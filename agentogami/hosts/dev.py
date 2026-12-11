"""`agentogami dev`: a local host for a client project, started from its folder in one command (the developer on-ramp).

What `agentogami dev` does, in a project made by `agentogami new`:

1. **This machine and `dev` only.** The host binds a loopback address (`--bind`, else `AGENTOGAMI_BIND`, else 127.0.0.1)
   on `deploy/dev.yaml`. Any other address, and `--env` other than `dev`, is refused before anything starts
   (`DevRefused`: one line, exit 2), and `dev_checks` refuses the same again on the settings the host is built on.
2. **A database.** The one the host would use when one is named: `AGENTOGAMI_DATABASE_URL`,
   `AGENTOGAMI_DATABASE_URL_SECRET`, or the variable of the deploy file's `state.postgres_dsn` (the template's is
   `AGENTOGAMI_SECRET_POSTGRES_DSN`). Otherwise a throwaway `pgvector/pgvector:pg16` container on a free port of
   127.0.0.1, its data in memory (`--tmpfs`), removed when dev ends (`throwaway_database`). Without Docker it prints the
   one line to set, and exits 2.
3. **Both migration phases**, expand then contract, on that database (`kernel/state/migrate.py:upgrade`), before the host
   opens its kernel.
4. **One token, for this process only.** A new random token at each start, written to `.agentogami/dev-token` (mode
   0600; the template's `.gitignore` lists `.agentogami/`). It joins the token table in memory: one entry added to the
   loaded deploy file (never to the file on disk) whose secret reference only this process answers, from memory
   (`DevSecrets`), and the host keeps its sha256 as it does for every token (`hosts/auth.py`). Nothing of it is in the
   database or in a file another host reads, so a host started the normal way, on the same folder and database, holds no
   entry it matches and answers 401. The next start of dev writes a new token, and the old one is accepted nowhere.
   Its person is `developer` in the client's own account: every role the agent's policy names, the scopes its tools
   ask for, the scopes a delivered agent's staff hold (`owner_access.STAFF_SCOPES`), and client staff, so the developer
   approves their own agent's actions through the approval route. A rule with `not_requester` still needs a second
   person, as everywhere. Never the operator scope.
5. **Dev defaults**, in memory only: the client id `dev` (`AGENTOGAMI_CLIENT_ID` when it is set); a model row the deploy
   file leaves out for a model the agent names, from the bundled price data, as the model screen fills one
   (`model_portal.model_facts`); and the `summarizer` role on the main model when the agent has none, through the function
   a designed agent's build uses (`built_agent_base.resolved_summarizer`), so a long conversation compacts.
6. **The host**, as `python -m agentogami.hosts` serves it (`__main__._run`), with the API docs on (`/api/docs`,
   `hosts/delivery.py`) beside whatever the client's own delivery file turns on. It prints the address and where the token
   file is, never the token. The chat page is the host's own: served when `AGENTOGAMI_UI_DIR` names the built UI and the
   delivery file has a widget. `agentogami run` (`hosts/dev_chat.py`) is the chat in the terminal.

Nothing here changes a default of the served host: `python -m agentogami.hosts` and every other command are as they were,
and `/api/docs` stays off unless a delivery file turns it on. The CLI's entry starts the one event loop, as the other
commands do (`loop.run_host`); nothing here runs a loop inside one.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import subprocess
import time
from collections.abc import Sequence
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from secrets import token_hex, token_urlsafe
from typing import Any

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import Secret, SecretRef, SecretResolver
from agentogami.hosts.client import ClientFiles
from agentogami.hosts.settings import BIND_VAR, CLIENT_ID_VAR, CLIENT_ROOT_VAR, ENV_VAR, PORT_VAR, HostSettings

__all__ = ["DEV_CLIENT_ID", "DEV_ENV", "DEV_IMAGE", "DEV_TOKEN_REF", "DEV_USER", "TOKEN_FILE", "DevRefused", "DevSecrets",
           "NoDocker", "dev_checks", "dev_client", "dev_delivery", "is_loopback", "migrate_dev", "start_dev",
           "throwaway_database", "write_token"]

DEV_ENV = "dev"
DEV_CLIENT_ID = "dev"   # NET-NEW (docs/REFERENCE-PARAMETERS.md "Developer on-ramp")
DEV_USER = "developer"  # the dev token's person, in the client's own account
DEV_IMAGE = "pgvector/pgvector:pg16"  # the database docs/QUICKSTART.md and the package's Compose file run
TOKEN_FILE = Path(".agentogami") / "dev-token"
# The reference of the dev token's entry. Only `DevSecrets` answers it, from this process's memory; it is first, so no
# environment variable of the same name is ever read for it.
DEV_TOKEN_REF = SecretRef(secret="agentogami-dev-token")
# NET-NEW (docs/REFERENCE-PARAMETERS.md "Developer on-ramp"): how long the throwaway database gets to accept connections
# once its container runs (the image is already there by then: `docker run` pulled it first).
DATABASE_READY_S = 60.0
DATABASE_POLL_S = 0.5
_DB_USER = _DB_NAME = "agentogami"

Docker = Callable[..., "tuple[int, str]"]


def run_docker(args: Sequence[str], *, timeout: float = 900, env: Mapping[str, str] | None = None) -> tuple[int, str]:
    """The Docker CLI, as `package.run_docker` runs it, with `env` added to the environment of this one `docker` process
    only (never to this process's own): how the throwaway database's password reaches `docker run -e POSTGRES_PASSWORD`
    without being on a command line another local user can read in the process list."""
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=False,
                              env=None if env is None else {**os.environ, **env})
    except FileNotFoundError:
        return 127, "docker is not installed"
    except subprocess.TimeoutExpired:
        return 124, f"docker {' '.join(args[:3])} timed out"
    return done.returncode, (done.stdout + done.stderr).strip()


class DevRefused(Exception):
    """`agentogami dev` cannot start: one line for stderr (`message`, never a secret) and the exit code (`code`)."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class NoDocker(DevRefused):
    """No database is named and Docker does not answer."""


def is_loopback(bind: str) -> bool:
    """Whether `bind` is an address of this machine only: a loopback IP (127.0.0.0/8, ::1) or `localhost`."""
    if bind.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(bind.strip().strip("[]")).is_loopback
    except ValueError:
        return False   # any other host name may resolve to an address the network reaches


def dev_checks(settings: HostSettings, env: str = DEV_ENV) -> None:
    """Dev mode only on a loopback address and on `deploy/dev.yaml`: `DevRefused` otherwise. Called on the CLI's options and
    again on the settings the host is built on, so no path reaches a dev host that the network can call."""
    if env != DEV_ENV or settings.env != DEV_ENV:
        raise DevRefused(f"dev mode runs only on deploy/{DEV_ENV}.yaml (--env {DEV_ENV}); start another environment "
                         "with python -m agentogami.hosts")
    if not is_loopback(settings.bind):
        raise DevRefused(f"dev mode binds only a loopback address such as 127.0.0.1, not {settings.bind}: its token is a "
                         "local developer's; serve a network with python -m agentogami.hosts and a deploy file's tokens")


class DevSecrets:
    """The host's resolver with the dev token answered first, from this process's memory (`DEV_TOKEN_REF`); every other
    reference goes to the host's own resolver. The value never prints (`Secret`, and this `repr`)."""

    def __init__(self, token: str, then: SecretResolver) -> None:
        self._token = Secret(token)
        self._then = then

    async def resolve(self, ref: SecretRef) -> Secret:
        if ref == DEV_TOKEN_REF:
            return self._token
        return await self._then.resolve(ref)

    def __repr__(self) -> str:
        return f"DevSecrets(dev token, then {type(self._then).__name__})"


def new_token() -> str:
    """A random token for one start of dev: 43 URL-safe characters (256 bits), well over the host's 16."""
    return token_urlsafe(32)


def write_token(root: Path, token: str) -> Path:
    """Write `token` to `<root>/.agentogami/dev-token`, readable by its owner only (0600; the folder 0700), replacing the
    one an earlier start wrote. Returns the file's path."""
    folder = root / TOKEN_FILE.parent
    folder.mkdir(mode=0o700, exist_ok=True)
    path = root / TOKEN_FILE
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(token + "\n")
    os.chmod(path, 0o600)   # a file an earlier start (or a person) made keeps its mode through os.open: set it
    return path


def dev_delivery(client: ClientFiles) -> Any:
    """The client's delivery file with the API docs on, or only the docs when it has none (`hosts/delivery.py`)."""
    from agentogami.hosts.delivery import DeliveryConfig, load_delivery

    found = load_delivery(client)
    return DeliveryConfig(docs=True, openai=False) if found is None else found.model_copy(update={"docs": True})


def _filled_models(client: ClientFiles) -> ClientFiles:
    """The deploy file with a row, from the bundled price data, for each model the agent names on one of its providers that
    the file does not list (`model_portal.model_facts`). A model the data does not know is left out: compose then refuses
    it at the start, as it would without dev."""
    from agentogami.hosts.model_portal import PROVIDERS, model_facts

    raw = client.deploy.model_dump(mode="json")
    added = False
    for role in client.spec.models.values():
        provider, _, name = role.model.partition(":")
        rows = (raw["providers"].get(provider) or {}).get("models")
        choice = PROVIDERS.get(provider)
        if rows is None or name in rows or choice is None or choice.prices_id is None:
            continue
        try:
            facts = model_facts(choice, name, window=None, prices=None, max_output=role.max_output_tokens)
        except ValueError:
            continue
        rows[name] = {**facts, "price_source": "the bundled genai-prices data, filled in by agentogami dev"}
        added = True
    if not added:
        return client
    return replace(client, deploy=type(client.deploy).model_validate(raw))


def _with_summarizer(client: ClientFiles) -> ClientFiles:
    """The agent with the `summarizer` role on its main model when it has none (`resolved_summarizer`)."""
    from agentogami.hosts.built_agent_base import resolved_summarizer

    spec = client.spec
    if "summarizer" in spec.models:
        return client
    raw = spec.model_dump(mode="json")
    raw["models"]["summarizer"] = resolved_summarizer(True, spec.models["main"]).model_dump(mode="json")
    return replace(client, spec=type(spec).model_validate(raw))


def _with_dev_token(client: ClientFiles, client_id: str) -> ClientFiles:
    """The deploy file with the dev token's entry (the module docstring, point 4). The client's folder must be importable:
    the scopes are read from its tools."""
    from agentogami.hosts.owner_access import STAFF_SCOPES
    from agentogami.kernel.compose import IdentitySpec, TokenSpec
    from agentogami.kernel.compose.tools import collect_bindings

    spec = client.spec
    tools = {scope for binding in collect_bindings(spec.tools.modules, _client_root=client.root)
             for scope in binding.spec.scopes}
    roles = sorted(spec.policy.roles)
    scopes = sorted({*STAFF_SCOPES, *tools, *(scope for role in roles for scope in spec.policy.roles[role])})
    entry = TokenSpec(token=DEV_TOKEN_REF, account=client_id, user=DEV_USER, scopes=tuple(scopes), roles=tuple(roles),
                      client_staff=True)
    identity = client.deploy.identity
    raw = client.deploy.model_dump(mode="json")
    raw["identity"] = IdentitySpec(tokens=(*identity.tokens, entry), google=identity.google).model_dump(mode="json")
    return replace(client, deploy=type(client.deploy).model_validate(raw))


def dev_client(client: ClientFiles, client_id: str) -> ClientFiles:
    """The loaded client with the dev defaults and the dev token's entry, in memory (the module docstring, points 4-5)."""
    return _with_dev_token(_with_summarizer(_filled_models(client)), client_id)


def database_named(settings: HostSettings, client: ClientFiles, environ: Mapping[str, str]) -> bool:
    """Whether the host has a database to use: a URL or a secret reference in the settings, or the variable of the deploy
    file's `state.postgres_dsn` set (the host's resolver reads the environment)."""
    if settings.database_url is not None or settings.database_url_secret is not None:
        return True
    return bool(environ.get(variable_for(client.deploy.state.postgres_dsn), "").strip())


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _last_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1][:300] if lines else "no output"


@contextmanager
def throwaway_database(docker: Docker, *, say: Callable[[str], None], ready_s: float = DATABASE_READY_S,
                       sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> Iterator[str]:
    """A `pgvector/pgvector:pg16` container on a free port of 127.0.0.1, its data in memory, for the block; yields its URL
    and removes the container when the block ends, however it ends. `NoDocker` when Docker does not answer, `DevRefused`
    when the container does not start or answer (`docker`: `run_docker`'s shape, which a test replaces; the password goes
    to it as `env`, never as an argument)."""
    code, _ = docker(["version", "--format", "{{.Server.Version}}"], timeout=30)
    if code != 0:
        raise NoDocker("no database: none is named and Docker is not available to start one")
    port, password = _free_port(), token_hex(16)
    name = f"agentogami-dev-{token_hex(4)}"
    say(f"agentogami dev: starting a throwaway database ({DEV_IMAGE}) on 127.0.0.1:{port}, its data in memory; "
        "the first start downloads the image")
    code, output = docker(["run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:5432",
                           "--tmpfs", "/var/lib/postgresql/data", "-e", f"POSTGRES_USER={_DB_USER}",
                           "-e", "POSTGRES_PASSWORD", "-e", f"POSTGRES_DB={_DB_NAME}", DEV_IMAGE],
                          env={"POSTGRES_PASSWORD": password})   # by the `docker` process's environment, never its arguments
    try:
        if code != 0:
            raise DevRefused(f"docker could not start {DEV_IMAGE}: {_last_line(output).replace(password, '***')}")
        # The image's first start runs its set-up on a server that listens on the socket file only; the TCP check answers
        # once the real server is up.
        deadline = clock() + ready_s
        while docker(["exec", name, "pg_isready", "-q", "-h", "127.0.0.1", "-U", _DB_USER, "-d", _DB_NAME],
                     timeout=30)[0] != 0:
            if clock() > deadline:
                raise DevRefused(f"the throwaway database did not accept connections within {ready_s:g} s")
            sleep(DATABASE_POLL_S)
        yield f"postgresql+psycopg://{_DB_USER}:{password}@127.0.0.1:{port}/{_DB_NAME}"
    finally:
        docker(["rm", "-f", name], timeout=60)


async def migrate_dev(settings: HostSettings, client: ClientFiles, secrets: SecretResolver) -> None:
    """Both migration phases on the host's database: expand, then contract (dev has no older deployment to stop)."""
    from alembic.util.exc import CommandError

    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.kernel.state.migrate import MigrationRefused, upgrade

    try:
        async with bootstrap(settings, secrets=secrets, database_ref=client.deploy.state.postgres_dsn) as host:
            await upgrade(host.engine)
            await upgrade(host.engine, contract=True)
    except MigrationRefused as error:   # its words name the step, never a value (`agentogami migrate` shows them too)
        raise DevRefused(str(error)) from None
    except CommandError:   # Alembic quotes the revision the database holds: not shown, as `agentogami migrate` does
        raise DevRefused("the database's migration history is not this release's; use another database") from None


async def _dev_host(settings: HostSettings, client: ClientFiles, secrets: SecretResolver, delivery: Any,
                    environ: Mapping[str, str], sandbox: Any) -> None:
    from agentogami.hosts.__main__ import _run
    from agentogami.hosts.code_sandbox import configured_code_sandbox

    dev_checks(settings)   # again, on what the host is built on
    await migrate_dev(settings, client, secrets)
    code_sandbox = configured_code_sandbox(environ)
    await _run(settings, client, secrets, delivery=delivery, **({} if sandbox is None else {"_task_sandbox": sandbox}),
               **({} if code_sandbox is None else {"_code_sandbox": code_sandbox}))


def serve_dev(settings: HostSettings, client: ClientFiles, secrets: SecretResolver, delivery: Any,
              environ: Mapping[str, str], sandbox: Any) -> None:
    """Migrate, then serve until a stop signal, on the process's one loop (`loop.run_host`)."""
    from agentogami.hosts.loop import run_host

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")  # as the host's
    logging.getLogger("alembic").setLevel(logging.WARNING)   # the migration's set-up lines say nothing to a developer
    run_host(_dev_host(settings, client, secrets, delivery, environ, sandbox))


def _say(line: str) -> None:
    print(line, flush=True)


def start_dev(*, root: Path, env: str = DEV_ENV, bind: str | None = None, port: int | None = None,
              environ: Mapping[str, str] | None = None, docker: Docker | None = None,
              serve: Callable[..., None] = serve_dev, say: Callable[[str], None] = _say) -> int:
    """`agentogami dev` in the project folder `root` (the module docstring). Returns the exit code; a refusal is
    `DevRefused`, one line. `docker` and `serve` are the Docker CLI and the host's run, which a test replaces."""
    from agentogami.hosts.__main__ import SERVICE_MISSING
    from agentogami.hosts.client import load_client, put_client_on_path
    from agentogami.hosts.provider_keys import host_secrets
    from agentogami.hosts.refusals import REFUSED, refusal_for
    from agentogami.hosts.start_checks import check_start

    if SERVICE_MISSING is not None:
        raise DevRefused(f"{SERVICE_MISSING} is not installed: install agentogami[service] (the host's API)")
    if docker is None:
        docker = run_docker
    environ = dict(os.environ if environ is None else environ)
    chosen = (bind if bind is not None else environ.get(BIND_VAR, "")).strip() or "127.0.0.1"
    environ.update({ENV_VAR: env, BIND_VAR: chosen, CLIENT_ROOT_VAR: environ.get(CLIENT_ROOT_VAR) or str(root)})
    if not environ.get(CLIENT_ID_VAR, "").strip():
        environ[CLIENT_ID_VAR] = DEV_CLIENT_ID
    if port is not None:
        environ[PORT_VAR] = str(port)
    settings = None
    try:
        settings = HostSettings.from_env(environ)
        dev_checks(settings, env)   # before anything is loaded, started or written
        client = load_client(settings.client_root, DEV_ENV)
        put_client_on_path(client.root)   # the tools import: their scopes, and `validate`
        client = dev_client(client, settings.client_id)
        token = new_token()
        secrets = DevSecrets(token, host_secrets(environ))
        sandbox = check_start(settings, client, environ, secrets)
        delivery = dev_delivery(client)
        with _database(settings, client, environ, docker, say) as settings:
            path = write_token(settings.client_root, token)
            scheme_host = f"[{settings.bind}]" if ":" in settings.bind else settings.bind
            say(f"agentogami dev: starting {client.spec.name} on http://{scheme_host}:{settings.port} (API docs: /api/docs); "
                f"the token is in {path}; chat with `agentogami run` in this folder; stop with Ctrl+C")
            serve(settings, client, secrets, delivery, environ, sandbox)
    except REFUSED as error:
        refusal = refusal_for(error, settings)
        raise DevRefused(refusal.why, refusal.code) from None
    return 0


@contextmanager
def _database(settings: HostSettings, client: ClientFiles, environ: Mapping[str, str], docker: Docker,
              say: Callable[[str], None]) -> Iterator[HostSettings]:
    """The settings on the named database, or on a throwaway one for the block (the module docstring, point 2)."""
    if database_named(settings, client, environ):
        yield settings
        return
    try:
        with throwaway_database(docker, say=say) as url:
            yield replace(settings, database_url=url)
    except NoDocker as refused:   # raised before the block starts, never by it
        variable = variable_for(client.deploy.state.postgres_dsn)
        raise DevRefused(f"{refused.message}. Install Docker, or run Postgres 16 with pgvector and name it:\n"
                         f"  export {variable}=postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/DATABASE") from None

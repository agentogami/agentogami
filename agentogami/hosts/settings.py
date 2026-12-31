"""The host's settings, read from the environment (work item 02.40; runtime-hosts.md section 4
"Defaults" and section 2 row design section 4.4 L328-331; rule 5).

`HostSettings.from_env()` reads what the process needs to start and refuses a bad value by the name of
its variable, never its value (`SettingsError`): a refusal message, a log line and the `repr` of the
record carry no password. The client the deployment serves is required; the database is given here or by
the client's deploy file (see below); the rest has the defaults of the spec and is overridable from its own
variable, with a range check.

| Variable | Field | Default |
|---|---|---|
| `AGENTOGAMI_DATABASE_URL` | `database_url` | a `postgresql+psycopg://` URL (dev and CI); at most one of these two |
| `AGENTOGAMI_DATABASE_URL_SECRET` | `database_url_secret` | ... or the name of a secret that holds that URL (see below) |
| `AGENTOGAMI_CLIENT_ID` | `client_id` | none: required (see below) |
| `AGENTOGAMI_CLIENT_ROOT` | `client_root` | the working directory: the client's folder, with `agent.yaml` (02.42) |
| `AGENTOGAMI_ENV` | `env` | `dev`: the deploy file is `deploy/<env>.yaml` (02.42) |
| `AGENTOGAMI_ARTIFACTS_DIR` | `artifacts_dir` | `<data dir>/agentogami/artifacts` (see below) |
| `AGENTOGAMI_LEASE_S` | `lease_s` | 30 |
| `AGENTOGAMI_RENEW_EVERY_S` | `renew_every_s` | 10 |
| `AGENTOGAMI_SCAN_EVERY_S` | `scan_every_s` | 5 |
| `AGENTOGAMI_DRAIN_S` | `drain_s` | 30 |
| `AGENTOGAMI_LOOP_STALL_WARN_S` | `loop_stall_warn_s` | 5 |
| `AGENTOGAMI_CLAIM_LIMIT` | `claim_limit` | 8 (see below) |
| `AGENTOGAMI_CLAIM_EVERY_S` | `claim_every_s` | 1 (see below) |
| `AGENTOGAMI_OTHER_VERSION_WAIT_S` | none: `other_version_wait_from_env` | 0 (see below) |
| `AGENTOGAMI_BIND` | `bind` | `127.0.0.1` (see below) |
| `AGENTOGAMI_PORT` | `port` | 8000; 0 asks the OS for a free port |
| `AGENTOGAMI_MAX_BODY_BYTES` | `max_body_bytes` | 10,000,000 (see below) |
| `AGENTOGAMI_UI_DIR` | `ui_dir` | none: the host serves no UI files (see below) |
| `AGENTOGAMI_OWNER_ACCESS` | `owner_access` | none: only the deploy file's tokens sign in (see below) |
| `AGENTOGAMI_OWNER_IDENTITY` | `owner_identity_from_env()` | none: the owner is the client's own account, user `owner` (see below) |
| `AGENTOGAMI_MODEL_OVERLAY` | `model_overlay` | none: no model screen (see below) |

- **The client.** An artifact store holds one client's bytes (one deployment per client in v1, design
  section 16 A3), so it is built for a `client_id`; every row carries it too. There is no default: a
  client's name is not a value to invent. The client's files are in `client_root` (`agent.yaml`, and
  `deploy/<env>.yaml` for the environment `env`, a plain name as `agentogami check --env` takes it), which
  `python -m agentogami.hosts` loads before any database (`hosts/client.py`, 02.42).
- **The artifacts folder** is the `agentogami/artifacts` folder of the data directory the vault already
  uses (`brain.ext.vault`: `AGENTOGAMI_DATA_DIR`, else `LOCALAPPDATA` on Windows or `XDG_DATA_HOME`
  elsewhere). A deployment sets `AGENTOGAMI_ARTIFACTS_DIR` to a volume it keeps; the store creates the
  folder on its first `put`.
- **The timings** are the spec's defaults (lease 30 s, renewal every 10 s, scan every 5 s, drain 30 s;
  tunes them in stage 2) and rule 5's 5 s stall threshold. A renewal must come before the
  lease runs out, so `renew_every_s` is below `lease_s`: the record refuses any other pair however it is
  built (`from_env`, the constructor or `dataclasses.replace`), with a `SettingsError` naming
  `AGENTOGAMI_RENEW_EVERY_S`.
- **The worker's claims (02.41).** `claim_limit` is how many runs the worker holds at once (it claims only
  for its free slots: a live concurrency cap, not a per-pass batch; runtime-hosts.md section 10: in stage 2
  the worker's claim limit bounds concurrency), and `claim_every_s` how often it looks for runs to claim.
  The limit is a whole number from 1 to `MAX_CLAIM_LIMIT`.
- **Another version's runs.** A host claims every run of its client, also one that another version of the agent admitted. While two
  versions of one agent run side by side (the Go live deployer moves visitors from one to the other), each leaves the other's runs
  alone for `AGENTOGAMI_OTHER_VERSION_WAIT_S` after they were admitted, so a run is answered by the version it was asked of; after that wait nobody
  else took it, and this host does. 0 for every host that is not one of two versions: Studio's runs many agents' runs, and waits for none.
- **The database URL, or a reference to it (02.49, 02.42).** At most one of `AGENTOGAMI_DATABASE_URL` and
  `AGENTOGAMI_DATABASE_URL_SECRET` is set; both is a `SettingsError` naming both variables, never a value, and a
  blank one counts as unset. With neither, the database is the deploy file's `state.postgres_dsn` (the
  `{secret: name}` entry of design section 12.2 L1215). `from_env` never resolves a reference: it keeps it as
  a `SecretRef`, and `resolve_database_url` is the one seam that turns the settings and the deploy file's
  reference into a URL, through the `SecretResolver` port, before `bootstrap` builds the engine, in this order:
  the URL, then the variable's reference, then the deploy file's. None of the three is a `SettingsError`. The
  settings never hold the resolved URL, so nothing that prints them can show it.
- **The API's address (02.42).** `serve` listens on `bind`:`port`. The default is loopback, so a host started
  without a decision is not reachable from the network; a container sets `AGENTOGAMI_BIND=0.0.0.0` (the variable,
  and the default, of the legacy image: `deploy/Dockerfile` L25, `deploy/entrypoint.py` L52). The port's default is uvicorn's own and reference's
  (`backend/Dockerfile` L48); 0 is a free port the OS picks, which the ready line names.
- **The body cap (02.42).** A request body over `max_body_bytes` is 413 before it is read whole. The default is
  Hermes's `MAX_REQUEST_BYTES` (`gateway/platforms/api_server.py` L233, 10 MB): a start's body is one user input
  (I11: never a history), so 10 MB is far above any typed or pasted input and still bounds what one request
  can make the process hold.
- **One port (Docker feature step 2).** With `AGENTOGAMI_UI_DIR` naming a folder of built UI files (the output of
  `npm run build` in `ui/`), the host also serves those files and adds the package nginx's security headers to every
  answer (`hosts/ui_files.py`), so the agent appliance needs no nginx. Unset, as behind the package's nginx, the host
  serves and adds nothing. A folder that does not exist, or holds neither `chat.html` nor `index.html`, is refused.
- **Owner access (Docker feature step 3).** With `AGENTOGAMI_OWNER_ACCESS` naming a file, the owner of an agent
  appliance signs in with a passphrase and makes API keys (`hosts/owner_access.py`), beside the deploy file's tokens. Its
  folder must exist. Unset, nothing changes. `AGENTOGAMI_OWNER_IDENTITY`, a JSON pair `["<account>", "<user>"]`, names the
  owner when it is not the client's own account and user `owner`: the appliance gives it the identity that approved the
  agent's connectors, so the keys the owner enters are the ones those connectors read.
- **The model screen (Docker feature step 4).** With `AGENTOGAMI_MODEL_OVERLAY` naming a file, and owner access and
  the sealed provider keys (`AGENTOGAMI_PROVIDER_KEYS`) on, the owner changes a role's provider and model there
  (`hosts/model_portal.py`); the supervisor applies the file at the next start. Its folder must exist.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from agentogami.contracts import SecretRef, SecretResolver

DATABASE_URL_VAR = "AGENTOGAMI_DATABASE_URL"
DATABASE_URL_SECRET_VAR = "AGENTOGAMI_DATABASE_URL_SECRET"
CLIENT_ID_VAR = "AGENTOGAMI_CLIENT_ID"
CLIENT_ROOT_VAR = "AGENTOGAMI_CLIENT_ROOT"
ENV_VAR = "AGENTOGAMI_ENV"
ARTIFACTS_DIR_VAR = "AGENTOGAMI_ARTIFACTS_DIR"
DATA_DIR_VAR = "AGENTOGAMI_DATA_DIR"  # the vault's (clients/brain/src/brain/ext/vault.py), reused for the default folder
BIND_VAR = "AGENTOGAMI_BIND"
PORT_VAR = "AGENTOGAMI_PORT"
MAX_BODY_BYTES_VAR = "AGENTOGAMI_MAX_BODY_BYTES"
DEPLOY_REF = "the deploy file's state.postgres_dsn"  # the third source of the database, after the two variables

# An environment's name, as `agentogami check --env` takes it (`cli._env_name`): it names the file
# `deploy/<env>.yaml`, so it cannot climb out of `deploy/` or read as an option.
ENV_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# NET-NEW (docs/REFERENCE-PARAMETERS.md has no row for a host's timings): the largest number of seconds
# a timing may be. A day is far above any lease, renewal, scan, drain or stall warning a host wants,
# and it keeps a typo such as 1e9 from making a dead worker's lease last 31 years.
MAX_SECONDS = 86_400.0

# OBSERVED (hermes): hermes-agent@0a374d167 hermes_cli/kanban_db_dispatch.py:DERIVED_MAX_IN_PROGRESS_CEILING
# (L1818: "never above 8 (more fan-out must be explicit in config)"), the most workers its dispatcher runs at
# once by default. Each of our runs is a task on the host's loop, not a process, and tunes it in stage 2.
CLAIM_LIMIT = 8
# NET-NEW (docs/REFERENCE-PARAMETERS.md has no row for it): the largest claim limit, a typo guard as
# `MAX_SECONDS` is; far above the 8 runs a host holds by default.
MAX_CLAIM_LIMIT = 256
# PROPOSED: how often the worker looks for runs to claim (a run saved in its own process wakes it at once). One second is the event stream's and the outbox
# relay's poll (spec 02.21 `POLL_S`; `agentogami/kernel/events/relay.py:IDLE_S`) and Hermes's floor for its
# dispatcher's interval (hermes-agent@0a374d167 gateway/kanban_watchers_dispatcher.py L54, "sanity floor").
CLAIM_EVERY_S = 1.0


class SettingsError(ValueError):
    """A setting is missing or refused. `variable` is the environment variable (or `DEPLOY_REF`, for the
    deploy file's database reference); the message names it and says what is wrong, and never carries the
    value, which may be a secret."""

    def __init__(self, variable: str, problem: str) -> None:
        self.variable = variable
        super().__init__(f"{variable} {problem}")


async def resolve_database_url(
    settings: HostSettings, secrets: SecretResolver | None, database_ref: SecretRef | None = None
) -> str:
    """The database URL: the settings' URL; else the value of the settings' secret reference; else the value of
    `database_ref`, the deploy file's `state.postgres_dsn` (02.42). A reference is resolved through `secrets` (the
    one seam of work item 02.49; `bootstrap` calls it before it builds the engine). The value is used without
    surrounding whitespace, as the plain variable is.

    None of the three is a `SettingsError` naming the variables. A reference and no resolver is a `SettingsError`
    naming where the reference came from. A reference that does not resolve raises the resolver's
    `SecretUnavailable` (the name and the kind, never a value) and nothing is built. The caller validates the
    URL, as for the plain variable.
    """
    if settings.database_url is not None:
        return settings.database_url
    reference, source = settings.database_url_secret, DATABASE_URL_SECRET_VAR
    if reference is None:
        reference, source = database_ref, DEPLOY_REF
    if reference is None:
        raise SettingsError(
            DATABASE_URL_VAR,
            f"is not set, nor is {DATABASE_URL_SECRET_VAR}, nor {DEPLOY_REF}: set one of them",
        )
    if secrets is None:
        raise SettingsError(
            source,
            "names a secret reference, but this process was started without a secret resolver to read it with",
        )
    return (await secrets.resolve(reference)).reveal().strip()


def database_source(settings: HostSettings) -> str:
    """Where the database URL is read from, for a message: the URL variable, else the secret variable, else the
    deploy file's `state.postgres_dsn` (`DEPLOY_REF`), the order `resolve_database_url` reads them in. A name,
    never the value."""
    if settings.database_url is not None:
        return DATABASE_URL_VAR
    return DATABASE_URL_SECRET_VAR if settings.database_url_secret is not None else DEPLOY_REF


def _text(environ: Mapping[str, str], variable: str) -> str | None:
    """The variable's value without surrounding spaces, or ``None`` when it is unset or blank (an empty
    `VAR=` in a compose file means unset)."""
    value = environ.get(variable, "").strip()
    return value or None


def _required(environ: Mapping[str, str], variable: str) -> str:
    value = _text(environ, variable)
    if value is None:
        raise SettingsError(variable, "is not set: it is required")
    return value


def _at_most_one_database(url: str | None, reference: SecretRef | None) -> None:
    """The database is given as a URL or as a secret reference, not both (with neither, the deploy file's
    reference gives it: `resolve_database_url`). The message names both variables and holds neither value."""
    if url is not None and reference is not None:
        raise SettingsError(DATABASE_URL_VAR, f"and {DATABASE_URL_SECRET_VAR} are both set: set at most one")


def _renewal_before_lease(lease_s: float, renew_every_s: float) -> None:
    """A renewal every `renew_every_s` keeps a `lease_s` lease only if it comes first (02.41 review F8)."""
    if not renew_every_s < lease_s:
        raise SettingsError(
            "AGENTOGAMI_RENEW_EVERY_S", "must be less than AGENTOGAMI_LEASE_S: a lease is renewed before it runs out"
        )


def _env_name(environ: Mapping[str, str]) -> str:
    """`AGENTOGAMI_ENV`, `dev` when unset; a name `ENV_NAME` refuses is refused without being echoed."""
    env = _text(environ, ENV_VAR) or "dev"
    if not ENV_NAME.match(env):
        raise SettingsError(
            ENV_VAR, "must be an environment's plain name (letters, digits, '.', '_' or '-', starting with a letter "
            "or a digit), such as dev or prod: it names the deploy file deploy/<env>.yaml"
        )
    return env


def _seconds(environ: Mapping[str, str], variable: str, default: float, *, allow_zero: bool = False) -> float:
    """The variable as a number of seconds in (0, MAX_SECONDS] ([0, MAX_SECONDS] when `allow_zero`)."""
    raw = _text(environ, variable)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SettingsError(variable, "must be a number of seconds") from None
    if not math.isfinite(value) or value > MAX_SECONDS or value < 0 or (value == 0 and not allow_zero):
        low = "at least 0" if allow_zero else "more than 0"
        raise SettingsError(variable, f"must be {low} and at most {MAX_SECONDS:g} seconds")
    return value


def _count(environ: Mapping[str, str], variable: str, default: int, most: int) -> int:
    """The variable as a whole number in [1, most]."""
    raw = _text(environ, variable)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0  # not a whole number: refused below, with the range
    if not 1 <= value <= most:
        raise SettingsError(variable, f"must be a whole number from 1 to {most}")
    return value


def _whole(environ: Mapping[str, str], variable: str, default: int, low: int, high: int, what: str) -> int:
    """The variable as a whole number in [low, high], or `default` when it is unset; `what` says what it must be."""
    raw = _text(environ, variable)
    if raw is None:
        return default
    if not re.fullmatch(r"[0-9]+", raw) or not low <= int(raw) <= high:
        raise SettingsError(variable, f"must be {what}")
    return int(raw)


def _ui_dir(environ: Mapping[str, str]) -> Path | None:
    """`AGENTOGAMI_UI_DIR`: a folder of built UI files the host serves on its own port, or unset."""
    from agentogami.hosts.ui_files import UI_DIR_VAR, check_ui_dir

    text = _text(environ, UI_DIR_VAR)
    if text is None:
        return None
    folder = Path(text).absolute()
    problem = check_ui_dir(folder)
    if problem is not None:
        raise SettingsError(UI_DIR_VAR, problem)
    return folder


def _owner_access(environ: Mapping[str, str]) -> Path | None:
    """`AGENTOGAMI_OWNER_ACCESS`: the owner's access record of an agent appliance, or unset."""
    return _volume_file(environ, "AGENTOGAMI_OWNER_ACCESS")


def owner_identity_from_env(environ: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    """`AGENTOGAMI_OWNER_IDENTITY`: the appliance owner's (account, user) as a JSON pair, or unset (``os.environ`` by
    default). Read here, not kept on `HostSettings`, so the public settings record (the contract surface) is unchanged
   ; `HostSettings.from_env` still checks it, so a bad value stops the host at its start."""
    environ = os.environ if environ is None else environ
    text = _text(environ, "AGENTOGAMI_OWNER_IDENTITY")
    if text is None:
        return None
    try:
        pair = json.loads(text)
    except ValueError:
        pair = None
    if (not isinstance(pair, list) or len(pair) != 2
            or not all(isinstance(part, str) and part.strip() == part and 0 < len(part) <= 128 and part.isprintable()
                       for part in pair) or pair[0] == "*"):
        raise SettingsError("AGENTOGAMI_OWNER_IDENTITY", 'must be a JSON pair ["<account>", "<user>"] of plain names')
    return pair[0], pair[1]


def other_version_wait_from_env(environ: Mapping[str, str] | None = None) -> float:
    """How long this host leaves another version's runs alone (module docstring). Not a field of the public `HostSettings`:
    only the Go live deployer sets it, and a new constructor parameter is a MAJOR change of the public surface."""
    return _seconds(os.environ if environ is None else environ, "AGENTOGAMI_OTHER_VERSION_WAIT_S", 0.0, allow_zero=True)


def _volume_file(environ: Mapping[str, str], variable: str) -> Path | None:
    """A file of the agent appliance's volume, or unset: its folder must exist."""
    text = _text(environ, variable)
    if text is None:
        return None
    path = Path(text).absolute()
    if not path.parent.is_dir() or path.is_dir():
        raise SettingsError(variable, "must name a file in an existing folder (the appliance's volume)")
    return path


def _bind(environ: Mapping[str, str]) -> str:
    """`AGENTOGAMI_BIND`: a host name or an address, one word."""
    bind = _text(environ, BIND_VAR) or "127.0.0.1"
    if re.search(r"[\s\x00-\x1f\x7f]", bind):
        raise SettingsError(BIND_VAR, "must be one host name or address to listen on, such as 127.0.0.1 or 0.0.0.0")
    return bind


def _default_artifacts_dir(environ: Mapping[str, str]) -> Path:
    # Pattern from clients/brain/src/brain/ext/vault.py (L740-749, the default `vault.sqlite` folder), so the vault and
    # the artifacts share one data directory.
    base = _text(environ, DATA_DIR_VAR)
    if base is None:
        if os.name == "nt":
            base = _text(environ, "LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        else:
            base = _text(environ, "XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "agentogami" / "artifacts"


def _masked(url: str) -> str:
    """`url` for a log or a `repr`: no password and no query string (a libpq `?password=` is a password
    too). Whatever does not parse is not shown at all."""
    try:
        return make_url(url).set(query={}).render_as_string(hide_password=True)
    except (ArgumentError, ValueError):  # the parser's own message quotes the raw URL: do not pass it on
        return "<not a database URL>"



# L126 `chat_shutdown_drain_seconds`: the drain is a setting), with changes: standard library only
# (pydantic-settings is not a dependency); the database URL has no default, since reference's L32 default
# carries credentials; every number is range-checked; a refusal names the variable and not the value;
# and the `repr` masks the URL's password.
@dataclass(frozen=True, repr=False)
class HostSettings:
    """What a host process needs to start (a frozen record; `from_env` builds it). The database is
    `database_url` or `database_url_secret`, at most one of the two (the other is ``None``; with neither, the
    deploy file's `state.postgres_dsn`). The client's files are in `client_root`, on `deploy/<env>.yaml`."""

    database_url: str | None
    client_id: str
    artifacts_dir: Path
    database_url_secret: SecretRef | None = None
    lease_s: float = 30.0
    renew_every_s: float = 10.0
    scan_every_s: float = 5.0
    drain_s: float = 30.0
    loop_stall_warn_s: float = 5.0
    claim_limit: int = CLAIM_LIMIT
    claim_every_s: float = CLAIM_EVERY_S
    client_root: Path = field(default_factory=Path.cwd)
    env: str = "dev"
    bind: str = "127.0.0.1"
    port: int = 8000
    max_body_bytes: int = 10_000_000  # Hermes gateway/platforms/api_server.py L233 MAX_REQUEST_BYTES (the docstring)
    ui_dir: Path | None = None
    owner_access: Path | None = None
    model_overlay: Path | None = None

    def __post_init__(self) -> None:
        # Here, not in `from_env`, so every way a record is built (`from_env`, the constructor, as the tests'
        # `settings_for` does, and `dataclasses.replace`) is checked, and `open_kernel` needs no check of its own.
        _at_most_one_database(self.database_url, self.database_url_secret)
        _renewal_before_lease(self.lease_s, self.renew_every_s)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> HostSettings:
        """The settings in `environ` (``os.environ`` by default). Raises `SettingsError`, naming the
        variable, for one that is missing or refused."""
        environ = os.environ if environ is None else environ
        database_url = _text(environ, DATABASE_URL_VAR)
        secret_name = _text(environ, DATABASE_URL_SECRET_VAR)
        database_url_secret = None if secret_name is None else SecretRef(secret=secret_name)
        _at_most_one_database(database_url, database_url_secret)
        client_id = _required(environ, CLIENT_ID_VAR)
        client_root = _text(environ, CLIENT_ROOT_VAR)
        env = _env_name(environ)
        artifacts = _text(environ, ARTIFACTS_DIR_VAR)
        owner_identity_from_env(environ)   # Checked at the start; read where it is used
        other_version_wait_from_env(environ)
        return cls(  # `__post_init__` checks the renewal against the lease
            database_url=database_url,
            database_url_secret=database_url_secret,
            client_id=client_id,
            artifacts_dir=Path(artifacts).absolute() if artifacts else _default_artifacts_dir(environ),
            lease_s=_seconds(environ, "AGENTOGAMI_LEASE_S", cls.lease_s),
            renew_every_s=_seconds(environ, "AGENTOGAMI_RENEW_EVERY_S", cls.renew_every_s),
            scan_every_s=_seconds(environ, "AGENTOGAMI_SCAN_EVERY_S", cls.scan_every_s),
            drain_s=_seconds(environ, "AGENTOGAMI_DRAIN_S", cls.drain_s, allow_zero=True),
            loop_stall_warn_s=_seconds(environ, "AGENTOGAMI_LOOP_STALL_WARN_S", cls.loop_stall_warn_s),
            claim_limit=_count(environ, "AGENTOGAMI_CLAIM_LIMIT", cls.claim_limit, MAX_CLAIM_LIMIT),
            claim_every_s=_seconds(environ, "AGENTOGAMI_CLAIM_EVERY_S", cls.claim_every_s),
            client_root=Path(client_root).absolute() if client_root else Path.cwd(),
            env=env,
            bind=_bind(environ),
            port=_whole(environ, PORT_VAR, cls.port, 0, 65535, "a port number from 0 to 65535 (0: any free port)"),
            max_body_bytes=_whole(
                environ, MAX_BODY_BYTES_VAR, cls.max_body_bytes, 1, 2**63 - 1, "a positive whole number of bytes"
            ),
            ui_dir=_ui_dir(environ),
            owner_access=_owner_access(environ),
            model_overlay=_volume_file(environ, "AGENTOGAMI_MODEL_OVERLAY"),
        )

    def __repr__(self) -> str:
        shown = {field.name: getattr(self, field.name) for field in fields(self)}
        if self.database_url is not None:
            shown["database_url"] = _masked(self.database_url)
        return "HostSettings(" + ", ".join(f"{name}={value!r}" for name, value in shown.items()) + ")"

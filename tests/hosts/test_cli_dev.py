"""`agentogami dev` (hosts/dev.py): the developer on-ramp's local host. `agentogami run` is tests/hosts/test_cli_run.py.

Offline: Docker is never called (a recording stand-in takes `dev.run_docker`'s place) and the model is a scripted
transport.

The attacks:
- a dev host on an address the network reaches is refused (the CLI's `--bind`, the environment's `AGENTOGAMI_BIND`, and the
  settings the host is built on), and so is `--env` other than dev; nothing is started or written first;
- the dev token is refused by a host started the normal way on the same folder and database, even one whose environment
  holds a variable named for the dev token's reference; `/api/docs` is off there;
- the token file is 0600 in a 0700 folder, replaced at each start, and the token is in no printed line and no log line.
And: the command parses; without Docker and without a database, dev prints the one line to set and exits 2 without a
traceback; a throwaway database is on loopback with its data in memory and is removed however dev ends; a named database
starts no container; the dev defaults are applied in memory and no file of the project changes; dev's own migration
migrates the schema the tests use; the page docs/FIRST-AGENT.md builds a project that passes `agentogami check`.
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import re
import stat
import sys
import uuid
from types import SimpleNamespace
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts import cli
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.dev import (
    DEV_TOKEN_REF, DEV_USER, TOKEN_FILE, DevRefused, DevSecrets, dev_checks, dev_client, dev_delivery, migrate_dev, start_dev,
    write_token,
)
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import PgSchema, isolated_schema, run_async

postgres = pytest.mark.postgres

KEY_VARIABLE = variable_for(SecretRef(secret="anthropic_api_key"))
DSN_VARIABLE = variable_for(SecretRef(secret="postgres_dsn"))
FAKE_KEY = "sk-ant-fake-onramp-0123456789abcdef"  # a literal fake, never a real key


# ---- the project and the stand-ins ------------------------------------------------------------------------------------


_PROJECTS = iter(range(1, 10_000))


@pytest.fixture(autouse=True)
def _the_folder_is_the_project(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev serves the folder it runs in unless `AGENTOGAMI_CLIENT_ROOT` names another: a value left in the environment by
    a developer's shell or by an earlier test must not choose the project these tests serve."""
    monkeypatch.delenv("AGENTOGAMI_CLIENT_ROOT", raising=False)


def new_project(tmp_path: Path) -> Path:
    """A project `agentogami new` makes, with a package name of its own (the host imports it for good)."""
    name = f"onramp-agent{next(_PROJECTS)}-{os.getpid()}"
    target = tmp_path / name
    with contextlib.redirect_stdout(io.StringIO()):
        assert cli.main(["new", name, "--dir", str(target)]) == 0
    return target


@contextlib.contextmanager
def restored_path() -> Iterator[None]:
    """`sys.path` as it was before the block: the host puts the project first on it for good."""
    path = list(sys.path)
    try:
        yield
    finally:
        sys.path[:] = path


class Docker:
    """`dev.run_docker`'s shape, recording each call and the environment it is given (`envs`, by call). `answers` maps a command (`version`, `run`, `exec`, `rm`) to its
    (exit code, output); `fail` makes every call an assertion (a test where dev must not reach Docker)."""

    def __init__(self, fail: bool = False, **answers: tuple[int, str]) -> None:
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []
        self.fail = fail
        self.answers = answers

    def __call__(self, args, *, timeout: float = 900, env=None) -> tuple[int, str]:
        assert not self.fail, f"dev reached Docker: {args}"
        self.calls.append(list(args))
        self.envs.append(None if env is None else dict(env))
        return self.answers.get(args[0], (0, "ok"))

    def commands(self) -> list[str]:
        return [call[0] for call in self.calls]


class Served:
    """The host's run, recorded instead of started."""

    def __init__(self, raises: BaseException | None = None) -> None:
        self.seen: dict[str, Any] = {}
        self.raises = raises

    def __call__(self, settings, client, secrets, delivery, environ, sandbox) -> None:
        self.seen.update(settings=settings, client=client, secrets=secrets, delivery=delivery)
        if self.raises is not None:
            raise self.raises


def environment(**more: str) -> dict[str, str]:
    return {KEY_VARIABLE: FAKE_KEY, **more}


# ---- parsing ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [["dev"], ["dev", "--bind", "127.0.0.1", "--port", "8010"], ["dev", "--env", "dev"]])
def test_the_commands_parse(argv: list[str]) -> None:
    args = cli._parser().parse_args(argv)
    assert args.command == argv[0] and callable(args.handler)


@pytest.mark.parametrize("argv", [["dev", "--port", "0"], ["dev", "--port", "http"], ["dev", "extra"]])
def test_a_bad_option_is_a_usage_error(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(argv) == 2
    assert "Traceback" not in capsys.readouterr().err


# ---- the attacks: only loopback, only dev -----------------------------------------------------------------------------


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", "192.168.1.20", "10.0.0.5", "dev.example.com"])
def test_dev_refuses_an_address_the_network_reaches_before_anything_starts(tmp_path: Path, bind: str) -> None:
    root = new_project(tmp_path)
    served = Served()
    with pytest.raises(DevRefused) as refused:
        start_dev(root=root, bind=bind, environ=environment(), docker=Docker(fail=True), serve=served)
    assert refused.value.code == 2 and "loopback" in refused.value.message and bind in refused.value.message
    assert served.seen == {} and not (root / TOKEN_FILE.parent).exists()


def test_dev_refuses_a_public_bind_from_the_environment_and_on_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = new_project(tmp_path)
    with pytest.raises(DevRefused, match="loopback"):
        start_dev(root=root, environ=environment(AGENTOGAMI_BIND="0.0.0.0"), docker=Docker(fail=True), serve=Served())
    monkeypatch.chdir(root)
    monkeypatch.setattr("agentogami.hosts.dev.run_docker", Docker(fail=True))
    assert cli.main(["dev", "--bind", "0.0.0.0"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("agentogami dev: dev mode binds only a loopback address") and "Traceback" not in err
    assert not (root / TOKEN_FILE.parent).exists()


@pytest.mark.parametrize("bind", ["127.0.0.1", "127.0.0.2", "::1", "localhost"])
def test_a_loopback_address_is_accepted(tmp_path: Path, bind: str) -> None:
    root = new_project(tmp_path)
    served = Served()
    with restored_path():
        assert start_dev(root=root, bind=bind, environ=environment(**{DSN_VARIABLE: "postgresql+psycopg://u:p@127.0.0.1/d"}),
                         docker=Docker(fail=True), serve=served) == 0
    assert served.seen["settings"].bind == bind


def test_dev_refuses_another_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    root = new_project(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setattr("agentogami.hosts.dev.run_docker", Docker(fail=True))
    assert cli.main(["dev", "--env", "prod"]) == 2
    err = capsys.readouterr().err
    assert "dev mode runs only on deploy/dev.yaml" in err and "Traceback" not in err
    assert not (root / TOKEN_FILE.parent).exists()


@pytest.mark.parametrize("fields", [{"bind": "0.0.0.0"}, {"env": "prod"}])
def test_the_host_built_for_dev_refuses_the_same_on_its_own_settings(tmp_path: Path, fields: dict[str, str]) -> None:
    """The check runs again on the settings the host is built on (`_dev_host`), so no caller reaches a dev host the network
    can call by building the settings itself."""
    from agentogami.hosts.dev import _dev_host

    settings = HostSettings(database_url=None, client_id="dev", artifacts_dir=tmp_path, **fields)
    with pytest.raises(DevRefused):
        dev_checks(settings)
    with pytest.raises(DevRefused):
        run_async(_dev_host(settings, None, None, None, {}, None))  # refused before the database or the client is read


# ---- the database -----------------------------------------------------------------------------------------------------


def test_without_docker_and_without_a_database_dev_prints_the_line_to_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = new_project(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setenv(KEY_VARIABLE, FAKE_KEY)
    for variable in (DSN_VARIABLE, "AGENTOGAMI_DATABASE_URL", "AGENTOGAMI_DATABASE_URL_SECRET", "AGENTOGAMI_BIND"):
        monkeypatch.delenv(variable, raising=False)
    docker = Docker(version=(127, "docker is not installed"))
    monkeypatch.setattr("agentogami.hosts.dev.run_docker", docker)
    with restored_path():
        code = cli.main(["dev"])
    err = capsys.readouterr().err
    assert code == 2 and "Traceback" not in err
    assert "Docker is not available" in err
    assert f"export {DSN_VARIABLE}=postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/DATABASE" in err
    assert docker.commands() == ["version"], "no container was tried"
    assert not (root / TOKEN_FILE).exists()


def test_dev_starts_a_throwaway_database_on_loopback_and_removes_it(tmp_path: Path) -> None:
    root = new_project(tmp_path)
    docker, served = Docker(), Served()
    with restored_path():
        assert start_dev(root=root, environ=environment(), docker=docker, serve=served, say=lambda line: None) == 0
    assert docker.commands()[:3] == ["version", "run", "exec"] and docker.commands()[-1] == "rm"
    run = docker.calls[1]
    name = run[run.index("--name") + 1]
    port = re.fullmatch(r"127\.0\.0\.1:(\d+):5432", run[run.index("-p") + 1]).group(1)
    assert run[-1] == "pgvector/pgvector:pg16" and run[run.index("--tmpfs") + 1] == "/var/lib/postgresql/data"
    assert docker.calls[-1] == ["rm", "-f", name]
    url = served.seen["settings"].database_url
    assert re.fullmatch(rf"postgresql\+psycopg://agentogami:[0-9a-f]{{32}}@127\.0\.0\.1:{port}/agentogami", url)


def test_the_throwaway_databases_password_is_on_no_command_line_and_in_no_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """The attack: a local user reads the process list. The password reaches `docker run -e POSTGRES_PASSWORD` through the
    `docker` process's environment only; no argument of any docker call, no printed line and no log line holds it."""
    root = new_project(tmp_path)
    docker, served, printed = Docker(), Served(), []
    before = dict(os.environ)
    with restored_path(), caplog.at_level(logging.DEBUG):
        start_dev(root=root, environ=environment(), docker=docker, serve=served, say=printed.append)
    url = served.seen["settings"].database_url
    password = re.fullmatch(r"postgresql\+psycopg://agentogami:([0-9a-f]{32})@.*", url).group(1)
    run_at = docker.commands().index("run")
    assert docker.envs[run_at] == {"POSTGRES_PASSWORD": password}
    assert "POSTGRES_PASSWORD" in docker.calls[run_at] and all(env is None for i, env in enumerate(docker.envs) if i != run_at)
    arguments = " ".join(" ".join(call) for call in docker.calls)
    assert password not in arguments
    assert "://" not in arguments, "no DSN on a command line"
    shown = "\n".join(printed) + capsys.readouterr().out + "\n".join(record.getMessage() for record in caplog.records)
    assert password not in shown
    assert dict(os.environ) == before, "never put in the dev process's own environment"


def test_the_docker_runner_gives_the_environment_to_that_one_process_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentogami.hosts import dev

    seen: list[Any] = []
    before = dict(os.environ)

    def run(argv, **options):
        seen.append((argv, options.get("env")))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dev.subprocess, "run", run)
    dev.run_docker(["run", "-e", "POSTGRES_PASSWORD", "img"], env={"POSTGRES_PASSWORD": "p" * 32})
    dev.run_docker(["version"])
    (argv, env), (_, plain) = seen
    assert argv == ["docker", "run", "-e", "POSTGRES_PASSWORD", "img"] and env["POSTGRES_PASSWORD"] == "p" * 32
    assert env["PATH"] == os.environ["PATH"], "the rest of the environment is kept, so docker is found"
    assert plain is None and dict(os.environ) == before


def test_the_throwaway_database_is_removed_when_the_host_fails(tmp_path: Path) -> None:
    root = new_project(tmp_path)
    docker = Docker()
    with restored_path(), pytest.raises(RuntimeError, match="host broke"):
        start_dev(root=root, environ=environment(), docker=docker, serve=Served(RuntimeError("host broke")),
                  say=lambda line: None)
    assert docker.commands()[-1] == "rm"


def test_a_database_that_never_answers_is_refused_and_removed(tmp_path: Path) -> None:
    from agentogami.hosts.dev import throwaway_database

    docker = Docker(exec=(2, "no response"))
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    with pytest.raises(DevRefused, match="did not accept connections"):
        with throwaway_database(docker, say=lambda line: None, ready_s=3, sleep=sleep, clock=lambda: now[0]):
            pass
    assert docker.commands()[-1] == "rm"


def test_dev_uses_the_named_database_and_starts_no_container(tmp_path: Path) -> None:
    root = new_project(tmp_path)
    served = Served()
    with restored_path():
        start_dev(root=root, environ=environment(**{DSN_VARIABLE: "postgresql+psycopg://u:p@127.0.0.1:5999/d"}),
                  docker=Docker(fail=True), serve=served, say=lambda line: None)
    assert served.seen["settings"].database_url is None, "the deploy file's reference names it, as for the host"


# ---- the token and the dev defaults -----------------------------------------------------------------------------------


def test_the_token_file_is_the_owners_only_new_at_each_start_and_never_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    root = new_project(tmp_path)
    (root / TOKEN_FILE.parent).mkdir()
    (root / TOKEN_FILE).write_text("an old token someone made readable\n")
    os.chmod(root / TOKEN_FILE, 0o644)
    printed: list[str] = []
    tokens = []
    with restored_path(), caplog.at_level(logging.DEBUG):
        for _ in range(2):
            served = Served()
            start_dev(root=root, environ=environment(**{DSN_VARIABLE: "postgresql+psycopg://u:p@127.0.0.1/d"}),
                      docker=Docker(fail=True), serve=served, say=printed.append)
            tokens.append((root / TOKEN_FILE).read_text().strip())
            assert stat.S_IMODE(os.stat(root / TOKEN_FILE).st_mode) == 0o600
            assert repr(served.seen["secrets"]).count(tokens[-1]) == 0
    assert tokens[0] != tokens[1] and len(tokens[0]) >= 40
    shown = "\n".join(printed) + capsys.readouterr().out + "\n".join(record.getMessage() for record in caplog.records)
    assert str(root / TOKEN_FILE) in shown and "http://127.0.0.1:8000" in shown
    assert all(token not in shown for token in tokens)


def test_a_new_token_folder_is_the_owners_only(tmp_path: Path) -> None:
    path = write_token(tmp_path, "t" * 43)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700


def test_the_template_keeps_the_token_out_of_git(tmp_path: Path) -> None:
    root = new_project(tmp_path)
    assert ".agentogami/" in (root / ".gitignore").read_text().splitlines()


def test_dev_applies_its_defaults_in_memory_only(tmp_path: Path) -> None:
    root = new_project(tmp_path)
    agent_before = (root / "agent.yaml").read_text()
    deploy_before = (root / "deploy" / "dev.yaml").read_text()
    data = yaml.safe_load(agent_before)
    data["models"]["main"]["model"] = "anthropic:claude-haiku-4-5"   # a model the deploy file does not list
    (root / "agent.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    served = Served()
    with restored_path():
        start_dev(root=root, environ=environment(**{DSN_VARIABLE: "postgresql+psycopg://u:p@127.0.0.1/d"}),
                  docker=Docker(fail=True), serve=served, say=lambda line: None)
    settings, client = served.seen["settings"], served.seen["client"]
    assert settings.client_id == "dev" and settings.env == "dev"
    assert client.spec.models["summarizer"].model == "anthropic:claude-haiku-4-5", "the summarizer is the main model"
    row = client.deploy.providers["anthropic"].models["claude-haiku-4-5"]
    assert row.window > 0 and row.prices.input > 0 and "agentogami dev" in row.price_source
    [entry] = [token for token in client.deploy.identity.tokens if token.token == DEV_TOKEN_REF]
    assert (entry.account, entry.user, entry.client_staff) == ("dev", DEV_USER, True)
    assert "text.read" in entry.scopes and "operator" not in entry.scopes
    assert served.seen["delivery"].docs is True
    assert (root / "deploy" / "dev.yaml").read_text() == deploy_before, "no file of the project is changed"
    assert "summarizer" not in (root / "agent.yaml").read_text()


# ---- on Postgres: the token by construction, and run through the real routes -----------------------------------------


@pytest.fixture(scope="module")
def migrated(pg_schema: PgSchema) -> Iterator[PgSchema]:
    """A schema of this module's own, migrated by dev's own migration (both phases)."""
    with isolated_schema(pg_schema.url) as schema:
        settings = HostSettings(database_url=schema.url.render_as_string(hide_password=False), client_id="dev",
                                artifacts_dir=Path("/nonexistent"))
        no_reference = SimpleNamespace(deploy=SimpleNamespace(state=SimpleNamespace(postgres_dsn=None)))
        run_async(migrate_dev(settings, no_reference, EnvSecretResolver({})))
        yield schema


def _settings(schema: PgSchema, tmp_path: Path, root: Path, **fields: Any) -> HostSettings:
    return HostSettings(database_url=schema.url.render_as_string(hide_password=False), client_id=f"dev-{uuid.uuid4().hex[:12]}",
                        artifacts_dir=tmp_path / "blobs", client_root=root, **{"port": 0, **fields})


@postgres
def test_the_dev_token_is_refused_by_a_host_started_the_normal_way(migrated: PgSchema, tmp_path: Path) -> None:
    root = new_project(tmp_path)
    token = "dev-token-for-this-test-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4"
    settings = _settings(migrated, tmp_path, root)

    async def answers(client, secrets, delivery=None) -> dict[str, int]:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http, \
                bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), **({} if delivery is None else {"delivery": delivery}))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dev.test") as api:
                    bearer = {"Authorization": f"Bearer {token}"}
                    return {"run": (await api.get("/api/runs/run_x", headers=bearer)).status_code,
                            "approvals": (await api.get("/api/approvals", headers=bearer)).status_code,
                            "docs": (await api.get("/api/docs")).status_code}

    with restored_path():
        put_client_on_path(root)
        plain = load_client(root, "dev")
        developer = dev_client(plain, settings.client_id)
        dev = run_async(answers(developer, DevSecrets(token, EnvSecretResolver({KEY_VARIABLE: FAKE_KEY})),
                                dev_delivery(developer)))
        # The normal host on the same folder and database, its environment even holding a variable named for the dev
        # token's reference with the token's value: the deploy file has no entry that reads it.
        normal = run_async(answers(plain, EnvSecretResolver({KEY_VARIABLE: FAKE_KEY, variable_for(DEV_TOKEN_REF): token})))
    assert dev == {"run": 404, "approvals": 200, "docs": 200}, "the dev host knows the token: an unknown run is 404"
    assert normal == {"run": 401, "approvals": 401, "docs": 404}


# ---- docs/FIRST-AGENT.md ----------------------------------------------------------------------------------------------


def test_the_first_agent_page_builds_a_project_that_passes_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The page's tool, its import line and its prompt line, written as the page says into a project `new` made, pass
    `agentogami check --env dev` with the tool listed (its commands are parsed by tests/test_doc_commands.py)."""
    page = (Path(__file__).resolve().parents[2] / "docs" / "FIRST-AGENT.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```(\w+)\n(.*?)```", page, flags=re.S)
    [tool_code] = [code for kind, code in blocks if kind == "python" and "@tool(" in code]
    [import_line] = [code for kind, code in blocks if kind == "python" and code.startswith("from my_agent.tools")]
    [prompt_line] = [code for kind, code in blocks if kind == "text" and "units.km_to_miles" in code]
    root = tmp_path / "my-agent"
    with contextlib.redirect_stdout(io.StringIO()):
        assert cli.main(["new", "my-agent", "--dir", str(root)]) == 0
    (root / "src" / "my_agent" / "tools" / "units.py").write_text(tool_code, encoding="utf-8")
    with open(root / "src" / "my_agent" / "tools" / "__init__.py", "a", encoding="utf-8") as stream:
        stream.write(import_line)
    with open(root / "prompts" / "system.md", "a", encoding="utf-8") as stream:
        stream.write("\n" + prompt_line)
    monkeypatch.chdir(root)
    monkeypatch.setenv(KEY_VARIABLE, FAKE_KEY)
    monkeypatch.setenv(DSN_VARIABLE, "postgresql+psycopg://u:p@127.0.0.1:5999/d")
    capsys.readouterr()
    code = cli.main(["check", "--env", "dev"])
    shown = capsys.readouterr()
    assert code == 0, shown.out + shown.err
    assert "units.km_to_miles" in shown.out and "text.word_count" in shown.out

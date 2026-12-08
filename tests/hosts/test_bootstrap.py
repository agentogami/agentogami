"""T02.40, the bootstrap half (work item 02.40; runtime-hosts.md section 2 row `hosts.bootstrap` and
section 6 T02.40; design section 4.4 L328-331 and section 4.1 rule 3; rules 4 and 5).

`HostSettings.from_env` reads the process's settings from the environment and refuses a bad one by the
variable's name, never its value. `bootstrap(settings)` builds the engine, the unit of work factory and
the artifact store, in that order, and releases them in reverse on a failed start and on stop. `python -m
agentogami.hosts` runs it under the host's loop until a stop signal. The Postgres tests run on the
`pg_schema` fixture (an empty schema; they need no tables).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool
from wiring_harness import DSN_VARIABLE, FAKE_KEY, KEY_VARIABLE, copy_client, restored_imports

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.contracts import ArtifactMissing, ArtifactStore, Scope, StateUnavailable
from agentogami.hosts import bootstrap as bootstrap_module
from agentogami.hosts.bootstrap import Host, bootstrap
from agentogami.hosts.settings import HostSettings, SettingsError
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import PgSchema, isolated_schema, run_async

postgres = pytest.mark.postgres  # the tests that need the Postgres test database

URL = "postgresql+psycopg://agentogami:s3cr3t-pw@127.0.0.1:5432/agentogami"
REQUIRED = {"AGENTOGAMI_DATABASE_URL": URL, "AGENTOGAMI_CLIENT_ID": "c1"}
OVERRIDABLE = {  # variable -> (field, default); the defaults are runtime-hosts.md section 4 and rule 5,
    # and the worker's claims (02.41: Hermes's default fan-out of 8, and a one-second poll)
    "AGENTOGAMI_LEASE_S": ("lease_s", 30),
    "AGENTOGAMI_RENEW_EVERY_S": ("renew_every_s", 10),
    "AGENTOGAMI_SCAN_EVERY_S": ("scan_every_s", 5),
    "AGENTOGAMI_DRAIN_S": ("drain_s", 30),
    "AGENTOGAMI_LOOP_STALL_WARN_S": ("loop_stall_warn_s", 5),
    "AGENTOGAMI_CLAIM_LIMIT": ("claim_limit", 8),
    "AGENTOGAMI_CLAIM_EVERY_S": ("claim_every_s", 1),
}


def _environ(**extra: str) -> dict[str, str]:
    return {**REQUIRED, **extra}


# --- settings ---------------------------------------------------------------------------------------


def test_host_settings_defaults_are_the_spec_ones(tmp_path: Path) -> None:
    settings = HostSettings.from_env(_environ(AGENTOGAMI_DATA_DIR=str(tmp_path)))
    assert settings.database_url == URL
    assert settings.client_id == "c1"
    assert {field: getattr(settings, field) for field, _ in OVERRIDABLE.values()} == {
        field: default for field, default in OVERRIDABLE.values()
    }
    assert settings.artifacts_dir == tmp_path / "agentogami" / "artifacts"
    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.lease_s = 1  # type: ignore[misc]


def test_host_settings_read_every_override(tmp_path: Path) -> None:
    artifacts = tmp_path / "blobs"
    settings = HostSettings.from_env(
        _environ(
            AGENTOGAMI_ARTIFACTS_DIR=str(artifacts),
            AGENTOGAMI_LEASE_S="60",
            AGENTOGAMI_RENEW_EVERY_S="20.5",
            AGENTOGAMI_SCAN_EVERY_S="2",
            AGENTOGAMI_DRAIN_S="0",
            AGENTOGAMI_LOOP_STALL_WARN_S="7.5",
            AGENTOGAMI_CLAIM_LIMIT="3",
            AGENTOGAMI_CLAIM_EVERY_S="0.25",
        )
    )
    assert settings.artifacts_dir == artifacts
    assert (settings.lease_s, settings.renew_every_s, settings.scan_every_s) == (60, 20.5, 2)
    assert (settings.drain_s, settings.loop_stall_warn_s) == (0, 7.5)
    assert (settings.claim_limit, settings.claim_every_s) == (3, 0.25)


def test_host_settings_empty_overrides_mean_the_default() -> None:
    """A compose file's `AGENTOGAMI_LEASE_S=` is an unset variable, not a zero."""
    settings = HostSettings.from_env(_environ(AGENTOGAMI_LEASE_S="", AGENTOGAMI_ARTIFACTS_DIR=" "))
    assert settings.lease_s == 30
    assert settings.artifacts_dir.name == "artifacts"


@pytest.mark.parametrize("missing", ["AGENTOGAMI_CLIENT_ID"])
@pytest.mark.parametrize("blank", [None, "", "   "], ids=["unset", "empty", "blank"])
def test_host_settings_refuse_a_missing_or_blank_required_variable(missing: str, blank: str | None) -> None:
    """The client id is required, and a blank value is a missing one; the refusal names the variable. The
    database URL is not required here since 02.42: the deploy file's `state.postgres_dsn` can give it, and
    `bootstrap` refuses none of the three (`test_missing_database_url_refuses_start`)."""
    environ = _environ(AGENTOGAMI_DATA_DIR="/nowhere")
    if blank is None:
        del environ[missing]
    else:
        environ[missing] = blank
    with pytest.raises(SettingsError) as refused:
        HostSettings.from_env(environ)
    assert refused.value.variable == missing
    assert missing in str(refused.value)
    assert URL not in str(refused.value)


def _bad_value_cases() -> list[Any]:
    cases = []
    for variable in OVERRIDABLE:
        bad_values = ["banana", "nan", "inf", "-1", "86401", "1e400", "10 s"]
        if variable != "AGENTOGAMI_DRAIN_S":  # a drain of 0 s is no drain: allowed
            bad_values.append("0")
        if variable == "AGENTOGAMI_CLAIM_LIMIT":  # a number of runs: whole, and at most 256
            bad_values += ["1.5", "257"]
        cases += [pytest.param(variable, bad, id=f"{variable}={bad}") for bad in bad_values]
    return cases


@pytest.mark.parametrize(("variable", "bad"), _bad_value_cases())
def test_host_settings_range_checks_name_the_variable_and_hide_the_value(variable: str, bad: str) -> None:
    with pytest.raises(SettingsError) as refused:
        HostSettings.from_env(_environ(**{variable: bad}))
    assert refused.value.variable == variable
    assert variable in str(refused.value)
    if bad != "0":  # the message itself says "86400": a lone zero cannot be told from its own digits
        assert bad not in str(refused.value), "a refused value is never echoed"
    assert URL not in str(refused.value)


def test_host_settings_renewal_must_come_before_the_lease_runs_out(tmp_path: Path) -> None:
    """A renewal every `renew_every_s` keeps a `lease_s` lease only if it comes first; with the default
    10 s renewal, a shorter lease is refused too. The record refuses it however it is built: from the
    environment, by its constructor (as the tests' `settings_for` builds it) and by `dataclasses.replace`, so
    no host reaches `open_kernel` with such a pair (02.41 review F8)."""
    good = HostSettings(database_url=URL, client_id="c1", artifacts_dir=tmp_path)
    builds: list[Callable[[], HostSettings]] = [
        lambda: HostSettings.from_env(_environ(AGENTOGAMI_LEASE_S="10", AGENTOGAMI_RENEW_EVERY_S="10")),
        lambda: HostSettings.from_env(_environ(AGENTOGAMI_LEASE_S="8")),
        lambda: HostSettings(database_url=URL, client_id="c1", artifacts_dir=tmp_path, lease_s=10, renew_every_s=15),
        lambda: dataclasses.replace(good, lease_s=10.0, renew_every_s=10.0),
    ]
    for build in builds:
        with pytest.raises(SettingsError) as refused:
            build()
        assert refused.value.variable == "AGENTOGAMI_RENEW_EVERY_S"
        assert "AGENTOGAMI_LEASE_S" in str(refused.value)
        assert URL not in str(refused.value)
    assert HostSettings.from_env(_environ(AGENTOGAMI_LEASE_S="11")).lease_s == 11
    assert dataclasses.replace(good, lease_s=11.0).lease_s == 11


@pytest.mark.parametrize(
    "url",
    [URL, URL + "?password=querysecret", "postgresql+psycopg://agentogami:s3cr3t-pw@127.0.0.1:5432/a?sslmode=require"],
)
def test_host_settings_repr_masks_the_password(url: str) -> None:
    settings = HostSettings.from_env(_environ(AGENTOGAMI_DATABASE_URL=url))
    for shown in (repr(settings), str(settings), f"{settings}", repr(dataclasses.replace(settings, lease_s=40))):
        assert "s3cr3t-pw" not in shown
        assert "querysecret" not in shown
        assert "agentogami:***@127.0.0.1:5432" in shown
        assert "client_id='c1'" in shown


# --- the database and the helpers the bootstrap tests share ---------------------------------------------

SCOPE = Scope(client_id="c1", tenant_id="t1")


@pytest.fixture(scope="module")
def hosts_db(pg_schema: PgSchema) -> Iterator[PgSchema]:
    """A schema of its own for this module, migrated to head (the artifact sweep reads its `artifacts` table)."""
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield schema


def _app_name() -> str:
    """A name only this test's connections carry, so the server can be asked how many are still open."""
    return f"agentogami-test-{uuid4().hex}"


def _url(schema: PgSchema, app: str) -> str:
    return schema.url.update_query_dict({"application_name": app}).render_as_string(hide_password=False)


def _settings(url: str, tmp_path: Path, **environ: str) -> HostSettings:
    return HostSettings.from_env(
        {
            "AGENTOGAMI_DATABASE_URL": url,
            "AGENTOGAMI_CLIENT_ID": "c1",
            "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs"),
            **environ,
        }
    )


def _open_connections(schema: PgSchema, app: str) -> int:
    """How many connections the server holds that were opened as `app`."""
    admin = create_engine(schema.url, poolclass=NullPool)
    try:
        with admin.connect() as connection:
            query = text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :app")
            return int(connection.execute(query, {"app": app}).scalar_one())
    finally:
        admin.dispose()


def _wait_until(condition: Callable[[], bool], what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


class RecordingEngine(AsyncEngine):
    """The real async engine, noting when it is disposed."""

    events: list[str]

    async def dispose(self, close: bool = True) -> None:
        self.events.append("engine.dispose")
        await super().dispose(close=close)


class FakeStore:
    """A store that holds something to release (`aclose`), to see the order the host releases in."""

    events: list[str]

    def __init__(self, root: Path, *, client_id: str, referenced: Any) -> None:
        self.events.append("store.make")

    async def aclose(self) -> None:
        self.events.append("store.aclose")


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Wrap the engine bootstrap makes so it notes `engine.make` and `engine.dispose`, in the list returned."""
    noted: list[str] = []
    real = bootstrap_module.make_engine

    def make_engine(url: Any, **kwargs: Any) -> RecordingEngine:
        engine = RecordingEngine(real(url, **kwargs).sync_engine)  # refuses a URL that is not Postgres first
        engine.events = noted
        noted.append("engine.make")
        return engine

    monkeypatch.setattr(bootstrap_module, "make_engine", make_engine)
    return noted


def _fail(what: str) -> Callable[..., Any]:
    def raise_it(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(what)

    return raise_it


# --- bootstrap ----------------------------------------------------------------------------------------


@postgres
def test_bootstrap_wires_every_port(hosts_db: PgSchema, tmp_path: Path) -> None:
    """Today's ports. Every field of `Host` is set and usable: a unit of work commits `SELECT 1`, the store
    puts and opens bytes, and its sweep reads the rows through the state component's `artifact_names`; the
    secret resolver is the one the host was given (02.42, C13: the kernel's provider keys are read with it)."""
    settings = _settings(_url(hosts_db, _app_name()), tmp_path)
    resolver = EnvSecretResolver({})

    async def scenario() -> None:
        async with bootstrap(settings, secrets=resolver) as host:
            assert [field.name for field in dataclasses.fields(host)] == [
                "settings", "engine", "units", "artifacts", "secrets"
            ]
            assert all(getattr(host, field.name) is not None for field in dataclasses.fields(host))
            assert host.settings is settings
            assert host.secrets is resolver
            assert isinstance(host.engine, AsyncEngine)
            assert not isinstance(host.engine.pool, NullPool), "the process engine is pooled (rule 4)"
            assert isinstance(host.units, SqlUnitOfWorkFactory)
            assert host.units.sessionmaker.kw["bind"] is host.engine, "the factory is on the process engine"
            assert isinstance(host.artifacts, ArtifactStore)

            async with host.units(SCOPE) as uow:
                assert (await uow.session.execute(text("SELECT 1"))).scalar_one() == 1

            ref = await host.artifacts.put(SCOPE, b"some bytes", "text/plain")
            assert await host.artifacts.open(ref) == b"some bytes"
            assert (settings.artifacts_dir / ref.name).is_file(), "the store writes under the settings' folder"

            old = time.time() - 3600
            os.utime(settings.artifacts_dir / ref.name, (old, old))
            swept = await host.artifacts.collect_unreferenced(datetime.now(timezone.utc))
            assert swept == 1, "the sweep asked the rows (none name the file) and removed the orphan"
            with pytest.raises(ArtifactMissing):
                await host.artifacts.open(ref)

    run_async(scenario())


@postgres
def test_the_process_engine_is_sized_for_the_claims(hosts_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """H1-06: the process engine's pool is `pool_for(claim_limit)`: a connection for each claimed run plus one response's
    widest batch (8), and a batch's worth more on demand. The second engine (F05.10) keeps SQLAlchemy's."""
    from agentogami.hosts.bootstrap import pool_for

    made: list[dict[str, Any]] = []
    real = bootstrap_module.make_engine

    def recording(url: Any, **kwargs: Any) -> Any:
        made.append(kwargs)
        return real(url, **kwargs)

    monkeypatch.setattr(bootstrap_module, "make_engine", recording)
    settings = _settings(_url(hosts_db, _app_name()), tmp_path)

    async def scenario() -> tuple[int, int]:
        async with bootstrap(settings) as host:
            pool = host.engine.pool
            return pool.size(), pool._max_overflow  # type: ignore[attr-defined]

    assert run_async(scenario()) == pool_for(settings.claim_limit) == (16, 8)
    assert made == [{"pool_size": 16, "max_overflow": 8}, {}]


@postgres
def test_shutdown_closes_pool_clients_and_mcp(hosts_db: PgSchema, tmp_path: Path) -> None:
    """Today that is the pool: on stop the engine is disposed, nothing is checked out, and the server holds no
    connection of ours, nor opens a new one. The provider clients and the MCP sessions the host will own
    arrive with 02.50 (gateway) and spec 04, which register their release on the same exit stack."""
    app = _app_name()
    settings = _settings(_url(hosts_db, app), tmp_path)

    async def scenario() -> AsyncEngine:
        async with bootstrap(settings) as host:
            async with host.units(SCOPE) as uow:
                await uow.session.execute(text("SELECT 1"))
            pool = host.engine.pool
            assert pool.checkedout() == 0 and pool.checkedin() == 1, "a used connection waits in the pool"
            assert _open_connections(hosts_db, app) >= 1
            return host.engine

    engine = run_async(scenario())
    assert engine.pool.checkedout() == 0
    assert engine.pool.checkedin() == 0, "no connection is kept in the pool after the stop"
    _wait_until(lambda: _open_connections(hosts_db, app) == 0, "the server to see the connections closed")
    time.sleep(0.3)
    assert _open_connections(hosts_db, app) == 0, "nothing connects again after the stop"


@postgres
@pytest.mark.parametrize(
    ("step", "built", "released"),
    [
        ("the unit of work factory", ["engine.make"], ["engine.dispose"]),
        ("the artifact store", ["engine.make"], ["engine.dispose"]),
        ("after the store", ["engine.make", "store.make", "engine.make"], ["engine.dispose", "store.aclose", "engine.dispose"]),
        ("a normal stop", ["engine.make", "store.make", "engine.make"], ["engine.dispose", "store.aclose", "engine.dispose"]),
    ],
)
def test_partial_startup_failure_releases_in_reverse_order(
    step: str,
    built: list[str],
    released: list[str],
    hosts_db: PgSchema,
    tmp_path: Path,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure at each step releases what was built, in reverse order, and nothing more (a step that never
    ran is not released). A failure after the last step, and a normal stop, release everything the same way."""
    FakeStore.events = events
    if step == "the unit of work factory":
        monkeypatch.setattr(bootstrap_module, "SqlUnitOfWorkFactory", _fail("units failed"))
    elif step == "the artifact store":
        monkeypatch.setattr(bootstrap_module, "FilesystemArtifactStore", _fail("store failed"))
    else:
        monkeypatch.setattr(bootstrap_module, "FilesystemArtifactStore", FakeStore)
    settings = _settings(_url(hosts_db, _app_name()), tmp_path)

    async def scenario() -> None:
        async with bootstrap(settings):
            events.append("running")
            if step == "after the store":
                raise RuntimeError("a step after the store failed")

    if step == "a normal stop":
        run_async(scenario())
        assert events == [*built, "running", *released]
        return
    with pytest.raises(RuntimeError, match="failed"):
        run_async(scenario())
    if step == "after the store":
        assert events == [*built, "running", *released]
    else:
        assert events == [*built, *released], "the step that failed built nothing, so nothing of it is released"


def test_unreachable_database_raises_state_unavailable_after_disposing_the_engine(
    tmp_path: Path, events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrong URL fails at start, not at the first run: the `SELECT 1` check raises `StateUnavailable` (nothing
    was committed), after the engine is disposed. Port 1 refuses the connection, which libpq on Windows
    never reports, so the check is bounded; the bound is shortened here."""
    monkeypatch.setattr(bootstrap_module, "DATABASE_CONNECT_TIMEOUT_S", 1.0)
    settings = _settings("postgresql+psycopg://agentogami:never-printed@127.0.0.1:1/agentogami", tmp_path)

    async def scenario() -> None:
        async with bootstrap(settings):
            raise AssertionError("the host must not start")

    with pytest.raises(StateUnavailable) as refused:
        run_async(scenario())
    assert refused.value.commit_unknown is False
    assert events == ["engine.make", "engine.dispose"]
    assert "never-printed" not in str(refused.value)


def test_a_database_url_that_is_not_postgres_is_refused_by_name(tmp_path: Path, events: list[str]) -> None:
    """No fallback store (design section 4.1 rule 3): another driver is a `SettingsError` naming the variable,
    and no engine is made or left behind."""
    settings = _settings("sqlite:///agentogami.db", tmp_path)

    async def scenario() -> None:
        async with bootstrap(settings):
            raise AssertionError("the host must not start")

    with pytest.raises(SettingsError) as refused:
        run_async(scenario())
    assert refused.value.variable == "AGENTOGAMI_DATABASE_URL"
    assert "fallback" in str(refused.value)
    assert events == []


# --- the entry point: `serve` and `python -m agentogami.hosts` ---------------------------------------------


def _host_command() -> list[str]:
    return [sys.executable, "-m", "agentogami.hosts"]


def _clean_environ(**extra: str) -> dict[str, str]:
    """This process's environment without any AGENTOGAMI_* variable (the test database's included) or DATABASE_URL."""
    environ = {k: v for k, v in os.environ.items() if not k.startswith("AGENTOGAMI_") and k != "DATABASE_URL"}
    return {**environ, **extra}


def test_missing_database_url_refuses_start(tmp_path: Path) -> None:
    """Both halves of T02.40's test, as 02.42 reads the database: `bootstrap` refuses settings with no URL, no
    reference and no deploy file's reference, naming the variables; and `python -m agentogami.hosts` in a cleaned
    environment, on a client whose deploy file names the database by a secret with no value, exits 2 before any
    database with one line naming the variable to set and no traceback."""
    settings = HostSettings.from_env({"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path)})
    assert (settings.database_url, settings.database_url_secret) == (None, None)

    async def scenario() -> None:
        async with bootstrap(settings):
            raise AssertionError("the host must not start")

    with pytest.raises(SettingsError) as refused:
        run_async(scenario())
    assert refused.value.variable == "AGENTOGAMI_DATABASE_URL"
    assert "AGENTOGAMI_DATABASE_URL_SECRET" in str(refused.value) and "postgres_dsn" in str(refused.value)

    root = copy_client(tmp_path)
    done = subprocess.run(
        _host_command(),
        env=_clean_environ(AGENTOGAMI_CLIENT_ID="c1", AGENTOGAMI_CLIENT_ROOT=str(root)),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 2
    assert DSN_VARIABLE in done.stderr
    assert "Traceback" not in done.stderr
    assert len(done.stderr.strip().splitlines()) == 1, done.stderr
    assert done.stdout == ""


@pytest.mark.parametrize(
    ("url", "code", "named"),
    [
        ("postgresql+psycopg://agentogami:never-printed@127.0.0.1:1/agentogami", 1, "AGENTOGAMI_DATABASE_URL"),
        ("sqlite://agentogami:never-printed@localhost/agentogami.db", 2, "AGENTOGAMI_DATABASE_URL"),
    ],
    ids=["database-does-not-answer", "not-postgres"],
)
def test_main_refuses_a_start_that_cannot_happen_in_one_line(
    url: str, code: int, named: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentogami.hosts.__main__ import main

    monkeypatch.setattr(bootstrap_module, "DATABASE_CONNECT_TIMEOUT_S", 1.0)
    environ = {
        "AGENTOGAMI_DATABASE_URL": url, "AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path),
        "AGENTOGAMI_CLIENT_ROOT": str(copy_client(tmp_path)),  # the client's files load before any database (02.42)
    }
    with restored_imports():
        assert main(environ) == code
    stderr = capsys.readouterr().err
    assert named in stderr
    assert "never-printed" not in stderr
    assert "Traceback" not in stderr
    assert len(stderr.strip().splitlines()) == 1, stderr


@postgres
def test_serve_waits_for_the_stop_event_then_releases_everything(
    hosts_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """`serve` builds the host, logs one ready line, and runs until told to stop; then the pool is released.
    Without a kernel it also logs one WARNING that the worker and the scanner are not running.
    This is the stop path the subprocess test sends a signal into, called directly."""
    from agentogami.hosts.__main__ import serve

    app = _app_name()
    settings = _settings(_url(hosts_db, app), tmp_path)

    def ready() -> list[logging.LogRecord]:
        return [r for r in caplog.records if r.name == "agentogami.hosts" and "host ready" in r.getMessage()]

    async def scenario() -> int:
        stop = asyncio.Event()
        task = asyncio.create_task(serve(settings, stop))
        while not ready():
            assert not task.done(), f"serve ended before it was ready: {task.exception()!r}"
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)
        assert not task.done(), "serve returned without a stop"
        running = _open_connections(hosts_db, app)
        stop.set()
        await asyncio.wait_for(task, 10)
        return running

    with caplog.at_level(logging.INFO, logger="agentogami.hosts"):
        running = run_async(scenario())
    assert len(ready()) == 1
    assert running >= 1
    # With no kernel the worker and the scanner do not run, and the host says so (02.41): a host that is ready but
    # idle must not look like a working one in the log.
    idle = [r for r in caplog.records if r.levelno == logging.WARNING and "no kernel" in r.getMessage()]
    assert [r.getMessage() for r in idle] == ["no kernel: the worker and the scanner are not running"]
    _wait_until(lambda: _open_connections(hosts_db, app) == 0, "the server to see the connections closed")


def _stop_signals() -> list[Any]:
    if sys.platform == "win32":  # a parent can send a child only Ctrl+Break, to a new process group
        return [pytest.param(signal.CTRL_BREAK_EVENT, id="ctrl-break")]
    return [pytest.param(signal.SIGINT, id="sigint"), pytest.param(signal.SIGTERM, id="sigterm")]


@postgres
@pytest.mark.parametrize("stop_signal", _stop_signals())
def test_python_m_agentogami_hosts_starts_and_stops_cleanly_on_a_signal(
    stop_signal: int, hosts_db: PgSchema, tmp_path: Path
) -> None:
    """`python -m agentogami.hosts` with a valid test URL and a client (a copy of `examples/assist_minimal`, its
    provider key a fake one: nothing is sent) starts the host, its kernel and its API (on loopback, on a port the
    OS picks: 02.42), logs one ready line, and on the stop signal exits 0 within seconds with no traceback and no
    connection left open at the server (the kernel's relay included)."""
    app = _app_name()
    environ = _clean_environ(
        AGENTOGAMI_DATABASE_URL=_url(hosts_db, app),
        AGENTOGAMI_CLIENT_ID="c1",
        AGENTOGAMI_ARTIFACTS_DIR=str(tmp_path / "blobs"),
        AGENTOGAMI_CLIENT_ROOT=str(copy_client(tmp_path)),
        AGENTOGAMI_PORT="0",
        **{KEY_VARIABLE: FAKE_KEY},
    )
    process = subprocess.Popen(
        _host_command(),
        env=environ,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
    )
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    seen: list[str] = []

    def read_until(wanted: Callable[[str], bool], what: str, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise AssertionError(f"timed out waiting for {what}; stderr so far:\n{''.join(seen)}") from None
            if line is None:
                raise AssertionError(f"the host ended before {what}; stderr:\n{''.join(seen)}")
            seen.append(line)
            if wanted(line):
                return

    try:
        read_until(lambda line: "host ready" in line, "the ready line", 90)
        assert _open_connections(hosts_db, app) >= 1, "the started host holds a connection to its database"
        process.send_signal(stop_signal)
        assert process.wait(timeout=15) == 0, f"stderr:\n{''.join(seen)}"
        reader.join(timeout=10)
        while not lines.empty():
            line = lines.get_nowait()
            if line is not None:
                seen.append(line)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    output = "".join(seen)
    assert "Traceback" not in output, output
    assert sum("host ready" in line for line in seen) == 1, output
    assert any("stopping: received" in line for line in seen), output
    _wait_until(lambda: _open_connections(hosts_db, app) == 0, "the server to see the connections closed")

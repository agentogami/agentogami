"""T02.49, part 1, the bootstrap half (work item 02.49; runtime-hosts.md section 2 row `hosts.bootstrap`, section
6 T02.49; design section 4.4 L328-331, section 12.1 L1123, section 12.2 L1212-1223 `state.postgres_dsn:
{ secret: ... }`).

The host's database URL is `AGENTOGAMI_DATABASE_URL` (a URL: dev and CI), else `AGENTOGAMI_DATABASE_URL_SECRET` (a
reference name), else the deploy file's `state.postgres_dsn` reference (02.42); the two variables are never both
set. `bootstrap(settings, secrets=..., database_ref=...)` resolves a reference through the `SecretResolver` port
before it builds the engine; an unresolvable one stops the start with `SecretUnavailable` and builds nothing.

The adapters' own tests are in `tests/adapters/test_secrets.py`.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine
from wiring_harness import copy_client, restored_imports

from agentogami.adapters.secrets import EnvSecretResolver, VaultSecretResolver, variable_for
from agentogami.contracts import Scope, Secret, SecretErrorKind, SecretRef, SecretResolver, SecretUnavailable
from brain.ext.vault import DevSealer, Vault
from agentogami.hosts.__main__ import main
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.settings import HostSettings, SettingsError, resolve_database_url
from agentogami.testing.db import PgSchema, run_async

postgres = pytest.mark.postgres  # the tests that need the Postgres test database

REFERENCE = "acme/test/postgres-dsn"
PLANT_PW = "pw-planted-3e8c1f94a7b2"
PLANT_URL = f"postgresql+psycopg://agentogami:{PLANT_PW}@127.0.0.1:1/agentogami"
SCOPE = Scope(client_id="c1", tenant_id="t1")


def _environ(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs"), **extra}


@pytest.fixture
def engines(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Notes each SQLAlchemy engine made while the test runs. It wraps SQLAlchemy's own `Engine.__init__`, not
    anything of agentogami's, so bootstrap runs unchanged."""
    made: list[str] = []
    real = Engine.__init__

    def noting(self: Engine, *args: Any, **kwargs: Any) -> None:
        made.append("engine")
        real(self, *args, **kwargs)

    monkeypatch.setattr(Engine, "__init__", noting)
    return made


class Recording:
    """A resolver that notes each call in `events`, then answers like the resolver it wraps."""

    def __init__(self, inner: SecretResolver, events: list[str]) -> None:
        self.inner, self.events = inner, events

    async def resolve(self, ref: SecretRef) -> Secret:
        self.events.append(f"resolve {ref.secret}")
        return await self.inner.resolve(ref)


# --- settings: one of two variables --------------------------------------------------------------------


def test_database_url_is_a_url_or_a_secret_reference_never_both_never_neither(tmp_path: Path) -> None:
    """`HostSettings` reads at most one of `AGENTOGAMI_DATABASE_URL` and `AGENTOGAMI_DATABASE_URL_SECRET`, and the
    database is read from exactly one source: the URL, else the variable's reference, else the deploy file's
    (02.42). A blank value is unset, a reference is kept as the reference (never resolved by `from_env`), and a
    refusal names the variables and never a value: both set at `from_env`, none of the three at the resolve."""
    plain = HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL=PLANT_URL))
    assert (plain.database_url, plain.database_url_secret) == (PLANT_URL, None)

    by_reference = HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL_SECRET=f"  {REFERENCE}  "))
    assert by_reference.database_url is None
    assert by_reference.database_url_secret == SecretRef(secret=REFERENCE)

    blank_url = HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL="  ", AGENTOGAMI_DATABASE_URL_SECRET="x"))
    assert blank_url.database_url is None and blank_url.database_url_secret == SecretRef(secret="x")
    blank_ref = HostSettings.from_env(
        _environ(tmp_path, AGENTOGAMI_DATABASE_URL=PLANT_URL, AGENTOGAMI_DATABASE_URL_SECRET="")
    )
    assert blank_ref.database_url == PLANT_URL and blank_ref.database_url_secret is None

    with pytest.raises(SettingsError) as refused:
        HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL=PLANT_URL, AGENTOGAMI_DATABASE_URL_SECRET=REFERENCE))
    refusals = [refused.value]
    deploy_ref = SecretRef(secret=REFERENCE)
    resolver = EnvSecretResolver({variable_for(deploy_ref): PLANT_URL})
    for given in ({}, {"AGENTOGAMI_DATABASE_URL": " ", "AGENTOGAMI_DATABASE_URL_SECRET": ""}):
        neither = HostSettings.from_env(_environ(tmp_path, **given))
        assert (neither.database_url, neither.database_url_secret) == (None, None)
        with pytest.raises(SettingsError) as refused:
            run_async(resolve_database_url(neither, resolver))
        assert "postgres_dsn" in str(refused.value), "the third source is named too"
        refusals.append(refused.value)
        assert run_async(resolve_database_url(neither, resolver, deploy_ref)) == PLANT_URL, "the deploy file's"
    for refusal in refusals:
        message = str(refusal)
        assert "AGENTOGAMI_DATABASE_URL" in message and "AGENTOGAMI_DATABASE_URL_SECRET" in message
        assert refusal.variable == "AGENTOGAMI_DATABASE_URL"
        assert PLANT_PW not in message and PLANT_URL not in message and REFERENCE not in message
    with pytest.raises(SettingsError, match="both"):
        HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL=PLANT_URL, AGENTOGAMI_DATABASE_URL_SECRET="x"))
    by_variable = HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL_SECRET="other/ref"))
    with pytest.raises(SecretUnavailable, match="other/ref"):
        run_async(resolve_database_url(by_variable, resolver, deploy_ref))  # the variable's reference comes first

    # `repr` shows the reference (a name, not a value) and no password.
    for shown in (repr(plain), repr(by_reference)):
        assert PLANT_PW not in shown
    assert "agentogami:***@127.0.0.1:1" in repr(plain)
    assert "SecretRef(secret='acme/test/postgres-dsn')" in repr(by_reference)
    assert "database_url=None" in repr(by_reference)


# --- bootstrap: the reference is resolved first --------------------------------------------------------


def test_unresolvable_reference_stops_bootstrap(tmp_path: Path, engines: list[str]) -> None:
    """A reference with no value: `SecretUnavailable` (the reference's name and the kind), raised by the
    resolver's own failure, and no engine is created. Nothing of agentogami's is patched."""
    settings = HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL_SECRET=REFERENCE))
    events: list[str] = []
    resolver = Recording(EnvSecretResolver({"AGENTOGAMI_SECRET_SOMETHING_ELSE": PLANT_URL}), events)

    async def scenario() -> None:
        async with bootstrap(settings, secrets=resolver):
            raise AssertionError("the host must not start")

    with pytest.raises(SecretUnavailable) as refused:
        run_async(scenario())
    assert (refused.value.name, refused.value.kind) == (REFERENCE, SecretErrorKind.NOT_CONFIGURED)
    assert events == [f"resolve {REFERENCE}"], "the resolver was asked once, for the reference in the settings"
    assert engines == [], "no engine was created"
    assert PLANT_PW not in str(refused.value)


def test_reference_without_a_resolver_is_a_clear_settings_error(
    tmp_path: Path, engines: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """A reference and no resolver: a `SettingsError` naming the variable, and no engine. The process entry
    always has a resolver (`EnvSecretResolver`, 02.42), so there a reference with no value is one line naming the
    variable to set, exit 2."""
    environ = _environ(tmp_path, AGENTOGAMI_DATABASE_URL_SECRET=REFERENCE)
    settings = HostSettings.from_env(environ)

    async def scenario() -> None:
        async with bootstrap(settings):
            raise AssertionError("the host must not start")

    with pytest.raises(SettingsError, match="resolver") as refused:
        run_async(scenario())
    assert refused.value.variable == "AGENTOGAMI_DATABASE_URL_SECRET"
    assert engines == []

    with restored_imports():
        assert main({**environ, "AGENTOGAMI_CLIENT_ROOT": str(copy_client(tmp_path))}) == 2
    stderr = capsys.readouterr().err
    assert REFERENCE in stderr and variable_for(SecretRef(secret=REFERENCE)) in stderr and "Traceback" not in stderr
    assert len(stderr.strip().splitlines()) == 1, stderr
    assert engines == []


def test_resolved_url_is_validated_like_the_plain_one(tmp_path: Path, engines: list[str]) -> None:
    """The value a reference resolves to is checked as `AGENTOGAMI_DATABASE_URL` is: another driver is refused with
    no fallback, a malformed value too, each by the variable's name and without the value, and no engine is
    made."""
    for value in (
        f"sqlite://agentogami:{PLANT_PW}@localhost/agentogami.db",
        f"not a url with {PLANT_PW}",
        f"postgresql+psycopg://agentogami:{PLANT_PW}@host:notaport/db",
    ):
        settings = HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL_SECRET=REFERENCE))
        resolver = EnvSecretResolver({variable_for(SecretRef(secret=REFERENCE)): f"  {value}\n"})

        async def scenario() -> None:
            async with bootstrap(settings, secrets=resolver):
                raise AssertionError("the host must not start")

        with pytest.raises(SettingsError) as refused:
            run_async(scenario())
        assert refused.value.variable == "AGENTOGAMI_DATABASE_URL_SECRET"
        assert PLANT_PW not in str(refused.value) and value not in str(refused.value)
        assert "value is refused" in str(refused.value)
        assert refused.value.__cause__ is None and refused.value.__context__ is None, "no parser error rides along"
        assert engines == []


def test_an_unreachable_resolved_url_raises_state_unavailable_without_the_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reference resolves, the engine is built, and the database does not answer: the same
    `StateUnavailable` as for a plain URL."""
    from agentogami.contracts import StateUnavailable
    from agentogami.hosts import bootstrap as bootstrap_module

    monkeypatch.setattr(bootstrap_module, "DATABASE_CONNECT_TIMEOUT_S", 1.0)
    settings = HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL_SECRET=REFERENCE))
    resolver = EnvSecretResolver({variable_for(SecretRef(secret=REFERENCE)): PLANT_URL})

    async def scenario() -> None:
        async with bootstrap(settings, secrets=resolver):
            raise AssertionError("the host must not start")

    with pytest.raises(StateUnavailable) as refused:
        run_async(scenario())
    assert refused.value.commit_unknown is False
    assert PLANT_PW not in str(refused.value)


# --- a resolvable reference reaches the real Postgres --------------------------------------------------


@contextlib.contextmanager
def _vault_with(tmp_path: Path, name: str, value: str) -> Iterator[VaultSecretResolver]:
    from agentogami.kernel.events import redact

    saved = list(redact._RUNTIME_VALUES)  # the vault's process-wide scrub list
    try:
        workspace = "ws_bbbbbbbbbbbb"
        vault = Vault(tmp_path / "vault" / "vault.sqlite", DevSealer("test-master-key"))
        vault.store_secret(workspace, name, value, kind="db_dsn")
        yield VaultSecretResolver(vault, workspace)
    finally:
        redact._RUNTIME_VALUES[:] = saved


@postgres
@pytest.mark.parametrize("adapter", ["env", "vault"])
def test_resolvable_reference_reaches_real_postgres(
    adapter: str, pg_schema: PgSchema, tmp_path: Path, engines: list[str]
) -> None:
    """The test database's URL (from `AGENTOGAMI_TEST_DATABASE_URL`) sits behind `AGENTOGAMI_SECRET_<NAME>` in a test
    environ mapping, or in a real vault. `bootstrap` resolves the reference first, once, then builds the engine
    on that URL: a unit of work reaches the database. The settings keep the reference and the host never holds
    the URL's password in a repr."""
    url = pg_schema.url.render_as_string(hide_password=False)
    password = pg_schema.url.password
    name = "acme-test-postgres-dsn" if adapter == "vault" else REFERENCE
    events = engines  # the engine fixture notes "engine" in this list; the resolver notes its calls in it too
    with contextlib.ExitStack() as stack:
        if adapter == "vault":
            inner: SecretResolver = stack.enter_context(_vault_with(tmp_path, name, url))
        else:
            inner = EnvSecretResolver({variable_for(SecretRef(secret=name)): url})
        resolver = Recording(inner, events)
        settings = HostSettings.from_env(_environ(tmp_path, AGENTOGAMI_DATABASE_URL_SECRET=name))
        assert settings.database_url is None

        async def scenario() -> None:
            async with bootstrap(settings, secrets=resolver) as host:
                events.append("started")
                assert isinstance(host.engine, AsyncEngine)
                assert host.engine.url.database == pg_schema.url.database
                async with host.units(SCOPE) as uow:
                    assert (await uow.session.execute(text("SELECT 1"))).scalar_one() == 1
                assert host.settings is settings and host.settings.database_url is None
                if password:  # `:<password>@` is where a URL carries it (the test password may be a common word)
                    assert f":{password}@" not in repr(host) and f":{password}@" not in repr(host.settings)
                    shown = repr(host.engine.sync_engine)
                    assert ":***@" in shown and f":{password}@" not in shown

        run_async(scenario())
    assert events[:2] == [f"resolve {name}", "engine"], "the reference is resolved once, before the engine is built"
    assert events.count(f"resolve {name}") == 1 and events[-1] == "started"

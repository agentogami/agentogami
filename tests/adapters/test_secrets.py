"""T02.49, part 1: the secrets adapters behind the `SecretResolver` port (work item 02.49; runtime-hosts.md
section 2 rows `ext/vault.py` and the secrets row, section 6 T02.49; spec 01 section 4.1 L55; design section
4.4 L330, section 12.1 L1123, section 12.2 L1212-1223).

- The environment adapter reads `AGENTOGAMI_SECRET_<NAME>` at every call, so a rotated value needs no restart.
- The vault adapter calls `brain.ext.vault.Vault.resolve` on a worker thread and keeps the vault's custody
  rules (its audit, its refusals, its sealed storage). Each vault error becomes one `SecretErrorKind`, and the
  `SecretUnavailable` carries the reference's name only.
- No value reaches a log record, an exception, a settings error, an audit event or a report.

`test_rotated_key_rebuilds_sdk_client_without_restart` (T02.49's fifth test) is part 2, in
`tests/kernel/gateway/test_key_rotation.py` (it needs the gateway harness and the Postgres fixture there): it
drives the environment adapter over a mutable dict through the real SDK clients on both wires, and compose's
wiring is `tests/kernel/compose/test_assemble.py::test_a_rotated_key_reaches_an_assembled_agents_next_request`.
The bootstrap half of T02.49 is in `tests/hosts/test_bootstrap_secrets.py`.
"""

from __future__ import annotations

import json
import logging
import threading
import traceback
from pathlib import Path
from typing import Any

import pytest

from agentogami.adapters.secrets import EnvSecretResolver, VaultSecretResolver, variable_for
from agentogami.adapters.secrets.vault import AUDIT_TOOL
from agentogami.contracts import Secret, SecretErrorKind, SecretRef, SecretResolver, SecretUnavailable
from brain.ext.vault import DevSealer, SealIntegrityError, Vault, VaultError, make_ref
from agentogami.hosts import bootstrap as bootstrap_module
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.settings import HostSettings, SettingsError
from agentogami.testing.db import run_async

WS = "ws_aaaaaaaaaaaa"
KIND = SecretErrorKind

# Planted values: distinctive, never a real credential. Every "never printed" assertion greps for them.
PLANT = "sk-planted-7c41e9d05b2a83f6"
PLANT_PW = "pw-planted-5d90b3a7e1c4"
PLANT_DSN = f"postgresql+psycopg://agentogami:{PLANT_PW}@127.0.0.1:1/agentogami"


@pytest.fixture(autouse=True)
def _restore_redactor_registry() -> Any:
    """The vault registers every value it stores or resolves in a process-wide scrub list (VAULT section 4);
    restore it so these values never bleed into other tests (as `tests/test_ext_vault.py` does)."""
    from agentogami.kernel.events import redact

    saved = list(redact._RUNTIME_VALUES)
    yield
    redact._RUNTIME_VALUES[:] = saved


class SpyVault(Vault):
    """A real vault that notes the thread each `resolve` ran on."""

    threads: list[int]

    def resolve(self, ref: str, **kwargs: Any) -> str:
        self.threads.append(threading.get_ident())
        return super().resolve(ref, **kwargs)


def _vault(tmp_path: Path, **kwargs: Any) -> SpyVault:
    vault = SpyVault(tmp_path / "platform" / "vault.sqlite", DevSealer("test-master-key"), **kwargs)
    vault.threads = []
    return vault


def _ref(name: str) -> SecretRef:
    return SecretRef(secret=name)


async def _failure(resolver: SecretResolver, name: str) -> SecretUnavailable:
    """The `SecretUnavailable` that resolving `name` raises (the test fails if it resolves)."""
    try:
        await resolver.resolve(_ref(name))
    except SecretUnavailable as error:
        return error
    raise AssertionError(f"{name!r} resolved, but it should not have")


# --- the environment adapter ---------------------------------------------------------------------------


def test_env_adapter_resolves_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    """One rule: the variable is `AGENTOGAMI_SECRET_` plus the name upper-cased, every character outside [A-Z0-9]
    turned into `_`. The variable is read at each call (no cache), a blank one is unset, and the error names
    the reference, never a value."""
    for name, variable in [
        ("anthropic", "AGENTOGAMI_SECRET_ANTHROPIC"),
        ("acme/prod/postgres-dsn", "AGENTOGAMI_SECRET_ACME_PROD_POSTGRES_DSN"),
        ("Acme.Prod key #2", "AGENTOGAMI_SECRET_ACME_PROD_KEY__2"),
        ("é", "AGENTOGAMI_SECRET__"),
    ]:
        assert variable_for(_ref(name)) == variable

    ref = _ref("acme/prod/postgres-dsn")
    variable = "AGENTOGAMI_SECRET_ACME_PROD_POSTGRES_DSN"
    environ = {variable: PLANT_DSN, "ACME_PROD_POSTGRES_DSN": "not-this-one", "acme/prod/postgres-dsn": "nor-this"}
    resolver = EnvSecretResolver(environ)
    assert isinstance(resolver, SecretResolver)

    async def scenario() -> None:
        secret = await resolver.resolve(ref)
        assert isinstance(secret, Secret)
        assert secret.reveal() == PLANT_DSN, "only the prefixed variable is read"
        assert PLANT_DSN not in f"{secret} {secret!r} {resolver!r}"

        environ[variable] = "postgresql+psycopg://rotated"
        assert (await resolver.resolve(ref)).reveal() == "postgresql+psycopg://rotated", "a rotated value, no restart"

        environ[variable] = "  padded-value\n"
        assert (await resolver.resolve(ref)).reveal() == "padded-value", "a trailing newline is not part of a key"

        for blank in ("", "   ", "\n"):
            environ[variable] = blank
            error = await _failure(resolver, ref.secret)
            assert (error.name, error.kind) == (ref.secret, KIND.NOT_CONFIGURED), f"blank {blank!r} is unset"

        del environ[variable]
        error = await _failure(resolver, ref.secret)
        assert (error.name, error.kind) == (ref.secret, KIND.NOT_CONFIGURED)
        assert error.args == (ref.secret, KIND.NOT_CONFIGURED)
        assert variable not in str(error), "the error names the reference; the variable is `check`'s to name"

        environ[variable] = PLANT
        assert (await resolver.resolve(ref)).reveal() == PLANT, "set again, read again"

    run_async(scenario())

    # No mapping given: the live process environment, read at each call.
    live = EnvSecretResolver()
    monkeypatch.delenv("AGENTOGAMI_SECRET_LIVE_ONE", raising=False)

    async def live_scenario() -> None:
        assert (await _failure(live, "live/one")).kind is KIND.NOT_CONFIGURED
        monkeypatch.setenv("AGENTOGAMI_SECRET_LIVE_ONE", "first")
        assert (await live.resolve(_ref("live/one"))).reveal() == "first"
        monkeypatch.setenv("AGENTOGAMI_SECRET_LIVE_ONE", "second")
        assert (await live.resolve(_ref("live/one"))).reveal() == "second"
        monkeypatch.delenv("AGENTOGAMI_SECRET_LIVE_ONE")
        assert (await _failure(live, "live/one")).kind is KIND.NOT_CONFIGURED

    run_async(live_scenario())


# --- the vault adapter ---------------------------------------------------------------------------------


def test_vault_adapter_behind_port(tmp_path: Path) -> None:
    """A real vault in a temp folder with the dev sealer: store, resolve through the port, revoke. The vault's own
    audit row for each resolve exists (the adapter adds no rule and removes none), it carries the adapter's fixed
    purpose label and a fresh call id, and no row or forwarded event carries the value."""
    forwarded: list[tuple[str, dict[str, Any]]] = []
    vault = _vault(tmp_path, audit=lambda event, payload: forwarded.append((event, payload)))
    resolver = VaultSecretResolver(vault, WS)
    assert isinstance(resolver, SecretResolver)
    handle = vault.store_secret(WS, "shopify-api", PLANT, kind="api_key")
    assert handle == make_ref(WS, "shopify-api")

    async def scenario() -> None:
        loop_thread = threading.get_ident()
        secret = await resolver.resolve(_ref("shopify-api"))
        assert isinstance(secret, Secret)
        assert secret.reveal() == PLANT
        assert vault.threads and loop_thread not in vault.threads, "sync SQLite runs on a worker thread, not the loop"

        await resolver.resolve(_ref("shopify-api"))
        resolved = [row for row in vault.audit_log(WS) if row["event"] == "secret_resolved"]
        assert len(resolved) == 2, "each resolve is audited by the vault itself"
        assert {row["ref"] for row in resolved} == {handle}
        assert {row["tool"] for row in resolved} == {AUDIT_TOOL}
        assert len({row["call_id"] for row in resolved}) == 2, "a fresh id per call"

        vault.revoke_secret(WS, "shopify-api")
        error = await _failure(resolver, "shopify-api")
        assert (error.name, error.kind) == ("shopify-api", KIND.AUTH_EXPIRED)
        assert error.args == ("shopify-api", KIND.AUTH_EXPIRED)
        assert PLANT not in f"{error!s} {error!r}"
        refused = [row for row in vault.audit_log(WS) if row["event"] == "secret_resolve_refused"]
        assert [row["detail"] for row in refused] == [{"reason": "revoked"}], "the vault refused and recorded it"

        vault.store_secret(WS, "shopify-api", PLANT, kind="api_key")  # the vault's fix path: re-enter it
        assert (await resolver.resolve(_ref("shopify-api"))).reveal() == PLANT

    run_async(scenario())
    assert PLANT not in json.dumps(vault.audit_log()) + json.dumps(forwarded)


def test_vault_adapter_maps_each_vault_error_to_one_kind(tmp_path: Path) -> None:
    """The table in the adapter's docstring, against a real vault: revoked, undeclared (permission), seal
    integrity, unknown name, a name the vault grammar refuses, a blank value, and anything else."""
    vault = _vault(tmp_path)
    vault.store_secret(WS, "live", PLANT, kind="api_key")
    vault.store_secret(WS, "revoked", PLANT, kind="api_key")
    vault.revoke_secret(WS, "revoked")
    vault.store_secret(WS, "blank", "   ", kind="token")  # the vault accepts it; a Secret does not
    vault.store_secret(WS, "allowed", PLANT, kind="api_key")
    other_key = Vault(vault.path, DevSealer("a-different-master-key"))  # same file, so every box fails to open
    declared = VaultSecretResolver(vault, WS, declared=["allowed"])

    class Exploding(Vault):
        """Fails the way a broken vault fails, with the value in the error text."""

        def __init__(self, error: BaseException) -> None:
            self.error = error

        def resolve(self, ref: str, **kwargs: Any) -> str:
            raise self.error

    async def scenario() -> None:
        resolver = VaultSecretResolver(vault, WS)
        assert (await resolver.resolve(_ref("live"))).reveal() == PLANT
        cases: list[tuple[SecretResolver, str, SecretErrorKind]] = [
            (resolver, "revoked", KIND.AUTH_EXPIRED),
            (declared, "live", KIND.AUTH_FAILED),  # not in the declared allowlist: the vault refuses and audits
            (VaultSecretResolver(other_key, WS), "live", KIND.INTERNAL),  # SealIntegrityError
            (resolver, "never-stored", KIND.NOT_CONFIGURED),  # the vault's unknown name
            (resolver, "acme/prod/postgres-dsn", KIND.REF_INVALID),  # not the vault grammar [a-z0-9._-]{1,64}
            (resolver, "UPPER", KIND.REF_INVALID),
            (resolver, "blank", KIND.EMPTY_VALUE),
            (VaultSecretResolver(Exploding(RuntimeError(PLANT)), WS), "live", KIND.INTERNAL),
            (VaultSecretResolver(Exploding(VaultError(f"quotes {PLANT}")), WS), "live", KIND.NOT_CONFIGURED),
            (
                VaultSecretResolver(Exploding(UnicodeDecodeError("utf-8", PLANT.encode(), 0, 1, "invalid")), WS),
                "live",
                KIND.INTERNAL,
            ),
        ]
        for subject, name, kind in cases:
            error = await _failure(subject, name)
            assert (error.name, error.kind) == (name, kind), name
            assert error.args == (name, kind)
            assert PLANT not in f"{error!s} {error!r} {traceback.format_exception(error)}"
            assert error.__cause__ is None and error.__context__ is None, "no vault exception rides along"
        assert (await declared.resolve(_ref("allowed"))).reveal() == PLANT

    run_async(scenario())
    audit = vault.audit_log(WS)
    refused = [row["detail"]["reason"] for row in audit if row["event"] == "secret_resolve_refused"]
    assert sorted(refused) == ["revoked", "seal-integrity", "undeclared", "unknown"], "the vault audited each refusal"
    assert isinstance(SealIntegrityError("x"), VaultError)


def test_vault_adapter_refuses_a_bad_workspace_at_construction(tmp_path: Path) -> None:
    """A workspace id the vault would refuse on every call fails once, at wiring, not at the first secret."""
    with pytest.raises(VaultError):
        VaultSecretResolver(_vault(tmp_path), "not-a-workspace")


# --- no value anywhere ---------------------------------------------------------------------------------


def _surfaces(error: BaseException) -> list[str]:
    """Everything an error shows: str, repr, args, and the same for its whole cause and context chain (a context
    that `raise ... from None` suppresses is not shown by Python, nor here), and the formatted traceback."""
    shown: list[str] = []
    seen: set[int] = set()
    todo: list[BaseException | None] = [error]
    while todo:
        current = todo.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        shown += [str(current), repr(current), repr(current.args)]
        shown += [str(arg) for arg in current.args]
        shown.append("".join(traceback.format_exception(type(current), current, current.__traceback__)))
        todo += [current.__cause__, None if current.__suppress_context__ else current.__context__]
    return shown


def test_secret_never_in_logs_events_or_reports(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plant distinctive values; run every adapter path and every error path, the settings errors and failed
    bootstraps. The value appears in no log record (every logger at DEBUG), no exception (str, repr, args, the
    cause and context chain, the traceback), no settings error, no vault audit row, no event the vault forwards
    and no `repr` of a settings record or an adapter."""
    monkeypatch.setattr(bootstrap_module, "DATABASE_CONNECT_TIMEOUT_S", 1.0)  # port 1 never answers on Windows
    caplog.set_level(logging.DEBUG)
    forwarded: list[tuple[str, dict[str, Any]]] = []
    vault = _vault(tmp_path, audit=lambda event, payload: forwarded.append((event, payload)))
    for name, value in [("api-key", PLANT), ("db-dsn", PLANT_DSN), ("blank", "   "), ("gone", PLANT)]:
        vault.store_secret(WS, name, value, kind="api_key")
    vault.revoke_secret(WS, "gone")
    wrong_key = Vault(vault.path, DevSealer("a-different-master-key"))

    class Exploding(Vault):
        def __init__(self, error: BaseException) -> None:
            self.error = error

        def resolve(self, ref: str, **kwargs: Any) -> str:
            raise self.error

    env = EnvSecretResolver(
        {
            "AGENTOGAMI_SECRET_API_KEY": PLANT,
            "AGENTOGAMI_SECRET_DB_DSN": PLANT_DSN,
            "AGENTOGAMI_SECRET_NOT_POSTGRES": f"sqlite://agentogami:{PLANT_PW}@localhost/agentogami.db",
            "AGENTOGAMI_SECRET_BLANK": "  ",
        }
    )
    on_vault = VaultSecretResolver(vault, WS)
    resolvers: list[SecretResolver] = [
        env,
        on_vault,
        VaultSecretResolver(wrong_key, WS),
        VaultSecretResolver(Exploding(RuntimeError(f"disk said {PLANT}")), WS),
        VaultSecretResolver(Exploding(UnicodeDecodeError("utf-8", PLANT.encode(), 0, 1, "invalid")), WS),
        VaultSecretResolver(Exploding(SealIntegrityError(f"quotes {PLANT}")), WS),
    ]
    errors: list[BaseException] = []
    revealed: list[str] = []

    async def resolve_all() -> None:
        for resolver in resolvers:
            for name in ("api-key", "db-dsn", "blank", "gone", "missing", "Bad/Name"):
                try:
                    revealed.append((await resolver.resolve(_ref(name))).reveal())
                except SecretUnavailable as error:
                    errors.append(error)

    run_async(resolve_all())
    assert PLANT in revealed and PLANT_DSN in revealed, "the planted values did resolve: the test is not vacuous"
    assert len(errors) > 20

    environ = {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs")}
    settings_errors: list[BaseException] = []
    for bad in (
        {"AGENTOGAMI_DATABASE_URL": PLANT_DSN, "AGENTOGAMI_DATABASE_URL_SECRET": "db-dsn"},  # both
        {"AGENTOGAMI_DATABASE_URL": PLANT_DSN, "AGENTOGAMI_LEASE_S": PLANT},
        {"AGENTOGAMI_DATABASE_URL": PLANT_DSN, "AGENTOGAMI_LEASE_S": "10", "AGENTOGAMI_RENEW_EVERY_S": PLANT_PW},
    ):
        with pytest.raises(SettingsError) as refused:
            HostSettings.from_env({**environ, **bad})
        settings_errors.append(refused.value)

    def start(secrets: SecretResolver | None, **variables: str) -> BaseException:
        settings = HostSettings.from_env({**environ, **variables})

        async def attempt() -> None:
            async with bootstrap(settings, secrets=secrets):
                raise AssertionError("the host must not start")

        with pytest.raises(Exception) as refused:
            run_async(attempt())
        return refused.value

    bootstrap_errors = [
        # neither variable and no deploy reference: since 02.42a the deploy file's `state.postgres_dsn` is a third
        # source, so `resolve_database_url` (not `from_env`) refuses it, naming the three sources
        start(env),
        start(None, AGENTOGAMI_DATABASE_URL_SECRET="db-dsn"),  # a reference and no resolver
        start(env, AGENTOGAMI_DATABASE_URL_SECRET="missing"),  # a reference with no value
        start(env, AGENTOGAMI_DATABASE_URL_SECRET="not-postgres"),  # a value that is not a Postgres URL
        start(env, AGENTOGAMI_DATABASE_URL_SECRET="db-dsn"),  # a value that is a URL nobody answers
        start(on_vault, AGENTOGAMI_DATABASE_URL_SECRET="db-dsn"),  # the same, through the vault
        start(None, AGENTOGAMI_DATABASE_URL=PLANT_DSN),  # the plain URL nobody answers
    ]
    assert [type(error).__name__ for error in bootstrap_errors] == [
        "SettingsError",
        "SettingsError",
        "SecretUnavailable",
        "SettingsError",
        "StateUnavailable",
        "StateUnavailable",
        "StateUnavailable",
    ]

    shown: list[str] = []
    for error in [*errors, *settings_errors, *bootstrap_errors]:
        shown += _surfaces(error)
    for record in caplog.records:
        shown += [record.getMessage(), repr(record.args), str(record.exc_text)]
        if record.exc_info:
            shown.append("".join(traceback.format_exception(*record.exc_info)))
    shown.append(caplog.text)
    shown.append(json.dumps(vault.audit_log()) + json.dumps(forwarded))
    shown += [repr(env), repr(on_vault), repr(HostSettings.from_env({**environ, "AGENTOGAMI_DATABASE_URL": PLANT_DSN}))]
    for text in shown:
        assert PLANT not in text
        assert PLANT_PW not in text
        assert PLANT_DSN not in text
    secret_logs = [r for r in caplog.records if r.name.startswith("agentogami.adapters.secrets")]
    assert secret_logs, "an unexpected vault failure is logged, so the check above covers a real log line"
    for record in secret_logs:
        assert "RuntimeError" in record.getMessage() or "SealIntegrityError" in record.getMessage() or (
            "UnicodeDecodeError" in record.getMessage()
        ), "a log line names the reference, the kind and the exception's type, nothing more"


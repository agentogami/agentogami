"""P3 Phase 4 vault durability and concurrency attack tests."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from brain.ext.vault import DevSealer, SecretRevokedError, Vault

WS = "ws_444444444444"
CANARY = "phase4-vault-canary-7f29d0-secret"


@pytest.fixture(autouse=True)
def _restore_redactor_registry():
    from agentogami.kernel.events import redact
    saved = list(redact._RUNTIME_VALUES)
    yield
    redact._RUNTIME_VALUES[:] = saved


def _vault(path: Path, *, audit=None, sealer=None) -> Vault:
    return Vault(path, sealer or DevSealer("phase4-master-key"), audit=audit)


def _secret_row(path: Path, name: str = "service-token"):
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT kind, scopes, sealed, created_at, rotated_at, revoked, "
            "last_test, backend FROM secrets WHERE workspace_id=? AND name=?",
            (WS, name),
        ).fetchone()


def _audit_count(path: Path) -> int:
    with sqlite3.connect(path) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0])


def _install_audit_abort(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TRIGGER abort_vault_audit
            BEFORE INSERT ON audit
            BEGIN
                SELECT RAISE(ABORT, 'phase4 audit insert blocked');
            END;
        """)


def _drop_audit_abort(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER abort_vault_audit")


def test_wal_and_full_are_reapplied_on_reopen(tmp_path: Path) -> None:
    path = tmp_path / "platform" / "vault.sqlite"
    first = _vault(path)
    ref = first.store_secret(WS, "service-token", "value-1", kind="token")
    with sqlite3.connect(path) as observer:
        mode = observer.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"
    reopened = _vault(path)
    with closing(reopened._conn()) as configured:
        mode = configured.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"
        assert configured.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert reopened.resolve(
        ref, tool="reader", call_id="after-reopen", declared_refs=[ref]
    ) == "value-1"


def test_concurrent_cold_vault_instances_share_one_durable_database(tmp_path: Path) -> None:
    path = tmp_path / "platform" / "vault.sqlite"
    workers = 10
    start = threading.Barrier(workers)
    ready = threading.Barrier(workers)

    def open_and_store(index: int) -> str:
        start.wait(timeout=10)
        vault = _vault(path)
        ready.wait(timeout=10)
        name = f"cold-{index:02d}"
        return vault.store_secret(WS, name, f"value-{index:02d}", kind="token")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        refs = list(pool.map(open_and_store, range(workers)))
    reopened = _vault(path)
    assert len(set(refs)) == workers
    assert {item["name"] for item in reopened.list_secrets(WS)} == {
        f"cold-{index:02d}" for index in range(workers)
    }
    audit = reopened.audit_log()
    stored = [row for row in audit if row["event"] == "secret_stored"]
    assert len(stored) == workers
    assert len({row["seq"] for row in audit}) == len(audit)


@pytest.mark.parametrize("operation", ["store", "rotate", "revoke", "record_test"])
def test_mutation_rolls_back_when_authoritative_audit_insert_aborts(
    tmp_path: Path, operation: str,
) -> None:
    path = tmp_path / "platform" / "vault.sqlite"
    vault = _vault(path)
    if operation != "store":
        vault.store_secret(WS, "service-token", "original-value", kind="token")
    before_row = _secret_row(path)
    before_audits = _audit_count(path)
    _install_audit_abort(path)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="audit insert blocked"):
            if operation == "store":
                vault.store_secret(WS, "service-token", "new-value", kind="token")
            elif operation == "rotate":
                vault.rotate_secret(WS, "service-token", "rotated-value")
            elif operation == "revoke":
                vault.revoke_secret(WS, "service-token")
            else:
                vault.record_test(
                    WS, "service-token", ok=False, error="connection refused"
                )
    finally:
        _drop_audit_abort(path)
    assert _secret_row(path) == before_row
    assert _audit_count(path) == before_audits
    if operation == "store":
        assert vault.list_secrets(WS) == []
    else:
        ref = f"secret_ref://{WS}/service-token"
        assert vault.resolve(
            ref, tool="reader", call_id=f"after-{operation}",
            declared_refs=[ref],
        ) == "original-value"


def test_forwarding_failure_keeps_committed_state_and_value_free_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "platform" / "vault.sqlite"
    calls: list[str] = []

    def unavailable(event: str, _payload: dict) -> None:
        calls.append(event)
        raise RuntimeError(f"recorder unavailable: {CANARY}")

    caplog.set_level(logging.WARNING, logger="brain.ext.vault")
    vault = _vault(path, audit=unavailable)
    caplog.clear()
    ref = vault.store_secret(
        WS, "service-token", CANARY, kind="token", scopes=["read"]
    )
    assert ref == f"secret_ref://{WS}/service-token"
    assert vault.list_secrets(WS)[0]["ref"] == ref
    stored = [row for row in vault.audit_log(WS)
              if row["event"] == "secret_stored"]
    assert len(stored) == 1
    assert calls[-1] == "secret_stored"
    assert "error_type=RuntimeError" in caplog.text
    assert CANARY not in caplog.text
    assert CANARY not in json.dumps(vault.audit_log())
    reopened = _vault(path)
    assert reopened.resolve(
        ref, tool="reader", call_id="durable", declared_refs=[ref]
    ) == CANARY


class _BlockingUnseal(DevSealer):
    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        super().__init__("phase4-master-key")
        self._entered = entered
        self._release = release

    def unseal(self, token: bytes) -> bytes:
        self._entered.set()
        if not self._release.wait(timeout=10):
            raise TimeoutError("test did not release blocked unseal")
        return super().unseal(token)


def _racing_vaults(tmp_path: Path):
    path = tmp_path / "platform" / "vault.sqlite"
    writer = _vault(path)
    ref = writer.store_secret(
        WS, "service-token", "original-value", kind="token"
    )
    entered = threading.Event()
    release = threading.Event()
    resolver = _vault(path, sealer=_BlockingUnseal(entered, release))
    return writer, resolver, ref, entered, release


def test_resolve_and_revoke_are_linearized_across_vault_instances(tmp_path: Path) -> None:
    writer, resolver, ref, entered, release = _racing_vaults(tmp_path)
    revoke_started = threading.Event()

    def revoke() -> None:
        revoke_started.set()
        writer.revoke_secret(WS, "service-token")

    with ThreadPoolExecutor(max_workers=2) as pool:
        resolving = pool.submit(
            resolver.resolve, ref, tool="reader", call_id="racing-revoke",
            declared_refs=[ref],
        )
        assert entered.wait(timeout=5)
        revoking = pool.submit(revoke)
        assert revoke_started.wait(timeout=5)
        with pytest.raises(TimeoutError):
            revoking.result(timeout=0.1)
        release.set()
        assert resolving.result(timeout=5) == "original-value"
        revoking.result(timeout=5)
    with pytest.raises(SecretRevokedError):
        resolver.resolve(
            ref, tool="reader", call_id="after-revoke", declared_refs=[ref]
        )


def test_resolve_and_rotate_are_linearized_across_vault_instances(tmp_path: Path) -> None:
    writer, resolver, ref, entered, release = _racing_vaults(tmp_path)
    rotate_started = threading.Event()

    def rotate() -> None:
        rotate_started.set()
        writer.rotate_secret(WS, "service-token", "rotated-value")

    with ThreadPoolExecutor(max_workers=2) as pool:
        resolving = pool.submit(
            resolver.resolve, ref, tool="reader", call_id="racing-rotate",
            declared_refs=[ref],
        )
        assert entered.wait(timeout=5)
        rotating = pool.submit(rotate)
        assert rotate_started.wait(timeout=5)
        with pytest.raises(TimeoutError):
            rotating.result(timeout=0.1)
        release.set()
        assert resolving.result(timeout=5) == "original-value"
        rotating.result(timeout=5)
    assert resolver.resolve(
        ref, tool="reader", call_id="after-rotate", declared_refs=[ref]
    ) == "rotated-value"

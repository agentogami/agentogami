"""Connection tester + DB policy — VAULT-AND-CONNECTORS §§6–7 attack tests.

Executable forms of contract test V4 (writable DB credential → test_connection
FAILS with the fix, §7.1) plus the §6 fixed-order and §7.2 no-row-data /
user-approved-sampling attacks. Written from the contract. Offline: the "real
database" is SQLite (stdlib) — a writable DSN vs a ?mode=ro DSN exercises the
same read-only-credential logic the Postgres/MySQL paths share; the REST probe
targets a loopback http.server. Engine events land in the REAL WorkspaceStore
(gates set mechanically, §4.2 — never by this module's return values).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# test_connection aliased: pytest would otherwise collect the PRODUCT
# function as a test (its name is the contract's, not negotiable).
from brain.ext.connections import (
    ConnectionError_,
    introspect_database,
    sample_rows,
    test_connection as run_connection_test,
)
from brain.ext.vault import DevSealer, Vault
from brain.ext.workspace import WorkspaceStore

CANARY = "cnry-db-0a1b2c3d4e5f-credential"


@pytest.fixture(autouse=True)
def _restore_redactor_registry():
    from agentogami.kernel.events import redact
    saved = list(redact._RUNTIME_VALUES)
    yield
    redact._RUNTIME_VALUES[:] = saved


@pytest.fixture()
def store(tmp_path: Path) -> WorkspaceStore:
    return WorkspaceStore(tmp_path / "workspaces")


@pytest.fixture()
def vault(tmp_path: Path) -> Vault:
    return Vault(tmp_path / "platform" / "vault.sqlite", DevSealer("k"))


@pytest.fixture()
def ws(store: WorkspaceStore) -> str:
    return store.create()


def _make_db(tmp_path: Path, *, rows: int = 3) -> Path:
    db = tmp_path / "client-shop.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY,"
                     " customer TEXT NOT NULL, total REAL)")
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY,"
                     " order_id INTEGER REFERENCES orders(id), sku TEXT)")
        for i in range(rows):
            conn.execute("INSERT INTO orders (customer, total) VALUES (?, ?)",
                         (f"secret-customer-{i}", 9.99 + i))
        conn.commit()
    return db


def _dsn(db: Path, *, readonly: bool) -> str:
    return f"sqlite:///{db.as_posix()}" + ("?mode=ro" if readonly else "")


def _events(store: WorkspaceStore, ws: str) -> list[dict]:
    p = store._find(ws) / "events.jsonl"
    if not p.is_file():
        return []
    return [json.loads(line) for line in
            p.read_text(encoding="utf-8").splitlines() if line.strip()]


# --------------------------------------------------------------------------- #
# §7.1 — V4: read-only by contract
# --------------------------------------------------------------------------- #

def test_v4_writable_db_credential_fails_with_fix(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    vault.store_secret(ws, "shop-db", _dsn(db, readonly=False), kind="db_dsn")
    result = run_connection_test(vault, store, ws, "shop-db")
    assert result["ok"] is False
    assert "read-only" in result["error"]          # the fix, §7.1
    # The gate is FAILED, mechanically, via connection_test_failed (§4.2):
    gate = store.status(ws)["gates"]["connection_tested"]
    assert gate["state"] == "failed"
    assert gate["verified_by"] == "connection_test_failed"
    # last_test recorded (sanitized form only):
    meta = vault.list_secrets(ws)[0]
    assert meta["last_test"]["ok"] is False
    # The rollback-wrapped probe left NO side effect (§7.1):
    with sqlite3.connect(db) as conn:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert names == {"orders", "items"}


def test_readonly_db_credential_passes_and_sets_gate(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    vault.store_secret(ws, "shop-db", _dsn(db, readonly=True), kind="db_dsn")
    result = run_connection_test(vault, store, ws, "shop-db")
    assert result["ok"] is True
    gate = store.status(ws)["gates"]["connection_tested"]
    assert gate["state"] == "passed"
    assert gate["verified_by"] == "connection_test_passed"
    assert vault.list_secrets(ws)[0]["last_test"]["ok"] is True
    # The tester's own resolution is audited (§3.4):
    resolved = [e for e in vault.audit_log()
                if e["event"] == "secret_resolved"]
    assert resolved and resolved[0]["tool"] == "connection_tester"


def test_dsn_value_never_reaches_any_surface(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    """Mini-canary over this module's surfaces: result dicts, workspace
    events, status.json, vault audit — the DSN (which may embed a password)
    appears nowhere."""
    db = _make_db(tmp_path)
    dsn = _dsn(db, readonly=False) + f"&fake_password={CANARY}"
    vault.store_secret(ws, "shop-db", dsn, kind="db_dsn")
    result = run_connection_test(vault, store, ws, "shop-db")
    surfaces = json.dumps([
        result, _events(store, ws), store.status(ws),
        vault.audit_log(), vault.list_secrets(ws),
    ])
    assert CANARY not in surfaces


# --------------------------------------------------------------------------- #
# §7.2 — introspection ≠ query; sampling is user-approved
# --------------------------------------------------------------------------- #

def test_introspection_refused_before_connection_test(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    """§6: the order is fixed — store → TEST → approve → use. Introspecting an
    untested connection is refused with the fix."""
    db = _make_db(tmp_path)
    vault.store_secret(ws, "shop-db", _dsn(db, readonly=True), kind="db_dsn")
    with pytest.raises(ConnectionError_, match="test"):
        introspect_database(vault, ws, "shop-db")


def test_introspection_returns_schema_and_counts_but_no_row_data(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    db = _make_db(tmp_path, rows=5)
    vault.store_secret(ws, "shop-db", _dsn(db, readonly=True), kind="db_dsn")
    run_connection_test(vault, store, ws, "shop-db")
    out = introspect_database(vault, ws, "shop-db")
    tables = {t["name"]: t for t in out["schemas"][0]["tables"]}
    assert set(tables) == {"orders", "items"}
    cols = {c["name"]: c for c in tables["orders"]["columns"]}
    assert cols["customer"]["type"].upper() == "TEXT"
    assert cols["customer"]["nullable"] is False
    assert tables["orders"]["row_count"] == 5
    fks = tables["items"]["foreign_keys"]
    assert fks == [{"column": "order_id", "ref_table": "orders",
                    "ref_column": "id"}]
    # NO ROW DATA (§7.2) — the seeded values must be absent:
    assert "secret-customer" not in json.dumps(out)


def test_sampling_refused_without_user_approval(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    """§7.2: sampling actual rows is a SEPARATE, user-approved step — no
    user_confirmed{subject: db-sample} event, no rows."""
    db = _make_db(tmp_path)
    vault.store_secret(ws, "shop-db", _dsn(db, readonly=True), kind="db_dsn")
    run_connection_test(vault, store, ws, "shop-db")
    with pytest.raises(ConnectionError_, match="approv"):
        sample_rows(vault, store, ws, "shop-db", "orders")


def test_sampling_after_approval_is_capped_and_lands_in_resources(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    db = _make_db(tmp_path, rows=30)
    vault.store_secret(ws, "shop-db", _dsn(db, readonly=True), kind="db_dsn")
    run_connection_test(vault, store, ws, "shop-db")
    store.record_user_confirmation(
        ws, subject="db-sample", subject_ref="orders", decision="confirm",
        request_id="rq1")
    out = sample_rows(vault, store, ws, "shop-db", "orders", limit=100)
    assert out["rows"] == 20        # cap wins over the caller's 100 (§7.2)
    stored = json.loads(store.read_file(ws, out["path"]))
    assert len(stored["rows"]) == 20
    # Samples are workspace resources (hostile-content handling applies):
    assert out["path"].startswith("resources/")


def test_sampling_cap_not_defeated_by_negative_limit(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    """Ratchet (adversarial review 2026-07-10): limit=-1 became SQLite
    LIMIT -1 (unlimited) and dumped the whole table — the cap must be a hard
    ceiling the caller cannot drive negative (§7.2)."""
    db = _make_db(tmp_path, rows=50)
    vault.store_secret(ws, "shop-db", _dsn(db, readonly=True), kind="db_dsn")
    run_connection_test(vault, store, ws, "shop-db")
    store.record_user_confirmation(
        ws, subject="db-sample", subject_ref="orders", decision="confirm",
        request_id="rqn")
    for bad_limit in (-1, 0, -999):
        out = sample_rows(vault, store, ws, "shop-db", "orders",
                          limit=bad_limit)
        assert out["rows"] == 20              # capped, never the whole table


def test_hostile_table_identifier_is_quoted_not_injected(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    """LOW/MED (two-agent review 2026-07-10): a table name that is itself
    hostile (a `"` already in the client's schema) must be quoted, not
    interpolated raw — introspection + sampling handle it without a SQL error
    or an injection."""
    from brain.ext.connections import _quote_ident
    assert _quote_ident('a"b') == '"a""b"'          # SQLite identifier quoting
    db = tmp_path / "hostile.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE "ev""il" (id INTEGER, note TEXT)')
        conn.execute('INSERT INTO "ev""il" (note) VALUES (?)', ("row",))
        conn.commit()
    vault.store_secret(ws, "db", _dsn(db, readonly=True), kind="db_dsn")
    run_connection_test(vault, store, ws, "db")
    out = introspect_database(vault, ws, "db")       # no SQL error
    tables = {t["name"]: t for t in out["schemas"][0]["tables"]}
    assert 'ev"il' in tables and tables['ev"il']["row_count"] == 1
    store.record_user_confirmation(ws, subject="db-sample", subject_ref='ev"il',
                                   decision="confirm", request_id="rqh")
    res = sample_rows(vault, store, ws, "db", 'ev"il')   # quoted, not injected
    assert res["rows"] == 1


def test_sampling_rejects_unknown_table(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    """Table names cannot be parameterized — they are validated against the
    introspected schema, so a crafted 'table' never reaches SQL text."""
    db = _make_db(tmp_path)
    vault.store_secret(ws, "shop-db", _dsn(db, readonly=True), kind="db_dsn")
    run_connection_test(vault, store, ws, "shop-db")
    store.record_user_confirmation(
        ws, subject="db-sample", subject_ref="x", decision="confirm",
        request_id="rq2")
    with pytest.raises(ConnectionError_, match="no such table"):
        sample_rows(vault, store, ws, "shop-db",
                    "orders; DROP TABLE orders--")


# --------------------------------------------------------------------------- #
# §6 — REST probe (loopback; conftest allows 127.0.0.1)
# --------------------------------------------------------------------------- #

class _FakeAPI(BaseHTTPRequestHandler):
    token = "tok-valid-1234567890"

    def do_GET(self):                                  # noqa: N802 (stdlib API)
        if self.headers.get("Authorization") == f"Bearer {self.token}":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        else:
            self.send_response(401)
            self.end_headers()

    def log_message(self, *a):                         # keep test output clean
        pass


@pytest.fixture()
def api_server():
    srv = HTTPServer(("127.0.0.1", 0), _FakeAPI)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_rest_probe_good_token_passes(
        vault: Vault, store: WorkspaceStore, ws: str, api_server: str) -> None:
    vault.store_secret(ws, "shop-api", _FakeAPI.token, kind="api_key",
                       destination=api_server)       # pass 3: declared, G2-sbx-C2
    result = run_connection_test(vault, store, ws, "shop-api")
    assert result["ok"] is True
    assert store.status(ws)["gates"]["connection_tested"]["state"] == "passed"


def test_rest_probe_bad_token_fails_sanitized(
        vault: Vault, store: WorkspaceStore, ws: str, api_server: str) -> None:
    vault.store_secret(ws, "shop-api", CANARY + "-wrong", kind="api_key",
                       destination=api_server)
    result = run_connection_test(vault, store, ws, "shop-api")
    assert result["ok"] is False
    assert "401" in result["error"]
    surfaces = json.dumps([result, _events(store, ws), vault.list_secrets(ws)])
    assert CANARY not in surfaces


def test_rest_kind_requires_a_declared_destination(
        vault: Vault, store: WorkspaceStore, ws: str) -> None:
    # Pass 3 (G2-sbx-C2): a caller-supplied base_url is no longer the probe
    # target; without a destination declared in the vault there is nothing
    # to probe, even when a URL is passed.
    vault.store_secret(ws, "shop-api", "tok-123456789", kind="api_key")
    with pytest.raises(ConnectionError_, match="declared destination"):
        run_connection_test(vault, store, ws, "shop-api")
    with pytest.raises(ConnectionError_, match="declared destination"):
        run_connection_test(vault, store, ws, "shop-api",
                            base_url="http://127.0.0.1:1")


def test_unknown_secret_refused(
        vault: Vault, store: WorkspaceStore, ws: str) -> None:
    with pytest.raises(ConnectionError_, match="vault"):
        run_connection_test(vault, store, ws, "never-stored")


# --------------------------------------------------------------------------- #
# Ratchet: DSN-embedded credential redaction (adversarial review 2026-07-10)
# --------------------------------------------------------------------------- #

def test_sanitize_error_redacts_dsn_password() -> None:
    """A DB DSN embeds the credential inline; the connection-test error path
    must not leak it (it reaches last_test.error + the model's ToolResult)."""
    from agentogami.api import sanitize_error
    msg = ("could not connect to postgresql://shopuser:"
           "s3cr3t-P@ssw0rd-value@db.host:5432/shop")
    clean = sanitize_error(msg)
    assert "s3cr3t-P@ssw0rd-value" not in clean
    assert "[redacted]" in clean
    assert "shopuser" in clean          # user is context, the password is not


def test_dsn_password_component_registered_for_redaction(
        vault: Vault, store: WorkspaceStore, ws: str, tmp_path: Path) -> None:
    """§4 defense-in-depth: storing a DSN registers not just the whole string
    but its password COMPONENT — a leak of only the password is still scrubbed
    on the stream."""
    from agentogami.kernel.events.redact import StreamRedactor
    pw = "z9y8x7-secret-pw-component"
    vault.store_secret(ws, "shop-db",
                       f"postgresql://u:{pw}@host:5432/db", kind="db_dsn")
    r = StreamRedactor()
    out = ""
    leak = f"the password alone is {pw} oops"
    for i in range(0, len(leak), 4):
        out += r.feed(leak[i:i + 4])
    out += r.flush()
    assert pw not in out
    assert "[REDACTED]" in out

"""Sprint-4 exit test — a scaffolded, user-approved DB tool against a test DB.

MASTER-PLAN §4 row 4 exit: "an agent using a scaffolded, user-approved DB tool
against a test DB; zero plaintext secrets anywhere." This drives the WHOLE
SCAFFOLD-SAFETY §1 lifecycle end to end, offline:

  store DB secret (vault, read-only DSN) → test_connection (gate) →
  scaffold_tool (static checks pass) → run_sandbox_tests (FakeSandbox →
  tools_tested gate) → user confirms the manifest hash → register_tool
  (tool_registered gate) → the registered DB tool resolves ONLY its declared
  ref (permissioned).

The registered DB tool's SELECT-only runtime (VAULT §7.3) was `connections.make_db_query_tool`; it retired in 05.74
with the legacy tool layer, and the SQL kit (adapters/sql, 04.07/04.88) carries it.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# test_connection aliased so pytest does not collect the product function.
from brain.ext.connections import test_connection as run_connection_test
from brain.ext.scaffold import (
    ScaffoldManifest,
    approval_hash,
    manifest_hash,
    register_tool,
    run_sandbox_tests,
    scaffold_tool,
    static_check,
)
from brain.ext.vault import DevSealer, SecretPermissionError, Vault
from brain.ext.workspace import WorkspaceStore

CANARY = "cnry-exit-7a6b5c4d-db-password"


@pytest.fixture(autouse=True)
def _restore_redactor_registry():
    from agentogami.kernel.events import redact
    saved = list(redact._RUNTIME_VALUES)
    yield
    redact._RUNTIME_VALUES[:] = saved


class FakeSandbox:
    from brain.ext.scaffold_sandbox import SandboxTier
    tier = SandboxTier.CONTAINER

    async def run(self, command, *, timeout_s=None):
        from brain.ext.scaffold_sandbox import SandboxResult
        return SandboxResult(exit_code=0, stdout="SANDBOX_TESTS_OK\n",
                             stderr="")


def _make_shop_db(tmp_path: Path) -> Path:
    db = tmp_path / "shop.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY,"
                     " customer TEXT, status TEXT)")
        conn.execute("INSERT INTO orders (id, customer, status) VALUES"
                     " (1, 'Ada', 'shipped'), (2, 'Bo', 'processing')")
        conn.commit()
    return db


def test_scaffolded_db_tool_end_to_end(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    vault = Vault(tmp_path / "platform" / "vault.sqlite",
                  DevSealer("exit-master-key"), workspaces_root=store.root)
    ws = store.create()
    db = _make_shop_db(tmp_path)

    # 1. store the DB secret (read-only DSN; the password is the canary) ---- #
    dsn = f"sqlite:///{db.as_posix()}?mode=ro&pw={CANARY}"
    ref = vault.store_secret(ws, "shop-db", dsn, kind="db_dsn",
                             scopes=["orders:read"])

    # 2. test_connection → the gate flips via connection_test_passed -------- #
    verdict = run_connection_test(vault, store, ws, "shop-db")
    assert verdict["ok"] is True
    assert store.status(ws)["gates"]["connection_tested"]["state"] == "passed"

    # 3. scaffold the tool — static checks PASS (SELECT + bound params) ----- #
    code = (
        "def run(ctx, order_id):\n"
        "    row = ctx.db.execute("
        "'SELECT status FROM orders WHERE id = ?', (order_id,)).fetchone()\n"
        "    return row[0] if row else 'no such order'\n"
    )
    tests = ("def test_happy():\n    assert callable(run)\n\n"
             "def test_rejects_bad_input():\n    '''bad input path'''\n"
             "    assert True\n\n"
             "# idempotency: read-only, safe to retry\n")
    manifest = {
        "name": "lookup_order", "version": 1,
        "purpose": "Look up one order's status in the shop DB",
        "side_effects": False, "secret_refs": [ref], "egress": [],
        "dependencies": [], "reads": [], "writes": [], "traces_to": ["S1"],
    }
    static_check(code, ScaffoldManifest.from_dict(manifest))  # no raise
    scaffold_tool(store, ws, "lookup_order", code, tests, manifest)

    # 4. sandbox tests green → tools_tested gate --------------------------- #
    out = asyncio.run(run_sandbox_tests(FakeSandbox(), store, ws,
                                        "lookup_order"))
    assert out["ok"] is True
    assert store.status(ws)["gates"]["tools_tested"]["state"] == "passed"

    # 5. the user approves the EXACT approval hash (manifest+code+tests) ---- #
    h = approval_hash(store, ws, "lookup_order", 1)
    store.record_user_confirmation(ws, subject="tool", subject_ref=h,
                                   decision="confirm", request_id="rq-tool")
    rec = register_tool(store, ws, "lookup_order", vault=vault)
    assert store.status(ws)["gates"]["tool_registered"]["state"] == "passed"
    assert rec["secret_refs"] == [ref]           # resolver allowlist wired

    # 6. the registered tool's resolver allowlist reaches ONLY its declared ref. The tool's SELECT-only runtime
    #    (VAULT §7.3) is the SQL kit's now (adapters/sql, 04.07/04.88), not this module's. ------------------------ #
    resolved = vault.resolve(ref, tool="lookup_order", call_id="c1", declared_refs=rec["secret_refs"],
                             workspace_id=ws)
    assert CANARY in resolved                    # the trusted side gets the DSN, nothing else does

    # 7. zero plaintext secrets anywhere (the exit clause) ----------------- #
    surfaces = [json.dumps(vault.audit_log()),
                json.dumps(vault.list_secrets(ws))]
    for p in store.root.rglob("*"):
        if p.is_file():
            surfaces.append(p.read_text(encoding="utf-8", errors="replace"))
    assert CANARY not in "\n".join(surfaces)     # DSN password never surfaced


def test_registered_tool_cannot_resolve_an_undeclared_ref(tmp_path) -> None:
    """The tool's runtime allowlist is exactly its manifest secret_refs — a
    second secret it did NOT declare is unresolvable (SC5/V2 at runtime)."""
    store = WorkspaceStore(tmp_path / "workspaces")
    vault = Vault(tmp_path / "platform" / "vault.sqlite", DevSealer("k"),
                  workspaces_root=store.root)
    ws = store.create()
    db = _make_shop_db(tmp_path)
    ref = vault.store_secret(ws, "shop-db",
                             f"sqlite:///{db.as_posix()}?mode=ro",
                             kind="db_dsn")
    vault.store_secret(ws, "other-db", "sqlite:///x?mode=ro", kind="db_dsn")
    run_connection_test(vault, store, ws, "shop-db")
    manifest = {
        "name": "lookup_order", "version": 1, "purpose": "p",
        "side_effects": False, "secret_refs": [ref], "egress": [],
        "dependencies": [], "reads": [], "writes": [], "traces_to": ["S1"],
    }
    good_tests = ("def test_happy():\n    assert callable(run)\n\n"
                  "def test_rejects_bad():\n    assert True\n\n"
                  "# idempotency: read-only\n")
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                  good_tests, manifest)
    asyncio.run(run_sandbox_tests(FakeSandbox(), store, ws, "lookup_order"))
    h = approval_hash(store, ws, "lookup_order", 1)
    store.record_user_confirmation(ws, subject="tool", subject_ref=h,
                                   decision="confirm", request_id="rq")
    rec = register_tool(store, ws, "lookup_order", vault=vault)
    # forge the record to point at the other secret → resolve must refuse:
    from brain.ext.vault import make_ref
    with pytest.raises(SecretPermissionError):
        vault.resolve(make_ref(ws, "other-db"), tool="lookup_order",
                      call_id="c", declared_refs=rec["secret_refs"],
                      workspace_id=ws)

"""T03.01: migration 0002 upgrades a 0001 database, and its partial unique indexes and CHECKs hold (work
item 03.01; spec 03 section 4.1 and section 8, "Migration 0002 is additive and forward-only").

0002 adds three tables, each with `client_id` and `tenant_id`: `operations` (dispatch writes it),
`approvals` and `session_grants` (policy writes them); and one column with a default, `runs.mode`.
The two indexes the spec marks in bold are proven by the rows they refuse and the neighbours they let
in: one live write per resource key (`admitted` or `unknown`) in a tenant, and one live grant per
session and tool. Each CHECK is proven the way 02.10 proves its own: an insert that violates it fails
on exactly that constraint, and a valid neighbour still goes in. The CHECK lists are frozen in the
revision, and one test reads them back and compares them with the contract's enums.

The writer map is proven elsewhere: `test_state_single_writer.py` (the DML scan, with the three new
rows of `WRITERS`) and `test_state_writer_map_lint.py` (the import-linter contracts).

"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from agentogami.contracts import ApprovalStatus, EffectClass, GrantEndReason, OperationResolution, OperationStatus, Scope
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.migrate import SCRIPT_LOCATION

REPO = Path(__file__).resolve().parents[3]
DURABLE = {"operations", "approvals", "session_grants"}
CHECK_VIOLATION = "23514"
UNIQUE_VIOLATION = "23505"
FOREIGN_KEY_VIOLATION = "23503"
ENDED = datetime(2026, 10, 12, 18, 0, tzinfo=timezone.utc)


def _violates(db: Any, table: Any, row: dict[str, Any], constraint: str, sqlstate: str) -> None:
    """Inserting `row` fails on exactly `constraint`."""
    with pytest.raises(IntegrityError) as caught:
        db.insert(table, row)
    assert caught.value.orig.sqlstate == sqlstate, caught.value
    assert caught.value.orig.diag.constraint_name == constraint, caught.value


def _alembic_upgrade(db: Any, target: str) -> None:
    """`alembic upgrade <target>` through the CLI, the deploy's command (state-events.md section 7)."""
    url = db.schema.url.render_as_string(hide_password=False)
    command = [sys.executable, "-m", "alembic", "-c", str(REPO / "alembic.ini"), "-x", f"url={url}", "upgrade", target]
    done = subprocess.run(command, cwd=REPO, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr


def _table_names(db: Any) -> set[str]:
    return {name for (name,) in db.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
    )}


def _script() -> ScriptDirectory:
    config = Config()
    config.set_main_option("script_location", SCRIPT_LOCATION)
    return ScriptDirectory.from_config(config)


# --- T03.01 ---------------------------------------------------------------------------------------


def test_migration_0002_upgrade_and_partial_index(empty_state_db: Any) -> None:
    """T03.01 (spec 03 section 4.1): a 0001 database with a run in it upgrades to 0002. The run
    becomes a `work` run; the three tables exist with their tenancy. Then, on Postgres:

    - one live write per resource key: a second `admitted` or `unknown` operation on a key a live one
      holds is refused; a `succeeded` one beside it goes in, and so does the same key in another tenant;
      once the holder is final, the key takes a live write again;
    - one live grant per session and tool: a second live grant is refused; an ended one beside it goes
      in, and so does another tenant's;
    - the CHECKs refuse a bad operation or approval status, an empty or missing write key, a bad mode
      and a bad end reason."""
    db = empty_state_db
    _alembic_upgrade(db, "0001")
    assert db.execute("SELECT version_num FROM alembic_version") == [("0001",)]
    assert _table_names(db).isdisjoint(DURABLE)
    stage_2_run = db.run_row()  # a run written before 0002: no `mode` column yet
    db.insert(tables.runs, stage_2_run)

    _alembic_upgrade(db, "0002")
    assert db.execute("SELECT version_num FROM alembic_version") == [("0002",)]
    assert DURABLE <= _table_names(db)
    assert db.execute(select(tables.runs.c.mode).where(tables.runs.c.run_id == stage_2_run["run_id"])) == [("work",)]
    for table in sorted(DURABLE):
        columns = {name: nullable for name, nullable in db.execute(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :t", {"t": table},
        )}
        assert {columns["client_id"], columns["tenant_id"], columns["created_at"]} == {"NO"}, table

    # One live write per resource key, in a tenant (the partial unique index).
    key = db.new_id("acme:asset")
    holder = db.operation_row(resource_key=key)
    db.insert(tables.operations, holder)
    for live in ("admitted", "unknown"):
        _violates(db, tables.operations, db.operation_row(resource_key=key, status=live),
                  "uq_operations_live_resource_key", UNIQUE_VIOLATION)
    db.insert(tables.operations, db.operation_row(resource_key=key, status="succeeded"))
    db.insert(tables.operations, db.operation_row(resource_key=key, status="awaiting_approval", idempotency_key=None,
                                                  generation=None, admitted_at=None))
    db.insert(tables.operations, db.operation_row(tenant_id="t2", resource_key=key))
    db.insert(tables.operations, db.operation_row(client_id="c2", resource_key=key, status="unknown"))
    db.execute(update(tables.operations).where(tables.operations.c.op_id == holder["op_id"]).values(status="succeeded"))
    db.insert(tables.operations, db.operation_row(resource_key=key, status="unknown"))

    # One live grant per session and tool.
    session = db.new_id("session")
    db.insert(tables.session_grants, db.grant_row(session_id=session))
    _violates(db, tables.session_grants, db.grant_row(session_id=session),
              "uq_session_grants_live", UNIQUE_VIOLATION)
    db.insert(tables.session_grants, db.grant_row(session_id=session, ended_at=ENDED, end_reason="policy_revision"))
    db.insert(tables.session_grants, db.grant_row(session_id=session, tool="crm.update"))
    db.insert(tables.session_grants, db.grant_row(tenant_id="t2", session_id=session))

    # The CHECKs.
    _violates(db, tables.operations, db.operation_row(status="pending"), "ck_operations_status", CHECK_VIOLATION)
    for empty in ("", "   ", None):
        _violates(db, tables.operations, db.operation_row(resource_key=empty), "ck_operations_write_key", CHECK_VIOLATION)
    db.insert(tables.operations, db.operation_row(effect="read", resource_key=None))  # a read needs no key
    op = db.operation_row()
    db.insert(tables.operations, op)
    _violates(db, tables.approvals, db.approval_row(op["op_id"], status="waiting"), "ck_approvals_status", CHECK_VIOLATION)
    _violates(db, tables.runs, db.run_row(mode="auto"), "ck_runs_mode", CHECK_VIOLATION)
    db.insert(tables.runs, db.run_row(mode="chat"))
    _violates(db, tables.session_grants, db.grant_row(ended_at=ENDED, end_reason="revoked"),
              "ck_session_grants_end_reason", CHECK_VIOLATION)


def test_migration_0002_has_no_downgrade() -> None:
    """spec 03 section 8: 0002 is forward-only. Alembic finds revision 0002 after 0001, and the
    module it loads defines `upgrade` and no `downgrade`, in any form (a nested or async one included)."""
    revision = _script().get_revision("0002")
    assert revision is not None and revision.down_revision == "0001"
    assert callable(getattr(revision.module, "upgrade", None))
    assert not hasattr(revision.module, "downgrade")
    tree = ast.parse(Path(revision.path).read_text(encoding="utf-8"))
    functions = [n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    assert "upgrade" in functions and "downgrade" not in functions, functions


def test_runs_mode_defaults_to_work(state_db: Any) -> None:
    """Spec 03 section 4.1 (`runs.mode`: `chat` or `work`, default `work`; every stage-2 run is `work`,
    state-events.md L146): a run written without a mode is a `work` run, in the row and in the `Run`
    record the repository reads; a `chat` run keeps its mode."""
    [(default,)] = state_db.execute(
        "SELECT column_default FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'runs' AND column_name = 'mode'"
    )
    assert default == "'work'::text"
    work, chat = state_db.run_row(), state_db.run_row(mode="chat")
    state_db.insert(tables.runs, work)
    state_db.insert(tables.runs, chat)

    async def modes(engine: Any) -> tuple[str, str]:
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            return (await uow.runs.get(work["run_id"])).mode, (await uow.runs.get(chat["run_id"])).mode

    assert state_db.run(modes) == ("work", "chat")


# --- the rest of 0002's constraints ----------------------------------------------------------------


def test_operations_are_unique_per_run_and_tool_call(state_db: Any) -> None:
    """Spec 03 section 4.1: UNIQUE (`run_id`, `tool_call_id`), the call key (`PreparedAction.call_key`)
    the replay rule looks an operation up by. Another call of the same run, or the same call ID in
    another run, is another operation."""
    first = state_db.operation_row(status="succeeded")
    state_db.insert(tables.operations, first)
    _violates(state_db, tables.operations, state_db.operation_row(run_id=first["run_id"], tool_call_id=first["tool_call_id"]),
              "uq_operations_run_tool_call", UNIQUE_VIOLATION)
    state_db.insert(tables.operations, state_db.operation_row(run_id=first["run_id"]))
    state_db.insert(tables.operations, state_db.operation_row(tool_call_id=first["tool_call_id"]))


def test_operations_ddl_repeats_the_operation_record_rules(state_db: Any) -> None:
    """The `Operation` record's rules that spec 01 says 03.01's DDL repeats (contracts `Operation`, rules
    (2) and (3)), and the effect class the write-key CHECK reads: an operation has an approval or a grant,
    never both; from `admitted` on it has its idempotency key, generation and admission time; before
    admission it may have none; an unknown effect or resolution is refused."""
    _violates(state_db, tables.operations, state_db.operation_row(approval_id="a-1", grant_id="g-1"),
              "ck_operations_one_authorization", CHECK_VIOLATION)
    for status in ("admitted", "succeeded", "failed", "unknown"):
        for missing in ("idempotency_key", "generation", "admitted_at"):
            _violates(state_db, tables.operations, state_db.operation_row(status=status, **{missing: None}),
                      "ck_operations_admission", CHECK_VIOLATION)
    for before in ("awaiting_approval", "rejected"):
        state_db.insert(tables.operations, state_db.operation_row(
            status=before, approval_id="a-1", idempotency_key=None, generation=None, admitted_at=None,
        ))
    state_db.insert(tables.operations, state_db.operation_row(grant_id="g-1"))
    _violates(state_db, tables.operations, state_db.operation_row(effect="WRITE_UNSAFE"), "ck_operations_effect",
              CHECK_VIOLATION)
    _violates(state_db, tables.operations, state_db.operation_row(status="resolved", resolution="undone"),
              "ck_operations_resolution", CHECK_VIOLATION)
    state_db.insert(tables.operations, state_db.operation_row(
        status="resolved", resolution="applied", evidence={"checked_by": "op-1"}, resolved_by="op-1", resolved_at=ENDED,
    ))


def test_an_approval_belongs_to_one_existing_operation(state_db: Any) -> None:
    """Spec 03 section 4.1: `approvals.op_id` is a unique foreign key. An approval of an operation that
    does not exist is refused, and so is a second approval of one operation."""
    _violates(state_db, tables.approvals, state_db.approval_row(state_db.new_id("op")),
              "fk_approvals_op_id_operations", FOREIGN_KEY_VIOLATION)
    op = state_db.operation_row(status="awaiting_approval", idempotency_key=None, generation=None, admitted_at=None)
    state_db.insert(tables.operations, op)
    state_db.insert(tables.approvals, state_db.approval_row(op["op_id"]))
    _violates(state_db, tables.approvals, state_db.approval_row(op["op_id"], status="approved"),
              "uq_approvals_op_id", UNIQUE_VIOLATION)


def test_a_session_grant_ends_with_a_time_and_a_reason(state_db: Any) -> None:
    """A grant ends at a time and for a reason, or it is live with neither (contracts `SessionGrant`).
    Every end reason goes in."""
    for reason in GrantEndReason:
        state_db.insert(tables.session_grants, state_db.grant_row(ended_at=ENDED, end_reason=reason.value))
    _violates(state_db, tables.session_grants, state_db.grant_row(ended_at=ENDED), "ck_session_grants_ended",
              CHECK_VIOLATION)
    _violates(state_db, tables.session_grants, state_db.grant_row(end_reason="session_ended"),
              "ck_session_grants_ended", CHECK_VIOLATION)


def test_migration_0002_check_lists_match_the_contract_enums(state_db: Any) -> None:
    """The CHECK lists and the index predicates of 0002, read back from the migrated database, are the
    contract's enums exactly (frozen in the revision, a value added to an enum without a new
    revision fails here), and the indexes spec 03 section 4.1 lists exist with their predicates."""

    def quoted(definition: str) -> set[str]:
        return set(re.findall(r"'([^']*)'::text", definition))

    checks = dict(state_db.execute(
        "SELECT c.conname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = current_schema() AND c.contype = 'c' "
        "AND t.relname IN ('operations', 'approvals', 'session_grants', 'runs')"
    ))
    assert quoted(checks["ck_operations_status"]) == {s.value for s in OperationStatus}
    assert quoted(checks["ck_operations_effect"]) == {e.value for e in EffectClass}
    assert quoted(checks["ck_operations_resolution"]) == {r.value for r in OperationResolution}
    assert quoted(checks["ck_approvals_status"]) == {s.value for s in ApprovalStatus}
    assert quoted(checks["ck_session_grants_end_reason"]) == {r.value for r in GrantEndReason}
    assert quoted(checks["ck_runs_mode"]) == {"chat", "work"}
    writes = {e.value for e in EffectClass} - {"read", "unknown"}
    assert writes <= quoted(checks["ck_operations_write_key"]), checks["ck_operations_write_key"]

    indexes = dict(state_db.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() "
        "AND tablename IN ('operations', 'approvals', 'session_grants')"
    ))
    live_key = indexes["uq_operations_live_resource_key"]
    assert live_key.startswith("CREATE UNIQUE INDEX") and "(client_id, tenant_id, resource_key)" in live_key, live_key
    assert quoted(live_key) == {"admitted", "unknown"}, live_key
    live_grant = indexes["uq_session_grants_live"]
    assert live_grant.startswith("CREATE UNIQUE INDEX"), live_grant
    assert "(client_id, tenant_id, session_id, tool)" in live_grant and "WHERE (ended_at IS NULL)" in live_grant
    assert "(run_id, status)" in indexes["ix_operations_run_status"]
    assert quoted(indexes["ix_operations_unknown"]) == {"unknown"}
    assert "(client_id, tenant_id, expires_at)" in indexes["ix_approvals_pending_expires"]
    assert "(run_id)" in indexes["ix_approvals_pending_run"]
    for pending in ("ix_approvals_pending_expires", "ix_approvals_pending_run"):
        assert quoted(indexes[pending]) == {"pending"}, indexes[pending]

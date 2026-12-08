"""T02.10: migration 0001 part A upgrades an empty database, and every constraint holds (work item
02.10; state-events.md section 4, the single-writer map, and section 6; design section 8.1, I10 and
section 12.6).

Each constraint is proven by direct inserts that violate it (the spec's "failure injected" column),
and by a valid neighbour that still goes in, so a constraint that refuses too much fails as well.
The CHECK lists are frozen in the revision, as history must be; one test reads them back from
the migrated database and compares them with the contract's enums, so a value added to `RunStatus`,
`LimitReason` or `TERMINAL_RUN_STATUSES` without a migration fails here.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError, IntegrityError

from agentogami.contracts import TERMINAL_RUN_STATUSES, LimitReason, RunStatus
from agentogami.kernel.state import tables
from agentogami.kernel.state.migrate import SCRIPT_LOCATION, upgrade
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.testing.db import PgSchema, run_async

REPO = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO / "agentogami" / "kernel" / "state" / "migrations"
PART_A = {"spec_snapshots", "run_requests", "runs", "run_segments", "messages", "message_tool_calls"}
PART_B = {"budget_scopes", "reservations", "outbox_events", "event_sequences", "policy_revisions"}  # 02.11
ARTIFACTS = {"artifacts"}  # 02.12
DURABLE = {"operations", "approvals", "session_grants"}  # 03.01, migration 0002
PROJECTIONS = {"history_projections"}  # 04.70, migration 0004
CHECK_VIOLATION = "23514"
UNIQUE_VIOLATION = "23505"


def _violates(state_db: Any, table: Any, row: dict[str, Any], constraint: str, sqlstate: str) -> None:
    """Inserting `row` fails on exactly `constraint`."""
    with pytest.raises(IntegrityError) as caught:
        state_db.insert(table, row)
    assert caught.value.orig.sqlstate == sqlstate, caught.value
    assert caught.value.orig.diag.constraint_name == constraint, caught.value


def _columns(state_db_or_schema: Any, table: str) -> dict[str, tuple[str, bool, str | None]]:
    rows = state_db_or_schema.execute(
        "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = :t",
        {"t": table},
    )
    return {name: (data_type, nullable == "YES", default) for name, data_type, nullable, default in rows}


class _Schema:
    """`execute` on a bare schema, for the tests that start from an empty one."""

    def __init__(self, schema: PgSchema) -> None:
        self.schema = schema

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        async def go() -> list[Any]:
            engine = self.schema.engine()
            try:
                async with engine.begin() as conn:
                    result = await conn.execute(text(sql), params or {})
                    return list(result.all()) if result.returns_rows else []
            finally:
                await engine.dispose()

        return run_async(go())


# --- the migration ------------------------------------------------------------------------------


def test_migration_0001_upgrade_on_empty_db(fresh_schema: PgSchema) -> None:
    """`alembic upgrade 0001`, the deploy's command (state-events.md section 7) stopped at 0001, on an empty
    schema: the CLI path of the async env, on the selector loop on Windows (rule 5). It creates the
    six part-A tables, the five part-B tables (02.11) and `artifacts` (02.12), and stamps 0001; every row
    carries `client_id`, `tenant_id` and `created_at` (state-events.md L43). A second upgrade is a no-op.
    The upgrade from 0001 to head (0002) is T03.01's (`test_state_migration_0002.py`)."""
    url = fresh_schema.url.render_as_string(hide_password=False)
    command = [sys.executable, "-m", "alembic", "-c", str(REPO / "alembic.ini"), "-x", f"url={url}", "upgrade", "0001"]
    for _ in range(2):
        done = subprocess.run(command, cwd=REPO, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stdout + done.stderr

    db = _Schema(fresh_schema)
    found = {name for (name,) in db.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
    )}
    assert found == PART_A | PART_B | ARTIFACTS | {"alembic_version"}
    assert db.execute("SELECT version_num FROM alembic_version") == [("0001",)]
    for table in sorted(PART_A | PART_B | ARTIFACTS):
        columns = _columns(db, table)
        assert columns["client_id"][:2] == ("text", False), table
        assert columns["tenant_id"][:2] == ("text", False), table
        assert columns["created_at"][:2] == ("timestamp with time zone", False), table
        assert columns["created_at"][2] == "now()", table


def test_a_failed_migration_leaves_nothing_behind(fresh_schema: PgSchema) -> None:
    """One transaction per migration (`transaction_per_migration=True`): when 0001 fails on its
    fifth table, the four it created before are gone and no revision is stamped (the version table,
    created in the first revision's transaction, is gone with them)."""
    db = _Schema(fresh_schema)
    db.execute("CREATE TABLE messages (x int)")

    async def go() -> None:
        engine = fresh_schema.engine()
        try:
            await upgrade(engine)
        finally:
            await engine.dispose()

    with pytest.raises(DBAPIError, match="already exists"):
        run_async(go())
    found = {name for (name,) in db.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
    )}
    assert found == {"messages"}


def test_no_revision_has_a_downgrade() -> None:
    """Forward-only (state-events.md section 8): no revision defines `downgrade`, and the
    template `alembic revision` writes from has none either."""
    revisions = sorted((MIGRATIONS / "versions").glob("*.py"))
    assert [p.name for p in revisions if p.name != "__init__.py"], "no revision found"
    offenders = [
        f"{path.name}:{node.lineno}"
        for path in revisions
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "downgrade"
    ]
    assert offenders == []
    assert "downgrade" not in (MIGRATIONS / "script.py.mako").read_text(encoding="utf-8")


def test_revisions_are_linear_numbered_with_one_head() -> None:
    """Linear numbered revisions: 0001, 0002, ... each pointing at the one before, one head,
    and no branches or dependencies. Read from the package's own script location, as a deploy does."""
    config = Config()
    config.set_main_option("script_location", SCRIPT_LOCATION)
    script = ScriptDirectory.from_config(config)
    revisions = sorted(script.walk_revisions(), key=lambda r: r.revision)
    assert [r.revision for r in revisions] == [f'{n:04d}' for n in range(1, len(revisions) + 1)]
    assert [r.down_revision for r in revisions] == [None, *(r.revision for r in revisions[:-1])]
    assert script.get_heads() == [revisions[-1].revision]
    assert all(not r.branch_labels and not r.dependencies for r in revisions)


def test_the_schema_tables_match_the_migrated_database(state_db: Any) -> None:
    """`tables` (the Core metadata the repositories query) and the migrated database agree, column by
    column, on name, type and nullability, so a revision and the metadata cannot drift apart."""
    assert set(tables.metadata.tables) == PART_A | PART_B | ARTIFACTS | DURABLE | PROJECTIONS | {"attachment_sources", "workspace_lifecycle", "erased_runs", "artifact_write_intents", "budget_caps", "google_invites", "account_members", "agent_addresses", "developer_keys", "developer_key_days", "approval_rules"}
    for name, table in tables.metadata.tables.items():
        in_db = _columns(state_db, name)
        declared = {
            column.name: (column.type.compile(dialect=postgresql.dialect()).lower(), column.nullable)
            for column in table.columns
        }
        assert {column: (type_name, nullable) for column, (type_name, nullable, _) in in_db.items()} == declared, name


# --- the constraints ----------------------------------------------------------------------------


def test_run_requests_unique_per_principal_and_key(state_db: Any) -> None:
    """state-events.md L48: UNIQUE (`client_id`, `tenant_id`, `subject_id`, `request_key`). The same
    four refuse a second row; a change in any one of them is another request."""
    first = state_db.request_row()
    state_db.insert(tables.run_requests, first)
    _violates(state_db, tables.run_requests, {**first, "run_id": state_db.new_id("run"), "fingerprint": "1" * 64},
              "pk_run_requests", UNIQUE_VIOLATION)
    for column, value in (("client_id", "c2"), ("tenant_id", "t2"), ("subject_id", "u2"), ("request_key", request_key_digest("other"))):
        state_db.insert(tables.run_requests, {**first, column: value})


def test_one_nonterminal_run_per_session_index(state_db: Any) -> None:
    """I10 (state-events.md L49): at most one nonterminal run per (`client_id`, `tenant_id`,
    `session_id`). Each nonterminal status holds the session; a terminal one frees it; many terminal
    runs may share it; another tenant's session of the same name is another session."""
    for status in RunStatus:
        session = state_db.new_id("session")
        holder = state_db.run_row(session_id=session, status=status.value,
                                  limit_reason="budget" if status is RunStatus.LIMIT_REACHED else None)
        state_db.insert(tables.runs, holder)
        second = state_db.run_row(session_id=session, status="admitted")
        if status in TERMINAL_RUN_STATUSES:
            state_db.insert(tables.runs, second)
            state_db.insert(tables.runs, state_db.run_row(session_id=session, status="completed"))
        else:
            _violates(state_db, tables.runs, second, "uq_runs_nonterminal_session", UNIQUE_VIOLATION)
            state_db.insert(tables.runs, state_db.run_row(tenant_id="t2", session_id=session, status="admitted"))
            state_db.insert(tables.runs, state_db.run_row(client_id="c2", session_id=session, status="admitted"))
            # The holder ends: the session is free for the next run.
            state_db.execute(update(tables.runs).where(tables.runs.c.run_id == holder["run_id"]).values(status="failed"))
            state_db.insert(tables.runs, second)


def test_runs_status_check_rejects_unknown_status(state_db: Any) -> None:
    """state-events.md L49: CHECK on `status` with all nine `RunStatus` values, so spec 03 changes no
    CHECK. Each value goes in; an unknown one is refused, on insert and on update."""
    for status in RunStatus:
        reason = "budget" if status is RunStatus.LIMIT_REACHED else None
        state_db.insert(tables.runs, state_db.run_row(status=status.value, limit_reason=reason))
    _violates(state_db, tables.runs, state_db.run_row(status="paused"), "ck_runs_status", CHECK_VIOLATION)
    row = state_db.run_row()
    state_db.insert(tables.runs, row)
    with pytest.raises(IntegrityError) as caught:
        state_db.execute(update(tables.runs).where(tables.runs.c.run_id == row["run_id"]).values(status="RUNNING"))
    assert caught.value.orig.diag.constraint_name == "ck_runs_status"


def test_runs_limit_reason_check_rejects_unknown_reason(state_db: Any) -> None:
    """state-events.md L49: CHECK on `limit_reason` with the section 5 values plus `no_progress`
   , set exactly when the status is `limit_reached` (design section 5 L474; the `Run`
    record's own rule, so a row the repository cannot read never lands)."""
    for reason in LimitReason:
        state_db.insert(tables.runs, state_db.run_row(status="limit_reached", limit_reason=reason.value))
    _violates(state_db, tables.runs, state_db.run_row(status="limit_reached", limit_reason="tokens"),
              "ck_runs_limit_reason", CHECK_VIOLATION)
    _violates(state_db, tables.runs, state_db.run_row(status="limit_reached", limit_reason=None),
              "ck_runs_limit_reason_status", CHECK_VIOLATION)
    _violates(state_db, tables.runs, state_db.run_row(status="failed", limit_reason="budget"),
              "ck_runs_limit_reason_status", CHECK_VIOLATION)


def test_runs_stop_reason_check_holds_the_frontier_reasons(state_db: Any) -> None:
    """(02.35b): `stop_reason` is the stop runtime's frontier set on a running run, so a resumed run keeps it.
    Its CHECK holds exactly the frontier's reasons (a refused tool-call count, `tool_calls`; the no-progress stop,
    `no_progress`), NULL until one is set; any other value is refused, on insert and on update. It is not tied to
    the status: an ended run keeps it as evidence. Pattern (L58 `stop_reason`, L138-144 `ck_agent_runs_stop_reason`)."""
    for reason in (None, "tool_calls", "no_progress"):
        state_db.insert(tables.runs, state_db.run_row(status="running", stop_reason=reason))
    state_db.insert(tables.runs, state_db.run_row(status="limit_reached", limit_reason="tool_calls",
                                                  stop_reason="tool_calls"))
    for other in sorted({r.value for r in LimitReason} - {"tool_calls", "no_progress"}) + ["cancelled", ""]:
        _violates(state_db, tables.runs, state_db.run_row(status="running", stop_reason=other),
                  "ck_runs_stop_reason", CHECK_VIOLATION)
    row = state_db.run_row(status="running")
    state_db.insert(tables.runs, row)
    with pytest.raises(IntegrityError) as caught:
        state_db.execute(update(tables.runs).where(tables.runs.c.run_id == row["run_id"]).values(stop_reason="budget"))
    assert caught.value.orig.diag.constraint_name == "ck_runs_stop_reason"


def test_check_lists_match_the_contract_enums(state_db: Any) -> None:
    """The CHECK lists and the partial index's predicate, read back from the migrated database, are
    the contract's enums exactly. 0001 freezes them as literals (history never changes), so a
    value added to `RunStatus`, `LimitReason` or `TERMINAL_RUN_STATUSES` fails here until a new
    revision changes the database to match."""

    def quoted(definition: str) -> set[str]:
        return set(re.findall(r"'([^']*)'::text", definition))

    checks = dict(state_db.execute(
        "SELECT c.conname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = current_schema() AND t.relname = 'runs' AND c.contype = 'c'"
    ))
    assert quoted(checks["ck_runs_status"]) == {s.value for s in RunStatus}
    assert quoted(checks["ck_runs_limit_reason"]) == {r.value for r in LimitReason}
    [(index,)] = state_db.execute(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
        "AND indexname = 'uq_runs_nonterminal_session'"
    )
    assert index.startswith("CREATE UNIQUE INDEX"), index
    assert "(client_id, tenant_id, session_id)" in index, index
    assert "status <> ALL" in index, index  # NOT IN the terminal set: a new nonterminal status is held too
    assert quoted(index) == {s.value for s in TERMINAL_RUN_STATUSES}


def test_message_tool_call_id_unique_per_run(state_db: Any) -> None:
    """state-events.md L52: PK (`run_id`, `tool_call_id`). A run never holds one tool-call id twice,
    whichever message carries it; another run may use the same id."""
    first = state_db.tool_call_row()
    state_db.insert(tables.message_tool_calls, first)
    _violates(state_db, tables.message_tool_calls, {**first, "message_idx": 7, "tool_name": "other"},
              "pk_message_tool_calls", UNIQUE_VIOLATION)
    state_db.insert(tables.message_tool_calls, {**first, "run_id": state_db.new_id("run")})


def test_messages_are_keyed_by_run_and_index_and_insert_only(state_db: Any) -> None:
    """state-events.md L51: PK (`run_id`, `idx`), `sdk_version` required, insert-only: an update or a
    delete is refused by the database itself."""
    first = state_db.message_row()
    state_db.insert(tables.messages, first)
    _violates(state_db, tables.messages, {**first, "segment_id": "other"}, "pk_messages", UNIQUE_VIOLATION)
    state_db.insert(tables.messages, {**first, "idx": 1})
    with pytest.raises(IntegrityError) as caught:
        state_db.insert(tables.messages, {**first, "idx": 2, "sdk_version": None})
    assert caught.value.orig.diag.column_name == "sdk_version"
    where = (tables.messages.c.run_id == first["run_id"]) & (tables.messages.c.idx == 0)
    with pytest.raises(DBAPIError, match="messages are insert-only"):
        state_db.execute(update(tables.messages).where(where).values(sdk_version="2.0.0"))
    with pytest.raises(DBAPIError, match="messages are insert-only"):
        state_db.execute(tables.messages.delete().where(where))
    assert state_db.execute(
        "SELECT sdk_version FROM messages WHERE run_id = :r AND idx = 0", {"r": first["run_id"]}
    ) == [("1.107.1",)]


def test_run_segments_unique_per_run_and_generation(state_db: Any) -> None:
    """state-events.md L50: PK `segment_id` and UNIQUE (`run_id`, `generation`): one segment per claim."""
    first = state_db.segment_row()
    state_db.insert(tables.run_segments, first)
    _violates(state_db, tables.run_segments, {**first, "segment_id": state_db.new_id("segment")},
              "uq_run_segments_run_generation", UNIQUE_VIOLATION)
    _violates(state_db, tables.run_segments, {**first, "generation": 2}, "pk_run_segments", UNIQUE_VIOLATION)
    state_db.insert(tables.run_segments, {**first, "segment_id": state_db.new_id("segment"), "generation": 2})


def test_spec_snapshots_unique_per_client_and_hash(state_db: Any) -> None:
    """state-events.md L47: PK (`client_id`, `spec_hash`)."""
    first = state_db.snapshot_row()
    state_db.insert(tables.spec_snapshots, first)
    _violates(state_db, tables.spec_snapshots, {**first, "tenant_id": "t2"}, "pk_spec_snapshots", UNIQUE_VIOLATION)
    state_db.insert(tables.spec_snapshots, {**first, "client_id": "c2"})

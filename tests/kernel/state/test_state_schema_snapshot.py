"""T02.11: the schema snapshot (work item 02.11; state-events.md section 6, "T02.11
`test_schema_snapshot_matches_golden`").

`golden/schema_snapshot.json` is every table the migrations create, read from the catalog of an empty
schema upgraded to head: columns, constraints, indexes, triggers and the trigger functions
(`schema_snapshot_writer.py` writes and checks it). A revision cannot change the database without the
golden changing in the same commit, and the file is the one place to read the whole schema.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import schema_snapshot_writer as writer
from agentogami.kernel.state import tables
from agentogami.testing.db import PgSchema, run_async


@pytest.mark.postgres
def test_schema_snapshot_matches_golden(fresh_schema: PgSchema) -> None:
    """The catalog after `upgrade head` on an empty schema is the golden, byte for byte once rendered,
    and the golden names no per-test schema. On a difference, run
    `python tests/kernel/state/schema_snapshot_writer.py --write` and read the diff."""
    snapshot = writer.snapshot_schema(fresh_schema)
    golden_text = writer.GOLDEN.read_text(encoding="utf-8")
    assert snapshot == json.loads(golden_text), f"the migrated schema differs from the golden: run `{writer.REGENERATE}`"
    assert writer.render(snapshot) == golden_text
    assert fresh_schema.name not in golden_text


def test_the_golden_holds_every_table_the_metadata_declares() -> None:
    """The tables are discovered from the catalog, not listed; this checks the other side: every table the
    Core metadata declares (the repositories and writers query these) is in the golden, with the same
    columns, so the golden cannot be missing a table the code writes."""
    golden = json.loads(writer.GOLDEN.read_text(encoding="utf-8"))
    assert writer.VERSION_TABLE not in golden["tables"]
    assert set(tables.metadata.tables) <= set(golden["tables"])
    for name, table in tables.metadata.tables.items():
        assert set(golden["tables"][name]["columns"]) == {column.name for column in table.columns}, name
    # Every table carries the tenancy columns and the creation time (state-events.md L43; design section 8.1).
    # The billing library's own `bk_*` tables and the host's `billing_agent_cursors` are not the kernel's rows.
    for name, entry in golden["tables"].items():
        if name.startswith("bk_") or name == "billing_agent_cursors":
            continue
        assert {"client_id", "tenant_id", "created_at"} <= set(entry["columns"]), name


@pytest.mark.postgres
def test_schema_snapshot_sees_a_changed_column_constraint_index_trigger_and_function(fresh_schema: PgSchema) -> None:
    """The snapshot is only worth having if each part of it moves when the database does. On the migrated
    schema, one change of each kind is made and read back: it shows in its own part and nowhere else."""
    before = writer.snapshot_schema(fresh_schema)
    changes: list[tuple[str, str]] = [
        ("ALTER TABLE run_requests ADD COLUMN extra integer", "columns"),
        ("ALTER TABLE run_requests ADD CONSTRAINT ck_run_requests_extra CHECK (extra > 0)", "constraints"),
        ("CREATE INDEX ix_run_requests_extra ON run_requests (extra)", "indexes"),
        ("DROP TRIGGER trg_messages_insert_only ON messages", "triggers"),
        ("CREATE FUNCTION extra_function() RETURNS integer LANGUAGE sql AS 'SELECT 1'", "functions"),
    ]

    async def apply(statement: str) -> None:
        engine = fresh_schema.engine()
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql(statement)
        finally:
            await engine.dispose()

    previous = before
    for statement, part in changes:
        run_async(apply(statement))
        after = writer.snapshot_schema(fresh_schema, migrate=False)
        assert after != previous, statement
        assert _moved_parts(previous, after) == {part}, statement
        previous = after


def _moved_parts(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    """Which parts of the snapshot differ: `columns`, `constraints`, `indexes`, `triggers`, `functions`."""
    moved = {"functions"} if before["functions"] != after["functions"] else set()
    for name, entry in after["tables"].items():
        moved |= {part for part, value in entry.items() if value != before["tables"][name][part]}
    return moved

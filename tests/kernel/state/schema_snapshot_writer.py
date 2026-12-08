"""Writes the schema snapshot golden: the database exactly as `alembic upgrade head` leaves it (work item
02.11; state-events.md section 5 row 02.11 and section 6 T02.11; design section 12.6).

    python tests/kernel/state/schema_snapshot_writer.py --check    # exit 1 when the golden is stale
    python tests/kernel/state/schema_snapshot_writer.py --write    # rewrite it

Both need ``AGENTOGAMI_TEST_DATABASE_URL`` (a database whose name ends in ``_test``; nothing else is read).
They migrate an empty schema of their own to head, read its catalog and drop it. ``test_schema_snapshot_matches_golden``
runs the same ``snapshot_schema`` and compares the result with ``golden/schema_snapshot.json``, so a
revision cannot change a table, a column, a constraint, an index or a trigger without this file
changing in the same commit. Run ``--write`` after any change to a revision, and read the diff.

What is read, from the catalog and never from a list of names: every ordinary table in the schema
(Alembic's own ``alembic_version`` excepted: its shape is Alembic's, pinned by 00.5), and for each, its
columns (type, nullability, default), every constraint as ``pg_get_constraintdef`` writes it, every
index as ``pg_get_indexdef``, and every user trigger as ``pg_get_triggerdef``; plus the schema's
functions as ``pg_get_functiondef``, because a trigger is only its function's behaviour. The file is
``json.dumps(indent=2, sort_keys=True)``, so names are sorted. The test schema's own name is taken out of
every definition (``pg_get_indexdef`` and the others qualify a name with it), and the writer refuses
to write a file that still holds it.

Pattern from hermes-agent@0a374d167 hermes_state_schema.py:SessionSchemaMixin._parse_schema_columns
(L707-753: the expected columns of every table, read from the database as built from the schema SQL, with
no list of table names) and _reconcile_columns (L755-785: diff the live database against that), with
changes: Hermes adds a missing column on startup; here the revisions own the schema, so the diff
is a failing test. Writing and checking in one script follows tests/contracts/surface_snapshot.py (01.08).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentogami.kernel.state.migrate import upgrade
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import ENV_VAR, PgSchema, isolated_schema, read_test_database_url, run_async

GOLDEN = Path(__file__).resolve().parent / "golden" / "schema_snapshot.json"
REGENERATE = "python tests/kernel/state/schema_snapshot_writer.py --write"
VERSION_TABLE = "alembic_version"

_TABLES = (
    "SELECT c.oid, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = :schema_name AND c.relkind IN ('r', 'p') AND c.relname <> :version_table"
)
_COLUMNS = (
    "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, pg_get_expr(d.adbin, d.adrelid) "
    "FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
    "WHERE a.attrelid = :oid AND a.attnum > 0 AND NOT a.attisdropped"
)
_CONSTRAINTS = "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = :oid"
_INDEXES = (
    "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = :oid"
)
_TRIGGERS = "SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger WHERE tgrelid = :oid AND NOT tgisinternal"
_FUNCTIONS = (
    "SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
    "WHERE n.nspname = :schema_name"
)


async def read_catalog(connection: AsyncConnection, schema_name: str) -> dict[str, Any]:
    """The catalog of the connection's current schema, with `schema_name` taken out of every definition."""

    async def rows(sql: str, **params: Any) -> list[Any]:
        return list((await connection.execute(text(sql), params)).all())

    def plain(definition: str) -> str:
        return definition.replace(f"{schema_name}.", "")

    def column(type_name: str, not_null: bool, default: str | None) -> str:
        """One line per column: `bigint NOT NULL DEFAULT 0`, so a diff reads like the DDL."""
        return type_name + (" NOT NULL" if not_null else "") + (f" DEFAULT {plain(default)}" if default else "")

    tables: dict[str, Any] = {}
    for oid, name in await rows(_TABLES, version_table=VERSION_TABLE, schema_name=schema_name):
        tables[name] = {
            "columns": {
                column_name: column(type_name, not_null, default)
                for column_name, type_name, not_null, default in await rows(_COLUMNS, oid=oid)
            },
            "constraints": {n: plain(d) for n, d in await rows(_CONSTRAINTS, oid=oid)},
            "indexes": {n: plain(d) for n, d in await rows(_INDEXES, oid=oid)},
            "triggers": {n: plain(d) for n, d in await rows(_TRIGGERS, oid=oid)},
        }
    functions = {n: plain(d) for n, d in await rows(_FUNCTIONS, schema_name=schema_name)}
    return {"tables": tables, "functions": functions}


def snapshot_schema(schema: PgSchema, *, migrate: bool = True) -> dict[str, Any]:
    """`schema` migrated to head (unless `migrate` is false: it already is), and its catalog."""

    async def go() -> dict[str, Any]:
        engine = schema.engine()
        try:
            if migrate:
                await upgrade(engine, contract=True)
            async with engine.connect() as connection:
                result = await read_catalog(connection, schema.name)
                result["namespaces"] = {logical: await read_catalog(connection, physical)
                                        for logical,physical in namespace_translation(schema.url).items()}
                return result
        finally:
            await engine.dispose()

    return run_async(go())


def render(snapshot: dict[str, Any]) -> str:
    return json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def current() -> tuple[dict[str, Any], str]:
    """The snapshot of an empty schema upgraded to head, and its file text."""
    url = read_test_database_url()
    if url is None:
        raise SystemExit(f"{ENV_VAR} is not set: name a throwaway database whose name ends in '_test'")
    with isolated_schema(url) as schema:
        snapshot = snapshot_schema(schema)
        text_ = render(snapshot)
        if schema.name in text_:
            raise SystemExit(f"refusing to write: the test schema's name {schema.name!r} is still in the snapshot")
    return snapshot, text_


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the schema snapshot golden, or check that it is current.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1 if the golden differs from the migrated schema; write nothing")
    mode.add_argument("--write", action="store_true", help="rewrite the golden from a freshly migrated schema")
    args = parser.parse_args(argv)

    snapshot, text_ = current()
    count = f"{len(snapshot['tables'])} tables, {len(snapshot['functions'])} functions"
    if args.write:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(text_, encoding="utf-8", newline="\n")
        print(f"wrote {GOLDEN.name} ({count})")
        return 0
    if not GOLDEN.is_file():
        print(f"missing {GOLDEN}: run `{REGENERATE}`", file=sys.stderr)
        return 1
    if GOLDEN.read_text(encoding="utf-8") != text_:
        print(f"{GOLDEN.name} differs from the migrated schema: run `{REGENERATE}` and read the diff", file=sys.stderr)
        return 1
    print(f"{GOLDEN.name} is current ({count})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

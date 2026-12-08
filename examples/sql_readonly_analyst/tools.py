"""Governed read-only SQL analyst tools for examples/sql_readonly_analyst.

Demonstrates AST/statement-level read-only enforcement (SELECT/WITH only, single statement, bounded row cap)
over an embedded SQLite analytics fixture (or an injected read-only database adapter on ctx.deps).
"""

import re
import sqlite3
from pydantic import BaseModel, Field
from agentogami.api import AuthorizedAction, EffectClass, NEVER, ToolContext, ToolOutcome, ToolSpec, tool

FORBIDDEN_SQL = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|ATTACH|DETACH|PRAGMA|VACUUM|GRANT|REVOKE)\b",
    re.IGNORECASE,
)
MAX_ROWS = 100


def _sample_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE monthly_revenue (month TEXT PRIMARY KEY, plan TEXT, mrr_usd INTEGER, active_accounts INTEGER)")
    conn.executemany(
        "INSERT INTO monthly_revenue VALUES (?, ?, ?, ?)",
        [
            ("2026-09", "starter", 18400, 92),
            ("2026-09", "team", 64000, 64),
            ("2026-10", "starter", 21200, 106),
            ("2026-10", "team", 73000, 73),
            ("2026-11", "starter", 24600, 123),
            ("2026-11", "team", 85000, 85),
        ],
    )
    return conn


class EmptyInput(BaseModel):
    pass


class SelectQuery(BaseModel):
    sql: str = Field(min_length=6, max_length=2000)


@tool(ToolSpec(
    name="analytics.describe_schema",
    version="1",
    input_model=EmptyInput,
    effect=EffectClass.READ,
    scopes=frozenset({"analytics.read"}),
    approval=NEVER,
))
async def describe_schema(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    schema = "Table monthly_revenue(month TEXT, plan TEXT, mrr_usd INTEGER, active_accounts INTEGER)"
    return ToolOutcome.success(receipt=None, model_result=schema)


@tool(ToolSpec(
    name="analytics.run_select_query",
    version="1",
    input_model=SelectQuery,
    effect=EffectClass.READ,
    scopes=frozenset({"analytics.read"}),
    approval=NEVER,
))
async def run_select_query(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    args = SelectQuery.model_validate(action.prepared.args)
    stmt = args.sql.strip().rstrip(";").strip()
    if ";" in stmt or not stmt.lower().startswith(("select ", "with ")) or FORBIDDEN_SQL.search(stmt):
        return ToolOutcome.no_effect_failure(
            receipt=None,
            model_result="Refused: only single read-only SELECT/WITH queries are permitted.",
        )
    conn = getattr(ctx.deps, "analytics_db", None) or _sample_connection()
    cur = conn.execute(f"SELECT * FROM ({stmt}) LIMIT {MAX_ROWS}")
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    return ToolOutcome.success(receipt=None, model_result=f"rows={len(rows)}: {rows}")

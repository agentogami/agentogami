"""migration 0048: `budget_caps.per_run` and `budget_caps.task_runs_max`.

Forward-only, one head, an expand step on top of 0047: two nullable columns, so an existing caps row keeps its meaning (NULL is the
file's value) and an older binary that does not read them keeps the file values. The database refuses a zero or negative value; the
bounds that depend on the running host are the save's (`tests/kernel/budget/test_caps_run_limits.py`). Their one writer is budget.
"""
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0047():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0048")
    assert scripts.get_heads() == ["0067"] and revision.down_revision == "0047"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_columns_are_budgets_and_nobody_elses():
    assert {"per_run", "task_runs_max"} <= set(tables.budget_caps.c.keys())
    assert WRITERS["budget_caps"] == "budget"


@pytest.mark.postgres
def test_the_columns_arrive_on_top_of_0047_an_existing_row_keeps_its_meaning_and_zero_is_refused(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0047")
            async with engine.begin() as conn:
                await conn.execute(text(
                    "INSERT INTO budget_caps (client_id, tenant_id, currency, platform_day, trial_day, paid_day, paid_accounts, "
                    "revision, updated_by, updated_at) VALUES ('c1', '*', 'USD', 5, 2, 50, '[\"acme\"]', 3, 'u9', :now)"), {"now": NOW})
            async with engine.connect() as conn:
                columns = {row[0] for row in await conn.execute(text(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'budget_caps'"))}
            assert not {"per_run", "task_runs_max"} & columns
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0067"
                row = (await conn.execute(text("SELECT platform_day, per_run, task_runs_max, revision FROM budget_caps"))).one()
            assert tuple(row) == (5, None, None, 3), "the old row: the same caps, both run limits the files'"

            async def run(statement, **params):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(statement, params)
                except IntegrityError:
                    return False
                return True

            per_run, tasks = text("UPDATE budget_caps SET per_run = :v"), text("UPDATE budget_caps SET task_runs_max = :v")
            assert await run(per_run, v=2_000_000) and await run(per_run, v=None)
            assert not await run(per_run, v=0) and not await run(per_run, v=-1)
            assert await run(tasks, v=1) and await run(tasks, v=None)
            assert not await run(tasks, v=0) and not await run(tasks, v=-1)
        finally:
            await engine.dispose()

    run_async(scenario())

"""Docker feature step 5, canonical 0042: the index the appliance console's event reads use (the step's review,
finding 1); expand, forward-only, nothing rewritten."""
from datetime import datetime, timedelta, timezone

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text

from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_0042_indexes_the_exported_outbox_in_the_consoles_cursor_order(fresh_schema):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0042')
    assert scripts.get_heads() == ['0072'] and revision.down_revision == '0041'
    assert revision.module.migration_kind == 'expand' and not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)

        async def indexes(conn):
            return {row[0]: row[1] for row in await conn.execute(text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'outbox_events' "
                "AND schemaname = current_schema()"))}
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, '0041')
            async with engine.begin() as conn:
                assert 'ix_outbox_events_exported' not in await indexes(conn)
                await conn.execute(text(
                    "INSERT INTO outbox_events (client_id, tenant_id, event_id, schema_version, seq, ts, type, session_id,"
                    " run_id, root_run_id, payload, exported_at) VALUES ('c1', 'c1', 'e1', 1, 1, now(), 'run.admitted',"
                    " 's', 'r1', 'r1', '{}', now())"))
                before = (await conn.execute(text('SELECT * FROM outbox_events'))).all()
            await migrate.upgrade(engine, contract=True)
            async with engine.begin() as conn:
                found = await indexes(conn)
                assert 'client_id, tenant_id, exported_at, run_id, seq' in found['ix_outbox_events_exported']
                assert 'WHERE (exported_at IS NOT NULL)' in found['ix_outbox_events_exported']
                assert (await conn.execute(text('SELECT * FROM outbox_events'))).all() == before
                # The console's read after a cursor (hosts/console.py events_after) can use it.
                await conn.execute(text('SET LOCAL enable_seqscan = off'))
                plan = '\n'.join(row[0] for row in await conn.execute(text(
                    "EXPLAIN SELECT * FROM outbox_events WHERE client_id = 'c1' AND tenant_id = 'c1' "
                    "AND exported_at IS NOT NULL AND (exported_at, run_id, seq) > (:at, '', 0) "
                    "ORDER BY exported_at, run_id, seq LIMIT 500"),
                    {'at': datetime.now(timezone.utc) - timedelta(days=1)}))
                assert 'ix_outbox_events_exported' in plan
                # the cursor comparison is the index's own condition, not a filter on every row it reads
                assert 'Index Cond' in plan and 'exported_at' in plan.split('Index Cond', 1)[1].split('\n')[0]
            await migrate.upgrade(engine, contract=True)  # the same head is safe to reopen
        finally:
            await engine.dispose()
    run_async(scenario())

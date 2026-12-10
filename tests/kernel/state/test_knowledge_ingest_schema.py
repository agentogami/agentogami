"""04.85 canonical 0023 preserves real predecessor journals and legacy costs."""
from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import insert, select, text

from agentogami.capabilities.exec.rpc import rpc
from agentogami.capabilities.knowledge.store import KnowledgeStore, ingest_results
from agentogami.contracts import TenantScope
from agentogami.hosts.pr_phases import phases
from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_knowledge_job_migration_preserves_legacy_cost_without_fabricating_selection(fresh_schema):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert scripts.get_heads() == ['0066']
    revision = scripts.get_revision('0023')
    assert revision.down_revision == '0022' and revision.module.migration_kind == 'expand'
    assert not hasattr(revision.module, 'downgrade')
    pr = dict(client_id='legacy', tenant_id='legacy', op_id='published', digest='bound-digest',
        step='pull-request', state='finished', request={'head': 'reviewed'}, receipt={'number': 17})
    child = dict(client_id='legacy', tenant_id='legacy', run_id='prior-run', parent_op_id='prior-parent',
        tool_call_id='rpc-' + 'a' * 64, tool='read_task', request_hash='b' * 64,
        state='completed', sequence=1, generation=1, args={'task': 'prior-task'},
        result={'status': 'done'}, result_hash='c' * 64)
    async def scenario():
        engine = fresh_schema.engine()
        scope = TenantScope(client_id='legacy', tenant_id='legacy')
        def predecessor(connection):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, '0022')
        try:
            async with engine.connect() as conn:
                await conn.run_sync(predecessor)
            await KnowledgeStore(engine).create_index('legacy-index', scope=scope, model_id='offline', dimensions=768)
            async with engine.begin() as conn:
                await conn.execute(insert(phases).values(**pr))
                await conn.execute(insert(rpc).values(**child))
                await conn.execute(insert(ingest_results).values(client_id='legacy', tenant_id='legacy',
                    job_id='legacy-job', index_name='legacy-index', pages_read=2, pages_skipped=[],
                    chunks=4, tokens=9, cost={'amount': 18, 'currency': 'USD'}))
            await migrate.upgrade(engine, contract=True)
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0066'
                assert dict((await conn.execute(select(phases))).mappings().one()) == pr
                assert dict((await conn.execute(select(rpc))).mappings().one()) == child
                row = (await conn.execute(select(ingest_results))).mappings().one()
            assert row['state'] == 'legacy'
            assert row['selection'] is row['owner_subject_id'] is row['run_id'] is None
            assert row['attempt_ids'] == []
            assert (row['pages_read'], row['chunks'], row['tokens'], row['cost']) == (
                2, 4, 9, {'amount': 18, 'currency': 'USD'})
            assert not await KnowledgeStore(engine).claim_job('legacy-job', scope=scope,
                owner_subject_id='u1', run_id='run1')
        finally:
            await engine.dispose()
    run_async(scenario())

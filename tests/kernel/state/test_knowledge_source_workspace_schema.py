"""canonical 0037: knowledge sources gain their workspace; the legacy backfill attributes only proved owners.

A source some job named but no single owner is proved for gets the residue marker '' (no run reads it); only a
source no job names stays NULL (what a delivered project's `knowledge load` writes)."""
import hashlib

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import insert, select, text

from agentogami.capabilities.knowledge.store import UNPROVED_WORKSPACE, chunk_rows, indexes, ingest_results, sources
from agentogami.kernel.state import migrate, tables
from agentogami.testing.db import run_async


VECTOR = [1.0] + [0.0] * 767
INDEX = 'client-knowledge'
A, B = 'ws_aaaaaaaaaaaa', 'ws_bbbbbbbbbbbb'


def legacy_id(kind, source):
    """The pre-0037 key, sha256(kind + ':' + source) (hosts/knowledge.py:_publish)."""
    return hashlib.sha256((kind + ':' + source).encode()).hexdigest()


# Columns that exist at 0036 (the Table objects already carry 0037's workspace_id).
_SOURCE_COLUMNS = ('client_id', 'tenant_id', 'index_name', 'source_id', 'kind', 'source', 'content_sha256', 'status',
                   'fetched_at')


@pytest.mark.postgres
def test_source_workspace_migration_backfills_only_proved_single_owners(empty_state_db):
    # The fixture, not `from conftest import`: which conftest that names depends on the collection order.
    fresh_schema = empty_state_db.schema
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert scripts.get_heads() == ['0070']
    revision = scripts.get_revision('0037')
    assert revision.down_revision == '0036' and revision.module.migration_kind == 'expand'
    assert not hasattr(revision.module, 'downgrade')
    rows = empty_state_db
    runs = {'run-a': A, 'run-a2': A, 'run-b': B, 'run-unproved': None}
    # (job, its run, selection kind, the sources it selected)
    jobs = [('j1', 'run-a', 'pages', ['https://shop.example/a-only']),
            ('j2', 'run-a2', 'pages', ['https://shop.example/a-only', 'https://shop.example/shared']),
            ('j3', 'run-b', 'pages', ['https://shop.example/shared', 'https://shop.example/b-only']),
            ('j4', 'run-unproved', 'document', ['0' * 32]),
            ('j5', 'run-a', 'document', ['0' * 32]),         # also selected by a run with no recorded origin
            ('j6', 'run-erased', 'document', ['1' * 32]),    # its run row is gone: no proof
            ('j7', 'run-b', 'pages', 7)]                     # a malformed selection names nothing
    expected = {('pages', 'https://shop.example/a-only'): A,
                ('pages', 'https://shop.example/b-only'): B,
                ('pages', 'https://shop.example/shared'): UNPROVED_WORKSPACE,   # two workspaces selected it
                ('document', '0' * 32): UNPROVED_WORKSPACE,                     # one claimant has no origin
                ('document', '1' * 32): UNPROVED_WORKSPACE,                     # the claimant run is unknown
                ('pages', 'https://shop.example/no-job'): None}                 # no job names it: NULL stays

    async def scenario():
        engine = fresh_schema.engine()

        def predecessor(connection):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, '0036')
        try:
            async with engine.connect() as conn:
                await conn.run_sync(predecessor)
            async with engine.begin() as conn:
                for run_id, workspace in runs.items():
                    await conn.execute(insert(tables.runs).values(**rows.run_row(run_id=run_id, status='completed',
                        workspace_id=workspace, workspace_owner_subject_id=None if workspace is None else 'u1')))
                await conn.execute(insert(indexes).values(client_id='c1', tenant_id='t1', name=INDEX,
                                                          model_id='offline', dimensions=768))
                for kind, source in expected:
                    source_id = legacy_id(kind, source)
                    await conn.execute(insert(sources).values(client_id='c1', tenant_id='t1', index_name=INDEX,
                        source_id=source_id, kind='page' if kind == 'pages' else 'document', source=source,
                        content_sha256='a' * 64))
                    await conn.execute(insert(chunk_rows).values(client_id='c1', tenant_id='t1', index_name=INDEX,
                        chunk_id='chunk-' + source_id[:8], source_id=source_id, position=1, total=1, text='text',
                        model_id='offline', dimensions=768, embedding=VECTOR))
                for job_id, run_id, kind, picked in jobs:
                    await conn.execute(insert(ingest_results).values(client_id='c1', tenant_id='t1', job_id=job_id,
                        index_name=INDEX, pages_read=1, pages_skipped=[], chunks=1, tokens=1, cost={},
                        state='complete', owner_subject_id='u1', run_id=run_id,
                        selection={'kind': kind, 'sources': picked}))
                # A legacy job (before 0023) has no selection and proves nothing.
                await conn.execute(insert(ingest_results).values(client_id='c1', tenant_id='t1', job_id='legacy',
                    index_name=INDEX, pages_read=1, pages_skipped=[], chunks=1, tokens=1, cost={}))
                before = (await conn.execute(select(*(sources.c[name] for name in _SOURCE_COLUMNS))
                                             .order_by(sources.c.source_id))).all()
                chunks_before = (await conn.execute(select(*(column for column in chunk_rows.c
                    if column.name not in ('embedding', 'text_vector', 'lexical', 'section_id', 'start_char', 'end_char', 'page_from', 'page_to'))).order_by(chunk_rows.c.chunk_id))).all()
            await migrate.upgrade(engine)
            async with engine.connect() as conn:
                assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0037'
                found = dict((await conn.execute(select(sources.c.source_id, sources.c.workspace_id))).all())
                after = (await conn.execute(select(*(sources.c[name] for name in _SOURCE_COLUMNS))
                                            .order_by(sources.c.source_id))).all()
                chunks_after = (await conn.execute(select(*(column for column in chunk_rows.c
                    if column.name not in ('embedding', 'text_vector', 'lexical', 'section_id', 'start_char', 'end_char', 'page_from', 'page_to'))).order_by(chunk_rows.c.chunk_id))).all()
                physical = engine.get_execution_options().get('schema_translate_map', {}).get('cap_knowledge',
                                                                                             'cap_knowledge')
                indexed = (await conn.execute(text('SELECT indexdef FROM pg_indexes WHERE schemaname = :schema AND '
                    "indexname = 'ix_knowledge_sources_workspace'"), {'schema': physical})).scalar_one()
            assert found == {legacy_id(kind, source): owner for (kind, source), owner in expected.items()}
            assert after == before and chunks_after == chunks_before, 'no other source column and no chunk changes'
            assert '(client_id, tenant_id, index_name, workspace_id)' in indexed
        finally:
            await engine.dispose()
    run_async(scenario())

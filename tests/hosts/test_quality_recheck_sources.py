"""T04.98k (P116, review item 1): content can change under the same source id, which `added_sources` cannot see.

A P70 replacement or a page fetched again at the same URL swaps the chunks and sets `sources.fetched_at`. `written_after` is the
host's question to the real store: was any kept listed source written after the basis report completed? Real forward migrations
and a real pgvector store; embeddings are synthetic.
"""
import hashlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.append(str(Path(__file__).parents[1] / 'kernel' / 'runtime'))
from runtime_harness import migrated_runtime_db

from sqlalchemy import select

from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, sources
from agentogami.contracts import Scope, TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.db import PgSchema

OWN = TenantScope(client_id='c1', tenant_id='t1')


@pytest.fixture(scope='module')
def db(pg_schema: PgSchema):
    yield from migrated_runtime_db(pg_schema)


def _chunk(text):
    return KnowledgeChunk('chunk-' + uuid4().hex[:6], text, EmbeddingVector('offline', 768, (1.0,) + (0.0,) * 767))


@pytest.mark.postgres
def test_a_listed_source_written_again_after_the_basis_report_is_a_change_and_an_untouched_one_is_not(db):
    from agentogami.hosts.quality_recheck import written_after

    async def scenario(engine):
        store, index = KnowledgeStore(engine), 'idx-' + uuid4().hex[:10]
        await store.create_index(index, scope=OWN, model_id='offline', dimensions=768)
        ids = {name: hashlib.sha256(name.encode()).hexdigest() for name in ('menu', 'prices')}
        for name, source_id in ids.items():
            await store.replace_source(index, source_id, scope=OWN, kind='document', source=name + '.md',
                content_sha256='1' * 64, chunks=[_chunk(f'{name} v1')], workspace_id='ws1')
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            async def ask(*names, completed):
                return await written_after(uow.session, OWN, index, [ids[name] for name in names], completed)
            now = datetime.now(timezone.utc)
            assert not await ask('menu', 'prices', completed=now + timedelta(seconds=5)), 'written before the report completed'
            assert await ask('menu', completed=now - timedelta(hours=1)), 'written after it'
            assert await ask('menu', 'prices', completed=now - timedelta(hours=1))
        await store.replace_source(index, ids['prices'], scope=OWN, kind='document', source='prices.md',
            content_sha256='2' * 64, chunks=[_chunk('prices v2')], workspace_id='ws1')   # P70: new text under the same id
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            stamp = (await uow.session.execute(select(sources.c.fetched_at).where(
                sources.c.index_name == index, sources.c.source_id == ids['menu']))).scalar_one()
            assert not await written_after(uow.session, OWN, index, [ids['menu']], stamp), 'the untouched one did not move'
            assert await written_after(uow.session, OWN, index, [ids['prices']], stamp), 'the replaced one is later than the other'
            assert await written_after(uow.session, OWN, index, [ids['menu'], 'gone'], stamp), 'a source the store no longer holds is unsure'
    db.run(scenario)

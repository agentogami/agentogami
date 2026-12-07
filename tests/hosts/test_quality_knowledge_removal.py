"""P70 x 04.96: removing a knowledge source does not break the quality cases that pin its chunks.

A case pins a chunk by id and digest (`QualityKnowledgeSources.read`). A removed source's chunk is simply "unavailable or
changed" (the existing refusal, no new behaviour), at generation and at the final check of a draft; and, as for a re-ingest,
a draft holding a chunk's source custody (the index row share lock) keeps a removal waiting until it commits.
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent))
from test_quality_knowledge_sources import (OWN, SID, attributed_run, db, fresh_index, generated, generator, guarded_action,  # noqa: F401
                                            ingest, reference, request)

from agentogami.capabilities.knowledge.store import KnowledgeStore
from agentogami.capabilities.quality.models import canonical
from agentogami.contracts import GuardViolation, Scope
from agentogami.kernel.dispatch.capability import _authorized
from agentogami.kernel.state import SqlUnitOfWorkFactory


@pytest.mark.postgres
def test_a_removed_source_makes_its_pinned_chunk_unavailable_at_generation_and_at_the_final_check(db):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        gen, ref = generator(engine, store), reference(index)
        ask = request(wid, ref)
        action = guarded_action(ask)
        scope = Scope(client_id='c1', tenant_id='t1')
        payload = await generated(engine, gen, run, ask)         # positive control: the pinned chunk is there
        token = gen._proposal.set((action, canonical(payload)))
        try:
            assert await store.remove_source(index, SID, scope=OWN, workspace_id=None) == 1
            with pytest.raises(GuardViolation, match='unavailable or changed'):
                await generated(engine, gen, run, ask)
            with _authorized(action):
                async with SqlUnitOfWorkFactory(engine)(scope) as uow:
                    with pytest.raises(GuardViolation, match='unavailable or changed'):
                        await gen.guard_current_sources(uow, run, action)
        finally:
            gen._proposal.reset(token)
    db.run(scenario)


@pytest.mark.postgres
def test_source_custody_blocks_a_removal_until_the_draft_commits(db):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        gen, ref = generator(engine, store), reference(index)
        ask = request(wid, ref)
        action = guarded_action(ask)
        payload = await generated(engine, gen, run, ask)
        token = gen._proposal.set((action, canonical(payload)))
        try:
            with _authorized(action):
                async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
                    await gen.guard_before_root(uow, run, action)
                    removal = asyncio.create_task(store.remove_source(index, SID, scope=OWN, workspace_id=None))
                    done, _ = await asyncio.wait({removal}, timeout=1.0)
                    assert not done, 'a removal deleted the chunk while the draft held its source custody'
            assert await asyncio.wait_for(removal, 10) == 1
        finally:
            gen._proposal.reset(token)
    db.run(scenario)

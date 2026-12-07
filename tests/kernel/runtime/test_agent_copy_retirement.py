"""Issue #111 / (spec copy-agent section 8, review R2): the real retirement coordinator erases a copy and leaves the original. Offline: real forward
migrations, real store and vault, real custodians; the composer of the copy step is the rig's stand-in."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_run_erasure import OWNER, _lifecycle
from test_workspace_retirement_coordinator import _coordinator, _rig

from agentogami.capabilities.knowledge.store import chunk_rows, ingest_results, sources
from agentogami.capabilities.quality.tables import evaluation_jobs, evaluation_reports, versions
from agentogami.contracts import PrincipalKind
from agentogami.hosts import workspace_retirement as retirement
from agentogami.hosts.agent_copy_origins import agent_copies
from agentogami.kernel.events.registry import WorkspaceAttribution
from tests.hosts.agent_copy_rig import ports_of, seed_source, start_for

pytestmark = pytest.mark.postgres


class _NoWorlds:
    async def __call__(self, scope, ref):
        class Host:
            async def recover(self):
                return 0
        return Host()


async def _knowledge_of(engine, workspace):
    async with engine.connect() as conn:
        found = (await conn.execute(select(sources.c.source_id, sources.c.content_sha256).where(sources.c.workspace_id == workspace))).all()
        ids = [row.source_id for row in found]
        chunks = (await conn.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.text).where(chunk_rows.c.source_id.in_(ids)))).all() if ids else []
        kept = {name: (await conn.execute(select(table).where(table.c.workspace_id == workspace))).all() for name, table in
                (('versions', versions), ('jobs', evaluation_jobs), ('reports', evaluation_reports))}
    return sorted(map(tuple, found)), sorted(map(tuple, chunks)), {name: len(rows) for name, rows in kept.items()}


def test_retire_copy_erases_all_and_keeps_original(runtime_db, tmp_path):
    assert OWNER.kind is PrincipalKind.USER
    rig = _rig(tmp_path)

    async def go(engine):
        source = await seed_source(engine, rig.products, OWNER)
        ports = ports_of(engine, rig.products, OWNER)
        result, _ = await start_for(ports, OWNER, source.wid)
        target = result['workspace_id']
        original = await _knowledge_of(engine, source.wid)
        copied = await _knowledge_of(engine, target)
        assert len(copied[0]) == 2 and len(copied[1]) == 4 and copied[2] == {'versions': 6, 'jobs': 1, 'reports': 1}
        receipt = await _coordinator(rig, engine, quality=retirement.QualityDeletion(engine, worlds=_NoWorlds())).retire(OWNER, target)
        assert receipt.state == 'erased' and receipt.complete is True and receipt.kept == {}
        left = await _knowledge_of(engine, target)
        assert left[0] == [] and left[1] == [] and left[2] == {'versions': 0, 'jobs': 0, 'reports': 0}
        async with engine.connect() as conn:
            assert (await conn.execute(select(ingest_results).where(ingest_results.c.selection['workspace_id'].astext == target))).first() is None
            [row] = (await conn.execute(select(agent_copies).where(agent_copies.c.copy_id == result['copy_id']))).mappings().all()
        assert row['state'] == 'published' and row['target_workspace_id'] == target, 'the audit record outlives the copy (section 4)'
        assert await _knowledge_of(engine, source.wid) == original, 'the original is untouched'
        assert sorted(entry.name for entry in rig.store._find(target).iterdir()) == ['.writer.lock']
        assert rig.products.owned(OWNER, source.wid).status(source.wid)['spec_current'] == 1
        return WorkspaceAttribution(workspace_id=target, client_id='c1', tenant_id='t1', subject_id='u1', kind='user')
    binding = runtime_db.run(go)
    assert _lifecycle(runtime_db, binding)['state'] == 'erased'

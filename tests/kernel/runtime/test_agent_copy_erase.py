"""Issue #111 / phase 2 (spec copy-agent section 4): the operator's erase of a copy under a legal order. It runs the real retirement coordinator for the exact target the audit row names, with the
human-owner check replaced, and the original is untouched. Offline: real forward migrations, real store and vault, real custodians; the composer of the copy step is the rig's stand-in."""
import pytest
from sqlalchemy import select, update
from test_run_erasure import OWNER, _lifecycle
from test_workspace_retirement_coordinator import _coordinator, _rig

from agentogami.capabilities.knowledge.store import sources
from agentogami.contracts import PrincipalKind
from agentogami.hosts import agent_copy, workspace_retirement as retirement
from agentogami.hosts.agent_copy_origins import agent_copies
from tests.hosts.agent_copy_rig import ports_of, seed_source, start_for, person

pytestmark = pytest.mark.postgres
OPERATOR = person(subject='operator', tenant='c1', client='c1', scopes=('operator',))


class _NoWorlds:
    async def __call__(self, scope, ref):
        class Host:
            async def recover(self):
                return 0
        return Host()


def _erasing(rig, engine, target_ports):
    coordinator = _coordinator(rig, engine, quality=retirement.QualityDeletion(engine, worlds=_NoWorlds()))
    return coordinator


def test_erase_runs_the_coordinator_for_exactly_the_rows_target(runtime_db, tmp_path):
    assert OWNER.kind is PrincipalKind.USER
    rig = _rig(tmp_path)

    async def go(engine):
        source = await seed_source(engine, rig.products, OWNER)
        ports = ports_of(engine, rig.products, OWNER, retirement=_erasing(rig, engine, None))
        result, _ = await start_for(ports, OWNER, source.wid, request_key='key-' + source.wid)
        target, copy_id = result['workspace_id'], result['copy_id']
        with pytest.raises(agent_copy.CopyRefused):
            await agent_copy.erase_copy(ports_of(engine, rig.products, OWNER), OPERATOR, copy_id, reason='legal_order')   # no coordinator wired: refused by name
        receipt = await agent_copy.erase_copy(ports, OPERATOR, copy_id, reason='legal_order')
        assert receipt['state'] == 'erased' and receipt['workspace_id'] == target
        [row] = (await _conn_rows(engine))
        assert row['erase_reason'] == 'legal_order' and row['erased_at'] is not None and row['erased_by_subject_id'] == 'operator', 'the audit row records who and why'
        assert row['state'] == 'published', 'the audit row outlives the copy, unchanged (section 4)'
        from agentogami.hosts.agent_copy_origins import list_copies
        async with engine.connect() as conn:
            [listed] = [item for item in await list_copies(conn, 'c1', limit=500) if item['copy_id'] == copy_id]
        assert listed['erase_reason'] == 'legal_order' and listed['erased_at'] is not None, 'the operator sees the erasure on the Copies page'
        assert rig.products.owned(OWNER, source.wid).status(source.wid)['spec_current'] == 1, 'the original is untouched'
        again = await agent_copy.erase_copy(ports, OPERATOR, copy_id, reason='another_order')
        assert again['state'] == 'erased', 'a repeat changes nothing'
        [row] = (await _conn_rows(engine))
        assert row['erase_reason'] == 'legal_order', 'and keeps the first reason'
    runtime_db.run(go)


def test_failed_row_with_landed_rows_is_shelled_and_erased_nothing_landed_only_records(runtime_db, tmp_path):
    rig = _rig(tmp_path)

    async def go(engine):
        source = await seed_source(engine, rig.products, OWNER)
        ports = ports_of(engine, rig.products, OWNER, retirement=_erasing(rig, engine, None))
        result, _ = await start_for(ports, OWNER, source.wid, request_key='key-' + source.wid)
        target = result['workspace_id']
        import shutil
        async with engine.begin() as conn:
            await conn.execute(update(agent_copies).where(agent_copies.c.copy_id == result['copy_id']).values(state='failed'))
        shutil.rmtree(rig.store._find(target))
        receipt = await agent_copy.erase_copy(ports, OPERATOR, result['copy_id'], reason='legal_order')
        assert receipt['state'] == 'erased'
        async with engine.connect() as conn:
            assert (await conn.execute(select(sources.c.source_id).where(sources.c.workspace_id == target))).first() is None, 'the landed rows are gone, through the coordinator and a restored shell'
        assert rig.store._find(target).exists(), 'the shell stays for the coordinator (it deletes its payload, not its marker folder)'
        async with engine.begin() as conn:
            row = (await conn.execute(select(agent_copies).where(agent_copies.c.copy_id == result['copy_id']))).mappings().one()
        async with engine.begin() as conn:
            await conn.execute(agent_copies.insert().values(**{key: row[key] for key in row.keys() if key not in ('copy_id', 'target_workspace_id', 'request_key_sha256', 'erased_at', 'erase_reason', 'erased_by_subject_id', 'job_run_id', 'quality_op_id', 'state')},
                                                            copy_id='nolanded', target_workspace_id='ws_notreal', request_key_sha256='x', job_run_id='job-x', quality_op_id='op-x', state='failed'))
        empty = await agent_copy.erase_copy(ports, OPERATOR, 'nolanded', reason='legal_order')
        assert empty == {'copy_id': 'nolanded', 'state': 'erased', 'workspace_id': 'ws_notreal'}
        [recorded] = [r for r in await _conn_rows(engine) if r['copy_id'] == 'nolanded']
        assert recorded['erase_reason'] == 'legal_order' and recorded['erased_at'] is not None, 'nothing landed: nothing to erase, and the audit row says so'
    runtime_db.run(go)


def test_erase_refuses_a_row_that_has_not_landed_or_no_such_row(runtime_db, tmp_path):
    from starlette.exceptions import HTTPException
    rig = _rig(tmp_path)

    async def go(engine):
        source = await seed_source(engine, rig.products, OWNER)
        ports = ports_of(engine, rig.products, OWNER, retirement=_erasing(rig, engine, None))
        result, _ = await start_for(ports, OWNER, source.wid, request_key='key-' + source.wid)
        async with engine.begin() as conn:
            await conn.execute(update(agent_copies).where(agent_copies.c.copy_id == result['copy_id']).values(state='committed'))
        with pytest.raises(HTTPException) as refused:
            await agent_copy.erase_copy(ports, OPERATOR, result['copy_id'], reason='legal_order')
        assert refused.value.status_code == 404
        with pytest.raises(HTTPException):
            await agent_copy.erase_copy(ports, OPERATOR, 'no-such-copy', reason='legal_order')
    runtime_db.run(go)


async def _conn_rows(engine):
    async with engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(select(agent_copies))).mappings().all()]


# --- review must-fix 4: names do not outlive the workspace they name ---

def _people():
    bob = person(subject='bob-p2', tenant='t-bob', client='c1', scopes=('workspace.build',))
    return bob, {OWNER: 'owner@example.com', bob: 'bob@example.com'}


async def _open_offer(engine, products, emails, bob):
    source = await seed_source(engine, products, OWNER)
    ports = ports_of(engine, products, OWNER, bob, emails=emails)
    view = await agent_copy.preview_offer(ports, OWNER, source.wid, email='bob@example.com')
    answer = await agent_copy.send_offer(ports, OWNER, source.wid, email='bob@example.com', request_key='k-' + source.wid, spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                                         travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en', rights_confirmed=True)
    from agentogami.capabilities.quality.tables import evaluation_attempt_states, evaluation_attempts, evaluation_jobs, evaluation_reports, worlds
    async with engine.begin() as conn:   # the seeded self-test's run data, which needs a live world host to drop; not what these tests are about
        for table in (evaluation_reports, evaluation_attempt_states, evaluation_attempts, evaluation_jobs, worlds):
            await conn.execute(table.delete().where(table.c.workspace_id == source.wid))
    return source, ports, answer['offer_id']


def test_retiring_a_workspace_closes_its_open_offers_in_the_decide_step(runtime_db, tmp_path):
    from agentogami.hosts import agent_copy_routes
    from agentogami.hosts.agent_copy_origins import agent_copy_offers
    rig = _rig(tmp_path)
    bob, emails = _people()

    async def go(engine):
        source, _, offer_id = await _open_offer(engine, rig.products, emails, bob)
        receipt = await _coordinator(rig, engine, quality=retirement.QualityDeletion(engine, worlds=_NoWorlds()), on_decided=(agent_copy_routes.close_offers_for_workspace,)).retire(OWNER, source.wid)
        assert receipt.state == 'erased'
        async with engine.connect() as conn:
            offer = (await conn.execute(select(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id))).mappings().one()
        assert offer['state'] == 'failed' and offer['refusal_code'] == 'source_erased' and offer['agent_name'] is None and offer['document_names'] is None and offer['recipient_email_sha256'] is None
    runtime_db.run(go)


def test_a_retirement_never_waits_for_an_offer_row_a_target_unit_holds(runtime_db, tmp_path):
    """The target unit locks the offer row and then the source's lifecycle; retirement holds the lifecycle first. SKIP LOCKED keeps that from a deadlock: the held offer ends through its own path."""
    import asyncio
    from agentogami.hosts import agent_copy_routes
    from agentogami.hosts.agent_copy_origins import agent_copy_offers
    rig = _rig(tmp_path)
    bob, emails = _people()

    async def go(engine):
        source, ports, offer_id = await _open_offer(engine, rig.products, emails, bob)
        _, _, active_offer = await _open_offer(engine, rig.products, emails, bob)
        async with engine.connect() as holder:
            transaction = await holder.begin()
            await holder.execute(select(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id).with_for_update())
            coordinator = _coordinator(rig, engine, quality=retirement.QualityDeletion(engine, worlds=_NoWorlds()), on_decided=(agent_copy_routes.close_offers_for_workspace,))
            receipt = await asyncio.wait_for(coordinator.retire(OWNER, source.wid), timeout=30)
            await transaction.rollback()
        assert receipt.state == 'erased'
        async with engine.connect() as conn:
            offer = (await conn.execute(select(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id))).mappings().one()
        assert offer['state'] == 'pending', 'skipped, not waited for'
        assert (await agent_copy.sweep_offers(ports))['source_gone'] == 1
        async with engine.connect() as conn:
            offer = (await conn.execute(select(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id))).mappings().one()
            other = (await conn.execute(select(agent_copy_offers).where(agent_copy_offers.c.offer_id == active_offer))).mappings().one()
        assert offer['state'] == 'failed' and offer['refusal_code'] == 'source_erased' and offer['agent_name'] is None and offer['recipient_email_sha256'] is None, 'the sweep ends what the decide step skipped'
        assert other['state'] == 'pending' and other['agent_name'] is not None, 'an active source is left alone'
    runtime_db.run(go)

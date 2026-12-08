"""Issue #111 / phase 2, adversarial review (must fix 3): an offer in `accepting` always has a way out: expiry with no live work, the sender's revoke, a retry in another language, or a failure closing it. Crash paths included."""
import asyncio

import pytest
from sqlalchemy import func, update
from starlette.exceptions import HTTPException

from agentogami.capabilities.knowledge.store import sources
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.hosts import agent_copy
from agentogami.hosts.agent_copy_origins import agent_copies, agent_copy_offers
from agentogami.hosts.product import ProductServices
from tests.hosts.test_agent_copy_offers import email_of, me, ports_for, rows_of, sent_offer
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres


@pytest.fixture
def products(tmp_path):
    return ProductServices(tmp_path / 'workspaces')


async def crashed_after_begin(engine, products, alice, bob):
    """A crash right after the accepting row was committed: no copy row yet."""
    source, ports, offer_id = await sent_offer(engine, products, alice, bob)
    screen = await agent_copy.view_offer(ports, bob, offer_id)
    await agent_copy._accept_begin(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'])
    return source, ports, offer_id, screen['consent']['sha256']


async def past_due(engine, offer_id):
    async with engine.begin() as conn:
        await conn.execute(update(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id).values(expires_at=func.now() - func.make_interval(0, 0, 0, 200)))


def test_accepting_past_its_time_with_no_live_work_is_expired_at_accept(state_db, products):
    """The reviewer's PoC: it published 200 days after expiry."""
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id, sha = await crashed_after_begin(engine, products, alice, bob)
        await past_due(engine, offer_id)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=sha, language='en')
        assert refused.value.code == 'offer_expired'
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == 'expired' and offer['agent_name'] is None and offer['document_names'] is None
        assert await rows_of(engine, sources, tenant_id=bob.tenant_id) == []
    state_db.run(scenario)


async def live_copy_row(engine, ports, sender, recipient, source, offer_id, sha):
    """A copy row of this offer that another worker is holding right now."""
    from sqlalchemy import select
    async with engine.begin() as conn:
        offer = (await conn.execute(select(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id))).mappings().one()
    row = await agent_copy._reserve_row(ports, products_store(ports), source=sender, target=recipient, wid=source.wid, role='owner', request_key='offer:' + offer_id, spec_hash=offer['source_spec_hash'],
                                        sources_digest=offer['source_sources_digest'], travel_digest=offer['travel_digest'], consent_sha256=offer['sender_consent_sha256'],
                                        sender_consent_version=offer['sender_consent_version'], recipient_consent_sha256=sha, recipient_consent_version=agent_copy.OFFER_CONSENT_VERSION)
    await agent_copy._begin_attempt(ports, row['copy_id'])
    return row['copy_id']


def products_store(ports):
    return ports.products.store(create=True)


def test_the_sweep_closes_a_stuck_accepting_offer_and_leaves_live_work_alone(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id, sha = await crashed_after_begin(engine, products, alice, bob)
        await past_due(engine, offer_id)
        copy_id = await live_copy_row(engine, ports, alice, bob, source, offer_id, sha)
        assert (await agent_copy.sweep_offers(ports))['expired'] == 0, 'a live lease means work is running: not closed'
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == 'accepting'
        async with engine.begin() as conn:
            await conn.execute(update(agent_copies).where(agent_copies.c.copy_id == copy_id).values(lease_until=func.now() - func.make_interval(0, 0, 0, 0, 0, 1)))
        assert (await agent_copy.sweep_offers(ports))['expired'] == 1
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        [copy] = await rows_of(engine, agent_copies, copy_id=copy_id)
        assert offer['state'] == 'expired' and offer['agent_name'] is None and copy['state'] == 'failed' and copy['refusal_code'] == 'offer_expired'
    state_db.run(scenario)


def test_the_sender_may_revoke_when_nothing_is_running(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id, sha = await crashed_after_begin(engine, products, alice, bob)
        copy_id = await live_copy_row(engine, ports, alice, bob, source, offer_id, sha)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.revoke_offer(ports, alice, offer_id)
        assert refused.value.code == 'offer_being_accepted', 'a live lease: the copy is being made right now'
        async with engine.begin() as conn:
            await conn.execute(update(agent_copies).where(agent_copies.c.copy_id == copy_id).values(lease_until=None, lease_owner=None))
        assert (await agent_copy.revoke_offer(ports, alice, offer_id))['state'] == 'revoked'
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        [copy] = await rows_of(engine, agent_copies, copy_id=copy_id)
        assert offer['state'] == 'revoked' and copy['state'] == 'failed' and copy['refusal_code'] == 'offer_revoked'
        with pytest.raises(agent_copy.CopyRefused) as closed:
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=sha, language='en')
        assert closed.value.code == 'offer_revoked', 'they had begun to accept, so they see why it closed'
    state_db.run(scenario)


def test_a_retry_in_another_language_restarts_the_consent_and_is_recorded(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id, sha = await crashed_after_begin(engine, products, alice, bob)
        await live_copy_row(engine, ports, alice, bob, source, offer_id, sha)
        async with engine.begin() as conn:   # the first attempt's worker died; its lease is gone
            await conn.execute(update(agent_copies).where(agent_copies.c.source_workspace_id == source.wid).values(lease_until=None, lease_owner=None))
        persian = await agent_copy.view_offer(ports, bob, offer_id, language='fa')
        result = await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=persian['consent']['sha256'], language='fa')
        assert result['state'] == 'published'
        [copy] = await rows_of(engine, agent_copies, copy_id=result['copy_id'])
        assert copy['recipient_consent_sha256'] == persian['consent']['sha256'] != sha, 'the words last read are the ones recorded'
    state_db.run(scenario)


def test_a_failure_during_the_first_steps_stays_open_for_a_retry(state_db, products, monkeypatch):
    """Before step 2 finishes nothing is lost by retrying; the offer stays open and the retry publishes."""
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        real = agent_copy._stream_snapshot

        async def unlucky(*args, **kwargs):
            raise RuntimeError('the database went away during the snapshot')
        monkeypatch.setattr(agent_copy, '_stream_snapshot', unlucky)
        with pytest.raises(RuntimeError):
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == 'accepting'
        monkeypatch.setattr(agent_copy, '_stream_snapshot', real)
        result = await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert result['state'] == 'published'
    state_db.run(scenario)


@pytest.mark.parametrize('where', ['register', 'import'])
def test_an_unnamed_failure_after_the_snapshot_closes_the_offer(state_db, products, monkeypatch, where):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)

        async def boom(*args, **kwargs):
            raise RuntimeError('the disk is full')
        monkeypatch.setattr(agent_copy, '_validate_and_register', boom) if where == 'register' else monkeypatch.setattr(QualityHostStore, 'import_copied', boom)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert refused.value.code == 'offer_unavailable'
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        [copy] = await rows_of(engine, agent_copies, source_workspace_id=source.wid)
        assert offer['state'] == 'failed' and offer['refusal_code'] == 'copy_failed' and copy['state'] == 'failed' and copy['refusal_code'] == 'copy_failed'
        assert await rows_of(engine, sources, tenant_id=bob.tenant_id) == []
        staging = products.root / '.platform' / 'copy-staging'
        assert not staging.exists() or list(staging.iterdir()) == []
    state_db.run(scenario)


def test_a_host_refusal_during_the_plan_does_not_leave_the_copy_writing(state_db, products, monkeypatch):
    """The source owner disappears during step 2: the copy row ends `failed`, not `writing` forever."""
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)

        async def gone(*args, **kwargs):
            raise HTTPException(404, 'unknown workspace')
        monkeypatch.setattr(agent_copy, '_plan', gone)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert refused.value.code == 'offer_unavailable'
        [copy] = await rows_of(engine, agent_copies, source_workspace_id=source.wid)
        assert copy['state'] == 'failed' and copy['refusal_code'] == 'sender_unavailable' and copy['lease_until'] is None
    state_db.run(scenario)


@pytest.mark.parametrize('how', ['list', 'view'])
def test_listing_or_viewing_closes_what_is_past_due(state_db, products, how):
    """Must-fix 4: names do not outlive expiry waiting for a restart."""
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        await past_due(engine, offer_id)
        if how == 'list':
            await agent_copy.my_offers(ports, alice)
        else:
            with pytest.raises(HTTPException):   # closed by this very read, so it has dropped its hash: the same 404 as any closed offer
                await agent_copy.view_offer(ports, bob, offer_id)
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == 'expired' and offer['agent_name'] is None
    state_db.run(scenario)


def test_the_sweep_fails_a_writing_copy_whose_offer_is_closed_once_its_lease_is_dead(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id, sha = await crashed_after_begin(engine, products, alice, bob)
        copy_id = await live_copy_row(engine, ports, alice, bob, source, offer_id, sha)
        async with engine.begin() as conn:
            await conn.execute(update(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id).values(state='revoked'))
        await agent_copy.sweep_offers(ports)
        [copy] = await rows_of(engine, agent_copies, copy_id=copy_id)
        assert copy['state'] == 'writing', 'a live attempt is left to end itself: the target unit refuses it'
        async with engine.begin() as conn:
            await conn.execute(update(agent_copies).where(agent_copies.c.copy_id == copy_id).values(lease_until=func.now() - func.make_interval(0, 0, 0, 0, 0, 1)))
        await agent_copy.sweep_offers(ports)
        [copy] = await rows_of(engine, agent_copies, copy_id=copy_id)
        assert copy['state'] == 'failed' and copy['refusal_code'] == 'offer_closed' and copy['lease_until'] is None
    state_db.run(scenario)


def test_the_sweep_leaves_an_own_account_copy_alone(state_db, products):
    """A `writing` row with a dead lease and no offer is the owner's own copy: it is retried by its own key, and nothing here may fail it."""
    from tests.hosts.agent_copy_rig import seed_source
    alice, bob = me(), me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_for(engine, products, alice, bob)
        view = await agent_copy.preview_own_agent(ports, alice, source.wid)
        row = await agent_copy._reserve_row(ports, products.store(create=True), source=alice, target=alice, wid=source.wid, role='owner', request_key='own', spec_hash=view['spec_hash'],
                                            sources_digest=view['sources_digest'], travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'])
        await agent_copy.sweep_offers(ports)
        [copy] = await rows_of(engine, agent_copies, copy_id=row['copy_id'])
        assert copy['state'] == 'writing'
    state_db.run(scenario)

"""Issue #111 / phase 2 (spec copy-agent sections 2, 3, 5, 8): sending a copy to another person. Every way across that must refuse, tried across two real accounts.

Real Postgres, real files, real quality journal; the composer is the rig's stand-in. No model is called. The recipient is always the signed-in principal the host authenticated; no test
can give the recipient as a request field because no entry takes one (see the AST scan).
"""
import asyncio
import shutil
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text as sql_text, update
from starlette.exceptions import HTTPException

from agentogami.capabilities.knowledge.store import sources
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts import agent_copy
from agentogami.hosts.agent_copy_origins import agent_copies, agent_copy_offers
from agentogami.hosts.product import ProductServices
from agentogami.kernel.state import tables
from tests.hosts.agent_copy_rig import person, ports_of, seed_source
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres
BUILD = ('workspace.build',)


def me(**over):
    token = uuid4().hex[:10]
    return person(**{'subject': 's' + token, 'tenant': 't' + token, 'scopes': BUILD, **over})


def email_of(person_):
    return f'{person_.subject_id}@example.com'


@pytest.fixture
def products(tmp_path):
    return ProductServices(tmp_path / 'workspaces')


async def rows_of(engine, table, **where):
    async with engine.connect() as conn:
        found = (await conn.execute(select(table).where(*(table.c[key] == value for key, value in where.items())))).mappings().all()
    return [dict(row) for row in found]


def ports_for(engine, products, *people, **kwargs):
    return ports_of(engine, products, *people, emails={p: email_of(p) for p in people}, **kwargs)


async def send(ports, sender, wid, *, to, request_key='send-1', language='en'):
    view = await agent_copy.preview_offer(ports, sender, wid, email=to, language=language)
    assert view['ok'], view['refusals']
    answer = await agent_copy.send_offer(ports, sender, wid, email=to, request_key=request_key, spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                                         travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language=language, rights_confirmed=True)
    return answer, view


async def accept(ports, recipient, offer_id, language='en'):
    screen = await agent_copy.view_offer(ports, recipient, offer_id, language=language)
    return await agent_copy.accept_offer(ports, recipient, offer_id, consent_sha256=screen['consent']['sha256'], language=language), screen


async def sent_offer(engine, products, sender, recipient, **kwargs):
    source = await seed_source(engine, products, sender, **kwargs)
    ports = ports_for(engine, products, sender, recipient)
    answer, _ = await send(ports, sender, source.wid, to=email_of(recipient))
    return source, ports, answer['offer_id']


# --- send: nothing before acceptance, and no answer about the address ---

def test_send_writes_only_the_offer_and_stores_no_email(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        [row] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert row['state'] == 'pending'
        assert await rows_of(engine, agent_copies, source_workspace_id=source.wid) == []
        assert await rows_of(engine, sources, tenant_id=bob.tenant_id) == []
        everything = str(row)
        assert email_of(bob) not in everything and bob.subject_id not in everything, 'the audit keeps a hash and a masked hint, never the address'
        assert row['recipient_hint'] and '@example.com' in row['recipient_hint'] and row['recipient_hint'] != email_of(bob)
        assert not list(products.root.glob(f'{bob.tenant_id}*/ws_*')), 'nothing is staged or written for the recipient'
    state_db.run(scenario)


def test_send_same_answer_for_unknown_email(state_db, products):
    """§3: the same 200 and the same shape for an address that has an account and one that does not; the send never looks the address up."""
    alice, bob = me(), me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_for(engine, products, alice, bob)
        known_view, known_answer = await send(ports, alice, source.wid, to=email_of(bob), request_key='known')
        unknown_view, unknown_answer = await send(ports, alice, source.wid, to='nobody-at-all@example.org', request_key='unknown')
        assert set(known_view) == set(unknown_view) == {'offer_id', 'state', 'expires_at'} and known_view['state'] == unknown_view['state'] == 'pending'
        assert set(known_answer) == set(unknown_answer)
        assert known_answer['ok'] is unknown_answer['ok'] is True and known_answer['refusals'] == unknown_answer['refusals'] == []
        lookups = []
        ports.identity.email_of = lambda *key: (lookups.append(key), None)[1]
        await agent_copy.preview_offer(ports, alice, source.wid, email='other@example.org')
        assert all(key == (alice.client_id, alice.tenant_id, alice.subject_id) for key in lookups), 'only the sender is ever looked up'
    state_db.run(scenario)


def test_send_is_refused_without_a_real_sender_or_consent(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_for(engine, products, alice, bob)
        view = await agent_copy.preview_offer(ports, alice, source.wid, email=email_of(bob))
        common = dict(email=email_of(bob), request_key='k', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'], travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en', rights_confirmed=True)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.send_offer(ports, alice, source.wid, **{**common, 'rights_confirmed': False})
        assert refused.value.code == 'rights_not_confirmed'
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.send_offer(ports, alice, source.wid, **{**common, 'consent_sha256': '0' * 64})
        assert refused.value.code == 'consent_changed'
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.send_offer(ports, alice, source.wid, **{**common, 'email': email_of(alice)})
        assert refused.value.code == 'own_email'
        no_mail = ports_of(engine, products, alice, bob)  # a deployment with no sign-in by email
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.send_offer(no_mail, alice, source.wid, **common)
        assert refused.value.code == 'sender_email_unknown'
        assert await rows_of(engine, agent_copy_offers, source_workspace_id=source.wid) == []
        with pytest.raises(HTTPException) as absent:
            await agent_copy.send_offer(ports, bob, source.wid, **common)
        assert absent.value.status_code == 404, "a foreign workspace is `products.owned`'s same 404"
    state_db.run(scenario)


def test_offer_limits_refuse_by_name(state_db, products, monkeypatch):
    alice, bob, carol = me(), me(), me()
    monkeypatch.setattr(agent_copy, 'OFFERS_PER_SENDER_DAY', 2)
    monkeypatch.setattr(agent_copy, 'OFFERS_PENDING_PER_RECIPIENT', 2)

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_for(engine, products, alice, bob, carol)
        for number in (1, 2):
            await send(ports, alice, source.wid, to=email_of(bob), request_key=f'limit-{number}')
        view = await agent_copy.preview_offer(ports, alice, source.wid, email=email_of(carol))
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.send_offer(ports, alice, source.wid, email=email_of(carol), request_key='limit-3', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                                        travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en', rights_confirmed=True)
        assert refused.value.code == 'offer_limit'
        # the same code for the per-recipient limit: the sender learns only their own limit was reached
        carol_sender = source_two = None
        async with engine.begin() as conn:
            await conn.execute(sql_text("UPDATE agent_copy_offers SET created_at = now() - interval '2 days'"))
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await send(ports, alice, source.wid, to=email_of(bob), request_key='limit-4')
        assert refused.value.code == 'offer_limit'
    state_db.run(scenario)


# --- accept: the one path across, and everything that refuses ---

def test_accept_by_the_signed_in_recipient_makes_a_separate_agent_of_theirs(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        result, screen = await accept(ports, bob, offer_id)
        assert result['state'] == 'published' and screen['consent']['text'].startswith(f'{email_of(alice)} wants to give you a copy of')
        target = result['workspace_id']
        status = products.owned(bob, target).status(target)
        assert status['principal']['tenant_id'] == bob.tenant_id and status['principal']['subject_id'] == bob.subject_id
        [row] = await rows_of(engine, agent_copies, copy_id=result['copy_id'])
        assert (row['source_tenant_id'], row['target_tenant_id']) == (alice.tenant_id, bob.tenant_id)
        assert row['sender_consent_sha256'] and row['recipient_consent_sha256'] == screen['consent']['sha256'], 'two consent columns, both filled'
        assert row['sender_consent_version'] == row['recipient_consent_version'] == agent_copy.OFFER_CONSENT_VERSION
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == 'accepted' and offer['copy_id'] == result['copy_id'] and offer['agent_name'] is None and offer['document_names'] is None and offer['recipient_email_sha256'] is None
        assert offer['recipient_hint'] and '@example.com' in offer['recipient_hint'] and bob.subject_id not in offer['recipient_hint'], 'the sender can still tell closed offers apart: a masked hint, not the address'
        new_sources = await rows_of(engine, sources, workspace_id=target)
        assert new_sources and all(item['tenant_id'] == bob.tenant_id for item in new_sources)
        assert await rows_of(engine, sources, tenant_id=alice.tenant_id, workspace_id=target) == []
    state_db.run(scenario)


def test_third_person_cannot_accept_offer(state_db, products):
    """§3: an offer is only ever for the signed-in holder of its address; anyone else gets the same 404 as an offer that does not exist, and nothing moves."""
    alice, bob, mallory = me(), me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        ports = ports_for(engine, products, alice, bob, mallory)
        real_screen = await agent_copy.view_offer(ports, bob, offer_id)
        for intruder_call in (agent_copy.view_offer(ports, mallory, offer_id), agent_copy.accept_offer(ports, mallory, offer_id, consent_sha256=real_screen['consent']['sha256'], language='en'),
                              agent_copy.decline_offer(ports, mallory, offer_id)):
            with pytest.raises(HTTPException) as refused:
                await intruder_call
            assert refused.value.status_code == 404 and refused.value.detail == 'unknown offer'
        with pytest.raises(HTTPException) as absent:
            await agent_copy.view_offer(ports, bob, 'no-such-offer-id')
        assert absent.value.status_code == 404 and absent.value.detail == 'unknown offer', 'a foreign offer is indistinguishable from an absent one'
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == 'pending' and await rows_of(engine, agent_copies, source_workspace_id=source.wid) == []
    state_db.run(scenario)


def test_a_person_no_longer_current_cannot_accept(state_db, products):
    """The signed-in person is re-read from the deployment's own records: a principal the authority no longer knows is the same 404, even with the right email on the record."""
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        without_bob = ports_of(engine, products, alice, emails={alice: email_of(alice), bob: email_of(bob)})
        with pytest.raises(HTTPException) as refused:
            await agent_copy.accept_offer(without_bob, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert refused.value.status_code == 404
    state_db.run(scenario)


def test_an_offer_to_your_own_address_is_no_path_into_your_own_account(state_db, products):
    """§2: the own-account path is the one-principal copy route; a sender who somehow holds the recipient's address on the record gets the same 404, never a copy to themselves through acceptance."""
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        same_account = ports_of(engine, products, alice, bob, emails={alice: email_of(bob), bob: email_of(alice)})
        with pytest.raises(HTTPException) as refused:
            await agent_copy.accept_offer(same_account, alice, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert refused.value.status_code == 404
    state_db.run(scenario)


def test_email_not_matching_the_signed_in_person_cannot_accept(state_db, products):
    """The match is on the deployment's record of the signed-in person's email, so a person whose email changed, or who has none here, is someone else."""
    alice, bob, carol = me(), me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        ports_no_email = ports_of(engine, products, alice, bob, emails={alice: email_of(alice)})   # bob's address no longer on the record
        with pytest.raises(HTTPException) as refused:
            await agent_copy.accept_offer(ports_no_email, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert refused.value.status_code == 404
        ports_other = ports_of(engine, products, alice, bob, carol, emails={alice: email_of(alice), bob: email_of(carol), carol: email_of(bob)})
        with pytest.raises(HTTPException) as swapped:
            await agent_copy.accept_offer(ports_other, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert swapped.value.status_code == 404, "bob's account now carries carol's address, so the offer is carol's, not bob's"
        result, _ = await accept(ports_other, carol, offer_id)
        assert products.owned(carol, result['workspace_id']).status(result['workspace_id'])['principal']['subject_id'] == carol.subject_id
    state_db.run(scenario)


@pytest.mark.parametrize('how', ['revoked', 'expired', 'declined'])
def test_a_closed_offer_can_never_be_accepted(state_db, products, how):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        if how == 'revoked':
            assert (await agent_copy.revoke_offer(ports, alice, offer_id))['state'] == 'revoked'
        elif how == 'declined':
            assert (await agent_copy.decline_offer(ports, bob, offer_id))['state'] == 'declined'
        else:
            async with engine.begin() as conn:
                await conn.execute(update(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id).values(expires_at=func.now() - func.make_interval(0, 0, 0, 1)))
        if how == 'revoked':   # the closed offer has dropped its address hash: to the recipient it is now the same 404 as any other
            with pytest.raises(HTTPException) as gone:
                await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
            assert gone.value.status_code == 404
        else:
            with pytest.raises(agent_copy.CopyRefused) as refused:
                await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
            assert refused.value.code == {'declined': 'offer_declined', 'expired': 'offer_expired'}[how]
        assert await rows_of(engine, agent_copies, source_workspace_id=source.wid) == []
        assert await rows_of(engine, sources, tenant_id=bob.tenant_id) == []
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == how and offer['agent_name'] is None, 'a closed offer keeps ids and hashes only'
    state_db.run(scenario)


def test_a_replayed_accept_returns_the_same_copy(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        first, screen = await accept(ports, bob, offer_id)
        second = await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert first == second and len(await rows_of(engine, agent_copies, source_workspace_id=source.wid)) == 1
    state_db.run(scenario)


def test_concurrent_accepts_one_copy(state_db, products, monkeypatch):
    """§8, barrier: two accepts of the same offer run at once and exactly one copy exists."""
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        arrived, release = asyncio.Event(), asyncio.Event()
        count = {'n': 0}
        real = agent_copy._plan

        async def held_plan(*args, **kwargs):
            count['n'] += 1
            arrived.set()
            await release.wait()
            return await real(*args, **kwargs)
        monkeypatch.setattr(agent_copy, '_plan', held_plan)
        first = asyncio.create_task(agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en'))
        await arrived.wait()
        second = await asyncio.gather(agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en'), return_exceptions=True)
        release.set()
        result = await first
        assert result['state'] == 'published' and isinstance(second[0], agent_copy.CopyRefused) and second[0].code == 'in_progress'
        assert count['n'] == 1 and len(await rows_of(engine, agent_copies, source_workspace_id=source.wid)) == 1
    state_db.run(scenario)


@pytest.mark.parametrize('how', ['lost_account', 'no_longer_owner', 'workspace_deleted'])
def test_sender_losing_authority_before_accept_stops_it(state_db, products, how):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        if how == 'lost_account':
            ports = ports_for(engine, products, bob)
        elif how == 'workspace_deleted':
            shutil.rmtree(products.owned(alice, source.wid)._find(source.wid))
        else:
            store = products.owned(alice, source.wid)
            status = store.status(source.wid)
            status['principal'] = {'client_id': 'c1', 'tenant_id': alice.tenant_id, 'subject_id': 'someone-else'}
            import json
            (store._find(source.wid) / 'status.json').write_text(json.dumps(status), encoding='utf-8')
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert refused.value.code == 'offer_unavailable', 'the recipient is not told why'
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == 'failed' and offer['refusal_code'] == 'sender_unavailable' and offer['copy_id'] is None
        assert await rows_of(engine, sources, tenant_id=bob.tenant_id) == []
    state_db.run(scenario)


def test_recipient_view_says_unavailable_when_the_source_is_gone(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        shutil.rmtree(products.owned(alice, source.wid)._find(source.wid))
        view = await agent_copy.view_offer(ports, bob, offer_id)
        assert view['available'] is False and view['consent'] is None and view['documents'] == []
    state_db.run(scenario)


def test_source_changed_after_the_offer_refuses_at_accept(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        async with engine.begin() as conn:
            await conn.execute(update(sources).where(sources.c.workspace_id == source.wid, sources.c.source_id == source.source_ids[0]).values(source='renamed-after-the-offer.pdf'))
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert refused.value.code == 'offer_unavailable'
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        [row] = await rows_of(engine, agent_copies, source_workspace_id=source.wid)
        assert offer['state'] == 'failed' and offer['refusal_code'] == 'source_changed' and row['refusal_code'] == 'source_changed'
        assert await rows_of(engine, sources, tenant_id=bob.tenant_id) == []
    state_db.run(scenario)


def test_a_too_long_offer_id_is_the_same_404_before_any_read(state_db, products):
    """reference's token-length guard: a value longer than any real id never reaches the database, and the answer is the same."""
    alice, bob = me(), me()

    async def scenario(engine):
        ports = ports_for(engine, products, alice, bob)
        for call in (agent_copy.view_offer(ports, bob, 'a' * 65), agent_copy.accept_offer(ports, bob, 'a' * 65, consent_sha256='0' * 64, language='en'),
                     agent_copy.revoke_offer(ports, bob, 'a' * 65)):
            with pytest.raises(HTTPException) as refused:
                await call
            assert refused.value.status_code == 404 and refused.value.detail == 'unknown offer'
    state_db.run(scenario)


def test_an_offer_changed_under_the_target_unit_stops_the_commit(state_db, products, monkeypatch):
    """§2: the offer's row is locked in the target unit; an offer that stopped being this recipient's `accepting` offer between step 3 and step 4 leaves nothing."""
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        real = agent_copy._plan

        async def revoke_while_planning(*args, **kwargs):
            planned = await real(*args, **kwargs)
            async with engine.begin() as conn:
                await conn.execute(update(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id).values(recipient_subject_id='someone-else'))
            return planned
        monkeypatch.setattr(agent_copy, '_plan', revoke_while_planning)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert refused.value.code == 'offer_unavailable'
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        [row] = await rows_of(engine, agent_copies, source_workspace_id=source.wid)
        assert offer['refusal_code'] == 'offer_changed' and row['state'] == 'failed' and row['refusal_code'] == 'offer_changed'
        assert await rows_of(engine, sources, tenant_id=bob.tenant_id) == []
    state_db.run(scenario)


def test_consent_changed_refuses_and_leaves_the_offer_open(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256='0' * 64, language='en')
        assert refused.value.code == 'consent_changed'
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == 'pending' and await rows_of(engine, agent_copies, source_workspace_id=source.wid) == []
    state_db.run(scenario)


def test_accept_takes_no_live_slot_and_spends_nothing(state_db, products):
    """§7: a copy takes no live slot and spends nothing until Go live, so a recipient with no room on their plan can still accept; Go live is where `require_live_slot` applies."""
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        result, _ = await accept(ports, bob, offer_id)
        async with engine.connect() as conn:
            assert (await conn.execute(select(func.count()).select_from(tables.reservations).where(tables.reservations.c.tenant_id == bob.tenant_id))).scalar_one() == 0
        status = products.owned(bob, result['workspace_id']).status(result['workspace_id'])
        assert status.get('deployed') in (None, False) and status['gates'] == {}
    state_db.run(scenario)


def test_recipient_who_cannot_build_is_refused_by_name(state_db, products):
    alice, bob = me(), me(scopes=())

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        screen = await agent_copy.view_offer(ports, bob, offer_id)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.accept_offer(ports, bob, offer_id, consent_sha256=screen['consent']['sha256'], language='en')
        assert refused.value.code == 'recipient_cannot_build' and await rows_of(engine, agent_copies, source_workspace_id=source.wid) == []
    state_db.run(scenario)


def test_each_party_sees_only_its_own_offers(state_db, products):
    alice, bob, carol = me(), me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        ports = ports_for(engine, products, alice, bob, carol)
        mine = await agent_copy.my_offers(ports, bob)
        assert [item['offer_id'] for item in mine['received']] == [offer_id] and mine['sent'] == []
        assert mine['received'][0]['agent'] == 'Warranty agent' and 'recipient' not in mine['received'][0]
        sender = await agent_copy.my_offers(ports, alice)
        assert [item['offer_id'] for item in sender['sent']] == [offer_id] and sender['received'] == []
        assert '@example.com' in sender['sent'][0]['recipient'] and email_of(bob) not in str(sender)
        assert await agent_copy.my_offers(ports, carol) == {'received': [], 'sent': []}
        with pytest.raises(HTTPException) as refused:
            await agent_copy.revoke_offer(ports, carol, offer_id)
        assert refused.value.status_code == 404, 'anyone else revoking is the same 404'
        with pytest.raises(HTTPException) as refused:
            await agent_copy.view_offer(ports, alice, offer_id)
        assert refused.value.status_code == 404, 'the sender does not read the recipient screen'
    state_db.run(scenario)


def test_revoke_only_before_acceptance_begins(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        await accept(ports, bob, offer_id)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.revoke_offer(ports, alice, offer_id)
        assert refused.value.code == 'already_accepted', 'once accepted the copy is theirs (§5)'
    state_db.run(scenario)


def test_sweep_expires_old_offers(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source, ports, offer_id = await sent_offer(engine, products, alice, bob)
        async with engine.begin() as conn:
            await conn.execute(update(agent_copy_offers).where(agent_copy_offers.c.offer_id == offer_id).values(expires_at=func.now() - func.make_interval(0, 0, 0, 1)))
        assert (await agent_copy.sweep_offers(ports))['expired'] == 1
        [offer] = await rows_of(engine, agent_copy_offers, offer_id=offer_id)
        assert offer['state'] == 'expired' and offer['agent_name'] is None
    state_db.run(scenario)


# --- no carried report, and what crosses in a case (spec section 6) ---

def test_upload_sourced_case_never_carries_the_sender_upload_id(state_db, products):
    """§6 review M4: an upload id in a `client` case's provenance is mapped to a value naming nothing of the sender, or the carry is refused."""
    import json
    alice, bob = me(), me()
    upload_id = 'upload-of-alice-' + uuid4().hex

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        async with engine.begin() as conn:
            first = (await conn.execute(select(versions).where(versions.c.workspace_id == source.wid, versions.c.kind == 'case').limit(1))).mappings().first()
            payload = dict(first['payload'])
            payload.update(source='client', provenance=json.dumps({'source_id': upload_id, 'file': 'x'}, sort_keys=True))
            await conn.execute(update(versions).where(versions.c.version_key == first['version_key']).values(payload=payload))
        ports = ports_for(engine, products, alice, bob)
        answer, _ = await send(ports, alice, source.wid, to=email_of(bob))
        result, _ = await accept(ports, bob, answer['offer_id'])
        async with engine.connect() as conn:
            copied = (await conn.execute(select(versions.c.payload).where(versions.c.workspace_id == result['workspace_id'], versions.c.kind == 'case'))).scalars().all()
        assert upload_id not in str(copied) and any('upload:' in str(payload.get('provenance')) for payload in copied)
    state_db.run(scenario)


def test_a_test_world_naming_the_sender_is_rebound_to_the_recipient(state_db, products):
    """§1: a test world's synthetic rows hold their tenant id (`demo_fixture`); across accounts every such whole value is the recipient's, so the sender's id does not cross."""
    alice, bob = me(), me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice, world_names_owner=True)
        ports = ports_for(engine, products, alice, bob)
        answer, _ = await send(ports, alice, source.wid, to=email_of(bob))
        result, _ = await accept(ports, bob, answer['offer_id'])
        async with engine.connect() as conn:
            copied = (await conn.execute(select(versions.c.payload).where(versions.c.workspace_id == result['workspace_id'], versions.c.kind == 'fixture'))).scalars().one()
        assert copied['synthetic_rows']['orders'][0]['tenant_id'] == bob.tenant_id and copied['synthetic_rows']['orders'][0]['owner'] == bob.subject_id
        assert copied['synthetic_rows']['orders'][0]['note'] == f'{alice.tenant_id} lives in prose', 'whole values only: prose is never rewritten, and the residue check only ever reads whole values too'
    state_db.run(scenario)


def test_a_source_without_a_report_still_needs_its_set_to_travel(state_db, products):
    """§6: no carried report is fine when a portable set and test world exist, and the copy gets no report; with neither, `no_carryable_report`."""
    alice, bob, carol = me(), me(), me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        async with engine.begin() as conn:
            from agentogami.capabilities.quality.tables import evaluation_jobs, evaluation_reports
            await conn.execute(update(evaluation_reports).where(evaluation_reports.c.workspace_id == source.wid).values(report=evaluation_reports.c.report))
            from agentogami.capabilities.quality.tables import evaluation_attempt_states, evaluation_attempts
            await conn.execute(evaluation_reports.delete().where(evaluation_reports.c.workspace_id == source.wid))
            await conn.execute(evaluation_attempt_states.delete().where(evaluation_attempt_states.c.workspace_id == source.wid))
            await conn.execute(evaluation_attempts.delete().where(evaluation_attempts.c.workspace_id == source.wid))
            await conn.execute(evaluation_jobs.delete().where(evaluation_jobs.c.workspace_id == source.wid))
        ports = ports_for(engine, products, alice, bob, carol)
        view = await agent_copy.preview_offer(ports, alice, source.wid, email=email_of(bob))
        assert view['ok'] and view['with_results'] is False and 'test results' not in view['consent']['text'].split(' as passages')[0]
        assert 'its test questions and expected answers and its test world' in view['consent']['text'], 'with no carried report the set and the test world still travel, and the sender is told'
        answer, _ = await send(ports, alice, source.wid, to=email_of(bob))
        result, screen = await accept(ports, bob, answer['offer_id'])
        assert 'run its self-test' in screen['consent']['text'] and 'its test questions and expected answers, its test world' in screen['consent']['text']
        [row] = await rows_of(engine, agent_copies, copy_id=result['copy_id'])
        assert row['report_sha256'] == ''
        async with engine.connect() as conn:
            assert (await conn.execute(select(func.count()).select_from(versions).where(versions.c.workspace_id == result['workspace_id']))).scalar_one() == 6
        own_view = await agent_copy.preview_own_agent(ports, alice, source.wid)
        assert own_view['ok'] is False and 'no_carryable_report' in own_view['refusals'], 'phase 1 own copies still need a carryable report'
        bare = await seed_source(engine, products, carol, sensitive_case=True)
        bare_view = await agent_copy.preview_offer(ports_for(engine, products, carol, bob), carol, bare.wid, email=email_of(bob))
        assert bare_view['ok'] is False and 'no_carryable_report' in bare_view['refusals'], 'a set that may not travel refuses by name'
    state_db.run(scenario)

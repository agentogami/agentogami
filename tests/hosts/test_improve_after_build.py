"""After a version is built the host continues the designer by itself.

When the client's build card was approved and the build succeeded, the conversation goes idle and nothing improves the agent unless
the client asks. Now the scanner's pass starts ONE designer turn of the platform in that conversation (the autopilot's own path,
`Runtime._start_host_continuation`: origin `unclassified`, never a person's message), bounded per build, per chain of builds without
a client message, by the build card's "fixing by itself" switch and by the client: a message from the client wins. The turn cannot
approve a build card or press Go live; a better version reaches the client as a new card, and the live agent stays the version the
client put live until the client's own Go live of the new one.

No live model: the designer is scripted (CensusTransport). Postgres tests need the lane database.
"""
import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_purpose_confirmation import purpose_ref, seed_needs
from test_quality_starter import _fixture as _starter_fixture, window_on


def _fixture(*args, window=True, **kwargs):
    """The starter's workspace with fixing by itself turned on (these tests are about the window); `window=False`: the default."""
    found = _starter_fixture(*args, **kwargs)
    if window:
        window_on(found[2], found[3])
    return found
from agentogami.hosts import improve_after_build as improve
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


# --- pure rules -----------------------------------------------------------------------------------------------------

def test_the_continuation_is_due_only_for_an_open_untested_build_nobody_spoke_after_within_the_chain():
    due = lambda **kw: improve.due(**{'window_open': True, 'self_tested': False, 'started': False,   # noqa: E731
                                      'person_after_build': False, 'chain': 0, **kw})
    assert due()
    assert not due(started=True), 'one continuation per build'
    assert not due(window_open=False), "the client turned 'fixing by itself' off on the card, or the window closed"
    assert not due(self_tested=True), "a self-test of this build is admitted: its end wakes the designer (the autopilot's wake)"
    assert not due(person_after_build=True), 'the client spoke after the build: the client has taken over'
    assert due(chain=improve.IMPROVE_TURNS - 1)
    assert not due(chain=improve.IMPROVE_TURNS), 'the chain of builds without a client message is bounded'


def test_the_continuation_text_is_a_platform_event_of_facts_never_steps():
    text = improve.BUILT_INPUT
    assert text.startswith('[Platform event, not a message from the client]')
    for word in (' now', ' next', ' first', ' then', ' before', 'do not', "don't"):
        assert word not in text.lower(), word
    from agentogami.hosts.autopilot import WAKE_INPUT
    assert text in improve.PLATFORM_INPUTS and WAKE_INPUT in improve.PLATFORM_INPUTS


# --- the host ---------------------------------------------------------------------------------------------------------

def _build_call(products, wid, text=None):
    """The designer asks for the build card of the design (with `text`, a new design first, recorded as proposed after the
    purpose the client confirmed, as the designer's proposal tool records it, so the design is current for that purpose)."""
    async def build(_):
        if text is not None:
            content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': text, 'dials': {'max_cost_usd': 0.5}})
            products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
            products.store().record_event(wid, 'spec_proposed',
                                          {'hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})
        content = products.store().read_file(wid, 'design/proposed-spec.json')
        return ToolCall('brain.build_agent', {'workspace_id': wid,
                                              'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})
    return build


async def _built(api, kernel, wid, key='build'):
    """The client's turn asks for the build; the client approves the card; the build runs in that turn."""
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                          json={'selected_mode': 'work'})).status_code == 200
    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                          json={'profile': 'act', 'expected_revision': 0})).status_code == 200
    run = await _turn(api, kernel, wid, key)
    await _approve_and_build(api, kernel, run)
    return run


async def _approve_and_build(api, kernel, run):
    [pending] = (await api.get('/api/approvals', headers=_headers())).json()
    decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                             json={'decision': 'approve', 'revision': pending['revision']})
    assert decided.status_code == 200, decided.text
    [lease] = await kernel.runtime.claim('improve-build', 1)
    assert lease.run_id == run
    await kernel.runtime.execute(lease)


async def _runs(kernel, wid):
    from agentogami.kernel.state import tables
    runs = tables.runs
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(runs.c.run_id, runs.c.status, runs.c.input, runs.c.cancel_requested).where(
            runs.c.session_id == f'brain:{wid}').order_by(runs.c.created_at))).mappings().all()


async def _origin(kernel, run_id):
    from agentogami.kernel.state import tables
    async with kernel.host.engine.connect() as conn:
        [payload] = (await conn.execute(select(tables.outbox_events.c.payload).where(
            tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == 'run.admitted'))).scalars().all()
    return payload.get('origin')


async def _execute(kernel, run_id):
    [lease] = await kernel.runtime.claim('improve-worker', 1)
    assert lease.run_id == run_id
    await kernel.runtime.execute(lease)


async def _review(api, wid):
    found = await api.get(f'/api/workspaces/{wid}/designer/review', headers=_headers())
    assert found.status_code == 200, found.text
    return found.json()


@pytest.mark.postgres
def test_a_built_version_continues_the_designer_once_by_itself(brain_api_db, brain_client, tmp_path):
    """After the build the host starts one designer turn in the same conversation, as the platform (never a person's message),
    carrying the facts note; the review card says the designer is improving while it runs; one per build. On the old code nothing
    starts a turn (the conversation stays idle until the client writes)."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build_call(products, wid), Text('Built'),
                                           Text('I tested it on two questions; nothing is worth changing.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            assert await improve.continue_due(kernel, products) == [], 'nothing is built yet'
            await _built(api, kernel, wid)
            committed = products.store().status(wid)['spec_ref']
            assert (await _review(api, wid))['improving'] is False
            [run_id] = await improve.continue_due(kernel, products)
            assert await improve.continue_due(kernel, products) == [], 'one continuation per build'
            assert await _origin(kernel, run_id) == 'unclassified', "never a person's message"
            row = [item for item in await _runs(kernel, wid) if item['run_id'] == run_id][0]
            assert row['input'] == improve.BUILT_INPUT
            assert (await _review(api, wid))['improving'] is True, "the badge reads 'Built · improving' while it works"
            await _execute(kernel, run_id)
            assert improve.BUILT_INPUT in source.requests[-1].body.decode('utf-8'), 'the designer read the facts note'
            assert (await _review(api, wid))['improving'] is False
            assert await improve.continue_due(kernel, products) == [], 'the same build is never continued twice'
            assert products.store().status(wid)['spec_ref'] == committed, 'nothing was rebuilt'
            # Studio: the platform's text is an event, never the client's words
            transcript = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
            parts = [part for message in transcript['messages'] for part in message['parts']]
            assert sum(part.get('kind') == 'event' and part.get('event') == improve.EVENT for part in parts) == 1
            assert not any(part.get('kind') == 'text' and part.get('text') == improve.BUILT_INPUT for part in parts)
    run_async(scenario())


@pytest.mark.postgres
def test_a_client_who_spoke_after_the_build_or_turned_fixing_by_itself_off_gets_no_continuation(brain_api_db, brain_client,
                                                                                                 tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build_call(products, wid), Text('Built'), Text('Yes, it is built.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _built(api, kernel, wid)
            await _turn(api, kernel, wid, 'client-after-build')
            assert await improve.continue_due(kernel, products) == [], 'the client has taken over'
    run_async(scenario())

    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path / 'off', brain_client, window=False)
    source = CensusTransport('anthropic', [_build_call(products, wid), Text('Built')])

    async def off():
        async with _serve(settings, client, products, source) as (api, kernel):
            # fixing by itself was never turned on: off by default
            await _built(api, kernel, wid)
            assert await improve.continue_due(kernel, products) == [], "the card said: after each test the designer waits"
    run_async(off())


@pytest.mark.postgres
def test_a_client_message_during_the_continuation_wins_and_there_are_never_two_designer_turns(brain_api_db, brain_client,
                                                                                               tmp_path):
    """The client's message while the platform's turn works: refused as busy (never a second turn at once), and the platform's
    turn is stopped for it, so Studio's queued message is admitted as soon as it ends; nothing continues that build afterwards."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build_call(products, wid), Text('Built'), Text('Testing it.'),
                                           Text('Here you are.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _built(api, kernel, wid)
            [run_id] = await improve.continue_due(kernel, products)
            [lease] = await kernel.runtime.claim('improve-worker', 1)
            assert lease.run_id == run_id
            busy = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                  json={'input': 'Stop, I want to change the tone.', 'request_key': 'client-during'})
            assert busy.status_code == 409 and busy.json().get('kind') == 'session_busy', busy.text
            row = [item for item in await _runs(kernel, wid) if item['run_id'] == run_id][0]
            assert row['cancel_requested'] is True, "the client's turn wins: the platform's turn is stopped"
            await kernel.runtime.execute(lease)
            row = [item for item in await _runs(kernel, wid) if item['run_id'] == run_id][0]
            assert row['status'] == 'cancelled'
            await _turn(api, kernel, wid, 'client-during')
            assert await improve.continue_due(kernel, products) == []
            assert [item['status'] for item in await _runs(kernel, wid)].count('running') == 0
    run_async(scenario())


@pytest.mark.postgres
def test_the_continuation_cannot_build_or_go_live_and_the_live_version_stays_until_the_clients_click(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The attack: the platform's turn asks for a rebuild and nothing is built or approved by it, only a card waits for the client;
    the version the client put live stays the live one. The client approves the card (an improved version is ready): the review
    offers Go live on the new version while the old one stays delivered, and the chain bound holds; the client's own Go live of
    the new version switches."""
    monkeypatch.setattr(improve, 'IMPROVE_TURNS', 1)
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build_call(products, wid, 'Answer the supplied case.'), Text('Built'),
                                           _build_call(products, wid, 'Answer the supplied case in two short lines.'),
                                           Text('An improved version is on its card.')])

    seed_needs(products.store(), wid, 'Answer the supplied case.')   # what the client said the agent is for (Understand)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            # the client confirmed the purpose on its card, so the design made after it is current and Go live can be offered
            assert (await api.post(f'/api/workspaces/{wid}/purpose', headers=_headers(), json={
                'subject_ref': purpose_ref('Answer the supplied case.'), 'request_id': 'purpose-1'})).status_code == 200
            await _built(api, kernel, wid)
            first = products.store().status(wid)['spec_ref']
            went = await api.post(f'/api/workspaces/{wid}/designer/deliver', headers=_headers(),
                                  json={'spec_hash': first['spec_hash'], 'request_id': 'golive-1'})
            assert went.status_code == 200, went.text
            assert went.json()['deliver']['clicked'] is True
            [run_id] = await improve.continue_due(kernel, products)
            await _execute(kernel, run_id)
            # the platform's turn asked for the build: a card waits for the client; nothing was built, approved or delivered
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            assert pending['status'] == 'pending', pending
            row = [item for item in await _runs(kernel, wid) if item['run_id'] == run_id][0]
            assert row['status'] == 'waiting_approval', row
            from agentogami.hosts import delivery_receipt
            from agentogami.contracts import SpecRef
            store = products.store()
            principal = SimpleNamespace(**store.status(wid)['principal'])   # the ledger reads client_id, tenant_id and subject_id
            assert products.store().status(wid)['spec_ref'] == first
            assert delivery_receipt.delivered(store, wid, principal, SpecRef.model_validate(first)), 'still the live version'
            review = await _review(api, wid)
            assert review['spec']['spec_hash'] == first['spec_hash'] and review['improving'] is False, 'the card waits for the client'
            # the client's own click on the card: the improved version is built; the old one stays delivered (live) until the
            # client's Go live of the new one, which the review offers
            await _approve_and_build(api, kernel, run_id)
            second = products.store().status(wid)['spec_ref']
            assert second != first
            review = await _review(api, wid)
            assert review['spec']['spec_hash'] == second['spec_hash']
            assert (review['deliver']['clicked'], review['deliver']['available']) == (False, True), review['deliver']
            assert delivery_receipt.delivered(store, wid, principal, SpecRef.model_validate(first))
            assert not delivery_receipt.delivered(store, wid, principal, SpecRef.model_validate(second))
            assert await improve.continue_due(kernel, products) == [], 'the chain bound: no client message since the last turn'
            switched = await api.post(f'/api/workspaces/{wid}/designer/deliver', headers=_headers(),
                                      json={'spec_hash': second['spec_hash'], 'request_id': 'golive-2'})
            assert switched.status_code == 200, switched.text
            assert switched.json()['deliver']['clicked'] is True
            assert delivery_receipt.delivered(store, wid, principal, SpecRef.model_validate(second))
    run_async(scenario())

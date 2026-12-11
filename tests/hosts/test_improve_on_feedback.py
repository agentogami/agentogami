"""A live agent's new raised or flagged answers wake its designer.

Before, an answer the client raised or rated unhappy waited until the client next talked to the designer: the platform's own
turns came only within a day of a build. Now the scanner's pass starts ONE designer turn of the platform in the conversation
of the committed build when the agent is live and at least one new item joined its review set since the designer last looked (its
last such turn, or the client's last own message there), at most once a day per agent. It is 's turn in every other respect:
origin `unclassified`, the platform's fixed text (facts, no steps), the client's message wins, nothing is approved, built or put
live by it; a better version reaches the client as a new build card and the client switches with their own click.

No live model: the designer is scripted (CensusTransport). Postgres tests need the lane database.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_improve_after_build import _approve_and_build, _build_call, _built, _execute, _origin, _review, _runs
from test_purpose_confirmation import purpose_ref, seed_needs
from test_quality_starter import _fixture as _starter_fixture, window_on


def _fixture(*args, window=True, **kwargs):
    """The starter's workspace with fixing by itself turned on (these tests are about the window); `window=False`: the default."""
    found = _starter_fixture(*args, **kwargs)
    if window:
        window_on(found[2], found[3])
    return found
from agentogami.hosts import improve_after_build as improve
from agentogami.hosts import improve_on_feedback as wake
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


# --- pure rules -----------------------------------------------------------------------------------------------------

def test_the_wake_is_due_only_with_a_new_item_and_at_most_once_a_day():
    now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
    assert wake.due(new_items=1, last_wake_at=None, now=now)
    assert not wake.due(new_items=0, last_wake_at=None, now=now), 'no new raised or flagged answer, no turn'
    assert not wake.due(new_items=3, last_wake_at=now - timedelta(hours=23), now=now), 'at most once a day per agent'
    assert wake.due(new_items=1, last_wake_at=now - timedelta(seconds=wake.WAKE_PERIOD_S), now=now)


def test_the_wake_text_is_a_platform_event_of_facts_never_steps():
    text = wake.RAISED_INPUT
    assert text.startswith('[Platform event, not a message from the client]')
    for word in (' now', ' next', ' first', ' then', ' before', 'do not', "don't", ' must', ' should', ' stop'):
        assert word not in text.lower(), word
    assert text in improve.PLATFORM_INPUTS, "the platform's own turn: the workbench exception, the badge, the Resume block"


# --- the host ---------------------------------------------------------------------------------------------------------

async def _flag(api, run_id, proper='The opening hours are 9 to 5.'):
    flagged = await api.post('/api/feedback/flag', headers=_headers(),
                             json={'message_id': run_id, 'proper_answer': proper})
    assert flagged.status_code == 201, flagged.text


async def _go_live(api, products, wid, request_id='golive-1'):
    ref = products.store().status(wid)['spec_ref']
    went = await api.post(f'/api/workspaces/{wid}/designer/deliver', headers=_headers(),
                          json={'spec_hash': ref['spec_hash'], 'request_id': request_id})
    assert went.status_code == 200, went.text
    return ref


async def _confirm_purpose(api, products, wid, text='Answer the supplied case.'):
    seed_needs(products.store(), wid, text)
    assert (await api.post(f'/api/workspaces/{wid}/purpose', headers=_headers(), json={
        'subject_ref': purpose_ref(text), 'request_id': 'purpose-1'})).status_code == 200


def _later(days=1, minutes=1):
    return datetime.now(timezone.utc) + timedelta(days=days, minutes=minutes)


@pytest.mark.postgres
def test_a_new_raised_answer_on_a_live_agent_wakes_the_designer_once_a_day(brain_api_db, brain_client, tmp_path):
    """The live agent gets a raised answer: one designer turn of the platform starts in the build's conversation, never a
    person's message, carrying the facts note; the facts block it reads says the raised answer waits. A second pass starts
    nothing; a further raised answer the same day starts nothing; a day later it does. On the old code nothing starts a turn."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build_call(products, wid, 'Answer the supplied case.'), Text('Built'),
                                           Text('Here is the answer.'), Text('I added the right answer to the test set.'),
                                           Text('Another one.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _confirm_purpose(api, products, wid)
            build_run = await _built(api, kernel, wid)
            await _go_live(api, products, wid)
            assert await wake.wake_due(kernel, products) == [], 'no raised answer yet'
            await _flag(api, build_run)
            [run_id] = await wake.wake_due(kernel, products)
            assert await wake.wake_due(kernel, products) == [], 'one turn for the same answers'
            assert await _origin(kernel, run_id) == 'unclassified', "never a person's message"
            row = [item for item in await _runs(kernel, wid) if item['run_id'] == run_id][0]
            assert row['input'] == wake.RAISED_INPUT
            assert (await _review(api, wid))['improving'] is True, "the badge reads 'Built · improving' while it works"
            await _execute(kernel, run_id)
            body = source.requests[-1].body.decode('utf-8')
            assert wake.RAISED_INPUT in body, 'the designer read the facts note'
            assert 'Answers the client raised with the right answer, waiting to go into the agent: 1.' in body, (
                'the facts block says how many raised answers wait')
            # Studio: the platform's text is an event, never the client's words
            transcript = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
            parts = [part for message in transcript['messages'] for part in message['parts']]
            assert sum(part.get('kind') == 'event' and part.get('event') == wake.EVENT for part in parts) == 1
            assert not any(part.get('kind') == 'text' and part.get('text') == wake.RAISED_INPUT for part in parts)
            # a further raised answer the same day: no second turn; a day later: one
            await _flag(api, run_id, 'Closed on Sundays.')
            assert await wake.wake_due(kernel, products) == [], 'at most once a day per agent'
            [again] = await wake.wake_due(kernel, products, now=_later())
            assert again != run_id
            assert await wake.wake_due(kernel, products, now=_later()) == []
    run_async(scenario())


@pytest.mark.postgres
def test_no_wake_when_the_agent_is_not_live_fixing_by_itself_is_off_or_the_client_spoke_after_the_answer(
        brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build_call(products, wid, 'Answer the supplied case.'), Text('Built'),
                                           Text('I saw the raised answer.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _confirm_purpose(api, products, wid)
            build_run = await _built(api, kernel, wid)
            await _flag(api, build_run)
            assert await wake.wake_due(kernel, products) == [], 'the agent is not live: the client is still building it'
            await _go_live(api, products, wid)
            await _turn(api, kernel, wid, 'client-after-flag')
            assert await wake.wake_due(kernel, products) == [], "the client's own turn after the answer already read it"
    run_async(scenario())

    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path / 'off', brain_client, window=False)
    source = CensusTransport('anthropic', [_build_call(products, wid, 'Answer the supplied case.'), Text('Built')])

    async def off():
        async with _serve(settings, client, products, source) as (api, kernel):
            # fixing by itself was never turned on: off by default
            await _confirm_purpose(api, products, wid)
            build_run = await _built(api, kernel, wid)
            await _go_live(api, products, wid)
            await _flag(api, build_run)
            assert await wake.wake_due(kernel, products) == [], "the card said: the designer waits for the client"
    run_async(off())


@pytest.mark.postgres
def test_a_client_message_during_the_wake_wins(brain_api_db, brain_client, tmp_path):
    """The client's message while the platform's turn works: refused as busy (never two turns at once), and the platform's turn
    is stopped for it, so Studio's queued message is admitted as soon as it ends. On the old code the wake keeps running."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build_call(products, wid, 'Answer the supplied case.'), Text('Built'),
                                           Text('Looking.'), Text('Here you are.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _confirm_purpose(api, products, wid)
            build_run = await _built(api, kernel, wid)
            await _go_live(api, products, wid)
            await _flag(api, build_run)
            [run_id] = await wake.wake_due(kernel, products)
            [lease] = await kernel.runtime.claim('wake-worker', 1)
            assert lease.run_id == run_id
            busy = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                  json={'input': 'Change the tone first.', 'request_key': 'client-during'})
            assert busy.status_code == 409 and busy.json().get('kind') == 'session_busy', busy.text
            row = [item for item in await _runs(kernel, wid) if item['run_id'] == run_id][0]
            assert row['cancel_requested'] is True, "the client's turn wins: the platform's turn is stopped"
            await kernel.runtime.execute(lease)
            row = [item for item in await _runs(kernel, wid) if item['run_id'] == run_id][0]
            assert row['status'] == 'cancelled'
            await _turn(api, kernel, wid, 'client-during')
    run_async(scenario())


@pytest.mark.postgres
def test_a_person_typing_the_wake_text_is_never_stopped_as_the_platforms_turn(brain_api_db, brain_client, tmp_path):
    """Attack: the stop for the client trusts the run's admission, never its words: a person's own turn whose text is the wake's
    is not cancelled when a second message of theirs meets it."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [Text('ok')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                                  json={'selected_mode': 'work'})).status_code == 200
            typed = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                   json={'input': wake.RAISED_INPUT, 'request_key': 'typed'})
            assert typed.status_code == 202, typed.text
            busy = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                  json={'input': 'And another thing.', 'request_key': 'second'})
            assert busy.status_code == 409, busy.text
            row = [item for item in await _runs(kernel, wid) if item['run_id'] == typed.json()['run_id']][0]
            assert row['cancel_requested'] is False, "a person's turn is never stopped as the platform's"
            assert await _origin(kernel, typed.json()['run_id']) == 'authenticated_human'
    run_async(scenario())


@pytest.mark.postgres
def test_the_wake_cannot_build_approve_or_go_live_and_the_live_version_stays(brain_api_db, brain_client, tmp_path):
    """Attack: the platform's turn asks for a rebuild; nothing is built, approved or put live by it, only a card waits for the
    client, and the version the client put live stays the live one."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build_call(products, wid, 'Answer the supplied case.'), Text('Built'),
                                           _build_call(products, wid, 'Answer the supplied case; opening hours are 9 to 5.'),
                                           Text('An improved version is on its card.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _confirm_purpose(api, products, wid)
            build_run = await _built(api, kernel, wid)
            first = await _go_live(api, products, wid)
            await _flag(api, build_run)
            [run_id] = await wake.wake_due(kernel, products)
            await _execute(kernel, run_id)
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            assert pending['status'] == 'pending', pending
            row = [item for item in await _runs(kernel, wid) if item['run_id'] == run_id][0]
            assert row['status'] == 'waiting_approval', row
            from agentogami.contracts import SpecRef
            from agentogami.hosts import delivery_receipt
            store = products.store()
            principal = SimpleNamespace(**store.status(wid)['principal'])
            assert store.status(wid)['spec_ref'] == first, 'nothing was built'
            assert delivery_receipt.delivered(store, wid, principal, SpecRef.model_validate(first)), 'still the live version'
            # the client's own click on the card builds the improved version; it is offered, the old one keeps serving
            await _approve_and_build(api, kernel, run_id)
            second = store.status(wid)['spec_ref']
            assert second != first
            review = await _review(api, wid)
            assert (review['deliver']['clicked'], review['deliver']['available']) == (False, True), review['deliver']
            assert not delivery_receipt.delivered(store, wid, principal, SpecRef.model_validate(second))
    run_async(scenario())

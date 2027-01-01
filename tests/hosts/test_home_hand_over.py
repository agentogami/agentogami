"""A new agent made from Home ends that Home conversation: the next Home message opens a fresh one.

Owner's decision (2026-12-19): each new agent starts with an empty conversation, so the designer sees only that job. In a walk as an
ordinary account, a person who already had one agent described a second one on Home and the designer's first reply quoted the
person's own earlier message about the first agent.

The fact is recorded by the host, never judged from the message: the person's agent was registered (`workspace_lifecycle`, written
when Studio's start_build card creates the agent) after the current Home conversation's first run. The next Home start then moves
the person's generation up by one, exactly as "New conversation" does; the old conversation's runs stay in the database. A person
who has made no agent since the conversation began keeps it. Real Postgres, the packaged brain client, a scripted model.
"""
from __future__ import annotations

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_home_conversation import drive, home_api, person, runs_of
from test_home_new_conversation import generation, say

from agentogami.hosts.home_conversation import home_session_id
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres

FIRST = 'An assistant that answers questions about our opening hours, marker-first-7c2a'
SECOND = 'Now an agent that tracks our orders'


async def make_agent(api, who='alice'):
    """What Studio's start_build card does first: create (and register) the agent."""
    made = await api.post('/api/workspaces', headers=_headers(who), json={})
    assert made.status_code == 201, made.text
    return made.json()['workspace_id']


def _texts(body):
    return [p['text'] for m in body['messages'] for p in m['parts'] if p['kind'] == 'text']


def test_after_a_new_agent_the_next_home_message_runs_in_a_fresh_conversation_without_the_earlier_job(
        brain_api_db, brain_client, tmp_path):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('I can build that.'), Text('Tell me about the orders.')]) as (
                api, kernel, _, model, s):
            alice = person(s.client_id)
            first = await say(api, kernel, FIRST, 'h-1')
            await make_agent(api)
            second = await say(api, kernel, SECOND, 'h-2')
            [row] = await runs_of(kernel, home_session_id(alice, 1))
            assert row['run_id'] == second and row['mode'] == 'chat', 'the message after the hand-over opened generation 1'
            assert await generation(kernel, alice) == 1
            asked = model.requests[-1].body.decode()
            assert SECOND in asked and 'marker-first-7c2a' not in asked and 'I can build that.' not in asked, \
                "the designer's context holds only the new job"
            assert [r['run_id'] for r in await runs_of(kernel, home_session_id(alice, 0))] == [first], 'nothing is deleted'
            now = (await api.get('/api/home/transcript', headers=_headers())).json()
            assert now['session_id'] == home_session_id(alice, 1) and _texts(now) == [SECOND, 'Tell me about the orders.']
    run_async(scenario())


def test_a_person_with_no_new_agent_keeps_one_conversation(brain_api_db, brain_client, tmp_path):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('One.'), Text('Two.'), Text('Three.')]) as (
                api, kernel, _, model, s):
            alice = person(s.client_id)
            await make_agent(api)   # an agent made BEFORE this conversation began is no hand-over from it
            await say(api, kernel, FIRST, 'k-1')
            await make_agent(api, 'bob')   # attack: another person's new agent never ends Alice's conversation
            await say(api, kernel, SECOND, 'k-2')
            await say(api, kernel, 'and one more thing', 'k-3')
            assert len(await runs_of(kernel, home_session_id(alice, 0))) == 3
            assert await generation(kernel, alice) in (None, 0)
            assert 'marker-first-7c2a' in model.requests[-1].body.decode(), 'the conversation goes on as one'
    run_async(scenario())


def test_a_hand_over_never_cuts_a_run_in_flight_off_its_conversation(brain_api_db, brain_client, tmp_path):
    """I10: while a Home run is not finished, a new agent does not move the conversation; the next message is the busy answer of
    today, in the same conversation, and the hand-over takes effect once that run has finished."""
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Working.'), Text('Fresh.')]) as (api, kernel, _, model, s):
            alice = person(s.client_id)
            started = await api.post('/api/home/runs', headers=_headers(), json={'input': FIRST, 'request_key': 'f-1'})
            assert started.status_code == 202
            await make_agent(api)
            busy = await api.post('/api/home/runs', headers=_headers(), json={'input': SECOND, 'request_key': 'f-2'})
            assert busy.status_code == 409, busy.text
            assert await generation(kernel, alice) in (None, 0)
            await drive(kernel)
            again = await say(api, kernel, SECOND, 'f-3')
            [row] = await runs_of(kernel, home_session_id(alice, 1))
            assert row['run_id'] == again and 'marker-first-7c2a' not in model.requests[-1].body.decode()
    run_async(scenario())


def test_the_words_that_made_an_agent_are_found_again_after_home_moved_on(brain_api_db, brain_client, tmp_path):
    """In a browser that kept no record, Talk showed the Brain's whole brief as the person's own message: the person's sentence and the
    card stay in the Home conversation the next message left. The host finds that turn by the agent's first message, for its owner."""
    brief = 'Create an opening hours agent. S1: answer from the hours the owner gave.'
    card = {'cards': [{'kind': 'start_build', 'label': 'Build it', 'brief': brief}]}

    async def scenario():
        script = [ToolCall('offer_actions', card), Text('Here is a card.'), Text('Started.'), Text('A new job.'), Text('Hello.')]
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, _, model, s):
            async def origin(wid, who='alice'):
                return await api.get(f'/api/home/transcript?brief_of={wid}', headers=_headers(who))
            alice = person(s.client_id)
            asked = await say(api, kernel, FIRST, 'b-1')
            wid = await make_agent(api)
            assert (await origin(wid)).json()['messages'] == [], 'nothing was sent to it yet'
            started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                     json={'input': brief, 'platform_text': brief, 'request_key': 'b-2'})
            assert started.status_code == 202, started.text
            await drive(kernel)
            await say(api, kernel, SECOND, 'b-3')
            assert await generation(kernel, alice) == 1
            found = (await origin(wid)).json()
            assert (found['session_id'], found['latest_run_id']) == (home_session_id(alice, 0), asked)
            assert _texts(found)[0] == FIRST
            assert [c['brief'] for m in found['messages'] for p in m['parts'] if p['kind'] == 'actions' for c in p['cards']] == [brief]
            # an agent the person wrote to directly has no such turn, and another person's agent is not found
            direct = await make_agent(api)
            await api.post(f'/api/sessions/brain:{direct}/runs', headers=_headers(), json={'input': 'Hi there', 'request_key': 'b-4'})
            await drive(kernel)
            assert (await origin(direct)).json()['messages'] == []
            assert (await origin(wid, 'bob')).status_code == 404
    run_async(scenario())


def test_the_sentence_that_made_an_agent_is_the_persons_request_to_its_test_writer_and_judge(brain_api_db, brain_client, tmp_path):
    """An agent made from Home starts with the Brain's brief, which is nobody's request, so its tests had no source in the person's own
    words. The Home sentence its card answered stands in the brief's place, for the writer and the judge; the brief never does."""
    from starlette.exceptions import HTTPException
    from agentogami.hosts.quality_client_requests import ClientRequestWriter, typed_until
    brief = 'Create an opening hours agent. S1: answer from the hours the owner gave.'
    card = {'cards': [{'kind': 'start_build', 'label': 'Build it', 'brief': brief}]}

    async def scenario():
        script = [ToolCall('offer_actions', card), Text('Here is a card.'), Text('Started.'), Text('Noted.'), Text('Hello.')]
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            async def design(wid, key, **body):
                started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={**body, 'request_key': key})
                assert started.status_code == 202, started.text
                await drive(kernel)
                return started.json()['run_id']
            alice, writer = person(s.client_id), ClientRequestWriter(kernel, products)
            await say(api, kernel, FIRST, 'w-1')
            wid = await make_agent(api)
            first = await design(wid, 'w-2', input=brief, platform_text=brief)
            await design(wid, 'w-3', input='Also answer in Spanish.')
            assert (await writer.words(alice, wid))[0] == (FIRST, 'Also answer in Spanish.')
            assert await typed_until(kernel, products, alice, wid, first) == (FIRST,), 'the judge reads up to the run that started the test'
            assert await typed_until(kernel, products, alice, wid, 'run-of-another-client') == ()
            for attack in (writer.words(person(s.client_id, 'bob'), wid), typed_until(kernel, products, person(s.client_id, 'bob'), wid, first)):
                with pytest.raises(HTTPException, match='unknown workspace'):   # the 404 of an agent that is not theirs
                    await attack
            # a text of the platform's that no card of theirs holds stays nobody's words
            other = await make_agent(api)
            await design(other, 'w-4', input='Composed by Studio.', platform_text='Composed by Studio.')
            assert (await writer.words(alice, other))[0] == ('',)
    run_async(scenario())


def test_a_file_from_home_is_read_in_the_new_agents_first_run_and_the_card_is_still_found(brain_api_db, brain_client, tmp_path):
    """A file attached on Home is uploaded to the new agent's conversation before its first message, which then carries it. Studio's sentence
    about the file stands on a line after the brief: the agent's Home turn, and so the person's own words, are found all the same."""
    from agentogami.hosts.quality_client_requests import ClientRequestWriter, typed_until
    brief = 'Create an opening hours agent.\nS1: answer from the hours the owner gave.'
    card = {'cards': [{'kind': 'start_build', 'label': 'Build it', 'brief': brief}]}
    first_message = f'{brief}\nI uploaded a document for my agent. Please read it.'

    async def scenario():
        script = [ToolCall('offer_actions', card), Text('Here is a card.'), Text('Read.'), Text('Started.')]
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            async def start(wid, key, text, **body):
                return await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                      json={'input': text, 'platform_text': text, 'request_key': key, **body})

            async def origin(wid):
                return (await api.get(f'/api/home/transcript?brief_of={wid}', headers=_headers())).json()['latest_run_id']
            alice = person(s.client_id)
            asked = await say(api, kernel, FIRST, 'a-1')
            wid = await make_agent(api)
            up = await api.post(f'/api/sessions/brain:{wid}/attachments', headers=_headers(),
                                files={'files': ('hours.txt', b'Sunday 10 to 14, marker-file-91d0', 'text/plain')})
            assert up.status_code == 201, up.text
            started = await start(wid, 'a-2', first_message, attachment_refs=[up.json()[0]['artifact_ref']])
            assert started.status_code == 202, started.text
            await drive(kernel)
            assert 'marker-file-91d0' in model.requests[-1].body.decode(), 'the first run has the file'
            assert await origin(wid) == asked
            assert (await ClientRequestWriter(kernel, products).words(alice, wid))[0] == (FIRST,)
            assert await typed_until(kernel, products, alice, wid, started.json()['run_id']) == (FIRST,)
            # attack: a first message that only begins like the brief is not that card's
            other = await make_agent(api)
            assert (await start(other, 'a-3', brief + '\nAnd more.\nAnd more still.')).status_code == 202
            await drive(kernel)
            assert await origin(other) is None
    run_async(scenario())


def test_the_judge_gets_what_the_person_said_at_home_before_the_card_and_nobody_elses_words(brain_api_db, brain_client, tmp_path):
    """The phone number they typed one Home message before the card was lost: the judge got the card's turn alone, and the brief that
    repeats the number is the Brain's. Not given: the Brain's brief and answers, what was said at Home after the card or about an
    earlier agent, and another person's Home."""
    from agentogami.hosts.quality_client_requests import ClientRequestWriter, typed_until
    number = 'We run a watch workshop. Visitors can call us on 020 7946 0123.'
    brief = 'Create an opening hours agent. S1: visitors call 020 7946 0123, repairs are free on Sundays.'
    card = {'cards': [{'kind': 'start_build', 'label': 'Build it', 'brief': brief}]}

    async def scenario():
        script = [Text('Noted.'), Text('Hello Bob.'), Text('You are open on Sundays, I think.'), ToolCall('offer_actions', card),
                  Text('Here is a card.'), Text('No, that is the price.'), Text('Started.'), Text('Noted.')]
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            async def design(wid, key, **body):
                started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={**body, 'request_key': key})
                assert started.status_code == 202, started.text
                await drive(kernel)
                return started.json()['run_id']
            await say(api, kernel, 'An agent for my other shop, its number is 020 7946 0177.', 'j-0')
            await make_agent(api)
            bob = await api.post('/api/home/runs', headers=_headers('bob'), json={'input': 'My number is 020 7946 0199.', 'request_key': 'j-b'})
            assert bob.status_code == 202, bob.text
            await drive(kernel)
            await say(api, kernel, number, 'j-1')
            await say(api, kernel, FIRST, 'j-2')
            await say(api, kernel, 'Is there a cheaper way?', 'j-3')
            wid = await make_agent(api)
            await design(wid, 'j-4', input=brief, platform_text=brief)
            last = await design(wid, 'j-5', input='Also answer in Spanish.')
            alice = person(s.client_id)
            assert await typed_until(kernel, products, alice, wid, last) == (number, FIRST, 'Also answer in Spanish.')
            assert (await ClientRequestWriter(kernel, products).words(alice, wid))[0] == (FIRST, 'Also answer in Spanish.'), \
                "the test writer's list counts the messages it has read, so it stays as it was"
    run_async(scenario())

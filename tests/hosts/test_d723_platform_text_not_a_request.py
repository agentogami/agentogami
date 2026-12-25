"""Only words the person typed are a client's request. Text the platform composed into a person's turn (Studio's hand-off
after an upload, a page choice or a finished self-test; the host's own self-test and scaffold inputs) is never quoted by the
client-request writer, and a writer reply that quotes it is dropped with its reason, recorded.

Study bc1-uc09 (2026-11-24), case ad408f: Studio's upload message "Please read it: use get_page_selection, then ingest_document with
exactly that selection." reached the writer as the client's turn and became a blocking client-request case. The mark is honest: the
host route records how much of the input Studio composed (`StartBody.platform_text`, from the real request), or the run's admission
says the host wrote it (`host_body`); never a match on the words, so a person who types the same words is still heard.
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_native import configured
from agentogami.capabilities.quality import client_requests as writer
from agentogami.hosts import quality_client_requests as host
from agentogami.testing.db import run_async
from tests.hosts.test_d638_client_request_writer import QUESTION, Runner, Writer
from tests.hosts.test_quality_diagnosis import Ledger

OPENING = ('I run the weekly sales report for our four managers. I want that to happen by itself, in the same shape every week, '
           'with anything unusual pointed out and the numbers exactly right.')
UPLOAD = 'I uploaded a document for my agent. Please read it.'   # Studio's knowledge.handoff.document (en)
OLD_UPLOAD = 'Please read it: use get_page_selection, then ingest_document with exactly that selection.'   # the uc09 text
TYPED = 'Every report should open with the total revenue for the week in whole pounds.'
PAGES = 'I chose 3 pages of my website on the card. Please read them.'   # knowledge.handoff.pagesOther, then the person's note
NOTE = 'My note: Please skip the terms page, it is out of date.'
PERSON = {'origin': 'authenticated_human', 'session_id': 's'}


def reply(*quotes):
    return json.dumps({'cases': [{'for': 'assistant', 'quote': quote, 'question': f'{QUESTION} ({n})', 'criteria': []}
                                 for n, quote in enumerate(quotes)]})


def sent(runner):
    return json.loads(runner.briefs[-1].payload.split('\n')[1])


def uc09_rows():
    """The design conversation of the uc09 shape: the opening brief, a whole hand-off after an upload, a typed request with the
    ticked upload's cue appended, and the host's own self-test run."""
    return [('r1', OPENING, PERSON), ('r2', OLD_UPLOAD, PERSON), ('r3', f'{TYPED}\n{UPLOAD}', PERSON),
            ('r4', 'Run the self-test of the current build.', {**PERSON, 'host_body': 'quality-route'}),
            ('r5', f'{PAGES}\n\n{NOTE}', PERSON)]


MARKS = {'r2': (0, len(OLD_UPLOAD)), 'r3': (0, len(UPLOAD)), 'r5': (len(PAGES), 0)}


def test_only_the_typed_words_of_the_uc09_conversation_reach_the_writer():
    messages = host.client_texts(uc09_rows(), MARKS)
    assert [text for text in messages if text] == [OPENING, TYPED, NOTE]
    assert len(messages) == 5, "one entry per message as before, so 's count of the messages read is unchanged"
    runner = Runner([reply(TYPED, 'Please skip the terms page')])
    payload = run_async(Writer(Ledger(), runner, messages=messages).ensure('owner', 'ws'))
    data = sent(runner)
    assert data['messages'] == [OPENING, TYPED, NOTE], 'the writer never sees the platform\'s text'
    assert [case['quote'] for case in payload['cases']] == [TYPED, 'Please skip the terms page']
    assert payload['messages_read'] == 5


def test_a_writer_reply_that_quotes_the_platforms_text_is_dropped_and_recorded():
    """The attack: a reply quoting Studio's hand-off (whole, or the cue after typed words) or the host's own input keeps no case;
    each is dropped as words the client did not write, and the record in the workspace ledger says so."""
    ledger = Ledger()
    messages = host.client_texts(uc09_rows(), MARKS)
    runner = Runner([reply('use get_page_selection, then ingest_document with exactly that selection.', UPLOAD,
                           'Run the self-test of the current build.', 'pages of my website on the card')])
    payload = run_async(Writer(ledger, runner, messages=messages).ensure('owner', 'ws'))
    assert payload['cases'] == [] and payload['dropped'] == [writer.DROPPED_QUOTE] * 4
    [event] = ledger.events
    assert event['type'] == host.WRITER_EVENT and event['payload']['dropped'] == [writer.DROPPED_QUOTE] * 4


def test_typed_words_that_equal_a_template_are_still_the_clients():
    """Decided by the mark, not by the words: the same sentence typed by the person (no mark) is theirs, and is not folded into
    the marked hand-off before it as a repeat."""
    rows = [('r1', UPLOAD, PERSON), ('r2', UPLOAD, PERSON)]
    assert host.client_texts(rows, {'r1': (0, len(UPLOAD))}) == ('', UPLOAD)
    assert host.client_texts(rows, {}) == (UPLOAD,), 'unmarked repeats fold into one, as before'


def test_a_mark_is_only_what_the_route_recorded_and_never_more_than_the_input():
    store = Ledger()
    host.record_platform_text(store, 'ws', 'r3', 0, len(UPLOAD))
    host.record_platform_text(store, 'ws', 'r3', 3, 0)   # a replay of the same start records nothing more
    assert host.platform_marks(store, 'ws') == {'r3': (0, len(UPLOAD))}
    store.events.append({'type': host.PLATFORM_TEXT_EVENT, 'subject': 'other', 'payload': {'run_id': 'r1', 'head': 0, 'tail': 9}})
    store.events.append({'type': host.PLATFORM_TEXT_EVENT, 'subject': host.PLATFORM_TEXT_SUBJECT,
                         'payload': {'run_id': 'r2', 'head': 0, 'tail': '5'}})
    assert host.platform_marks(store, 'ws') == {'r3': (0, len(UPLOAD))}, 'another subject or a malformed count marks nothing'


# the real route and the host's own read --------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_the_route_records_studios_part_and_the_writer_reads_only_what_the_person_typed(brain_api_db, brain_client, tmp_path):
    from agentogami.testing.census.models import CensusTransport, Text
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    who = _who(settings.client_id)
    wid = products.create(who)
    model = CensusTransport('anthropic', [Text('Noted'), Text('Read'), Text('Noted again'), Text('Yes'), Text('Pages')])

    async def say(api, kernel, key, text, platform=None):
        body = {'input': text, 'request_key': key, **({} if platform is None else {'platform_text': platform})}
        result = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json=body)
        assert result.status_code == 202, result.text
        [lease] = await kernel.runtime.claim('d723-' + key, 1)
        await kernel.runtime.execute(lease)
        return result

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await say(api, kernel, 'open', OPENING)
            await say(api, kernel, 'upload', UPLOAD, UPLOAD)
            await say(api, kernel, 'typed', f'{TYPED}\n{UPLOAD}', UPLOAD)
            await say(api, kernel, 'same', UPLOAD)   # the person types the very words of the template: theirs
            await say(api, kernel, 'pages', f'{PAGES}\n\n{NOTE}', PAGES)   # the page choice: Studio's sentence, then their note
            refused = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                     json={'input': TYPED, 'request_key': 'bad', 'platform_text': 'the total revenue'})
            assert refused.status_code == 422, 'a platform part that is neither the start nor the end of the input is refused'
            messages, _ = await host.ClientRequestWriter(kernel, products).words(who, wid)
            return messages

    messages = run_async(scenario())
    assert [text for text in messages if text] == [OPENING, TYPED, UPLOAD, NOTE]

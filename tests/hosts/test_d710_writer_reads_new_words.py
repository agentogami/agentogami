"""At a rebuild the client-request writer reads only the client's messages that are new since it last wrote for the
workspace; the client's documents are their material, never a quoted request.

Study bc1-uc08 (2026-11-24): build 1 met every gate with 3 client-request cases; each new document meant a rebuild, the writer ran
again because the words' digest changed, reread every word with the earlier quotes marked covered, and added cases (3, then 5, then
8), all 5 added ones quoting words written before build 1. So an agent that met the gate was re-examined on new cases from old words
every time the client added anything. Offline: the host's parts are scripted as in test_d638_client_request_writer.
"""
import json

from agentogami.capabilities.quality import client_requests as writer
from agentogami.hosts import quality_client_requests as host
from agentogami.testing.db import run_async
from tests.hosts.test_d638_client_request_writer import OPENING, QUESTION, SINGLE, Runner, Writer
from tests.hosts.test_quality_diagnosis import Ledger

GLOSSARY = ('glossary.md', 'Refunds are not taken off revenue; they are reported on their own.')
DATA = ('data-access.md', 'If someone needs the data changed, say who can do it (Priya).')
NEW = 'From now on every answer about revenue should give the date range it covers.'


def reply(*quotes):
    return json.dumps({'cases': [{'for': 'assistant', 'quote': quote, 'question': f'{QUESTION} ({n})', 'request': f'Does what was asked: "{quote}"',
                                  'criteria': []} for n, quote in enumerate(quotes)]})


def sent(runner):
    return json.loads(runner.briefs[-1].payload.split('\n')[1])


def first_build(ledger):
    payload = run_async(Writer(ledger, Runner([reply(SINGLE)]), documents=(GLOSSARY,)).ensure('owner', 'ws'))
    assert len(payload['cases']) == 1
    return payload


def test_a_rebuild_for_a_new_document_makes_no_model_request_and_writes_no_case():
    ledger = Ledger()
    first_build(ledger)
    runner = Runner([reply(SINGLE)])
    for task in ('task-2', 'task-3'):
        assert run_async(Writer(ledger, runner, task=task, documents=(GLOSSARY, DATA)).ensure('owner', 'ws')) is None
    assert runner.briefs == [], 'no request at all'
    assert len(ledger.events) == 1 and len(host.recorded_cases(ledger, 'ws')[0]) == 1, 'the earlier case stays and still runs'


def test_a_rebuild_after_new_messages_sends_only_those_and_keeps_only_cases_quoting_them():
    ledger = Ledger()
    first_build(ledger)
    runner = Runner([reply(NEW, 'writes a personal first email for each person')])
    payload = run_async(Writer(ledger, runner, task='task-2', messages=(OPENING, SINGLE, NEW), documents=(GLOSSARY, DATA))
                        .ensure('owner', 'ws'))
    data = sent(runner)
    assert data['messages'] == [NEW], 'only the words new since the last request'
    assert [item['name'] for item in data['documents']] == ['glossary.md', 'data-access.md'], 'the documents are its material'
    assert [case['quote'] for case in payload['cases']] == [NEW]
    assert payload['dropped'] == [writer.DROPPED_QUOTE], 'a quote from older words is not among the words it read'
    # and the build after that, with nothing new said or given, asks nothing (a misquote leaves NEW unread, and the same
    # unread words and documents are not asked again)
    later = Runner([reply(NEW)])
    assert run_async(Writer(ledger, later, task='task-3', messages=(OPENING, SINGLE, NEW), documents=(GLOSSARY, DATA))
                     .ensure('owner', 'ws')) is None
    assert later.briefs == []


def test_a_documents_sentence_is_the_clients_material_never_a_quoted_request():
    cases, dropped = writer.read_reply(reply(GLOSSARY[1]), (OPENING,), (GLOSSARY,))
    assert cases == [] and dropped == [writer.DROPPED_QUOTE]
    assert not writer.quotable((), (GLOSSARY,)), 'documents alone give the writer nothing to quote: no request'
    assert 'documents' in writer.WRITER_INSTRUCTIONS and 'quote only messages' in writer.WRITER_INSTRUCTIONS


def test_a_record_written_before_d710_is_read_as_before_once_then_only_new_words_count():
    """A workspace whose writer record predates has no count of the messages it read: an unchanged set of words still asks
    nothing; changed words ask once as before (every message, the earlier quotes covered), and from then on only new ones."""
    ledger = Ledger()
    legacy = first_build(ledger)
    ledger.events[0]['payload'] = {key: value for key, value in legacy.items() if key != 'messages_read'}
    same = Runner([reply(SINGLE)])
    assert run_async(Writer(ledger, same, task='task-2', documents=(GLOSSARY,)).ensure('owner', 'ws')) is None
    runner = Runner([reply(NEW)])
    run_async(Writer(ledger, runner, task='task-3', messages=(OPENING, SINGLE, NEW)).ensure('owner', 'ws'))
    assert sent(runner)['messages'] == [OPENING, SINGLE, NEW] and sent(runner)['already_covered'] == [SINGLE]
    after = Runner([reply(NEW)])
    assert run_async(Writer(ledger, after, task='task-4', messages=(OPENING, SINGLE, NEW)).ensure('owner', 'ws')) is None
    assert after.briefs == []


def test_a_build_the_writer_could_not_read_leaves_its_words_for_the_next_build():
    """A final refusal (no judge, the cap, credits) read nothing, so the next build still reads those words; only the provider's
    refusal of the content is never sent again."""
    ledger = Ledger()
    run_async(Writer(ledger, Runner(['not json'])).ensure('owner', 'ws'))
    assert ledger.events[0]['payload']['dropped'] == [writer.UNUSABLE]
    # Unchanged words are not asked again; once the client says something new, the unread words go with it
    same = Runner([reply(SINGLE)])
    assert run_async(Writer(ledger, same, task='task-2').ensure('owner', 'ws')) is None and same.briefs == []
    runner = Runner([reply(SINGLE)])
    payload = run_async(Writer(ledger, runner, task='task-3', messages=(OPENING, SINGLE, NEW)).ensure('owner', 'ws'))
    assert sent(runner)['messages'] == [OPENING, SINGLE, NEW] and len(payload['cases']) == 1

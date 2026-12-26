"""A request the writer dropped once is written again, and messages past the writer's
window are never counted as read. The reviewer's scenarios H1 to H5 (`ry1-review-2/p_host.py`, `p_host_h4.py`). Offline: the host's
parts are scripted as in test_d638_client_request_writer.

What bounds the cost when the writer misquotes at every build: the messages stay unread, but a build whose unread words and
documents are those of the last request asks nothing (the digest rule), so the writer runs again only when the client said or gave
something new, as the released code did; and each request stays bounded by WRITER_CLAIMS per build and the card's testing cap.
"""
import json

from agentogami.capabilities.quality.models import digest
from agentogami.hosts import quality_client_requests as host
from agentogami.testing.db import run_async
from tests.hosts.test_d638_client_request_writer import OPENING, QUESTION, SINGLE, Runner, Writer
from tests.hosts.test_quality_diagnosis import Ledger

NEW = 'From now on every answer about revenue should give the date range it covers.'


def item(quote, question=QUESTION):
    return {'for': 'assistant', 'quote': quote, 'question': question, 'criteria': ['Gives the email.']}


def reply(*items):
    return json.dumps({'cases': list(items)})


def sent(runner):
    return json.loads(runner.briefs[-1].payload.split('\n')[1])['messages'] if runner.briefs else None


def quotes(ledger):
    return [case['quote'] for case in host.recorded_cases(ledger, 'ws')[0]]


def build_two(first):
    ledger = Ledger()
    run_async(Writer(ledger, Runner([first])).ensure('owner', 'ws'))
    runner = Runner([reply(item(SINGLE))])
    run_async(Writer(ledger, runner, task='task-2', messages=(OPENING, SINGLE, NEW)).ensure('owner', 'ws'))
    return ledger, runner


def test_h1_a_request_dropped_beside_a_kept_one_is_read_again():
    ledger, runner = build_two(reply(item('splits our lead list into those groups'), {'for': 'assistant', 'quote': SINGLE, 'criteria': ['x']}))
    assert sent(runner) == [OPENING, SINGLE, NEW] and SINGLE in quotes(ledger)


def test_h2_h3_a_misquoted_request_is_read_again():
    for wrong in (SINGLE.replace('Sometimes', 'Often'),
                  'I approve every batch before anything goes out. Sometimes we just need the first email'):
        ledger, runner = build_two(reply(item(wrong)))
        assert sent(runner) == [OPENING, SINGLE, NEW] and SINGLE in quotes(ledger), wrong


def test_a_writer_that_misquotes_asks_again_only_when_the_client_gives_something_new():
    ledger, again = Ledger(), Runner([reply(item('words the client never wrote at all'))] * 3)
    run_async(Writer(ledger, again).ensure('owner', 'ws'))
    run_async(Writer(ledger, again, task='task-2').ensure('owner', 'ws'))
    assert len(again.briefs) == 1, 'nothing new: no request'
    run_async(Writer(ledger, again, task='task-3', documents=(('rules.md', 'A new rule.'),)).ensure('owner', 'ws'))
    assert len(again.briefs) == 2, 'a new document: asked again, as the released code did'


def test_h5_requests_left_out_for_room_are_written_once_room_is_freed():
    ledger = Ledger()
    seven = ('splits our lead list into those groups', 'writes a personal first email for each person',
             'sorts the replies into interested, objection and unsubscribe', 'I approve every batch before anything goes out',
             'Sometimes we just need the first email for one named lead', 'I want an assistant that helps us',
             "Hi, I'm Dee Hollin, head of marketing")
    first = run_async(Writer(ledger, Runner([reply(*map(item, seven))])).ensure('owner', 'ws'))
    assert len(first['cases']) == 7
    three = 'Always sign as Dee Hollin at the end. Never mention prices in a first email. Write every email in British English.'
    asked = ('Always sign as Dee Hollin at the end', 'Never mention prices in a first email', 'Write every email in British English')
    run_async(Writer(ledger, Runner([reply(*map(item, asked))]), task='task-2', messages=(OPENING, SINGLE, three))
              .ensure('owner', 'ws'))
    assert quotes(ledger)[-1:] == [asked[0]]
    runner = Runner([reply(*map(item, asked))])
    retired = tuple(case['input'] for case in first['cases'][:3])
    third = Writer(ledger, runner, task='task-3', messages=(OPENING, SINGLE, three), retired=retired)
    third.gone = frozenset(digest(case) for event in ledger.events for case in event['payload'].get('cases') or ()
                           if case['input'] in retired)   # taken out on the client's own card, which asks for no new question
    run_async(third.ensure('owner', 'ws'))
    assert sent(runner) == [three] and set(asked) <= set(quotes(ledger))


def test_h4_messages_past_the_writers_window_are_not_counted_as_read():
    big = tuple(('Row %d of the export, ' % n) * 280 for n in range(5))
    ask = 'Always copy Priya on every first email we send out to a lead.'
    ledger, runner = Ledger(), Runner([reply(item('splits our lead list into those groups'))])
    payload = run_async(Writer(ledger, runner, messages=(OPENING, *big, ask)).ensure('owner', 'ws'))
    assert ask not in sent(runner) and payload['messages_read'] < len((OPENING, *big, ask))
    later = Runner([reply(item(ask))])
    run_async(Writer(ledger, later, task='task-2', messages=(OPENING, *big, ask, NEW)).ensure('owner', 'ws'))
    assert ask in sent(later) and ask in quotes(ledger)


def test_r4_while_dropped_words_stay_unread_later_builds_say_a_request_was_left_out():
    """Build 1 keeps one case and misquotes SINGLE; builds 2 and 3 with the same words ask nothing (the bound),
    and their staging receipt says the earlier request left a case out and is asked again when the client says something new."""
    ledger = Ledger()
    run_async(Writer(ledger, Runner([reply(item('splits our lead list into those groups'),
                                           item(SINGLE.replace('Sometimes', 'Often')))])).ensure('owner', 'ws'))
    for task in ('task-2', 'task-3'):
        runner = Runner([reply(item(SINGLE))])
        assert run_async(Writer(ledger, runner, task=task).ensure('owner', 'ws')) is None and runner.briefs == []
        note = host.recorded_cases(ledger, 'ws', task)[1]
        assert note is not None and 'left out 1 case' in note and 'something new' in note, note
    # once the words are read for good, no such note
    run_async(Writer(ledger, Runner([reply(item(SINGLE))]), task='task-4', messages=(OPENING, SINGLE, NEW)).ensure('owner', 'ws'))
    assert host.recorded_cases(ledger, 'ws', 'task-5')[1] is None

"""The writer's record counts the client's messages as read only when the writer really read
them, a workspace with only an old record keeps the old rule after a refusal, and the workspace's first request may fill its room.

Review probe `probe_rebuild.py`: a reply in the old shape had every case dropped, `messages_read` advanced, the next build asked
nothing and the workspace had no case at all, so `client_requests` read met over zero cases. Offline: the host's parts are scripted
as in test_d638_client_request_writer.
"""
import json

from agentogami.capabilities.quality import client_requests as writer
from agentogami.hosts import quality_client_requests as host
from agentogami.testing.db import run_async
from tests.hosts.test_d638_client_request_writer import OPENING, QUESTION, SINGLE, Runner, Writer
from tests.hosts.test_quality_diagnosis import Ledger


def reply(*cases):
    return json.dumps({'cases': list(cases)})


def asks(quote, question=QUESTION):
    return {'for': 'assistant', 'quote': quote, 'question': question, 'criteria': []}


def test_a_reply_whose_cases_are_all_dropped_for_their_shape_leaves_the_messages_unread():
    ledger = Ledger()
    payload = run_async(Writer(ledger, Runner([reply({'for': 'assistant', 'quote': SINGLE, 'question': QUESTION, 'criteria': 'not a list'})]))
                        .ensure('owner', 'ws'))
    assert payload['cases'] == [] and payload['dropped'] == [writer.DROPPED_SHAPE]
    runner = Runner([reply(asks(SINGLE))])
    # Asked again once the client says something new (unchanged words are not asked twice), with the unread ones
    again = run_async(Writer(ledger, runner, task='task-2', messages=(OPENING, SINGLE, 'One more wish: be brief always.'))
                      .ensure('owner', 'ws'))
    assert len(runner.briefs) == 1 and len(again['cases']) == 1, 'the next build reads those messages again'


def test_a_reply_whose_drops_are_about_the_words_themselves_reads_them_for_good():
    ledger = Ledger()
    # A quote too short to name a request is final for the words (a misquote no longer is: the writer's mistake)
    run_async(Writer(ledger, Runner([reply(asks('email for one'))])).ensure('owner', 'ws'))
    runner = Runner([reply(asks(SINGLE))])
    # a new document alone: read words are not asked again (unread ones would be, the documents having changed)
    assert run_async(Writer(ledger, runner, task='task-2', documents=(('x.md', 'More material.'),))
                     .ensure('owner', 'ws')) is None and runner.briefs == []


def test_a_workspace_with_only_an_old_record_keeps_the_old_rule_after_a_refusal():
    """Review 1 (8): a pre-record, then a final refusal that read nothing: the old words' digest decides, so unchanged words
    ask nothing (the refusal's words are those of the last request) instead of a re-read of every old word."""
    ledger = Ledger()
    legacy = run_async(Writer(ledger, Runner([reply(asks(SINGLE))])).ensure('owner', 'ws'))
    ledger.events[0]['payload'] = {key: value for key, value in legacy.items() if key != 'messages_read'}
    run_async(Writer(ledger, Runner(['not json']), task='task-2', messages=(OPENING, SINGLE, 'One more wish: be brief always.'))
              .ensure('owner', 'ws'))
    runner = Runner([reply(asks(SINGLE))])
    assert run_async(Writer(ledger, runner, task='task-3', messages=(OPENING, SINGLE, 'One more wish: be brief always.'))
                     .ensure('owner', 'ws')) is None
    assert runner.briefs == []


def test_the_workspaces_first_request_may_fill_its_room_and_later_ones_write_a_few():
    wishes = [f'we want wish number {n} done for us' for n in range(host.MAX_LIVE_CASES + 1)]
    said = ' '.join(wish + '.' for wish in wishes)
    ledger, runner = Ledger(), Runner([reply(*[asks(wish, f'Question {n}?') for n, wish in enumerate(wishes)])])
    payload = run_async(Writer(ledger, runner, messages=(said,)).ensure('owner', 'ws'))
    assert writer.FIRST_CASES == host.MAX_LIVE_CASES == 8
    assert len(payload['cases']) == host.MAX_LIVE_CASES and f'at most {writer.FIRST_CASES} cases' in runner.briefs[0].instructions
    assert f'at most {writer.WRITER_CASES} cases' in writer.WRITER_INSTRUCTIONS

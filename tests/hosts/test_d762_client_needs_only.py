"""The platform's case writer writes a case only from what the client asks the AGENT to do for its users.

Live run cmp-uc09-p14-c-r1: two of the platform's client-request cases could never pass. The test driver typed the upload hand-off
"I uploaded a document for my agent's knowledge. Please read it: use get_page_selection, then ingest_document with exactly that
selection." as an ordinary message (Studio marks its own hand-off, so the product never quotes it), and the writer, given only
that new message to quote, made a case of it (the agent "has no get_page_selection") and a second one whose question held
figures ("£12,480 from 336 orders") that are in none of the client's words, tied to the same upload sentence. Now:

1. a paragraph of a person's message that names one of the designer's own tools (the tools the engine recorded the designer calling
   in this design conversation) is addressed to the designer, not a need: it never reaches the writer, marked or not;
2. (amended) no figure check: a question may hold a year, a period or a quantity of its own; the bad case's cause was its quote.
"""
import json

from agentogami.capabilities.quality import client_requests as writer
from agentogami.testing.db import run_async
from tests.hosts.test_d638_client_request_writer import Runner, Writer
from tests.hosts.test_quality_diagnosis import Ledger

OPENING = ('Hi, I run the weekly sales report for our four managers at Harbourside. Every Monday I take last week\'s export and '
           'write a short summary with the total revenue and anything unusual pointed out.')
HANDOFF = ('I uploaded a document for my agent’s knowledge. Please read it: use get_page_selection, then ingest_document with '
           'exactly that selection.')   # the driver's DOC_HANDOFF, typed unmarked
FIRST_HANDOFF_SENTENCE = 'I uploaded a document for my agent’s knowledge.'
TYPED = 'Every report should open with the total revenue for the week in whole pounds.'
DESIGNER_TOOLS = frozenset({'get_page_selection', 'ingest_document', 'run_exam'})
FIGURES = ('For the weekly report, Harbour shop had revenue of £12,480 from 336 orders last week. Work out the average order '
           'value as it should be written in the report.')


class NeedsWriter(Writer):
    def __init__(self, *args, tools=DESIGNER_TOOLS, **kwargs):
        super().__init__(*args, **kwargs)
        self.tools = tools

    async def designer_tools(self, principal, wid):
        return self.tools


def reply(*cases):
    return json.dumps({'cases': [{'for': 'assistant', 'quote': quote, 'question': question, 'criteria': []} for quote, question in cases]})


def sent(runner):
    return json.loads(runner.briefs[-1].payload.split('\n')[1])


def test_a_paragraph_naming_the_designers_own_tools_is_not_the_clients_need():
    messages = (OPENING, HANDOFF, f'{TYPED}\n\n{HANDOFF}', 'Please keep the revenue_gbp column as it is in the export.')
    kept = writer.for_the_agent(messages, DESIGNER_TOOLS)
    assert kept == (OPENING, '', TYPED, messages[3]), 'one entry per message (counts them); a CSV column name is no tool'
    assert writer.for_the_agent(messages, ()) == messages, 'with no designer tool recorded, nothing is taken out'
    plain = ('Please invoke the weekly report every Monday.',)
    assert writer.for_the_agent(plain, {'invoke'}) == plain, 'a one-word tool name is an ordinary word of the client\'s'


def test_the_unmarked_hand_off_reaches_no_case_and_its_first_sentence_cannot_be_quoted():
    """The attack: the driver's unmarked hand-off as a client turn. The writer never sees it, and a reply quoting either sentence of
    it keeps no case: each is dropped as words the client did not write, and the record says so."""
    ledger = Ledger()
    runner = Runner([reply((FIRST_HANDOFF_SENTENCE, 'Please read the document I uploaded.'),
                           ('use get_page_selection, then ingest_document', 'Use get_page_selection on my upload.'),
                           (TYPED[:-1], 'Please write this week\'s summary opening.'))])
    payload = run_async(NeedsWriter(ledger, runner, messages=(OPENING, HANDOFF, TYPED)).ensure('owner', 'ws'))
    assert sent(runner)['messages'] == [OPENING, TYPED]
    assert [case['quote'] for case in payload['cases']] == [TYPED[:-1]]
    assert payload['dropped'] == [writer.DROPPED_QUOTE, writer.DROPPED_QUOTE]
    assert payload['messages_read'] == 3, 'the hand-off still counts as a message read'
    assert ledger.events[-1]['payload']['dropped'] == payload['dropped']


def test_a_question_may_hold_a_year_or_a_quantity_the_quoted_sentence_does_not():
    """as amended: no figure check. A fair question holds a period, a year or a quantity of its own (d709's studied case
    "What were net revenue and refunds for Q1 2026?"); the bad uc09 case came from a quote addressed to the designer, which
    `for_the_agent` and DESIGNER_RULE take away."""
    for question in (FIGURES, 'What were net revenue and refunds for Q1 2026?'):
        cases, dropped = writer.read_reply(reply((TYPED[:-1], question)), (OPENING, TYPED), ())
        assert dropped == [] and [case['input'] for case in cases] == [question]


def test_the_writers_instructions_say_what_is_not_a_request():
    text = writer.WRITER_INSTRUCTIONS
    assert writer.DESIGNER_RULE in text and writer.MATERIAL_RULE in text


def test_a_test_looks_wrong_finding_points_the_brain_to_the_clients_retire_card():
    """Item 3: the client takes a wrong platform case out on their own card (transition_quality_case, ApprovalAlways, reviewer role
    client; 's tests prove the card's approval retires it and the gate then reads the others). The diagnosis now says so, and
    that the brain never takes it out itself."""
    from types import SimpleNamespace
    from agentogami.hosts.quality_diagnosis import _proposal_line
    line = _proposal_line(SimpleNamespace(kind='client_question', question='Is this case one of your needs?'))
    assert line.startswith('ask the client: Is this case one of your needs?')
    assert 'transition_quality_case' in line and 'retired' in line and 'card' in line


# the host's own read of the designer's tools -----------------------------------------------------------------------------------

import pytest  # noqa: E402

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: E402,F401
from test_api import api_db, no_network  # noqa: E402,F401
from test_brain_mounting_union import _serve  # noqa: E402
from test_quality_native import configured  # noqa: E402


@pytest.mark.postgres
def test_the_designers_tools_are_the_calls_the_engine_recorded_in_this_design_conversation(brain_api_db, brain_client, tmp_path):
    from agentogami.hosts import quality_client_requests as host
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    who = _who(settings.client_id)
    wid, other = products.create(who), products.create(who)
    model = CensusTransport('anthropic', [ToolCall('get_page_selection', {}), Text('Nothing chosen yet.')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                     json={'input': HANDOFF, 'request_key': 'handoff'})
            assert started.status_code == 202, started.text
            [lease] = await kernel.runtime.claim('d762-handoff', 1)
            await kernel.runtime.execute(lease)
            reader = host.ClientRequestWriter(kernel, products)
            return await reader.designer_tools(who, wid), await reader.designer_tools(who, other)

    mine, theirs = run_async(scenario())
    assert 'get_page_selection' in mine
    assert theirs == frozenset(), "another workspace's design conversation names none of this one's calls"

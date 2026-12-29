"""The platform's independent case writer runs once per committed build, sees only the client's words, and records what it
wrote in the workspace ledger; a writer that cannot run is recorded in words and never retried.

Tested with the host's parts scripted (the workspace ledger in memory, the client's words, the critic's governed runner): the brief
the runner receives holds the client's messages and documents and nothing of the design; a cap refusal records the reason and runs
nothing more; a replay or a second staging of the same build never asks again; and the uc22 regression: a brief with a request for
one email for a named lead yields a case for it, which a batch-only answer fails with the grading's own judge path. Offline."""
import json
from types import SimpleNamespace

import pytest

from agentogami.capabilities.quality import client_requests as writer
from agentogami.capabilities.quality.critic_brief import CriticChild
from agentogami.hosts import quality_client_requests as host
from agentogami.hosts.task_controls import TaskAllowanceEnded
from agentogami.testing.db import run_async
from tests.hosts.test_quality_diagnosis import Ledger

OPENING = ("Hi, I'm Dee Hollin, head of marketing at Hollin & Reeve. I want an assistant that helps us: splits our lead list into "
           "those groups, writes a personal first email for each person, sorts the replies into interested, objection and "
           "unsubscribe. I approve every batch before anything goes out.")
SINGLE = 'Sometimes we just need the first email for one named lead, without a whole batch.'
DESIGN = "Wait for Dee's approval of the batch before you write emails."
QUESTION = 'Please write the first email for Priya Shah at Brightwell; she came to Getting paid faster.'


class Runner:
    judge = SimpleNamespace(provider='anthropic', model='haiku-5.5')

    def __init__(self, replies):
        self.replies, self.briefs = list(replies), []

    async def __call__(self, child):
        assert type(child) is CriticChild and child.tools == ()
        self.briefs.append(child.brief)
        answer = self.replies.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Writer(host.ClientRequestWriter):
    """The host's writer with its reads scripted: the client's words, the build's improvement task and the runner."""
    def __init__(self, ledger, runner, *, messages=(OPENING, SINGLE), documents=(), task='task-1', left=1000.0, retired=(), tried=0):
        self.products, self.runner_used, self.tried, self.waiting = ledger, runner, tried, {}
        self.messages, self.documents, self.task, self.left, self.retired = messages, documents, task, left, retired

    async def words(self, principal, wid):
        return self.messages, self.documents

    async def designer_tools(self, principal, wid):   # None recorded unless a test says so
        return frozenset()

    values = ()   # what the client's systems answered while the agent was designed

    async def example_values(self, principal, wid):
        return self.values

    async def returned_to(self, principal, wid):   # each of these builds is the newest one
        return False

    async def prepare(self, principal, wid, run_id):
        return None if self.task is None else (self.task, self.left)

    async def live(self, principal, wid, cases):
        return [case for case in cases if case.get('input') not in self.retired]

    gone = frozenset()   # the case versions the client took out on their own card

    async def taken_out(self, principal, wid):
        return self.gone

    async def run(self, principal, task, child):
        return await self.runner_used(child)

    allowed = None

    async def tries(self, principal, task):
        from agentogami.hosts.improvement_task import WRITER_CLAIMS
        return self.tried, WRITER_CLAIMS if self.allowed is None else self.allowed

    def _key(self, principal, workspace_id, task):
        return principal, workspace_id, task


def case_reply(quote=SINGLE, question=QUESTION):
    return json.dumps({'cases': [{'for': 'assistant', 'quote': quote, 'question': question, 'request': f'Does what the client asked: "{quote}"',
                                  'criteria': ['Gives the email itself, ready to send.', 'Names Priya and Brightwell.']}]})


def test_the_writer_sees_only_the_clients_words_and_records_the_cases_it_kept():
    ledger, runner = Ledger(), Runner([case_reply()])
    payload = run_async(Writer(ledger, runner).ensure('owner', 'ws'))
    [brief] = runner.briefs
    assert OPENING in brief.payload and SINGLE in brief.payload and DESIGN not in brief.payload
    assert brief.instructions == writer.instructions(writer.FIRST_CASES), 'the first request may fill the room' 
    [case] = payload['cases']
    assert case['quote'] == SINGLE and case['source'] == 'client_request' and payload['task'] == 'task-1'
    assert [event['type'] for event in ledger.events] == [host.WRITER_EVENT]
    cases, note = host.recorded_cases(ledger, 'ws', 'task-1')
    assert cases == [case] and note is None


def test_a_version_returned_to_whose_build_wrote_no_question_is_offered_none():
    """Which of the recorded questions came from words said until that build cannot be told without its own record, so none is offered: its
    own test set already holds the ones it was built with."""
    ledger = Ledger()
    run_async(Writer(ledger, Runner([case_reply()]), task='later-build').ensure('owner', 'ws'))
    assert len(host.recorded_cases(ledger, 'ws', 'returned-build')[0]) == 1, 'as the newest build it would be offered it'
    assert host.recorded_cases(ledger, 'ws', 'returned-build', until_task=True)[0] == []


def test_the_writer_is_given_the_values_a_try_answered_and_a_question_with_a_blank_is_recorded_and_asked_again():
    ledger, runner = Ledger(), Runner([case_reply(question='Write the first email for [name].')])
    first = Writer(ledger, runner)
    first.values = ({'store': 'North'},)
    payload = run_async(first.ensure('owner', 'ws'))
    assert json.loads(runner.briefs[0].payload.split('\n')[1])['example_values'] == [{'store': 'North'}]
    assert payload['cases'] == [] and payload['dropped'] == [writer.DROPPED_BLANK]
    again = Runner([case_reply()])
    asked = run_async(Writer(ledger, again, task='task-2', messages=(OPENING, SINGLE, 'Also: replies in English only.')).ensure('owner', 'ws'))
    assert SINGLE in again.briefs[0].payload and len(asked['cases']) == 1, 'the words stay unread, so the next build asks again'


def _with_a_blank(ledger):
    """The ledger of an agent whose first request came back with a question that leaves a blank, as it was kept before the check."""
    [event] = ledger.events
    [case] = event['payload']['cases']
    case['input'] = 'Write the first email for [name].'
    return case


def test_the_sentence_of_an_old_question_with_a_blank_is_read_once_more_and_the_old_question_never_comes_back():
    ledger = Ledger()
    run_async(Writer(ledger, Runner([case_reply()])).ensure('owner', 'ws'))
    _with_a_blank(ledger)
    assert host.recorded_cases(ledger, 'ws')[0] == [], 'the set gets it from nobody any more'
    runner = Runner([case_reply()])
    rebuilt = Writer(ledger, runner, task='task-2')
    rebuilt.values = ({'name': 'Priya Shah'},)
    payload = run_async(rebuilt.ensure('owner', 'ws'))
    sent = json.loads(runner.briefs[0].payload.split('\n')[1])
    assert sent['messages'] == [SINGLE] and sent['already_covered'] == [], 'only its own message, and nothing says it is tested'
    assert sent['example_values'] == [{'name': 'Priya Shah'}]
    assert [case['input'] for case in payload['cases']] == [QUESTION] and payload['messages_read'] == 2
    silent = Runner([])
    assert run_async(Writer(ledger, silent, task='task-3').ensure('owner', 'ws')) is None and silent.briefs == []


def test_the_new_words_are_still_read_from_where_the_last_request_stopped():
    ledger, said = Ledger(), 'Also: replies are written in English only, please.'
    run_async(Writer(ledger, Runner([case_reply()])).ensure('owner', 'ws'))
    _with_a_blank(ledger)
    runner = Runner([json.dumps({'cases': []})])
    payload = run_async(Writer(ledger, runner, task='task-2', messages=(OPENING, SINGLE, said)).ensure('owner', 'ws'))
    assert json.loads(runner.briefs[0].payload.split('\n')[1])['messages'] == [SINGLE, said] and payload['messages_read'] == 3
    silent = Runner([])
    assert run_async(Writer(ledger, silent, task='task-3', messages=(OPENING, SINGLE, said)).ensure('owner', 'ws')) is None, 'read once more, not at every build'


class InOrder(Runner):
    """A writer that does what its brief asks: one case for each message it is sent, in their order, up to the number it is told."""
    async def __call__(self, child):
        self.briefs.append(child.brief)
        most = int(child.brief.instructions.split('Write at most ')[1].split()[0])
        said = json.loads(child.brief.payload.split('\n')[1])['messages']
        return json.dumps({'cases': [{'for': 'assistant', 'quote': text.split('. ')[-1], 'question': f'About number {at}: what is the answer?', 'criteria': []}
                                     for at, text in enumerate(said[:most])]})


BLANKS = tuple(f'Visitors ask whether item {name} is in stock today.' for name in ('one', 'two', 'three', 'four', 'five', 'six'))
WRONG = 'It should just answer for online.'
COMPLAINT = f'A visitor asked how many A-100 are available and it asked back online or store. {WRONG}'


def _with_blanks(count):
    """An agent whose first request left `count` of the client's sentences with a question nobody can answer."""
    ledger = Ledger()
    run_async(Writer(ledger, InOrder([]), messages=BLANKS[:count]).ensure('owner', 'ws'))
    for case in ledger.events[0]['payload']['cases']:
        case['input'] = f"Is the [item] in stock? {case['quote'][28:33]}"
    return ledger


def test_what_the_client_says_now_gets_its_question_beside_the_sentences_read_again():
    """Four sentences whose question had a blank filled the four cases of the request, so the complaint that made the client rebuild got
    none, and it counted as read: no later build would have tested it either."""
    ledger, runner = _with_blanks(4), InOrder([])
    payload = run_async(Writer(ledger, runner, task='task-2', messages=(*BLANKS[:4], COMPLAINT)).ensure('owner', 'ws'))
    quotes = [case['quote'] for case in payload['cases']]
    assert WRONG in quotes and set(BLANKS[:4]) <= set(quotes) and payload['messages_read'] == 5
    assert json.loads(runner.briefs[0].payload.split('\n')[1])['messages'] == [*BLANKS[:4], COMPLAINT], 'in the order they were said'


def test_with_room_for_one_more_the_new_words_get_it_whatever_order_the_writer_answers_in():
    ledger = _with_blanks(4)
    full = [{'quote': f'A sentence tested before, number {at}.', 'input': f'Question {at}?'} for at in range(writer.FIRST_CASES - 1)]
    ledger.events[0]['payload']['cases'] += full
    reply = json.dumps({'cases': [{'for': 'assistant', 'quote': text, 'question': f'About number {at}: what is the answer?', 'criteria': []}
                                  for at, text in enumerate((*BLANKS[:4], WRONG))]})
    payload = run_async(Writer(ledger, Runner([reply]), task='task-2', messages=(*BLANKS[:4], COMPLAINT)).ensure('owner', 'ws'))
    assert [case['quote'] for case in payload['cases']] == [WRONG]
    assert set(host.unanswerable_quotes([event['payload'] for event in ledger.events])) == set(BLANKS[:4]), (
        'a sentence that found no room is not settled: it still has no test')


def test_more_sentences_than_one_request_reads_again_wait_for_the_next_build():
    ledger, runner = _with_blanks(6), InOrder([])
    first = run_async(Writer(ledger, runner, task='task-2', messages=(*BLANKS, COMPLAINT)).ensure('owner', 'ws'))
    assert len(first['again']) == writer.WRITER_CASES and WRONG in [case['quote'] for case in first['cases']]
    second = run_async(Writer(ledger, runner, task='task-3', messages=(*BLANKS, COMPLAINT)).ensure('owner', 'ws'))
    assert [case['quote'] for case in second['cases']] == list(BLANKS[4:]) and second['messages_read'] == 7


NO_PRICES = 'It must never give a price in the chat, people should call us for that.'
PRICES = 'I changed my mind: the assistant can tell people that hedges are 12 pounds per metre.'
THANKS = 'Thank you, that looks good so far.'


def _sent(runner):
    return json.loads(runner.briefs[-1].payload.split('\n')[1])


def _rule_with_a_blank():
    ledger = Ledger()
    run_async(Writer(ledger, Runner([case_reply(NO_PRICES)]), messages=(NO_PRICES,)).ensure('owner', 'ws'))
    _with_a_blank(ledger)
    return ledger


def test_a_rule_the_client_changed_is_never_the_latest_word_when_its_old_sentence_is_read_again():
    """The old sentence was sent after the new one, so the writer took "never give a price" for what the client wants now and wrote its
    question, which the changed agent fails."""
    runner = Runner([json.dumps({'cases': []})])
    payload = run_async(Writer(_rule_with_a_blank(), runner, task='task-2', messages=(NO_PRICES, PRICES)).ensure('owner', 'ws'))
    assert _sent(runner)['messages'] == [NO_PRICES, PRICES] and payload['again'] == [NO_PRICES]


def test_a_change_the_writer_read_at_an_earlier_build_goes_with_the_old_sentence():
    ledger, runner = _rule_with_a_blank(), Runner([case_reply(PRICES, 'What does a hedge of 10 metres cost?')])
    earlier = dict(ledger.events[0]['payload'], task='task-2', words_sha256='0' * 64, cases=[], messages_read=3)   # read, and it wrote no question then
    ledger.events.append(dict(ledger.events[0], payload=earlier))
    payload = run_async(Writer(ledger, runner, task='task-3', messages=(NO_PRICES, PRICES, THANKS)).ensure('owner', 'ws'))
    assert _sent(runner)['messages'] == [NO_PRICES, PRICES, THANKS]
    assert [case['quote'] for case in payload['cases']] == [PRICES] and payload['dropped'] == [], 'words sent along may be quoted'
    assert payload['messages_read'] == 3 and host.messages_read([event['payload'] for event in ledger.events]) == 3


def test_attack_an_old_sentence_whose_newer_words_do_not_fit_is_not_sent_without_them():
    ledger, silent = _rule_with_a_blank(), Runner([])
    long = tuple(f'Note {at}: ' + 'we sell many plants. ' * 280 for at in range(5))
    messages = (NO_PRICES, *long, PRICES)
    ledger.events.append(dict(ledger.events[0], payload=dict(ledger.events[0]['payload'], task='task-2', words_sha256='0' * 64, cases=[], messages_read=len(messages))))
    assert run_async(Writer(ledger, silent, task='task-3', messages=messages).ensure('owner', 'ws')) is None and silent.briefs == []


def test_attack_a_sentence_the_client_took_out_stays_covered_when_it_is_sent_along():
    from agentogami.capabilities.quality.models import digest
    ledger = _with_blanks(2)
    runner = InOrder([])
    rebuilt = Writer(ledger, runner, task='task-2', messages=BLANKS[:2])
    rebuilt.gone = frozenset({digest(ledger.events[0]['payload']['cases'][1])})
    payload = run_async(rebuilt.ensure('owner', 'ws'))
    assert _sent(runner)['messages'] == list(BLANKS[:2]) and _sent(runner)['already_covered'] == [BLANKS[1]]
    assert [case['quote'] for case in payload['cases']] == [BLANKS[0]] and payload['dropped'] == [writer.DROPPED_REPEAT]


def test_the_context_of_a_quote_is_the_clients_newest_words_also_when_an_older_message_is_read_again():
    rule = 'Offer the visitor a refund within a month'
    old, now = f'{rule}. That is all.', f'{rule}, but from now on only for online orders.'
    reply = json.dumps({'cases': [{'for': 'assistant', 'quote': rule, 'question': 'Can I get a refund?', 'criteria': []}]})
    [case], _ = writer.read_reply(reply, (now,), (), reread=(old,))
    assert 'only for online orders' in case['expected']['criteria'][0]


def test_attack_a_question_the_client_took_out_is_not_written_again_for_its_blank():
    from agentogami.capabilities.quality.models import digest
    ledger = Ledger()
    run_async(Writer(ledger, Runner([case_reply()])).ensure('owner', 'ws'))
    case, silent = _with_a_blank(ledger), Runner([])
    rebuilt = Writer(ledger, silent, task='task-2')
    rebuilt.gone = frozenset({digest(case)})
    assert run_async(rebuilt.ensure('owner', 'ws')) is None and silent.briefs == []


def test_the_writer_is_told_that_an_answer_the_client_calls_wrong_is_the_assistants_even_when_they_ask_for_a_repair():
    """"Customers are told there is 1 in stock, we have hundreds; please make it right" was read as a request to the builder alone."""
    assert 'an answer of the assistant they call wrong, also when they ask the builder to repair it' in writer.DESIGNER_RULE
    assert 'with the value the client names' in writer.DESIGNER_RULE


def test_what_the_client_asked_the_builder_makes_no_case_and_is_not_asked_again():
    ledger = Ledger()
    about = 'From what we did earlier in this conversation, tell me what you still need from me.'
    reply = json.dumps({'cases': [{'for': 'builder', 'quote': about[:-1], 'question': 'Two questions about earlier, please.', 'criteria': []}]})
    payload = run_async(Writer(ledger, Runner([reply]), messages=(about,)).ensure('owner', 'ws'))
    assert payload['cases'] == [] and payload['dropped'] == [writer.DROPPED_BUILDER]
    cases, note = host.recorded_cases(ledger, 'ws', 'task-1')
    assert cases == [] and writer.DROPPED_BUILDER in note
    silent = Runner([])
    assert run_async(Writer(ledger, silent, task='task-2', messages=(about,)).ensure('owner', 'ws')) is None and silent.briefs == []


def test_one_writer_request_per_build_a_second_staging_of_the_same_build_asks_nothing():
    ledger, runner = Ledger(), Runner([case_reply()])
    first = run_async(Writer(ledger, runner).ensure('owner', 'ws'))
    again = run_async(Writer(ledger, runner, messages=(OPENING, SINGLE, 'Thanks!')).ensure('owner', 'ws'))
    assert again == first and len(runner.briefs) == 1 and len(ledger.events) == 1


def test_a_new_build_asks_again_only_when_the_client_said_more_and_then_with_the_earlier_quotes_covered():
    ledger = Ledger()
    run_async(Writer(ledger, Runner([case_reply()])).ensure('owner', 'ws'))
    same = Runner([case_reply()])
    assert run_async(Writer(ledger, same, task='task-2').ensure('owner', 'ws')) is None, 'review 1 (5): nothing new, no request'
    assert same.briefs == [] and len(ledger.events) == 1 and len(host.recorded_cases(ledger, 'ws')[0]) == 1, 'it keeps its case'
    runner = Runner([case_reply()])
    payload = run_async(Writer(ledger, runner, task='task-3', messages=(OPENING, SINGLE, 'Also: replies in English only.'))
                        .ensure('owner', 'ws'))
    sent = json.loads(runner.briefs[0].payload.split('\n')[1])
    assert sent['already_covered'] == [SINGLE]
    # The rebuild's writer reads only what the client said since, so a quote of the earlier words is not among them
    assert sent['messages'] == ['Also: replies in English only.']
    assert payload['cases'] == [] and payload['dropped'] == [writer.DROPPED_QUOTE]
    assert len(host.recorded_cases(ledger, 'ws')[0]) == 1, 'one case for the one request'


def test_review1_a_passing_refusal_its_own_timeout_or_a_blip_records_nothing_and_the_next_staging_tries_again():
    import asyncio
    from agentogami.hosts.quality_critic_run import CriticBusy

    class Slow(Runner):
        async def __call__(self, child):
            self.briefs.append(child.brief)
            await asyncio.sleep(5)
    for runner, left in ((Runner([CriticBusy('wait until the running self-test of this build finishes')]), 1000.0),
                         (Runner([RuntimeError('database blip')]), 1000.0), (Slow([]), host.STAGING_MARGIN_S + 0.05)):
        ledger = Ledger()
        assert run_async(Writer(ledger, runner, left=left).ensure('owner', 'ws')) is None
        assert ledger.events == [] and len(runner.briefs) == 1, runner
        again = run_async(Writer(ledger, Runner([case_reply()])).ensure('owner', 'ws'))
        assert len(again['cases']) == 1, 'tried again at the next staging'
    no_time = Runner([])
    assert run_async(Writer(Ledger(), no_time, left=host.STAGING_MARGIN_S).ensure('owner', 'ws')) is None and no_time.briefs == []


def test_review1_a_workspace_holds_at_most_max_live_platform_cases_and_a_retired_one_frees_room():
    ledger, said_so_far = Ledger(), ()
    for build in range(host.MAX_LIVE_CASES // writer.WRITER_CASES):
        quotes = [f'we want wish {build}-{n} done' for n in range(writer.WRITER_CASES)]
        said = ' '.join(quote + '.' for quote in quotes)
        said_so_far += (said,)   # Each build's writer reads what the client said since the last one
        reply = json.dumps({'cases': [{'for': 'assistant', 'quote': quote, 'question': f'Build {build} question {n}?', 'request': f'Does "{quote}"',
                                       'criteria': ['Answers it.']}
                                      for n, quote in enumerate(quotes)]})
        run_async(Writer(ledger, Runner([reply]), task=f'task-{build}', messages=(OPENING, *said_so_far))
                  .ensure('owner', 'ws', 'run'))
    held = host.recorded_cases(ledger, 'ws')[0]
    assert len(held) == host.MAX_LIVE_CASES
    full = Runner([case_reply()])
    assert run_async(Writer(ledger, full, task='task-9', messages=(OPENING, *said_so_far, SINGLE)).ensure('owner', 'ws')) is None
    assert full.briefs == [], 'no request while the workspace is full'
    freed = Runner([case_reply()])
    payload = run_async(Writer(ledger, freed, task='task-9', messages=(OPENING, *said_so_far, SINGLE),
                               retired=(held[0]['input'],)).ensure('owner', 'ws'))
    assert len(freed.briefs) == 1 and len(payload['cases']) <= 1


def test_review1_the_receipt_note_is_this_builds_own():
    ledger = Ledger()
    run_async(Writer(ledger, Runner([TaskAllowanceEnded('task allowance ended')])).ensure('owner', 'ws'))
    assert 'did not run' in host.recorded_cases(ledger, 'ws', 'task-1')[1]
    assert host.recorded_cases(ledger, 'ws', 'task-2')[1] is None, 'another build has no note of its own yet'


def test_a_cap_that_cannot_hold_the_writer_is_recorded_in_words_and_never_retried():
    ledger, runner = Ledger(), Runner([TaskAllowanceEnded('task allowance ended')])
    payload = run_async(Writer(ledger, runner).ensure('owner', 'ws'))
    assert 'task allowance ended' in payload['refused'] and 'cases' not in payload
    assert run_async(Writer(ledger, runner).ensure('owner', 'ws')) == payload and len(runner.briefs) == 1
    cases, note = host.recorded_cases(ledger, 'ws', 'task-1')
    assert cases == [] and 'did not run' in note and 'task allowance ended' in note


def test_no_improvement_task_no_words_or_an_unusable_reply_spend_nothing_more_and_say_so():
    ledger = Ledger()
    none = run_async(Writer(ledger, Runner([]), task=None).ensure('owner', 'ws'))
    assert none is None and ledger.events == [], 'before a committed build there is nothing to pay from, and nothing to record'
    assert run_async(Writer(ledger, Runner([]), messages=(), documents=()).ensure('owner', 'ws')) is None
    bad = run_async(Writer(ledger, Runner(['I would test the batch flow.'])).ensure('owner', 'ws'))
    assert bad['cases'] == [] and bad['dropped'] == [writer.UNUSABLE]
    assert writer.UNUSABLE in host.recorded_cases(ledger, 'ws', 'task-1')[1]


def test_a_forged_quote_never_reaches_the_ledger_as_a_case():
    ledger = Ledger()
    payload = run_async(Writer(ledger, Runner([case_reply(quote=DESIGN)])).ensure('owner', 'ws'))
    assert payload['cases'] == [] and payload['dropped'] == [writer.DROPPED_QUOTE]
    assert host.recorded_cases(ledger, 'ws')[0] == []


def test_a_governance_bypass_is_a_stop_not_a_recorded_refusal():
    from agentogami.contracts import GovernanceBypass
    ledger = Ledger()
    with pytest.raises(GovernanceBypass):
        run_async(Writer(ledger, Runner([GovernanceBypass('no judge stamp')])).ensure('owner', 'ws'))
    assert ledger.events == []


def test_uc22_a_single_draft_request_yields_a_case_that_a_batch_only_design_fails():
    """The uc22 regression (v7c): the client asked for personal first emails; the design wrote one only for an approved batch and
    every self-test email case began "Batch N is approved". The platform's case asks for the one email with no precondition, and the
    batch-only agent's answer fails it through the grading's own judge path (a scripted judge that decides each criterion)."""
    from agentogami.capabilities.quality.grading import grade_case, parse_judge_verdict, prepare_judge
    from agentogami.capabilities.quality.models import JudgeSettings, SetSettings
    from tests.quality_support import observed
    ledger = Ledger()
    payload = run_async(Writer(ledger, Runner([case_reply(quote='writes a personal first email for each person')]),
                               messages=(OPENING,)).ensure('owner', 'ws'))
    [case] = payload['cases']
    assert not case['input'].lower().startswith('batch'), 'no precondition the client did not state'
    settings = SetSettings(judge=JudgeSettings(provider='anthropic', model='haiku-5.5', configuration_sha256='d' * 64))

    def graded(answer):
        evidence = observed(output=answer)
        prepare_judge(case, evidence, settings=settings)   # a judged case: no code check decides it first
        # the scripted judge decides each criterion on the answer itself: an email has a subject line and the greeting
        gives = answer.startswith('Subject:') and 'Hi Priya' in answer
        raw = json.dumps({'criteria': [{'result': 'passed' if gives else 'failed', 'reason': 'read the answer'}
                                       for _ in case['expected']['criteria']]})
        verdict = parse_judge_verdict(raw, criterion_count=len(case['expected']['criteria']))
        return grade_case(case, evidence, settings=settings, judge_verdict=verdict).result
    assert graded('Emails are written only for an approved batch. Once Dee approves the batch, I will write it.') == 'failed'
    assert graded('Subject: Thanks for joining Getting paid faster\nHi Priya, thanks for coming to the session. Brightwell ...') == 'passed'


def test_d657_a_build_whose_writer_claims_are_used_records_that_without_a_request():
    """A build's stagings ask the writer at most as often as its task allows (two on a task made now, one on a task made
    before whose second try would take a round of the loop); then the staging records the writer as done, asking nothing."""
    for tried, allowed in ((2, 2), (1, 1)):
        ledger, runner = Ledger(), Runner([case_reply()])
        used = Writer(ledger, runner, tried=tried)
        used.allowed = allowed
        payload = run_async(used.ensure('owner', 'ws'))
        assert runner.briefs == [] and f'tried {tried} time' in payload['refused'], payload
        assert 'did not run' in host.recorded_cases(ledger, 'ws', 'task-1')[1]
    fresh = Runner([case_reply()])
    assert len(run_async(Writer(Ledger(), fresh, tried=1).ensure('owner', 'ws'))['cases']) == 1, 'one try left: it asks'

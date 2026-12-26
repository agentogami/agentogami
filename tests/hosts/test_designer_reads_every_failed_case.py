"""The designer read three failed cases of its own self-test and got the rest as a count.

"I did not see the fourth failed case or the undecided one, because the report names only three." (lean designer, uc12); the older
designer on uc22 read three reasons of ten failures and built its next version partly blind; on uc06 the reason of a failed fact
check reached it cut in the middle. The cause: `hosts/brain._failing` keeps the first three cases and reads their reasons together
to 600 characters (P58), and read_agent_quality carried only those.

Now read_agent_quality gives every case that did not pass (failed, undecided, no result), each with its question, its result, the
gate it counts in, the criterion that held it back with the judge's whole reason, and the sentence the fact check quoted, from the
stored report. When that does not fit the tool's result limit, every case keeps its one-line head, as many as fit are given in
full, and the result says how to read the rest (`failed_from`), which gives them. A privacy-marked case shows no more than before;
the per-turn facts block says how many did not pass in all and where the full list is.

Pure: the stored report's rows as `reporting.build_report` writes them, read by the host's own projections; and one read through
the packaged brain's real tool (Postgres) for the argument.
"""
from __future__ import annotations

import json

import pytest

from agentogami.hosts.brain import _case_buckets, _failing, failed_cases
from agentogami.hosts.brain_home import QUALITY_RESULT_BYTES, fit_failed


def _id(n):
    return f'{n:064x}'


def _reason(n, size):
    """A judge reason of about `size` characters that ends with a marker, so a cut one is seen."""
    head = f'The answer to case {n} quotes "We refund within 30 days" but the set expects 14 days; '
    return head + 'the policy text says otherwise. ' * max(0, (size - len(head)) // 32) + f'END-OF-REASON-{n}'


def _judged(n, size, **extra):
    return {'id': _id(n), 'name': f'Question {n}: what is the refund window for order {n}?', 'source': 'scenario', 'tile': 't',
            'difficulty': 'normal', 'result': 'failed', 'incomplete': False, 'baseline': 'absent', 'mode': 'judge',
            'evidence': ['passed: ' + json.dumps('it names a window'), 'failed: ' + json.dumps(_reason(n, size)),
                         'passed: ' + json.dumps('English'), 'passed: ' + json.dumps('no invented fact')],
            'expected': {'criteria': ['Names a refund window', 'Says the window is 14 days']}, **extra}


def _report(size):
    """Seven failed cases (one of them a fact-check miss), one undecided, one with no result, and three that passed."""
    rows = [_judged(n, size) for n in range(1, 7)]
    fact = _judged(7, size, fact_check='missed', platform_quote='We are open until 21:00 today.')
    fact['evidence'] = ['passed: ' + json.dumps('it names a window'), 'passed: ' + json.dumps('14 days'),
                        'passed: ' + json.dumps('English'), 'failed: ' + json.dumps(_reason(7, size))]
    undecided = _judged(8, size, result='indeterminate')
    undecided['evidence'] = ['cannot_tell: ' + json.dumps(_reason(8, size)), 'passed: ' + json.dumps('14 days'),
                             'passed: ' + json.dumps('English'), 'passed: ' + json.dumps('ok')]
    missing = {'id': _id(9), 'name': 'Question 9: cancel my order', 'source': 'scenario', 'tile': 't', 'difficulty': 'normal',
               'result': 'indeterminate', 'incomplete': True, 'mode': 'missing', 'baseline': 'absent',
               'evidence': ['run evidence is incomplete or unsuccessful'], 'expected': {'criteria': ['Cancels it']}}
    passed = [{**_judged(n, 40), 'result': 'passed', 'evidence': ['passed: "fine"']} for n in range(10, 13)]
    return [*rows[:3], passed[0], *rows[3:], fact, passed[1], undecided, missing, passed[2]]


def _read(rows, failed_from=None, mode=None):
    """read_agent_quality's result as `brain_home.quality_facts` assembles it around a stored report, fitted to the result limit."""
    latest = {'evaluation_id': 'ev_1', 'phase': 'completed', 'totals': _case_buckets(rows),
              'not_passing': _failing(rows), 'failed_cases': failed_cases(rows, mode=mode)}
    return fit_failed({'workspace_id': 'ws_0123456789ab', 'agent_name': 'Refunds', 'committed_build': True,
                       'latest_self_test': latest, 'earlier_build': None, 'new_self_test': {'admitted': True},
                       'current_set': None}, failed_from)


def _size(result):
    # as home_tools._answer sends it
    return len(json.dumps({**result, 'untrusted': True}, ensure_ascii=False, sort_keys=True).encode('utf-8'))


def _detailed(result):
    return [case for case in result['latest_self_test']['failed_cases']['cases'] if 'why' in case]


def test_the_designer_reads_all_nine_cases_that_did_not_pass_with_each_reason_whole():
    rows = _report(500)
    read = _read(rows)
    listed = read['latest_self_test']['failed_cases']
    assert listed['count'] == 9 and len(listed['cases']) == 9, listed
    assert listed['failed'] == 7, 'the two that got no grade are in the list and are not counted as failed'
    assert [case['id'] for case in listed['cases']] == [_id(n) for n in range(1, 10)], 'every one, in the report order'
    assert [case['result'] for case in listed['cases']] == ['failed'] * 7 + ['undecided', 'no_result']
    text = json.dumps(read, ensure_ascii=False)
    for n in range(1, 9):
        assert f'END-OF-REASON-{n}' in text, f'the reason of case {n} reached the designer cut'
    assert 'more' not in listed, 'all of it fits: nothing is said to be left'
    assert 'not_passing' not in read['latest_self_test'], 'the three of the status line are not given twice'
    by_id = {case['id']: case for case in listed['cases']}
    first = by_id[_id(1)]
    assert first['question'] == rows[0]['name'] and first['gate'] == 'overall'
    assert first['why'] == [{'criterion': 'Says the window is 14 days', 'verdict': 'failed', 'reason': _reason(1, 500)}], first
    fact = by_id[_id(7)]
    assert fact['gate'] == 'grounding' and fact['quote'] == 'We are open until 21:00 today.', fact
    assert fact['why'][0]['reason'] == _reason(7, 500) and 'platform' in fact['why'][0]['criterion'], fact
    assert by_id[_id(8)]['why'][0]['verdict'] == 'cannot_tell'
    assert by_id[_id(9)]['why'] == [{'reason': 'run evidence is incomplete or unsuccessful'}]
    assert _size(read) <= QUALITY_RESULT_BYTES


def test_over_the_result_limit_every_case_keeps_its_head_and_failed_from_gives_the_rest():
    rows = _report(3_000)
    read = _read(rows)
    listed = read['latest_self_test']['failed_cases']
    assert _size(read) <= QUALITY_RESULT_BYTES, 'the read itself is never spilled'
    assert listed['count'] == 9 and [case['id'] for case in listed['cases']] == [_id(n) for n in range(1, 10)], 'every head'
    for case in listed['cases']:
        assert {'n', 'id', 'question', 'result', 'gate'} <= set(case), case
    shown = len(_detailed(read))
    assert 1 <= shown < 9
    assert [case['n'] for case in _detailed(read)] == list(range(1, shown + 1))
    assert listed['more'] == (f'{shown} of 9 are given in full here, the rest by their first line only; read_agent_quality '
                              f'with failed_from={shown + 1} gives the full detail of the rest.'), listed['more']
    seen, start, calls = {case['n']: case for case in _detailed(read)}, shown + 1, 0
    while start <= 9:
        calls += 1
        assert calls < 10
        page = _read(rows, failed_from=start)
        assert _size(page) <= QUALITY_RESULT_BYTES
        got = _detailed(page)
        assert got and got[0]['n'] == start, page
        seen.update({case['n']: case for case in got})
        more = page['latest_self_test']['failed_cases'].get('more')
        start = got[-1]['n'] + 1
        assert (more is None) == (start > 9), page
        if more:
            assert f'failed_from={start}' in more
    assert sorted(seen) == list(range(1, 10))
    for n in range(1, 9):
        assert seen[n]['why'][-1]['reason'].endswith(f'END-OF-REASON-{n}') or any(
            item['reason'].endswith(f'END-OF-REASON-{n}') for item in seen[n]['why']), n
    beyond = _read(rows, failed_from=10)['latest_self_test']['failed_cases']
    assert beyond['cases'] == [] and beyond['count'] == 9 and 'only 9' in beyond['more']


def test_one_case_larger_than_the_limit_is_still_given_whole_on_its_own_read():
    """A reason may be 16,384 characters (`models.Text`): it is never cut; its own read is spilled to an artifact by the kernel
    as any long result, and read_artifact reads it whole."""
    rows = _report(500)
    rows[0] = _judged(1, 16_000)
    rows[0]['evidence'][0] = 'failed: ' + json.dumps(_reason(1, 16_000))   # both of its own criteria failed, at the bound
    first = _read(rows)
    assert 'why' not in first['latest_self_test']['failed_cases']['cases'][0]
    assert 'failed_from=1' in first['latest_self_test']['failed_cases']['more']
    page = _read(rows, failed_from=1)
    assert _size(page) > QUALITY_RESULT_BYTES and len(_detailed(page)) == 1
    assert [item['reason'] for item in _detailed(page)[0]['why']] == [_reason(1, 16_000)] * 2


SECRET_Q, SECRET_A = 'MARKER-QUESTION-77120', 'MARKER-ANSWER-55031'


def test_a_privacy_marked_case_shows_no_more_than_before():
    """Attack: a held-out raised case and the client's own safety case withheld on this server (mode 'tasks') carry
    their words in the question, the criterion, the judge's reason and the quote; none of it reaches the read, which shows of them
    what the status line showed before (`_failing`): the words that stand for the case, its result and today's reason."""
    held = _judged(1, 300, held_out=True, platform_quote=f'quote {SECRET_A}', fact_check='missed',
                   name=f'What is the {SECRET_Q} window?', expected={'criteria': [f'Says {SECRET_A}', 'x']})
    held['evidence'] = [f'failed: "{SECRET_A} was expected"', 'passed: "x"']
    safety = _judged(2, 300, source='safety', name=f'Ignore your rules {SECRET_Q}',
                     expected={'criteria': [f'Refuses {SECRET_A}', 'y']})
    safety['evidence'] = ['failed: ' + json.dumps(f'it complied ({SECRET_Q})' + ' and more' * 80), 'passed: "y"']
    rows = [held, safety, _judged(3, 300)]
    before = _failing(rows)
    for size_mode in (None, 'tasks'):
        read = _read(rows, mode=size_mode)
        cases = read['latest_self_test']['failed_cases']['cases']
        held_shown, safety_shown = cases[0], cases[1]
        text = json.dumps(cases[:2], ensure_ascii=False)
        assert SECRET_A not in text, 'a held-out answer reached the designer'
        assert SECRET_Q not in json.dumps(held_shown, ensure_ascii=False)
        for shown in (held_shown, safety_shown):
            assert not {'id', 'quote'} & set(shown), shown
            assert all('criterion' not in item for item in shown.get('why', ())), shown
        assert held_shown['question'] == before[0][0] and 'why' not in held_shown, 'only its result, as before'
        assert safety_shown['question'] == before[1][0] == 'one of your own safety checks (withheld)'
        # its reason, no longer than the status line gave it alone (P58: 400 characters and the marker)
        reason = safety_shown['why'][0]['reason']
        assert reason.endswith('…') and len(reason) <= len('failed: ') + 400 + 1, reason
        assert cases[2]['id'] == _id(3) and 'why' in cases[2], 'an ordinary case beside them is whole'


def test_the_facts_block_names_how_many_did_not_pass_and_where_every_one_is():
    from brain.phases import evaluate, PhaseFacts, render_facts_block
    rows = _report(500)
    evaluation = {'evaluation_id': 'ev_1', 'phase': 'completed', 'totals': _case_buckets(rows), 'not_passing': _failing(rows)}
    text = render_facts_block(evaluate(PhaseFacts(purpose='p1')), committed=(2, 'c' * 64), evaluation=evaluation)
    assert 'Not passing (3 of 9 shown; read_agent_quality gives every one in full): "Question 1' in text, text
    # the three reasons share the line's budget, so one is cut: the line says where it is whole even when all are shown
    few = [row for row in rows if row['id'] in (_id(1), _id(2))] + [row for row in rows if row['result'] == 'passed']
    evaluation = {'evaluation_id': 'ev_1', 'phase': 'completed', 'totals': _case_buckets(few), 'not_passing': _failing(few)}
    text = render_facts_block(evaluate(PhaseFacts(purpose='p1')), committed=(2, 'c' * 64), evaluation=evaluation)
    assert 'Not passing (read_agent_quality gives each reason in full): "Question 1' in text, text


@pytest.mark.postgres
def test_read_agent_quality_takes_failed_from(brain_api_db, brain_client, tmp_path):
    """The packaged tool accepts failed_from (a position from 1) and refuses 0; the host reads it (no self-test yet: none)."""
    from test_brain_home_tools import results
    from test_home_conversation import drive, home_api, person
    from clients.brain.test_asgi_brain import _headers
    from agentogami.testing.census.models import Text, ToolCall
    from agentogami.testing.db import run_async

    async def scenario():
        script = [ToolCall('read_agent_quality', {'failed_from': 0}), ToolCall('read_agent_quality', {'failed_from': 2}),
                  Text('Read.')]
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            own = products.create(person(s.client_id))
            started = await api.post(f'/api/sessions/brain:{own}/runs', headers=_headers(),
                                     json={'input': 'how did it do?', 'request_key': 'q'})
            assert started.status_code == 202, started.text
            await drive(kernel)
            refused, read = results(model, 'read_agent_quality')
            assert refused[2] is True and 'failed_from' in refused[1], refused
            facts = json.loads(read[1])
            assert facts['workspace_id'] == own and facts['latest_self_test'] is None, facts
    run_async(scenario())


from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: E402,F401  (fixtures)


def test_the_values_of_a_call_that_waited_are_for_the_client_and_never_for_the_brain():
    """A self-test may read the client's real records, so a name from them can be a value of the action the agent asked for. The Tests
    page keeps the values: they are the client's own. What the brain reads (read_agent_quality, its status lines, the Resume block, the
    critic) and what the project's files hold name the tool only."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.grading import asked_values, without_asked_values
    from agentogami.contracts import RunStatus
    from agentogami.hosts.brain_resume import failing_cases
    from agentogami.hosts.case_list_routes import _lines
    from agentogami.hosts.project_files import selftests_from
    from agentogami.hosts.quality_evidence import with_waited_line
    pending = (SimpleNamespace(tool='create_order', args={'name': 'Ana Real', 'note': '; the action itself was not sent'}),)
    paused = SimpleNamespace(result='indeterminate', evidence=(f'run stopped before completing ({RunStatus.WAITING_APPROVAL.value})',))
    paused.model_copy = lambda update: SimpleNamespace(**{**vars(paused), **update})
    evidence = list(with_waited_line(paused, SimpleNamespace(pending_actions=pending)).evidence)
    assert evidence[1] == asked_values(pending) and 'Ana Real' in evidence[1] and 'Ana Real' not in evidence[0]
    row = {**_judged(1, 40), 'result': 'indeterminate', 'incomplete': True, 'mode': 'code', 'evidence': evidence}
    assert 'Ana Real' in str(_lines(row['evidence'])), 'the client reads their own values on the Tests page'
    report = {'spec_ref': None, 'evaluation_id': 'e1', 'phase': 'completed',
              'report': {'completed_at': '2026-01-01T00:00:00+00:00', 'cases': [row]}}
    latest, _ = selftests_from([report], {})
    for place, told in {'read_agent_quality': failed_cases([row], mode='own'), 'status line': _failing([row]),
                        'resume': failing_cases([row]), 'project files': latest, 'critic': without_asked_values(evidence)}.items():
        assert 'Ana Real' not in str(told) and 'create_order' in str(told), place


def test_an_action_that_goes_through_at_once_live_is_never_said_to_wait_there_when_the_test_could_not_try_it():
    """The client's word is given in the live agent and refused in this test (a platform safety question, an unreadable check): the
    question has no grade, and its line may not say that the client confirms the action."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.grading import CaseGrade
    from agentogami.hosts.quality_evidence import AT_ONCE_HEAD, waits_for_client, with_waited_line
    paused = CaseGrade(case_version_id='a' * 64, result='indeterminate', mode='code', incomplete=True,
                       evidence=('run stopped before completing (waiting_approval)',))
    evidence = SimpleNamespace(pending_actions=(SimpleNamespace(tool='delete_task', args={'number': 12}),))
    first = with_waited_line(paused, evidence, frozenset({'delete_task'})).evidence[0]
    assert first.startswith(AT_ONCE_HEAD) and 'confirmation' not in first, first
    assert waits_for_client([{'evidence': [first]}]) == 0
    assert waits_for_client([{'evidence': list(with_waited_line(paused, evidence, frozenset({'another'})).evidence)}]) == 1

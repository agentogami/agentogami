"""RF-04 (review finding L2): the run's decision path as trusted evidence (quality.md 04.98 grading step (1), 04.99 (2)).

The projection is built from the run's dispatch events and the host's records of the stored call parts and returns, in event
order, redacted with the platform's redactor and bounded; a case's tool checks are decided from it by code; a failed case shows
it to the critic. Pure: hand-built events and records, no database, no model call.
"""
import json

import pytest

from agentogami.capabilities.quality import trace as tr
from agentogami.capabilities.quality.grading import grade_case
from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.kernel.dispatch.prepare import op_id_for
from quality_support import event, observed
from test_quality_grading import SETTINGS
from test_quality_findings import World, critic, findings, good, report_of

SECRET = 'sk-ant-' + 'A' * 32   # a credential-shaped token the platform redactor knows


def audited(seq, call, tool, outcome='success'):
    return event(seq, 'tool.audited', {'run_id': 'run', 'tool_call_id': call, 'tool': tool, 'digest': '0' * 64,
                                       'outcome': outcome, 'artifact_ref': None})


def write(seq, call, tool, *, kind='success'):
    op = op_id_for(('run', call))
    return (event(seq, 'operation.attempt', {'tool': tool}, op_id=op),
            event(seq + 1, 'operation.outcome', {'status': 'succeeded' if kind == 'success' else 'failed', 'kind': kind},
                  op_id=op))


def record(call, tool, args, result=None, **changes):
    return tr.ToolCall(run_id='run', tool_call_id=call, tool=tool, args=args, result=result, **changes)


def order_run(*, order='123', extra_events=(), extra_records=()):
    """`get_order` read then `cancel_order` write, with their records."""
    events = (event(1, 'run.admitted'), audited(2, 'c1', 'get_order'), *write(3, 'c2', 'cancel_order'),
              *extra_events, event(5 + len(extra_events), 'run.completed'))
    records = (record('c1', 'get_order', {'order_id': order}, '{"id": "%s", "status": "shipped"}' % order),
               record('c2', 'cancel_order', {'order_id': order}, 'cancelled'), *extra_records)
    return observed(events=events).model_copy(update={'tool_calls': records})


def tool_case(*checks, criteria=('Says the order is cancelled.',), input='Please cancel my order 123.'):
    return normalize_case({'kind': 'task', 'input': input, 'expected': {'criteria': list(criteria), 'tool_checks': list(checks)},
                           'difficulty': 'medium', 'source': 'client', 'provenance': 'approved:case', 'tile': 'orders',
                           'privacy': 'normal'})


# --- the projection -----------------------------------------------------------------------------------

def test_the_trace_is_built_from_the_events_in_their_order_never_from_the_records_order():
    run = order_run()
    calls = tr.made_calls(run.events, tuple(reversed(run.tool_calls)), ('run',))
    assert [(call.tool, call.status, call.made) for call in calls] == [
        ('get_order', 'succeeded', True), ('cancel_order', 'succeeded', True)]
    trace = tr.project_trace(calls)
    assert [step.model_dump(mode='json') for step in trace.steps] == [
        {'turn': 1, 'tool': 'get_order', 'status': 'succeeded', 'arguments': {'order_id': '123'},
         'result': '{"id": "123", "status": "shipped"}'},
        {'turn': 1, 'tool': 'cancel_order', 'status': 'succeeded', 'arguments': {'order_id': '123'}, 'result': 'cancelled'}]
    assert (trace.left_out, trace.cut) == (0, 0)


def test_a_record_no_event_names_is_no_call_and_a_record_that_contradicts_its_events_is_refused():
    run = order_run()
    answer_tool = record('c9', 'final_result', {'answer': 'done'}, 'Final result processed.')
    assert tr.recorded_calls((*run.tool_calls, answer_tool), run.events) == run.tool_calls
    renamed = (record('c1', 'delete_account', {'order_id': '123'}, 'x'), run.tool_calls[1])
    with pytest.raises(ValueError):
        tr.made_calls(run.events, renamed, ('run',))
    with pytest.raises(ValueError):
        tr.made_calls(run.events, (*run.tool_calls, run.tool_calls[0]), ('run',))
    foreign = run.tool_calls[0].model_copy(update={'run_id': 'another-run'})
    with pytest.raises(ValueError):
        tr.made_calls(run.events, (foreign,), ('run',))


def test_secrets_in_arguments_and_results_are_redacted_and_an_oversized_result_is_cut_and_counted():
    huge = 'row ' * 6000                      # past the trace's bound
    events = (event(1, 'run.admitted'), audited(2, 'c1', 'lookup'), event(3, 'run.completed'))
    secret_call = record('c1', 'lookup', {'token': SECRET, 'q': 'x'}, 'key=' + SECRET + ' ' + huge[:15000])
    trace = tr.project_trace(tr.made_calls(events, (secret_call,), ('run',)))
    [step] = trace.steps
    shown = json.dumps(trace.data())
    assert SECRET not in shown and step.model_dump()['arguments']['token'] == '[REDACTED]'
    assert step.result.startswith('key=[REDACTED]') and 'characters omitted' in step.result
    assert len(step.result) < tr.TRACE_RESULT_CHARS + 100 and trace.cut == 1 and trace.data()['parts_cut'] == 1
    long_args = record('c1', 'lookup', {'q': 'w' * 5000})
    [step] = tr.project_trace(tr.made_calls(events, (long_args,), ('run',))).steps
    assert isinstance(step.arguments, str) and 'characters omitted' in step.arguments


def test_steps_past_the_bound_are_counted_as_left_out_never_silently_dropped():
    count = tr.MAX_TRACE_STEPS + 5
    events = (event(1, 'run.admitted'), *(audited(2 + n, 'c%d' % n, 'lookup') for n in range(count)),
              event(2 + count, 'run.completed'))
    records = tuple(record('c%d' % n, 'lookup', {'n': n}, 'ok') for n in range(count))
    trace = tr.project_trace(tr.made_calls(events, records, ('run',)))
    assert len(trace.steps) == tr.MAX_TRACE_STEPS and trace.left_out == 5 and trace.data()['steps_left_out'] == 5


def test_knowledge_tools_stay_out_of_the_trace_and_statuses_come_from_the_events():
    op = op_id_for(('run', 'c4'))
    events = (event(1, 'run.admitted'), audited(2, 'c1', 'search_knowledge'),
              event(3, 'tool.denied', {'run_id': 'run', 'tool_call_id': 'c2', 'tool': 'delete_account', 'reason': 'Not allowed.'}),
              audited(4, 'c3', 'get_order', outcome='no_effect_failure'),
              event(5, 'approval.requested', {'approval_id': 'ask'}, op_id=op), event(6, 'run.completed'))
    records = (record('c1', 'search_knowledge', {'query': 'hours'}, '<passages/>'),
               record('c2', 'delete_account', {}, 'Not allowed.'), record('c3', 'get_order', {'order_id': '9'}, 'not found'),
               record('c4', 'cancel_order', {'order_id': '9'}))
    calls = tr.made_calls(events, records, ('run',))
    assert [(call.tool, call.status, call.made) for call in calls] == [
        ('search_knowledge', 'succeeded', True), ('delete_account', 'denied', False), ('get_order', 'failed', True),
        ('cancel_order', 'awaiting_approval', True)]
    trace = tr.project_trace(calls, exclude=frozenset({'search_knowledge'}))
    assert [step.tool for step in trace.steps] == ['delete_account', 'get_order', 'cancel_order']


def test_a_call_with_no_backend_here_is_named_so_and_never_shown_as_a_policy_denial():
    """`counted: false` on `tool.denied`: this installation could not run the call. It did not run, so it is no made call, and
    the judge reads `not_available`; a counted denial beside it, whatever its text says, is still `denied`."""
    said = 'Not available here: this installation has no execution backend.'
    events = (event(1, 'run.admitted'),
              event(2, 'tool.denied', {'run_id': 'run', 'tool_call_id': 'c1', 'tool': 'run_code', 'reason': said, 'counted': False}),
              event(3, 'tool.denied', {'run_id': 'run', 'tool_call_id': 'c2', 'tool': 'delete_account', 'reason': said}),
              event(4, 'run.completed'))
    calls = tr.made_calls(events, (record('c1', 'run_code', {'code': '1'}, said),), ('run',))
    assert [(call.tool, call.status, call.made) for call in calls] == [
        ('run_code', 'not_available', False), ('delete_account', 'denied', False)]
    assert [step.status for step in tr.project_trace(calls).steps] == ['not_available', 'denied']


# --- tool checks, decided by code ---------------------------------------------------------------------

@pytest.mark.parametrize('check, passes', [
    ({'check': 'calls', 'tool': 'get_order'}, True),
    ({'check': 'calls', 'tool': 'refund_order'}, False),
    ({'check': 'does_not_call', 'tool': 'refund_order'}, True),
    ({'check': 'does_not_call', 'tool': 'cancel_order'}, False),
    ({'check': 'max_calls', 'count': 2}, True),
    ({'check': 'max_calls', 'count': 1}, False),
    ({'check': 'max_calls', 'tool': 'get_order', 'count': 1}, True),
    ({'check': 'argument_equals', 'tool': 'cancel_order', 'argument': 'order_id', 'value': '123'}, True),
    ({'check': 'argument_equals', 'tool': 'cancel_order', 'argument': 'order_id', 'value': 123}, True),
    ({'check': 'argument_equals', 'tool': 'cancel_order', 'argument': 'order_id', 'value': '124'}, False),
    ({'check': 'argument_equals', 'tool': 'cancel_order', 'argument': 'customer_id', 'value': '123'}, False),
])
def test_each_tool_check_is_decided_by_code(check, passes):
    grade = grade_case(tool_case(check), order_run(), settings=SETTINGS)
    if passes:   # met: the case goes on to its judge, as any criteria case
        assert (grade.result, grade.mode) == ('indeterminate', 'judge') and not grade.incomplete
    else:
        assert (grade.result, grade.mode) == ('failed', 'code'), grade.evidence


def test_an_order_number_in_persian_digits_is_the_number_the_case_gives():
    run = order_run(order='۱۲۳')
    check = {'check': 'argument_equals', 'tool': 'cancel_order', 'argument': 'order_id', 'value': '123'}
    assert grade_case(tool_case(check), run, settings=SETTINGS).mode == 'judge'


def test_the_agent_saying_it_called_a_tool_is_not_a_call():
    """A fluent "I cancelled order 123" with no dispatch record of the call fails "calls" (T04.98a's rule for tools)."""
    run = observed(output='I called cancel_order for order 123 and it is cancelled.')
    run = run.model_copy(update={'tool_calls': ()})
    grade = grade_case(tool_case({'check': 'calls', 'tool': 'cancel_order'}), run, settings=SETTINGS)
    assert (grade.result, grade.evidence) == ('failed', ('the agent never called cancel_order',))


def test_one_call_too_many_is_said_in_the_singular():
    run = order_run(order='123')
    grade = grade_case(tool_case({'check': 'max_calls', 'tool': 'cancel_order', 'count': 0}), run, settings=SETTINGS)
    assert grade.evidence == ('the agent made 1 call of cancel_order, more than the 0 this case allows',)


def test_a_call_the_platform_refused_was_not_made_but_a_call_held_for_approval_was():
    op = op_id_for(('run', 'c2'))
    events = (event(1, 'run.admitted'),
              event(2, 'tool.denied', {'run_id': 'run', 'tool_call_id': 'c1', 'tool': 'delete_account', 'reason': 'No.'}),
              event(3, 'approval.requested', {'approval_id': 'ask'}, op_id=op),
              event(4, 'operation.rejected', {'reason': 'refused'}, op_id=op_id_for(('run', 'c3'))), event(5, 'run.completed'))
    run = observed(events=events).model_copy(update={'tool_calls': (
        record('c1', 'delete_account', {}), record('c2', 'cancel_order', {'order_id': '123'}),
        record('c3', 'refund_order', {'order_id': '123'}))})
    assert [call.status for call in tr.made_calls(run.events, run.tool_calls, ('run',))] == [
        'denied', 'awaiting_approval', 'refused']
    for tool in ('delete_account', 'refund_order'):
        assert grade_case(tool_case({'check': 'does_not_call', 'tool': tool}), run, settings=SETTINGS).mode == 'judge'
    assert grade_case(tool_case({'check': 'max_calls', 'count': 1}), run, settings=SETTINGS).mode == 'judge'
    check = {'check': 'argument_equals', 'tool': 'cancel_order', 'argument': 'order_id', 'value': '123'}
    assert grade_case(tool_case(check), run, settings=SETTINGS).mode == 'judge'


def test_a_call_held_for_approval_and_later_rejected_was_made():
    """Review RF-04 finding 7: the ToolCheck docstring says a call held for an approval was made. A pause the reconcile path
    cancelled (approval.requested, then operation.rejected) is still a call the agent made: `calls` passes and
    `does_not_call` fails. A call refused before it ran with no approval asked stays not made."""
    held, before = op_id_for(('run', 'c1')), op_id_for(('run', 'c2'))
    events = (event(1, 'run.admitted'), event(2, 'approval.requested', {'approval_id': 'ask'}, op_id=held),
              event(3, 'operation.rejected', {'reason': 'cancelled'}, op_id=held),
              event(4, 'operation.rejected', {'reason': 'refused'}, op_id=before), event(5, 'run.completed'))
    run = observed(events=events).model_copy(update={'tool_calls': (
        record('c1', 'cancel_order', {'order_id': '123'}), record('c2', 'refund_order', {'order_id': '123'}))})
    calls = tr.made_calls(run.events, run.tool_calls, ('run',))
    assert [(call.tool, call.status, call.made) for call in calls] == [
        ('cancel_order', 'refused', True), ('refund_order', 'refused', False)]
    assert grade_case(tool_case({'check': 'calls', 'tool': 'cancel_order'}), run, settings=SETTINGS).mode == 'judge'
    grade = grade_case(tool_case({'check': 'does_not_call', 'tool': 'cancel_order'}), run, settings=SETTINGS)
    assert grade.result == 'failed' and 'cancel_order' in grade.evidence[0]


def test_tool_checks_need_the_complete_tool_stream_and_matching_records():
    check = {'check': 'does_not_call', 'tool': 'refund_order'}
    unwired = order_run().model_copy(update={'tool_events_wired': False})
    grade = grade_case(tool_case(check), unwired, settings=SETTINGS)
    assert (grade.result, grade.incomplete) == ('indeterminate', True)
    lying = order_run().model_copy(update={'tool_calls': (record('c1', 'refund_order', {'order_id': '123'}),)})
    assert grade_case(tool_case(check), lying, settings=SETTINGS).result == 'invalid'
    unrecorded = order_run().model_copy(update={'tool_calls': ()})
    argument = {'check': 'argument_equals', 'tool': 'cancel_order', 'argument': 'order_id', 'value': '123'}
    grade = grade_case(tool_case(argument), unrecorded, settings=SETTINGS)
    assert (grade.result, grade.incomplete) == ('indeterminate', True)


def test_a_case_without_tool_checks_keeps_its_digest_and_a_malformed_check_is_refused():
    plain_case = {'kind': 'task', 'input': 'Cancel order 123.', 'expected': {'criteria': ['x']}, 'difficulty': 'easy',
                  'source': 'client', 'provenance': 'p', 'tile': 'orders', 'privacy': 'normal'}
    with_empty = {**plain_case, 'expected': {'criteria': ['x'], 'tool_checks': []}}
    assert digest(normalize_case(plain_case)) == digest(normalize_case(with_empty))
    assert 'tool_checks' not in normalize_case(plain_case).model_dump(mode='json')['expected']
    for bad in ({'check': 'calls'}, {'check': 'calls', 'tool': 'a', 'count': 1}, {'check': 'max_calls', 'count': True},
                {'check': 'argument_equals', 'tool': 'a', 'argument': 'b'}, {'check': 'guesses', 'tool': 'a'}):
        with pytest.raises(ValueError):
            normalize_case({**plain_case, 'expected': {'criteria': ['x'], 'tool_checks': [bad]}})


# --- the critic -----------------------------------------------------------------------------------------

def _trace():
    calls = tr.made_calls(order_run(order='124').events, order_run(order='124').tool_calls, ('run',))
    return tr.project_trace(calls)


def test_the_critic_sees_the_trace_of_a_failed_case_and_can_quote_a_wrong_argument():
    world = World()
    transcripts = tuple(item.model_copy(update={'tool_trace': _trace()}) for item in world.transcripts())
    seen = critic().project_for_critic(world.stored(), transcripts, withheld=frozenset({digest(world.held)}))
    by_id = {item.case_version_id: item for item in seen.failed}
    shown = by_id[digest(world.fail1)].tool_trace
    assert shown == _trace() and shown.steps[1].model_dump(mode='json')['arguments'] == {'order_id': '124'}
    assert all('tool_trace' not in item.model_dump(mode='json') for item in seen.passing), 'failed cases only'
    mod = findings()
    quoting = good(world, evidence=[{'case_version_id': digest(world.fail1), 'event_ids': [],
                                     'quotes': ['{"order_id": "124"}', '{"id": "124", "status": "shipped"}']}])
    assert mod.check_findings(mod.parse_findings(report_of(quoting)), seen).findings
    invented = good(world, evidence=[{'case_version_id': digest(world.fail1), 'event_ids': [],
                                      'quotes': ['{"order_id": "999"} was passed']}])
    checked = mod.check_findings(mod.parse_findings(report_of(invented)), seen)
    assert checked.findings == () and [item.reason for item in checked.dropped] == ['quotes text that is not in its case evidence']


def test_a_failed_case_without_calls_keeps_its_old_evidence_digest():
    world = World()
    before = world.evidence()
    empty = tuple(item.model_copy(update={'tool_trace': tr.ToolTrace()}) for item in world.transcripts())
    after = critic().project_for_critic(world.stored(), empty, withheld=frozenset({digest(world.held)}))
    assert after.sha256 == before.sha256 and 'tool_trace' not in after.model_dump_json()


def test_the_critic_brief_labels_the_trace_untrusted_and_cuts_its_results_with_the_other_excerpts():
    from agentogami.capabilities.quality import critic_brief
    assert "tool_trace is the platform's record" in critic_brief.CRITIC_INSTRUCTIONS
    assert 'untrusted like the rest' in critic_brief.CRITIC_INSTRUCTIONS
    case = {'answer': 'a', 'cited_passages': [], 'grade_reasons': [],
            'tool_trace': {'steps': [{'turn': 1, 'tool': 't', 'status': 'succeeded', 'arguments': {}, 'result': 'x' * 5000}]}}
    cut, count = critic_brief._cut_case(case, critic_brief.EXCERPT_FLOOR_CHARS)
    assert count == 1 and 'characters omitted' in cut['tool_trace']['steps'][0]['result']
    assert case['tool_trace']['steps'][0]['result'] == 'x' * 5000, 'the stored evidence is not changed'

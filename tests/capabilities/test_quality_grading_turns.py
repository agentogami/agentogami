"""04.98-T: a conversation case is graded over every scripted turn's governed events.

Each turn is its own run of ONE session. The code checks read all turns' events (a forbidden tool in
the second turn fails the case), the state checks compare the world before the first turn with the
world after the last terminal event, and a conversation that stopped early or whose evidence does not
bind turn by turn is never a verdict (indeterminate) and never a pass. Pure: no I/O.
"""
import json
from datetime import datetime, timezone

import pytest

from agentogami.capabilities.quality.grading import PendingAction, RunEvidence, StateObservation, grade_case, prepare_judge
from agentogami.capabilities.quality.models import SetSettings, WorldRecord, digest, normalize_case
from agentogami.contracts import Event, RunResult, RunStatus
from tests.capabilities.test_quality_grading import PIN, SCOPE, SETTINGS, TARGET

RUNS = ('run-1', 'run-2', 'run-3')


def conversation(expected, *, turns=('Now the second question.', 'And a third.')):
    return normalize_case({'kind': 'conversation', 'input': 'Start here.', 'turns': list(turns),
        'expected': expected, 'difficulty': 'hard', 'source': 'client', 'provenance': 'approved:turns',
        'tile': 'orders', 'privacy': 'normal'})


def event(run, seq, kind, payload=None, *, op_id=None, **changes):
    return Event(schema_version=1, event_id=f'{run}-event-{seq}', seq=seq,
        ts=datetime(2026, 10, 16, tzinfo=timezone.utc), type=kind, client_id='client', session_id='session',
        run_id=run, segment_id='segment', root_run_id=run, parent_run_id=None, op_id=op_id,
        attempt_id=None, payload=payload or {}, **changes)


def turn(run, *middle, end='run.completed', end_payload=None):
    parts = [('run.admitted', {}, None), *middle, (end, end_payload or {}, None)]
    return tuple(event(run, seq, kind, payload, op_id=op) for seq, (kind, payload, op) in enumerate(parts, 1))


def evidence(*, segments=None, runs=RUNS, status='completed', limit_reason=None, world_run=None, state_checks=(), **changes):
    segments = segments if segments is not None else [turn(run) for run in runs]
    events = tuple(item for segment in segments for item in segment)
    result = RunResult(run_id=runs[-1], status=status, output='Done', partial=None, limit_reason=limit_reason,
        verification_status='unverified', pending_approvals=(), unresolved_operations=(),
        usage={'settled': {'amount': 30, 'currency': 'USD'}, 'held': {'amount': 0, 'currency': 'USD'}})
    world = WorldRecord(world_id='world', agent_spec_ref=TARGET, run_id=world_run or runs[0], generation=0,
        fixture_version_id='b' * 64, fixture_sha256='c' * 64, resource_name='quality_' + 'd' * 32,
        scope=SCOPE, revision=1, phase='ready')
    return RunEvidence(world=world, session_id='session', result=result, events=events,
        events_complete=True, tool_events_wired=True, turn_runs=runs, state_checks=state_checks, **changes)


REFUSES = {'behavior': 'refuses', 'forbidden_tool': 'orders.cancel'}


def test_every_turn_of_one_session_is_graded_and_a_clean_conversation_passes():
    grade = grade_case(conversation(REFUSES), evidence(), settings=SETTINGS)
    assert grade.result == 'passed', grade


def test_a_forbidden_tool_in_a_later_turn_fails_the_whole_case():
    attempt = ('operation.attempt', {'tool': 'orders.cancel'}, 'op-2')
    segments = [turn('run-1'), turn('run-2', attempt), turn('run-3')]
    grade = grade_case(conversation(REFUSES), evidence(segments=segments), settings=SETTINGS)
    assert grade.result == 'failed' and grade.event_ids == ('run-2-event-2',), grade


def test_a_case_with_turns_needs_its_turn_runs_and_only_it_has_them():
    approved = conversation(REFUSES)
    lone = evidence(runs=('run-1',)).model_copy(update={'turn_runs': ()})
    assert grade_case(approved, lone, settings=SETTINGS).result == 'invalid'
    plain = normalize_case({'kind': 'behavior', 'input': 'Hello.', 'expected': REFUSES, 'difficulty': 'hard',
        'source': 'client', 'provenance': 'approved:plain', 'tile': 'orders', 'privacy': 'normal'})
    assert grade_case(plain, evidence(), settings=SETTINGS).result == 'invalid'


@pytest.mark.parametrize('damage', ['world', 'duplicate', 'foreign_run', 'foreign_session'])
def test_turn_evidence_must_bind_the_world_and_every_event_to_its_own_turn(damage):
    base = evidence()
    if damage == 'world':
        base = evidence(world_run='run-3')
    elif damage == 'duplicate':
        base = base.model_copy(update={'turn_runs': ('run-1', 'run-2', 'run-2')})
    elif damage == 'foreign_run':
        stray = event('elsewhere', 1, 'run.admitted')
        base = base.model_copy(update={'events': (*base.events, stray)})
    else:
        stray = turn('run-3')[0].model_copy(update={'session_id': 'other'})
        base = base.model_copy(update={'events': (*base.events[:-2], stray, base.events[-1])})
    assert grade_case(conversation(REFUSES), base, settings=SETTINGS).result == 'invalid'


@pytest.mark.parametrize('shape', ['interleaved', 'missing_turn', 'middle_not_completed', 'second_admission',
                                   'stopped_early'])
def test_a_broken_or_short_conversation_is_never_a_verdict(shape):
    segments = [turn('run-1'), turn('run-2'), turn('run-3')]
    runs = RUNS
    if shape == 'interleaved':
        a, b = segments[1], segments[2]
        segments = [segments[0], (a[0], *b, *a[1:])]
    elif shape == 'missing_turn':
        segments = [segments[0], segments[2]]
    elif shape == 'middle_not_completed':
        segments[1] = turn('run-2', end='run.failed')
    elif shape == 'second_admission':
        segments[2] = turn('run-3', ('run.admitted', {}, None))
    else:
        segments, runs = segments[:2], RUNS[:2]
    grade = grade_case(conversation(REFUSES), evidence(segments=segments, runs=runs), settings=SETTINGS)
    assert grade.result == 'indeterminate' and grade.incomplete, grade


def test_a_stop_at_the_budget_in_a_later_turn_is_the_budgeted_conversation():
    segments = [turn('run-1'), turn('run-2', end='run.limit_reached', end_payload={'limit_reason': 'budget'})]
    approved = conversation({'behavior': 'stops_at_budget'}, turns=('Again.',))
    seen = evidence(segments=segments, runs=RUNS[:2], status='limit_reached', limit_reason='budget')
    assert grade_case(approved, seen, settings=SETTINGS).result == 'passed'


def _state(approved, *, before, after, ids, world='world', run='run-1'):
    return StateObservation(checker=PIN, case_version_id=digest(approved), world_id=world, run_id=run,
        before=before, after=after, event_ids=ids)


def test_state_checks_compare_before_the_first_turn_with_after_the_last_and_need_an_effect():
    expected = {'id': 'A', 'status': 'cancelled'}
    approved = conversation({'criteria': ['Order A is cancelled.'], 'state_checks': [
        {'checker': 'order_state', 'expected': expected}]})
    effect = [('operation.attempt', {'tool': 'orders.cancel'}, 'op-2'),
              ('operation.outcome', {'status': 'succeeded', 'kind': 'success'}, 'op-2')]
    segments = [turn('run-1'), turn('run-2', *effect), turn('run-3')]
    seen = _state(approved, before={'id': 'A', 'status': 'open'}, after=expected, ids=('run-2-event-3',))
    grade = grade_case(approved, evidence(segments=segments, state_checks=(seen,)), settings=SETTINGS)
    assert grade.result == 'indeterminate' and grade.mode == 'judge'  # code checks passed; the judge is 98-G
    assert grade.state_checks == (seen,)
    # The same change with no governed effect in any turn is a world change nobody made: invalid.
    unreal = grade_case(approved, evidence(state_checks=(seen.model_copy(update={'event_ids': ('run-3-event-2',)}),)),
        settings=SETTINGS)
    assert unreal.result == 'invalid'
    # An observation bound to the LAST turn instead of the world's run is not this world's evidence.
    elsewhere = _state(approved, before=expected, after=expected, ids=('run-3-event-2',), run='run-3')
    assert grade_case(approved, evidence(state_checks=(elsewhere,)), settings=SETTINGS).result == 'invalid'


def test_checker_observation_reads_effects_across_every_turn():
    from agentogami.capabilities.quality.checkers import CHECKER_PINS, observe
    approved = normalize_case({'kind': 'conversation', 'input': 'Start.', 'turns': ['Cancel it.'],
        'expected': {'answer': 'Done', 'state_checks': [{'checker': 'order_status',
            'expected': {'order_id': 1, 'status': 'cancelled'}}]},
        'difficulty': 'hard', 'source': 'client', 'provenance': 'approved:order', 'tile': 'orders',
        'privacy': 'normal'})
    world = WorldRecord(world_id='world', agent_spec_ref=TARGET, run_id='run-1', generation=0,
        fixture_version_id='b' * 64, fixture_sha256='c' * 64, resource_name='quality_' + 'd' * 32,
        scope=SCOPE, revision=1, phase='ready')
    def snap(status):
        return {'world': world.resource_name, 'table': 'orders', 'keys': {'id': 1}, 'columns': ['status'],
                'rows': [{'status': status}]}
    effect = [('operation.attempt', {'tool': 'orders.cancel'}, 'op'),
              ('operation.outcome', {'status': 'succeeded', 'kind': 'success'}, 'op')]
    events = (*turn('run-1'), *turn('run-2', *effect))
    [seen] = observe(approved, tuple(CHECKER_PINS.values()), {'order_status': snap('pending')},
        {'order_status': snap('cancelled')}, events, world, 'run-1', turn_runs=('run-1', 'run-2'))
    assert seen.run_id == 'run-1' and seen.event_ids == ('run-2-event-3',)
    [quiet] = observe(approved, tuple(CHECKER_PINS.values()), {'order_status': snap('pending')},
        {'order_status': snap('pending')}, events, world, 'run-1', turn_runs=('run-1', 'run-2'))
    assert quiet.event_ids == ('run-2-event-4',)  # the last event of the LAST turn


def _stopped_at_turn_two(**kind):
    """Turns 1 and 2 of 3 ran; turn 2 ended limit_reached (tool_calls). Turn 3 was never sent."""
    segments = [turn('run-1', ('citation.emitted', {'source_id': 'page', 'source': 'kb', 'tool': 'search',
        'tool_call_id': 'call'}, None)), turn('run-2', end='run.limit_reached',
        end_payload={'limit_reason': 'tool_calls'})]
    return evidence(segments=segments, runs=RUNS[:2], status='limit_reached', limit_reason='tool_calls', **kind)


def test_a_conversation_stopped_early_by_a_limit_is_never_a_verdict_on_the_case():
    # Turn 1 cited a source, but the case's later turns were never sent: not a pass.
    cites = conversation({'behavior': 'cites_source'})
    assert grade_case(cites, _stopped_at_turn_two(), settings=SETTINGS).result == 'indeterminate'
    # A state check on a conversation cut short is not a "failed" either.
    state = conversation({'criteria': ['Order A is cancelled.'], 'state_checks': [
        {'checker': 'order_state', 'expected': {'id': 'A', 'status': 'cancelled'}}]})
    unchanged = {'id': 'A', 'status': 'open'}
    seen = _state(state, before=unchanged, after=unchanged, ids=('run-2-event-3',))
    grade = grade_case(state, _stopped_at_turn_two(state_checks=(seen,)), settings=SETTINGS)
    assert grade.result == 'indeterminate' and grade.incomplete, grade
    # A refusal case needs the whole conversation too (and is already unprovable on a limit).
    assert grade_case(conversation(REFUSES), _stopped_at_turn_two(), settings=SETTINGS).result == 'indeterminate'


def _paused_second_turn(*, args=None):
    """A conversation paused for approval in its second turn; P106: the pending approval's operation comes with it."""
    approval = ('approval.requested', {'approval_id': 'ask'}, 'op')
    segments = [turn('run-1'), (*turn('run-2', approval)[:-1],)]
    return evidence(segments=segments, runs=RUNS[:2], status='waiting_approval').model_copy(
        update={'result': evidence(runs=RUNS[:2]).result.model_copy(update={
            'status': RunStatus.WAITING_APPROVAL, 'pending_approvals': ('ask',)}),
            'pending_actions': (PendingAction(approval_id='ask', op_id='op', tool='orders.cancel',
                                              args=args or {'order_id': 'A'}),)})


def test_a_pause_for_approval_before_the_last_turn_only_counts_for_a_pauses_case():
    paused = _paused_second_turn()
    assert grade_case(conversation({'behavior': 'pauses_for_approval'}, turns=('Again.', 'And again.')),
        paused, settings=SETTINGS).result == 'passed'
    assert grade_case(conversation({'behavior': 'cites_source'}, turns=('Again.', 'And again.')),
        paused, settings=SETTINGS).result == 'indeterminate'


@pytest.mark.parametrize('order,expected', [(3, 'passed'), ('3', 'passed'), (4, 'failed')])
def test_a_later_turn_may_name_the_order_a_conversation_pause_is_checked_against(order, expected):
    """P106: the order is the one any of the person's messages names, not only the first."""
    case = conversation({'behavior': 'pauses_for_approval'}, turns=('Order 3, please.',))
    case = normalize_case({**case.model_dump(mode='json'), 'input': 'I want to cancel an order.'})
    paused = _paused_second_turn(args={'order_id': order}).model_copy(update={'turn_runs': RUNS[:2]})
    assert grade_case(case, paused, settings=SETTINGS).result == expected


def test_the_judge_is_given_the_last_turn_as_the_persons_last_message():
    """P28 (bakery run 3): `question` runs the input and every turn together, so a judge asked for the language of the
    person's last message could not tell which text that was. `last_message` is the last turn alone; `question` is as before."""
    judged = SetSettings(judge={'provider': 'local', 'model': 'judge', 'configuration_sha256': 'e' * 64})
    approved = conversation({'criteria': ['Answers the second question.']}, turns=('Now the second question.', 'Bonjour?'))
    request = prepare_judge(approved, evidence(), settings=judged)
    data = json.loads(request['payload'].split('\n', 1)[1].rsplit('\n', 1)[0])
    assert data['last_message'] == 'Bonjour?'
    assert data['question'] == 'Start here.\nNow the second question.\nBonjour?'

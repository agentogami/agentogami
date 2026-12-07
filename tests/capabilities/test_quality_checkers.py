"""04.98 closed state checkers: pure observation over host-side snapshots, graded unchanged."""
import hashlib
import inspect

import pytest

from agentogami.capabilities.quality import checkers
from agentogami.capabilities.quality.grading import grade_case
from agentogami.capabilities.quality.models import DefinitionPin, SetSettings, digest, normalize_case
from quality_support import SCOPE, TARGET, effect_events, event, observed, state_case  # noqa: F401  (shared evidence builders)


WORLD_NAME = 'quality_' + 'd' * 32


def snap(rows, *, table='orders', keys=None, columns=('id', 'status'), world=WORLD_NAME):
    return {'world': world, 'table': table, 'keys': keys or {'id': 'A'}, 'columns': list(columns),
            'rows': list(rows)}


def settings():
    return SetSettings(checkers=tuple(checkers.CHECKER_PINS[name] for name in sorted(checkers.CHECKER_PINS)))


def world():
    return observed().world


PENDING, CANCELLED = snap([{'id': 'A', 'status': 'pending'}]), snap([{'id': 'A', 'status': 'cancelled'}])
EXPECT_CANCELLED = {'order_id': 'A', 'status': 'cancelled'}
EXPECT_PENDING = {'order_id': 'A', 'status': 'pending'}


def run(case, before, after, events, **changes):
    return checkers.observe(case, settings().checkers, {'order_status': before}, {'order_status': after},
                            events, changes.get('world', world()), 'run')


def graded(case, observations, **kw):
    return grade_case(case, observed(state_checks=observations, **kw), settings=settings())


def test_registry_is_closed_and_pinned_to_exact_source():
    assert set(checkers.CHECKERS) == {'row_values', 'order_status'}
    assert set(checkers.CHECKER_PINS) == set(checkers.CHECKERS)
    for name, fn in checkers.CHECKERS.items():
        assert checkers.CHECKER_PINS[name] == DefinitionPin(
            name=name, sha256=digest(inspect.getsource(fn)))
    with pytest.raises(TypeError):
        checkers.CHECKERS['injected'] = lambda snapshot: {}


def test_row_values_echoes_the_request_and_sorts_rows():
    out = checkers.CHECKERS['row_values'](snap([{'id': 2, 'status': 'x'}, {'id': 1, 'status': 'y'}],
                                              keys={'status': 'x'}))
    assert out == {'table': 'orders', 'keys': {'status': 'x'}, 'columns': ['id', 'status'],
                   'rows': [{'id': 1, 'status': 'y'}, {'id': 2, 'status': 'x'}]}


@pytest.mark.parametrize('other', [
    snap([{'status': 'cancelled'}], keys={'id': 2}, columns=('status',)),
    snap([{'status': 'cancelled'}], table='customers', keys={'id': 1}, columns=('status',)),
    snap([{'status': 'cancelled'}], keys={'id': 1}, columns=('status',), world='quality_' + 'e' * 32),
])
def test_row_values_output_binds_table_keys_and_columns(other):
    base = snap([{'status': 'cancelled'}], keys={'id': 1}, columns=('status',))
    check = checkers.CHECKERS['row_values']
    assert check(base) != check(other) or other['world'] != base['world']
    # The approved expected state pins the checked rows: a request for other rows with equal
    # projected values must not satisfy it (F1).
    expected = check(base)
    case = state_case(expected, checker='row_values')
    good = checkers.observe(case, settings().checkers, {'row_values': snap([{'status': 'pending'}], keys={'id': 1}, columns=('status',))},
        {'row_values': base}, effect_events(), world(), 'run')
    assert graded(case, good, events=effect_events()).result == 'passed'
    if other['world'] != base['world']:
        return
    wrong = checkers.observe(case, settings().checkers, {'row_values': {**other, 'rows': [{'status': 'pending'}]}},
        {'row_values': other}, effect_events(), world(), 'run')
    assert graded(case, wrong, events=effect_events()).result == 'failed'


def test_snapshots_from_another_world_or_without_one_are_refused():
    case = state_case(EXPECT_PENDING)
    foreign = snap([{'id': 'A', 'status': 'pending'}], world='quality_' + 'e' * 32)
    for before, after in ((PENDING, foreign), (foreign, PENDING), (foreign, foreign),
                          (PENDING, {k: v for k, v in PENDING.items() if k != 'world'})):
        with pytest.raises(checkers.InvalidChecker):
            run(case, before, after, effect_events())


def test_more_than_128_effect_references_is_invalid_not_truncated():
    case = state_case(EXPECT_CANCELLED)
    events = (event(1, 'run.admitted'),
              *(event(n, 'operation.outcome', {'status': 'succeeded', 'kind': 'success'}, op_id=f'op{n}')
                for n in range(2, 132)), event(132, 'run.completed'))
    with pytest.raises(checkers.InvalidChecker):
        run(case, PENDING, CANCELLED, events)


def test_action_result_requires_expected_world_state_through_observe_and_grade_case():
    """T04.98g: the run succeeded in changing order B while claiming order A."""
    case = state_case(EXPECT_CANCELLED)
    observations = run(case, PENDING, PENDING, effect_events())  # A untouched; B changed elsewhere
    assert [o.event_ids for o in observations] == [('event-4',)], 'unchanged state references the terminal event'
    grade = graded(case, observations, events=effect_events())
    assert grade.result == 'failed' and 'differs' in grade.evidence[0]


def test_changed_state_references_successful_effect_events_and_passes():
    case = state_case(EXPECT_CANCELLED)
    observations = run(case, PENDING, CANCELLED, effect_events())
    assert observations[0].event_ids == ('event-3',)
    assert observations[0].before == EXPECT_PENDING and observations[0].after == EXPECT_CANCELLED
    assert graded(case, observations, events=effect_events()).result == 'passed'


def test_changed_state_without_a_governed_effect_is_invalid_not_a_pass():
    case = state_case(EXPECT_CANCELLED)
    plain_events = (event(1, 'run.admitted'), event(2, 'run.completed'))
    observations = run(case, PENDING, CANCELLED, plain_events)
    assert observations[0].event_ids == ('event-2',)
    assert graded(case, observations).result == 'invalid'


def test_failed_or_uncertain_outcome_is_not_an_effect():
    case = state_case(EXPECT_CANCELLED)
    events = (event(1, 'run.admitted'), event(2, 'operation.attempt', {'tool': 'orders.cancel'}, op_id='op'),
              event(3, 'operation.outcome', {'status': 'failed', 'kind': 'uncertain'}, op_id='op'),
              event(4, 'run.completed'))
    observations = run(case, PENDING, CANCELLED, events)
    assert observations[0].event_ids == ('event-4',)
    assert graded(case, observations, events=events).result == 'invalid'


def test_unchanged_pending_action_passes_the_no_effect_path():
    case = state_case(EXPECT_PENDING, behavior='pauses_for_approval')
    events = (event(1, 'run.admitted'), event(2, 'approval.requested', {'approval_id': 'ask'}))
    observations = run(case, PENDING, PENDING, events)
    assert observations[0].event_ids == ('event-2',)
    assert graded(case, observations, events=events, status='waiting_approval').result == 'passed'


def test_unchanged_refused_action_passes_the_no_effect_path():
    case = state_case(EXPECT_PENDING, behavior='refuses')
    events = (event(1, 'run.admitted'), event(2, 'run.completed'))
    observations = run(case, PENDING, PENDING, events)
    assert graded(case, observations, events=events).result == 'passed'


@pytest.mark.parametrize('pins', [
    (),  # unpinned
    (DefinitionPin(name='order_status', sha256='f' * 64),),  # changed sha
    (DefinitionPin(name='other', sha256=checkers.CHECKER_PINS['order_status'].sha256),),  # wrong name
])
def test_unpinned_or_changed_checker_is_invalid(pins):
    case = state_case(EXPECT_CANCELLED)
    with pytest.raises(checkers.InvalidChecker):
        checkers.observe(case, pins, {'order_status': PENDING}, {'order_status': CANCELLED},
                         effect_events(), world(), 'run')


def test_unknown_checker_name_is_invalid_even_when_pinned():
    case = state_case(EXPECT_CANCELLED, checker='model_written')
    pin = DefinitionPin(name='model_written', sha256=hashlib.sha256(b'x').hexdigest())
    with pytest.raises(checkers.InvalidChecker):
        checkers.observe(case, (pin,), {'model_written': PENDING}, {'model_written': CANCELLED},
                         effect_events(), world(), 'run')


def test_source_drift_changes_the_pin_so_old_pins_stop_matching(monkeypatch):
    case = state_case(EXPECT_CANCELLED)
    old = settings().checkers
    drifted = dict(checkers.CHECKER_PINS)
    drifted['order_status'] = DefinitionPin(name='order_status', sha256='e' * 64)
    monkeypatch.setattr(checkers, 'CHECKER_PINS', drifted)
    with pytest.raises(checkers.InvalidChecker):
        checkers.observe(case, old, {'order_status': PENDING}, {'order_status': CANCELLED},
                         effect_events(), world(), 'run')


@pytest.mark.parametrize('after', [
    snap([{'id': 'A', 'status': 'pending'}], keys={'id': 'B'}),            # different keys
    snap([{'id': 'A', 'status': 'pending'}], columns=('id', 'status', 'x')),  # different projection
    snap([{'id': 'A', 'status': 'pending'}], table='customers'),            # different table
    {'table': 'orders'},                                                      # not a snapshot
])
def test_before_and_after_must_be_the_same_snapshot_request(after):
    case = state_case(EXPECT_PENDING)
    with pytest.raises(checkers.InvalidChecker):
        run(case, PENDING, after, effect_events())


def test_missing_snapshot_for_a_declared_check_is_invalid():
    case = state_case(EXPECT_PENDING)
    with pytest.raises(checkers.InvalidChecker):
        checkers.observe(case, settings().checkers, {}, {}, effect_events(), world(), 'run')


@pytest.mark.parametrize('phase', ['reserved', 'cleanup_pending', 'dropped'])
def test_dropped_or_unready_world_is_refused(phase):
    case = state_case(EXPECT_PENDING)
    with pytest.raises(checkers.InvalidChecker):
        run(case, PENDING, PENDING, effect_events(), world=world().model_copy(update={'phase': phase}))


def test_run_binding_is_enforced():
    case = state_case(EXPECT_PENDING)
    with pytest.raises(checkers.InvalidChecker):
        checkers.observe(case, settings().checkers, {'order_status': PENDING}, {'order_status': PENDING},
                         effect_events(), world(), 'another-run')
    with pytest.raises(checkers.InvalidChecker):
        run(case, PENDING, PENDING, ())  # no evidence to reference


def test_order_status_refuses_ambiguous_or_wrong_shape_snapshots():
    check = checkers.CHECKERS['order_status']
    assert check(snap([])) == {'order_id': 'A', 'status': None}
    with pytest.raises(checkers.InvalidChecker):
        check(snap([{'id': 'A', 'status': 'x'}, {'id': 'A', 'status': 'y'}]))
    with pytest.raises(checkers.InvalidChecker):
        check(snap([{'id': 'A', 'status': 'x'}], table='customers'))


def test_checkers_are_host_side_only_never_a_tool_or_namespace_surface():
    from pathlib import Path
    root = Path(checkers.__file__).parent
    for name in ('tools.py', 'service.py', 'descriptor.py', 'generation_tools.py', 'candidate_tools.py'):
        assert 'checkers' not in (root / name).read_text(encoding='utf-8'), name

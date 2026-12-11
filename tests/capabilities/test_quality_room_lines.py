"""Production 2026-12-11: a case or judge run that the shared day room stopped is never a verdict on the agent.

`quality_evidence.stopped_by_room` reads the run's own records only: it ended `limit_reached: budget`, its `run.limit_reached`
names the person's or the deployment's day as the row that refused (`limit_scope`, the brake's record), and its own allowance
(the attempt's frozen spend) still had room. Its
lines are what the report and Studio show (`ui/src/components/runWords.ts` matches them whole), so they are pinned here.
"""
from pathlib import Path
from types import SimpleNamespace

from agentogami.contracts import Cost, LimitReason, RunStatus, UsageSummary
from agentogami.hosts.quality_evidence import (JUDGE_ROOM_INCOMPLETE, JUDGE_ROOM_RETRY, ROOM_INCOMPLETE, ROOM_LINES, ROOM_RETRY,
                                               limit_scope_in, lost_to_room, stopped_by_room)

ALLOWANCE = SimpleNamespace(spend=800_000)


def result(status=RunStatus.LIMIT_REACHED, reason=LimitReason.BUDGET, settled=4_000, held=0):
    return SimpleNamespace(status=status, limit_reason=reason, usage=UsageSummary(
        settled=Cost(amount=settled, currency='USD'), held=Cost(amount=held, currency='USD')))


def test_a_budget_stop_that_names_a_shared_day_row_is_a_stop_by_the_shared_room():
    """Plants: count any budget stop (one its own row refused, or one that names no row: a limit raised elsewhere, an older run),
    a run that used its own allowance, or any limit (time, requests)."""
    assert stopped_by_room(result(), ALLOWANCE, 'principal')
    assert stopped_by_room(result(), ALLOWANCE, 'deployment')
    assert stopped_by_room(result(settled=0), ALLOWANCE, 'principal'), 'refused at its first model call: nothing spent'
    assert not stopped_by_room(result(), ALLOWANCE, 'root_run'), "the run's own allowance refused"
    assert not stopped_by_room(result(), ALLOWANCE, None), 'no row named: not known to be the shared room'
    assert not stopped_by_room(result(settled=760_000, held=47_000), ALLOWANCE, 'principal'), 'its own allowance was used'
    assert not stopped_by_room(result(reason=LimitReason.ACTIVE_TIME), ALLOWANCE, 'principal')
    assert not stopped_by_room(result(status=RunStatus.COMPLETED, reason=None), ALLOWANCE, 'principal')


def test_the_named_row_is_read_from_the_runs_own_limit_event():
    event = lambda kind, run_id, payload: SimpleNamespace(type=SimpleNamespace(value=kind), run_id=run_id, payload=payload)
    events = (event('run.admitted', 'r1', {}), event('run.limit_reached', 'r0', {'limit_scope': 'deployment'}),
              event('run.limit_reached', 'r1', {'limit_reason': 'budget', 'limit_scope': 'principal'}))
    assert limit_scope_in(events, 'r1') == 'principal'
    assert limit_scope_in(events[:1], 'r1') is None
    assert limit_scope_in((event('run.limit_reached', 'r1', {'limit_reason': 'budget'}),), 'r1') is None


def test_the_room_lines_are_recognised_and_never_a_verdict():
    for line in ROOM_LINES:
        assert lost_to_room(SimpleNamespace(evidence=(line,)))
        assert 'not a fault of the agent' in line or 'runs once more' in line
    assert not lost_to_room(SimpleNamespace(evidence=('run stopped before completing (limit_reached: budget)',)))
    assert not lost_to_room(None)


def test_studio_matches_the_room_lines_byte_for_byte():
    words = (Path(__file__).resolve().parents[2] / 'ui' / 'src' / 'components' / 'runWords.ts').read_text(encoding='utf-8')
    for line in (ROOM_RETRY, ROOM_INCOMPLETE, JUDGE_ROOM_RETRY, JUDGE_ROOM_INCOMPLETE):
        assert '"' + line + '"' in words, line

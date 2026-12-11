"""Production 2026-12-11: a case or judge run that the shared day room stopped is never a verdict on the agent.

`quality_evidence.stopped_by_room` reads the run's own records only: it ended `limit_reached: budget` while its own allowance
(the attempt's frozen spend) still had room, so the refusing row was a shared one (the person's or the deployment's day). Its
lines are what the report and Studio show (`ui/src/components/runWords.ts` matches them whole), so they are pinned here.
"""
from pathlib import Path
from types import SimpleNamespace

from agentogami.contracts import Cost, LimitReason, RunStatus, UsageSummary
from agentogami.hosts.quality_evidence import (JUDGE_ROOM_INCOMPLETE, JUDGE_ROOM_RETRY, ROOM_INCOMPLETE, ROOM_LINES, ROOM_RETRY,
                                               lost_to_room, stopped_by_room)

ALLOWANCE = SimpleNamespace(spend=800_000)


def result(status=RunStatus.LIMIT_REACHED, reason=LimitReason.BUDGET, settled=4_000, held=0):
    return SimpleNamespace(status=status, limit_reason=reason, usage=UsageSummary(
        settled=Cost(amount=settled, currency='USD'), held=Cost(amount=held, currency='USD')))


def test_a_budget_stop_with_the_runs_own_allowance_left_is_a_stop_by_the_shared_room():
    """Plants: count any budget stop (a run that used its own allowance is the run's own stop), or any limit (time, requests)."""
    assert stopped_by_room(result(), ALLOWANCE)
    assert stopped_by_room(result(settled=0), ALLOWANCE), 'refused at its first model call: nothing spent'
    assert not stopped_by_room(result(settled=760_000, held=47_000), ALLOWANCE), 'its own allowance was used'
    assert not stopped_by_room(result(reason=LimitReason.ACTIVE_TIME), ALLOWANCE)
    assert not stopped_by_room(result(status=RunStatus.COMPLETED, reason=None), ALLOWANCE)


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

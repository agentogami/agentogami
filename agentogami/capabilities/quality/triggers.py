"""04.99 triggers: when an improvement may start, and what the weekly check tells the Inbox. Pure.

Triggers (quality.md 04.99): the client's Improve button, a new approved set version, and a weekly check the
client approved once. A trigger never starts a model run by itself; it says what the host should do and why.
A new approved set version does NOT retarget a running improvement: an improvement pins one set and one sample
for its whole task, so a newer pin needs a new baseline evaluation and a new task (never a silent substitution).
"""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from .models import Digest, Frozen, Name, Text


class TriggerFacts(Frozen):
    """Stored facts the host read: nothing here comes from a model or the caller."""
    has_committed_build: bool
    current_set_sha256: Digest | None            # the workspace's current approved set (hosts/build_task)
    baseline_set_sha256: Digest | None           # the set the latest completed baseline of the committed build ran on
    tested_set_sha256: Digest | None = None      # the set the newest self-test of the committed build ran on, graded whole or not
    improvement_running: bool = False
    self_test_running: bool = False              # an admitted, unfinished self-test of the committed build
    baseline_graded: bool = True                 # the latest baseline graded at least one answer (passed or failed)
    weekly_schedule_approved: bool = False


class TriggerDecision(Frozen):
    action: Literal['start_improvement', 'evaluate_baseline', 'run_weekly_check', 'nothing']
    reason: Text


READY = 'The latest self-test ran on the current test set, so this agent can be improved now.'
UNTESTED = 'This version has not been tested yet.'
STALE = 'The test questions changed after this version was last tested. Test it again before an improvement.'
# A report with a question left ungraded is no baseline: an improvement compares two full results
PART_GRADED = ('The self-test of this version has finished, but not every question got a grade, so there is no full result to improve '
               'from yet. You can still tell the Brain what to change.')
NOTHING_GRADED = ('The latest self-test graded none of its answers, so there is nothing to improve from yet. '
                  'Run the self-test again.')


def decide(kind: Literal['improve', 'new_set_version', 'weekly'], facts: TriggerFacts) -> TriggerDecision:
    if not facts.has_committed_build:
        return TriggerDecision(action='nothing', reason='There is no built agent to improve yet.')
    if facts.current_set_sha256 is None:
        return TriggerDecision(action='nothing', reason='There is no approved test set yet.')
    stale = facts.baseline_set_sha256 != facts.current_set_sha256
    if kind == 'weekly':
        if not facts.weekly_schedule_approved:
            return TriggerDecision(action='nothing', reason='The weekly check was not approved by the client.')
        return TriggerDecision(action='run_weekly_check', reason='The approved weekly check is due.')
    if kind == 'new_set_version':
        if not stale:
            return TriggerDecision(action='nothing', reason='The baseline already ran on the current set.')
        return TriggerDecision(action='evaluate_baseline',
                               reason='A new approved set needs a new baseline before any improvement.')
    if facts.improvement_running:
        return TriggerDecision(action='nothing', reason='An improvement is already running.')
    if facts.self_test_running:
        return TriggerDecision(action='nothing', reason='A self-test is already running.')
    if stale:
        if facts.tested_set_sha256 == facts.current_set_sha256:
            return TriggerDecision(action='nothing', reason=PART_GRADED)
        tested = facts.tested_set_sha256 or facts.baseline_set_sha256
        return TriggerDecision(action='evaluate_baseline', reason=UNTESTED if tested is None else STALE)
    if not facts.baseline_graded:   # an improvement learns from graded answers; a run with none graded gives it nothing
        return TriggerDecision(action='nothing', reason=NOTHING_GRADED)
    # what is true now, never who asked: the panel shows this before anyone asked anything (live ra1: "The client asked to improve
    # this agent." after a self-test, to a client who had asked nothing)
    return TriggerDecision(action='start_improvement', reason=READY)


class FailedCaseRef(Frozen):
    id: Digest
    name: Text
    result: Literal['failed', 'indeterminate', 'invalid']
    tile: Name


class WeeklyAlert(Frozen):
    """A new failure of the weekly check, for the Inbox, with the critic's findings."""
    evaluation_id: Name
    report_sha256: Digest
    new_failures: tuple[FailedCaseRef, ...] = Field(min_length=1, max_length=109)
    findings: dict


class WeeklyCheck(Frozen):
    """What one weekly evaluation found, recorded every week (alert or not): the next week compares with THIS."""
    evaluation_id: Name
    report_sha256: Digest
    failing: tuple[Text, ...] = Field(max_length=109)


def new_failures(card, previously_failing) -> tuple[FailedCaseRef, ...]:
    """The cases of this weekly report card that did not pass and were not failing in the PREVIOUS weekly check
    (by their question). A case that failed, passed, and failed again is new again."""
    seen = set(previously_failing)
    return tuple(FailedCaseRef(id=row['id'], name=row['name'], result=row['result'], tile=row['tile'])
                 for row in card['failures'] if row['name'] not in seen)

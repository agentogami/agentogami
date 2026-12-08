"""Live b7-uc08: a self-test whose drive failed the same GuardViolation every time was retried for about 36 minutes (eight drives,
10 s to 900 s apart), with nothing for the client or the brain to do but wait.

Review of 680e432fe: every guard sentence is a fixed string, so a race that repeats its sentence must keep the normal retries. Only
a guard the platform classifies as deterministic where it raises it (`quality_evidence.DeterministicRefusal`, by type, never by its
words: the judge's evidence check, today the only one) ends the evaluation early, and only after two drives in a row that each
made no progress (no step finished): the second ends it as the eighth failure does today (`retrying: false`, the sentence as its
reason)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentogami.contracts import GuardViolation
from agentogami.hosts import quality_scan
from agentogami.hosts.quality_evidence import DeterministicRefusal
from agentogami.hosts.quality_scan import MAX_DRIVE_FAILURES, QualityEvaluationScan

SAME = 'evaluation judge evidence differs from the graded case attempt'
RACE = 'evaluation unresolved attempt needs another driver'


def _scan(now):
    scan = QualityEvaluationScan.__new__(QualityEvaluationScan)
    scan.kernel = SimpleNamespace(clock=lambda: now)
    scan.products, scan.http_client, scan._every_s = None, None, 5.0
    scan._tasks, scan._failures, scan._reasons = {}, {}, {}
    return scan


def _drives(monkeypatch, failures):
    """Drive the scan once per (error, steps finished in that drive)."""
    import agentogami.hosts.quality_driver as quality_driver
    raised = iter(failures)

    class Driver:
        def __init__(self, *args, **kwargs):
            self.error, self.progressed = next(raised)

        async def run(self, **kwargs):
            raise self.error

    monkeypatch.setattr(quality_driver, 'QualityEvaluationDriver', Driver)
    scan = _scan(datetime(2026, 11, 23, tzinfo=timezone.utc))
    job = SimpleNamespace(evaluation_id='job-1')
    for _ in failures:
        asyncio.run(scan._drive(job, False))
    return scan


def test_a_deterministic_refusal_on_two_drives_without_progress_ends_the_evaluation(monkeypatch):
    scan = _drives(monkeypatch, [(DeterministicRefusal(SAME), 0), (DeterministicRefusal(SAME), 0)])
    assert scan._failures['job-1'][0] == MAX_DRIVE_FAILURES, 'ended: the scanner launches no third drive'
    assert scan._reasons['job-1'] == (SAME, True), 'the plain sentence, and given up (retrying: false)'
    assert scan.given_up() == frozenset({'job-1'})


@pytest.mark.parametrize('times', [2, 3])
def test_a_transient_guard_repeating_its_fixed_sentence_keeps_the_normal_retries(monkeypatch, times):
    scan = _drives(monkeypatch, [(GuardViolation(RACE), 0)] * times)
    assert scan._failures['job-1'][0] == times < MAX_DRIVE_FAILURES
    assert scan._reasons['job-1'] == (RACE, False), 'still retrying'
    # the judge's own sentence raised as a plain guard is no classification either: never by the words
    plain = _drives(monkeypatch, [(GuardViolation(SAME), 0)] * times)
    assert plain._failures['job-1'][0] == times and plain._reasons['job-1'] == (SAME, False)


def test_a_deterministic_refusal_after_a_drive_that_made_progress_does_not_end_yet(monkeypatch):
    scan = _drives(monkeypatch, [(DeterministicRefusal(SAME), 0), (DeterministicRefusal(SAME), 2)])
    assert scan._failures['job-1'][0] == 2 and scan._reasons['job-1'] == (SAME, False)
    # ... and the next drive without progress is the second in a row: it ends
    scan = _drives(monkeypatch, [(DeterministicRefusal(SAME), 0), (DeterministicRefusal(SAME), 2),
                                 (DeterministicRefusal(SAME), 0)])
    assert scan._failures['job-1'][0] == MAX_DRIVE_FAILURES and scan._reasons['job-1'] == (SAME, True)
    # a transient failure between two deterministic ones breaks the row
    scan = _drives(monkeypatch, [(DeterministicRefusal(SAME), 0), (GuardViolation(RACE), 0), (DeterministicRefusal(SAME), 0)])
    assert scan._failures['job-1'][0] == 3 and scan._reasons['job-1'] == (SAME, False)
    assert quality_scan.MAX_DRIVE_FAILURES == 8


def test_the_judges_evidence_check_raises_the_deterministic_refusal():
    from agentogami.hosts.quality_evidence import DeterministicRefusal
    assert issubclass(DeterministicRefusal, GuardViolation), 'every reader of a guard still reads it as one'
    import inspect
    from agentogami.hosts import quality_judge
    source = inspect.getsource(quality_judge.QualityJudgeStarter._case_evidence)
    assert "raise DeterministicRefusal('evaluation judge evidence differs from the graded case attempt')" in source

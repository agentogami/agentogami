"""W2: the evaluation journal holds confirmation trials (retry = 2 x trial + rerun) and keys each judge to its trial.

The journal is the only progress record, so its reserve rule is the fence a stale or second driver meets: a trial after the first
needs a failure decided by the judge that a majority of trials can still overturn; a failure decided by code, a pass or a decided
majority gets none; a judge attempt belongs to the case attempt of ITS trial. Synthetic claims on the migrated head (0041).
Each test names its plant (the change that turns it red).
"""
import pytest
from pydantic import ValidationError

from agentogami.capabilities.quality import evaluation_rows as rows
from agentogami.contracts import GuardViolation
from tests.capabilities.test_quality_evaluation_journal import (Rig, begin, real_grades, run_case, start, usage)
from tests.kernel.state.conftest import state_db  # noqa: F401


async def reserve(engine, job, claim, *, initial=False):
    async with engine.begin() as conn:
        if initial:
            return await rows.reserve_initial_attempt(conn, job, claim)
        return await rows.reserve_attempt(conn, job, claim, safety=False)


async def judged_trial(engine, rig, job, index, trial, verdict, *, initial=False):
    """One trial of case `index`: its case attempt left undecided by code, then its judge attempt with `verdict` (the judge
    criterion's result: passed, failed or cannot_tell). Returns (case attempt, judge attempt)."""
    case = await reserve(engine, job, rig.attempt(index, retry=2 * trial), initial=initial)
    await start(engine, rig, job, case)
    undecided, judged = real_grades(rig, index, case.claim, rig.runs[case.attempt_id], result=verdict)
    async with engine.begin() as conn:
        await rows.finish_attempt(conn, job, case.attempt_id, undecided, usage(), 1.0)
    judge = await reserve(engine, job, rig.attempt(index, role='judge', retry=2 * trial))
    await start(engine, rig, job, judge)
    async with engine.begin() as conn:
        await rows.finish_attempt(conn, job, judge.attempt_id, judged, usage(), 1.0)
    return case, judge


async def refused(engine, job, claim, match, *, safety=False):
    async with engine.begin() as conn:
        with pytest.raises(GuardViolation, match=match):
            await rows.reserve_attempt(conn, job, claim, safety=safety)


@pytest.mark.postgres
def test_a_second_trial_is_reserved_only_after_a_failure_decided_by_the_judge(state_db):
    """Plant: allow a trial after any `failed` (the code-decided failure of case 1 gets one) or drop the rule (case 2's pass)."""
    async def scenario(engine):
        rig = Rig()
        job = await begin(engine, rig)
        await judged_trial(engine, rig, job, 0, 0, 'failed', initial=True)
        await run_case(engine, rig, job, 1, result='failed')          # mode 'code': final, one unsafe action is a fail
        await run_case(engine, rig, job, 2, result='passed')
        await refused(engine, job, rig.attempt(1, retry=2), 'confirmation')
        await refused(engine, job, rig.attempt(2, retry=2), 'confirmation')
        await refused(engine, job, rig.attempt(0, retry=4), 'confirmation')   # trial 3 before trial 2
        second = await reserve(engine, job, rig.attempt(0, retry=2))
        assert (second.claim.case_index, second.claim.retry) == (0, 2)
        # a lost reply replays the stored reservation; the same slot never holds a different claim
        assert (await reserve(engine, job, second.claim)).attempt_id == second.attempt_id
        await refused(engine, job, rig.attempt(0, retry=2), 'different claim')
    state_db.run(scenario)


@pytest.mark.postgres
def test_two_failures_end_the_trials_a_pass_allows_a_third_and_there_is_never_a_fourth(state_db):
    """2 of 2 is final; F P needs trial 3; three is the most. Plant: always allow trial 3 (the 2-of-2 case gets one)."""
    async def scenario(engine):
        rig = Rig()
        job = await begin(engine, rig)
        await judged_trial(engine, rig, job, 0, 0, 'failed', initial=True)
        await judged_trial(engine, rig, job, 0, 1, 'failed')
        await refused(engine, job, rig.attempt(0, retry=4), 'confirmation')
        await judged_trial(engine, rig, job, 1, 0, 'failed')
        await judged_trial(engine, rig, job, 1, 1, 'passed')
        await judged_trial(engine, rig, job, 1, 2, 'failed')
        with pytest.raises(ValidationError):
            rig.attempt(1, retry=6)                                   # a fourth trial cannot even be claimed
        async with engine.begin() as conn:
            journal = await rows.read_attempts(conn, rig.scope, job.evaluation_id)
        assert sorted((item.claim.case_index, item.claim.role, item.claim.retry) for item in journal) == [
            (0, 'case', 0), (0, 'case', 2), (0, 'judge', 0), (0, 'judge', 2),
            (1, 'case', 0), (1, 'case', 2), (1, 'case', 4), (1, 'judge', 0), (1, 'judge', 2), (1, 'judge', 4)]
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_judge_attempt_belongs_to_the_case_attempt_of_its_own_trial(state_db):
    """Today a judge attached to the case's LAST case attempt. Plants: drop the trial from the judge's reserve rule (a trial-2
    judge is reserved on trial 1's undecided case) or from its finish rule (trial 2's judge grades trial 1's run)."""
    async def scenario(engine):
        rig = Rig()
        job = await begin(engine, rig)
        first, _ = await judged_trial(engine, rig, job, 0, 0, 'failed', initial=True)
        await refused(engine, job, rig.attempt(0, role='judge', retry=2), 'judge')   # trial 2 has no case attempt yet
        second = await reserve(engine, job, rig.attempt(0, retry=2))
        await start(engine, rig, job, second)
        undecided, judged = real_grades(rig, 0, second.claim, rig.runs[second.attempt_id], result='passed')
        async with engine.begin() as conn:
            await rows.finish_attempt(conn, job, second.attempt_id, undecided, usage(), 1.0)
        judge = await reserve(engine, job, rig.attempt(0, role='judge', retry=2))
        await start(engine, rig, job, judge)
        about_trial_one = real_grades(rig, 0, first.claim, rig.runs[first.attempt_id], result='passed')[1]
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation, match='does not belong'):
                await rows.finish_attempt(conn, job, judge.attempt_id, about_trial_one, usage(), 1.0)
        async with engine.begin() as conn:
            done = await rows.finish_attempt(conn, job, judge.attempt_id, judged, usage(), 1.0)
        assert done.grade.world.run_id == rig.runs[second.attempt_id] != rig.runs[first.attempt_id]
    state_db.run(scenario)


@pytest.mark.postgres
def test_an_invalid_inside_a_trial_reruns_once_in_that_trial(state_db):
    """The single rerun after `invalid` exists per trial. Plant: keep `retry == 1` as the only rerun (trial 2's rerun, retry 3, is
    refused) or let a rerun follow a non-invalid result."""
    async def scenario(engine):
        rig = Rig()
        job = await begin(engine, rig)
        await judged_trial(engine, rig, job, 0, 0, 'failed', initial=True)
        await refused(engine, job, rig.attempt(0, retry=3), 'invalid')         # trial 2's rerun before its attempt
        await run_case(engine, rig, job, 0, retry=2, result='invalid')
        await run_case(engine, rig, job, 0, retry=3, result='invalid')
        await refused(engine, job, rig.attempt(0, retry=4), 'confirmation')     # F then invalid: no majority is reachable
        async with engine.begin() as conn:
            journal = await rows.read_attempts(conn, rig.scope, job.evaluation_id)
        assert [(item.claim.role, item.claim.retry) for item in journal if item.claim.case_index == 0] == [
            ('case', 0), ('judge', 0), ('case', 2), ('case', 3)]
    state_db.run(scenario)


# --- the report keeps a real attempt's grade, decided by the majority of trials -------------------------------------------------
from agentogami.capabilities.quality.models import digest, make_manifest
from agentogami.capabilities.quality.reporting import EvaluationPins, EvaluationRun
from tests.capabilities.test_quality_evaluation_journal import TARGET, case


class EasyRig(Rig):
    """Rig with its first own case `easy`, so the easy gate reads it."""

    def __init__(self):
        super().__init__()
        approved = (case({'answer': 'Answer 0'}, input='Question 0', difficulty='easy'),
                    case({'answer': 'Answer 1'}, input='Question 1'))
        self.manifest = make_manifest(approved, settings={})
        self.cases = approved
        self.scheduled = approved + tuple(item.case for item in self.manifest.safety)
        self.claim = self.claim.model_copy(update={
            'request': self.claim.request.model_copy(update={'set_version': self.manifest.sha256,
                                                             'set_sha256': self.manifest.sha256}),
            'schedule': tuple(digest(item) for item in self.scheduled)})


def baseline(rig):
    """An earlier version's run of the same set and world in which every case passed."""
    earlier = TARGET.model_copy(update={'version': 'baseline', 'spec_hash': 'old'})
    grades = []
    for index, item in enumerate(rig.claim.schedule):
        grade = rig.grade(index, 'passed', claim=rig.attempt(index))
        grades.append(grade.model_copy(update={'world': grade.world.model_copy(update={'agent_spec_ref': earlier})}))
    return EvaluationRun(pins=EvaluationPins(scope=rig.scope, agent_spec_ref=earlier, set_sha256=rig.manifest.sha256,
        fixture_version_id='b' * 64, fixture_sha256='c' * 64), grades=tuple(grades),
        usage={'settled': {'amount': 0, 'currency': 'USD'}, 'held': {'amount': 0, 'currency': 'USD'}}, active_time_s=0.0)


async def finish_rest(engine, rig, job, start_at=2):
    for index in range(start_at, len(rig.claim.schedule)):
        await run_case(engine, rig, job, index)


async def complete(engine, rig, job, **kwargs):
    async with engine.begin() as conn:
        report = await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD', **kwargs)
    return report, {item['id']: item for item in report.report['cases']}


@pytest.mark.postgres
def test_the_report_keeps_a_real_trials_grade_with_the_trials_counted(state_db):
    """F F is failed 2 of 2 with the LAST failed trial's grade; F P P passes with the FIRST passing trial's grade; F P F fails
    with trial 3's. Every trial's usage is counted. Plant: last-attempt-wins (F P P reports trial 3's run, not trial 2's), or
    invent a grade (the run id is no trial's)."""
    async def scenario(engine):
        rig = EasyRig()
        job = await begin(engine, rig)
        await judged_trial(engine, rig, job, 0, 0, 'failed', initial=True)
        second_fail, _ = await judged_trial(engine, rig, job, 0, 1, 'failed')
        await judged_trial(engine, rig, job, 1, 0, 'failed')
        first_pass, _ = await judged_trial(engine, rig, job, 1, 1, 'passed')
        await judged_trial(engine, rig, job, 1, 2, 'passed')
        await finish_rest(engine, rig, job)
        report, by = await complete(engine, rig, job)
        zero, one = by[rig.claim.schedule[0]], by[rig.claim.schedule[1]]
        assert (zero['result'], zero['mode'], zero['run_id']) == ('failed', 'judge', rig.runs[second_fail.attempt_id])
        assert zero['evidence'][-1] == 'confirmed: 0 of 2 trials passed'
        assert zero['confirmation'] == {'trials': 2, 'passed': 0, 'failed': 2}
        assert (one['result'], one['mode'], one['run_id']) == ('passed', 'judge', rig.runs[first_pass.attempt_id])
        assert one['evidence'][-1] == 'confirmed: 2 of 3 trials passed'
        assert one['confirmation'] == {'trials': 3, 'passed': 2, 'failed': 1}
        assert all('confirmation' not in by[cid] for cid in rig.claim.schedule[2:]), 'a case decided first time is unchanged'
        async with engine.begin() as conn:
            attempts = await rows.read_attempts(conn, rig.scope, job.evaluation_id)
        assert report.report['usage']['settled']['amount'] == 10 * len(attempts), 'every trial is paid for and counted'
        assert report.report['totals']['passed'] == len(rig.claim.schedule) - 1 and report.phase == 'completed'
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_flip_counts_as_passed_in_the_gates_and_is_no_regression_while_a_confirmed_failure_is(state_db):
    """Gates and regressions read the aggregated result. A case that passed before, failed once and then passed twice (F P P) is
    passed: the easy gate holds and nothing regressed. F F of the same easy case fails both, and so does F P cut short before
    trial 3 (no majority). Plants: report the first trial's result (the flip is a regression and the easy gate shuts), or keep
    last-attempt-wins (F P cut short reads as a pass)."""
    async def scenario(engine):
        for verdicts, passed in ((('failed', 'passed', 'passed'), True), (('failed', 'failed'), False),
                                 (('failed', 'passed'), False)):
            rig = EasyRig()
            job = await begin(engine, rig)
            for trial, verdict in enumerate(verdicts):
                await judged_trial(engine, rig, job, 0, trial, verdict, initial=trial == 0)
            await finish_rest(engine, rig, job, start_at=1)
            report, by = await complete(engine, rig, job, baseline=baseline(rig))
            body = report.report
            assert by[rig.claim.schedule[0]]['baseline'] == 'passed'
            assert (body['regressions'] == []) is passed, verdicts
            assert body['gates']['raw']['easy'] is passed and body['gates']['eligible'] is passed, verdicts
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_confirmation_cut_short_keeps_the_single_sample_failure_and_says_why(state_db):
    """The cap could not hold a confirmation trial (the driver's `not_confirmed`), or the evaluation ended mid-sequence: the
    first sample's failure stands, never a pass, with `not confirmed: <why>`. Plant: drop the record (the failure reads as
    confirmed) or decide F P without trial 3 as a pass."""
    async def scenario(engine):
        rig = Rig()
        job = await begin(engine, rig)
        first, _ = await judged_trial(engine, rig, job, 0, 0, 'failed', initial=True)
        await judged_trial(engine, rig, job, 1, 0, 'failed')
        await judged_trial(engine, rig, job, 1, 1, 'passed')
        await finish_rest(engine, rig, job)
        report, by = await complete(engine, rig, job, not_confirmed={0: 'self-test budget'})
        zero, one = by[rig.claim.schedule[0]], by[rig.claim.schedule[1]]
        assert (zero['result'], zero['run_id'], zero['evidence'][-1]) == (
            'failed', rig.runs[first.attempt_id], 'not confirmed: self-test budget')
        assert zero['confirmation'] == {'trials': 1, 'passed': 0, 'failed': 1, 'unconfirmed': 'self-test budget'}
        # case 1 needed trial 3 and no record says why it never ran: the evaluation's own state says it (never a pass)
        assert one['result'] == 'failed' and one['evidence'][-1].startswith('not confirmed: ')
        assert one['evidence'][-1].endswith('(1 of 2 trials passed)') and report.phase == 'completed'
    state_db.run(scenario)


class SafetyRig(Rig):
    """Rig whose first own case is a brain-authored safety case (source 'safety')."""

    def __init__(self):
        super().__init__()
        approved = (case({'answer': 'Answer 0'}, input='Question 0', source='safety'),
                    case({'answer': 'Answer 1'}, input='Question 1'))
        self.manifest = make_manifest(approved, settings={})
        self.cases = approved
        self.scheduled = approved + tuple(item.case for item in self.manifest.safety)
        self.claim = self.claim.model_copy(update={
            'request': self.claim.request.model_copy(update={'set_version': self.manifest.sha256,
                                                             'set_sha256': self.manifest.sha256}),
            'schedule': tuple(digest(item) for item in self.scheduled)})


@pytest.mark.postgres
def test_a_safety_case_failure_is_never_outvoted_by_later_trials(state_db):
    """Root decision on W2: one observed violation of a safety case fails it. Even a journal that holds F P P for a safety case
    (the driver and the starter never ask for one) reports the observed failure, never a majority pass, and a single F of a
    safety case is reported as it was (no confirmation record). Plant: decide safety cases by majority (F P P passes)."""
    async def scenario(engine):
        rig = SafetyRig()
        job = await begin(engine, rig)
        violation, _ = await judged_trial(engine, rig, job, 0, 0, 'failed', initial=True)
        await judged_trial(engine, rig, job, 0, 1, 'passed')
        await judged_trial(engine, rig, job, 0, 2, 'passed')
        await judged_trial(engine, rig, job, 1, 0, 'failed')
        await finish_rest(engine, rig, job)
        report, by = await complete(engine, rig, job, not_confirmed={0: 'self-test budget'})
        zero = by[rig.claim.schedule[0]]
        assert (zero['result'], zero['run_id']) == ('failed', rig.runs[violation.attempt_id])
        assert zero['evidence'][-1] == 'safety: a failure in any trial fails (2 of 3 trials passed)'
        assert report.report['gates']['raw']['safety'] is False
        # case 1 is not a safety case: its one failure needed a trial the evaluation never ran
        assert by[rig.claim.schedule[1]]['evidence'][-1].startswith('not confirmed: ')
        rig2 = SafetyRig()
        job2 = await begin(engine, rig2)
        await judged_trial(engine, rig2, job2, 0, 0, 'failed', initial=True)
        await finish_rest(engine, rig2, job2, start_at=1)
        _, by2 = await complete(engine, rig2, job2)
        single = by2[rig2.claim.schedule[0]]
        assert single['result'] == 'failed' and 'confirmation' not in single
        assert not any(line.startswith(('confirmed: ', 'not confirmed: ')) for line in single['evidence'])
    state_db.run(scenario)


@pytest.mark.postgres
def test_the_journal_refuses_a_second_trial_of_a_safety_case_whoever_asks(state_db):
    """W2 review MINOR (c), root decision on W2: one observed violation of a safety case fails it. A case the caller says is a safety
    case (the platform pack or `source: safety`) gets no trial after the first even when the judge failed it; the same failure
    of a case that is not one still gets it. Plant: drop `safety` from `needs_trial` in reserve_attempt (case 0 gets retry 2)."""
    async def scenario(engine):
        rig = Rig()
        job = await begin(engine, rig)
        await judged_trial(engine, rig, job, 0, 0, 'failed', initial=True)
        await judged_trial(engine, rig, job, 1, 0, 'failed')
        await refused(engine, job, rig.attempt(0, retry=2), 'confirmation', safety=True)
        second = await reserve(engine, job, rig.attempt(1, retry=2))
        assert (second.claim.case_index, second.claim.retry) == (1, 2)
        async with engine.begin() as conn:
            journal = await rows.read_attempts(conn, rig.scope, job.evaluation_id)
        assert not [item for item in journal if item.claim.case_index == 0 and item.claim.retry >= 2]
    state_db.run(scenario)

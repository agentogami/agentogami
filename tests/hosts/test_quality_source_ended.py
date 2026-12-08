"""P55 (live R8 run 1, evaluation 7529cd22): an evaluation whose source run was cancelled (or failed) stayed `admitted` for ever.

The self-test is admitted by the brain's `eval_run` call and may start only once that run COMPLETED (hosts/quality_starter.py
`require_source_completed`). When the run is cancelled, fails or hits a limit instead, the job can never run: the driver read
the flag as "approval unavailable", the scanner retried it with a longer wait each time, and the job kept its place as the
build's one open self-test (so a new self-test was refused "already running") and held its host-made task. 98-W already closes
a job whose source TASK can never run again (`evaluation_closed`) and P11 one whose build was superseded; this is the third
fact that never reverts: the source RUN ended without completing. The scanner now drives such a job in closing mode, which
completes it `incomplete` with reason `source_ended`, in one unit with the end of its self-test task (`partial`, so the next
self-test of the build reopens it: the person only pressed Stop).

Style of tests/hosts/test_quality_recovery.py and test_self_test_task_end.py: the actual writers, the scanner hook, the
provider the only fake. Zero live model calls. The source run's end is written to its row as tests/hosts/test_quality_parallel.py
`_p48_scenario` does.
"""
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_driver import _journal, _target
from test_quality_recovery import Killed, _hook, _pass, _report
from test_self_test_task_end import _admit_two_evaluations, _build_and_publish, _job_and_task
from agentogami.capabilities.quality.tables import evaluation_jobs, evaluation_reports
from agentogami.contracts import GuardViolation
from agentogami.hosts.quality_driver import QualityEvaluationDriver
from agentogami.hosts.quality_progress import open_evaluations
from agentogami.hosts.task_controls import ACTIVE, TaskControls
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.testing.db import run_async

REASON = 'source_ended'


async def _end_source(kernel, job, status, *, cancel_requested=False, generation_by=0):
    """The brain's run ends the way R8's did, after it admitted the self-test (its row is what the scanner reads)."""
    runs = tables.runs
    async with kernel.host.engine.begin() as conn:
        run = (await conn.execute(select(runs).where(runs.c.run_id == job.claim.run_id))).mappings().one()
        assert run['status'] == 'completed' and run['generation'] == job.claim.generation, 'the rig changed'
        await conn.execute(runs.update().where(runs.c.run_id == job.claim.run_id).values(
            status=status, cancel_requested=cancel_requested, generation=runs.c.generation + generation_by,
            limit_reason='budget' if status == 'limit_reached' else None))   # the row's own check: a reason iff limit_reached


async def _phase(kernel, job):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(evaluation_jobs.c.phase).where(
            evaluation_jobs.c.evaluation_id == job.evaluation_id))).scalar_one()


async def _reports(kernel, job):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(evaluation_reports.c.report_sha256).where(
            evaluation_reports.c.evaluation_id == job.evaluation_id))).scalars().all()


async def _open(kernel, job, wid):
    async with kernel.host.engine.connect() as conn:
        return await open_evaluations(conn, client_id=job.claim.scope.client_id, tenant_id=job.claim.scope.tenant_id,
                                      workspace_id=wid)


def _rig(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, source = _admit_two_evaluations(brain_api_db, brain_client, tmp_path)
    return settings, client, products, wid, shared, source, _target()


@pytest.mark.postgres
@pytest.mark.parametrize('status, cancel_requested', [('cancelled', True), ('failed', False), ('limit_reached', False)])
def test_a_source_run_that_ended_unfinished_closes_the_evaluation_and_frees_its_slot(
        brain_api_db, brain_client, tmp_path, status, cancel_requested):
    """R8 run 1: the source run is cancelled (or fails, or hits its limits) after it admitted the self-test. One scanner pass
    completes the job incomplete / `source_ended` with the full denominator and no attempt, claim or model request; it is no
    longer the build's open self-test (a new one is admitted at once, not refused "already running") and its host-made task
    no longer counts toward the person's cap (`partial`, reopened by that next self-test). Nothing is left to retry.
    Plant: drop the source-ended fact in QualityEvaluationScan.candidates (the job stays admitted, the drive fails and backs off)."""
    settings, client, products, wid, shared, source, target = _rig(brain_api_db, brain_client, tmp_path)
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'ended')
            job, task = await _job_and_task(kernel, settings, wid, nth=0)
            assert task['state'] == 'open' and await _phase(kernel, job) == 'admitted'
            await _end_source(kernel, job, status, cancel_requested=cancel_requested)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                found = [(item.evaluation_id, closing) for item, closing in await hook.candidates()]
                assert await _pass(hook) == []
            report = await _report(kernel, job)
            assert report is not None, ('the evaluation was not closed', dict(hook._reasons))   # the bug: admitted for ever
            assert found == [(job.evaluation_id, REASON)]
            assert report.phase == 'incomplete' and report.report['incomplete_reason'] == REASON
            assert len(report.report['cases']) == len(job.claim.schedule)   # the full denominator, none of it run
            assert await _phase(kernel, job) == 'incomplete'
            assert not hook._failures and not hook._reasons and not target.requests
            assert await _journal(kernel, job) == ()
            # the slot is free: the build has no open self-test, and the task is not an active one
            assert await _open(kernel, job, wid) == []
            _, ended = await _job_and_task(kernel, settings, wid, nth=0)
            assert ended['state'] == 'partial' and ended['state'] not in ACTIVE and ended['waiting_reason'] is None
            controls = TaskControls(authority=None, clock=datetime.now,
                config=SimpleNamespace(max_active_tasks_per_principal=1, max_task_runs_per_deployment=99))
            async with kernel.host.units(scope_of(_who(settings.client_id))) as uow:
                await controls.capacity(uow, {**ended, 'task_id': 'task_other', 'state': 'open'})   # raises if it held the cap
            # and the person can run the build's self-test again: admitted (not "already running"), the task reopened
            await _turn(api, kernel, wid, 'ended-eval-2')
            second, reopened = await _job_and_task(kernel, settings, wid, nth=1)
            assert second.evaluation_id != job.evaluation_id and await _phase(kernel, second) == 'admitted'
            assert reopened['task_id'] == ended['task_id'] and reopened['state'] == 'open'
    run_async(scenario())


@pytest.mark.postgres
def test_a_second_pass_a_restarted_hook_and_a_duplicate_close_change_nothing(brain_api_db, brain_client, tmp_path):
    """Idempotence and restart: after the close, another pass has no candidate; a hook made after a restart finds none; a driver
    run again for the same closed job (a lost reply, a second process) returns the stored report and writes nothing; and once
    the build's next self-test reopened the task, a late duplicate close does not stop it again or touch the new job.
    Plant: drop the stored-report return at the top of QualityEvaluationDriver._close (the replay runs the close a second time)."""
    settings, client, products, wid, shared, source, target = _rig(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.hosts.quality_scan import QualityEvaluationScan
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'twice')
            job, _ = await _job_and_task(kernel, settings, wid, nth=0)
            await _end_source(kernel, job, 'cancelled', cancel_requested=True)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                assert await _pass(hook) == []
                stored = await _report(kernel, job)
                assert stored.phase == 'incomplete' and len(await _reports(kernel, job)) == 1
                _, ended = await _job_and_task(kernel, settings, wid, nth=0)
                assert ended['state'] == 'partial'
                # another pass, and a hook of a restarted process: a closed job is no candidate
                assert await hook.candidates() == [] and await _pass(hook) == []
                assert await QualityEvaluationScan(kernel, products=products).candidates() == []
                # the same step run again, from the stale `admitted` job object the first driver held
                again = await QualityEvaluationDriver(kernel, job, products=products, closing=REASON).run(http_client=http)
                assert again == stored and await _reports(kernel, job) == [stored.sha256]
                assert (await _job_and_task(kernel, settings, wid, nth=0))[1] == ended   # not even a revision moved
                # the next self-test of the build reopens the task; a late duplicate close leaves it and the new job alone
                await _turn(api, kernel, wid, 'twice-eval-2')
                second, reopened = await _job_and_task(kernel, settings, wid, nth=1)
                assert reopened['state'] == 'open'
                again = await QualityEvaluationDriver(kernel, job, products=products, closing=REASON).run(http_client=http)
                assert again == stored
                assert (await _job_and_task(kernel, settings, wid, nth=1))[1] == reopened
                assert await _phase(kernel, second) == 'admitted' and await _report(kernel, second) is None
            assert not target.requests
    run_async(scenario())


@pytest.mark.postgres
def test_a_crash_inside_the_close_writes_nothing_and_the_next_pass_closes(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Restart safety: the report, the job's phase and the end of its task are one unit. A process that dies after the report was
    written in the unit but before it committed leaves nothing (no report, job `admitted`, task as it was), and the next pass,
    which re-derives the close from the durable run row alone, completes it once.
    Plant: end the self-test task in a unit of its own after the report's (the crash then leaves a report and an open task)."""
    settings, client, products, wid, shared, source, target = _rig(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.hosts import self_test_task
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'crash')
            job, task = await _job_and_task(kernel, settings, wid, nth=0)
            await _end_source(kernel, job, 'failed')
            ends = self_test_task.end_self_test_task
            async def dies_after_the_write(uow, claim, report):
                await ends(uow, claim, report)
                raise Killed('killed before the close committed')
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                with monkeypatch.context() as patch:
                    patch.setattr(self_test_task, 'end_self_test_task', dies_after_the_write)
                    errors = await _pass(hook)
                assert len(errors) == 1 and type(errors[0]) is Killed
                assert await _report(kernel, job) is None and await _reports(kernel, job) == []
                assert await _phase(kernel, job) == 'admitted'
                assert (await _job_and_task(kernel, settings, wid, nth=0))[1] == task
                assert [closing for _, closing in await hook.candidates()] == [REASON]   # still found, from durable facts only
                assert await _pass(hook) == []
            report = await _report(kernel, job)
            assert report.phase == 'incomplete' and report.report['incomplete_reason'] == REASON
            assert len(await _reports(kernel, job)) == 1 and (await _job_and_task(kernel, settings, wid, nth=0))[1][
                'state'] == 'partial'
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('status, cancel_requested', [
    ('running', False),            # the brain's run is still going: the self-test waits for it (EvaluationSourcePending)
    ('running', True),             # a cancel is in flight: the worker has not ended the run yet
    ('waiting_approval', False), ('interrupted', False), ('needs_reconciliation', False),   # may still complete
    ('admitted', False),
])
def test_a_source_run_that_may_still_complete_is_never_closed(brain_api_db, brain_client, tmp_path, status, cancel_requested):
    """Negative: only a source run that ENDED without completing closes the job. One still running, waiting, interrupted,
    awaiting reconciliation or being cancelled keeps the existing behaviour (wait, or fail and back off): no report, the job
    stays admitted and the build's open self-test, its task is untouched, nothing is claimed or sent.
    Plant: also treat `running` as ended (QualityEvaluationScan then closes a job whose source is still working)."""
    settings, client, products, wid, shared, source, target = _rig(brain_api_db, brain_client, tmp_path)
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'live')
            job, task = await _job_and_task(kernel, settings, wid, nth=0)
            await _end_source(kernel, job, status, cancel_requested=cancel_requested)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                assert [(item.evaluation_id, closing) for item, closing in await hook.candidates()] == [
                    (job.evaluation_id, False)]
                await _pass(hook)
            assert await _report(kernel, job) is None and await _phase(kernel, job) == 'admitted'
            assert [item['evaluation_id'] for item in await _open(kernel, job, wid)] == [job.evaluation_id]
            assert (await _job_and_task(kernel, settings, wid, nth=0))[1] == task
            assert await _journal(kernel, job) == () and not target.requests
            if status == 'running' and not cancel_requested:
                assert not hook._failures   # a wait is not a failure
    run_async(scenario())


@pytest.mark.postgres
def test_a_completed_source_is_driven_not_closed(brain_api_db, brain_client, tmp_path):
    """Negative: a completed source run is the ordinary case. The scanner drives the job (not closing mode) and it completes
    with a real result; `source_ended` appears nowhere. Plant: treat every source as ended (the job would close, run nothing)."""
    settings, client, products, wid, shared, source, target = _rig(brain_api_db, brain_client, tmp_path)
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'whole')
            job, _ = await _job_and_task(kernel, settings, wid, nth=0)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                assert [closing for _, closing in await hook.candidates()] == [False]
                assert await _pass(hook) == []
            report = await _report(kernel, job)
            assert report.phase == 'completed' and 'incomplete_reason' not in report.report
            assert len(report.report['cases']) == len(job.claim.schedule) and target.requests   # the cases really ran
    run_async(scenario())


@pytest.mark.postgres
def test_a_source_run_of_another_generation_is_not_closed_by_this_fact(brain_api_db, brain_client, tmp_path):
    """Negative (the fence): the job pins the generation of the run that admitted it. A source run now at another generation
    is `source run changed`, a different fact, so this close does not apply to it: not a candidate for closing, and a driver
    forced into the closing mode refuses and writes nothing. Plant: drop the generation condition from the source-ended fact."""
    settings, client, products, wid, shared, source, target = _rig(brain_api_db, brain_client, tmp_path)
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'moved')
            job, task = await _job_and_task(kernel, settings, wid, nth=0)
            await _end_source(kernel, job, 'cancelled', cancel_requested=True, generation_by=1)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                assert [closing for _, closing in await hook.candidates()] == [False]
                await _pass(hook)
                with pytest.raises(GuardViolation, match='not closed'):
                    await QualityEvaluationDriver(kernel, job, products=products, closing=REASON).run(http_client=http)
            assert await _report(kernel, job) is None and await _phase(kernel, job) == 'admitted'
            assert (await _job_and_task(kernel, settings, wid, nth=0))[1] == task and not target.requests
    run_async(scenario())


@pytest.mark.postgres
def test_closing_is_never_a_bypass_and_a_stale_job_cannot_close(brain_api_db, brain_client, tmp_path):
    """Fences of the closing driver itself: asked to close a job whose source run COMPLETED it refuses (`not closed`) and writes
    nothing; and a driver holding a job whose pins are not the stored ones (a stale claim, here another generation) cannot close
    it even when the stored source run did end. Plant: skip the source-ended proof in QualityEvaluationDriver._closed."""
    settings, client, products, wid, shared, source, target = _rig(brain_api_db, brain_client, tmp_path)
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'bypass')
            job, task = await _job_and_task(kernel, settings, wid, nth=0)
            async with httpx.AsyncClient(transport=target) as http:
                with pytest.raises(GuardViolation, match='not closed'):
                    await QualityEvaluationDriver(kernel, job, products=products, closing=REASON).run(http_client=http)
                assert await _report(kernel, job) is None and await _phase(kernel, job) == 'admitted'
                await _end_source(kernel, job, 'cancelled', cancel_requested=True)
                stale = job.model_copy(update={'claim': job.claim.model_copy(update={'generation': job.claim.generation + 1})})
                with pytest.raises(GuardViolation, match='pins changed'):
                    await QualityEvaluationDriver(kernel, stale, products=products, closing=REASON).run(http_client=http)
            assert await _report(kernel, job) is None and await _phase(kernel, job) == 'admitted'
            assert (await _job_and_task(kernel, settings, wid, nth=0))[1] == task and not target.requests
    run_async(scenario())


@pytest.mark.postgres
def test_the_driver_names_an_ended_source_as_it_is_not_as_an_unavailable_approval(brain_api_db, brain_client, tmp_path):
    """The R8 log read "exact consumed build approval unavailable" for a cancelled source run. The driver's one check before it
    fans out now says what happened (`did not complete successfully`), opens no attempt, and a cancel still in flight (the run is
    not over) keeps the old refusal. Plant: put the cancel_requested test back ahead of the status in QualityEvaluationDriver._source_ready."""
    settings, client, products, wid, shared, source, target = _rig(brain_api_db, brain_client, tmp_path)
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'named')
            job, _ = await _job_and_task(kernel, settings, wid, nth=0)
            async with httpx.AsyncClient(transport=target) as http:
                await _end_source(kernel, job, 'cancelled', cancel_requested=True)
                with pytest.raises(GuardViolation, match='did not complete successfully'):
                    await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
                runs = tables.runs
                async with kernel.host.engine.begin() as conn:   # the worker has not ended the run yet: still cancelling
                    await conn.execute(runs.update().where(runs.c.run_id == job.claim.run_id).values(status='running'))
                with pytest.raises(GuardViolation, match='approval unavailable'):
                    await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            assert await _journal(kernel, job) == () and not target.requests
    run_async(scenario())

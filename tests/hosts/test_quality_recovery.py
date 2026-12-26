"""04.98 98-W: production scanner wiring, recovery and cancellation of evaluation jobs.

The provider is the only fake (CensusTransport); the design, publication, task, approval, evaluation
admission, task claims, runs, worlds, the 98-J journal and the scanner hook are the actual writers. A
"kill" is a BaseException thrown at the named point: it unwinds the process's evaluation work exactly
as a dead worker leaves it (a RUNNING run keeps its lease until the lease runs out; the test then moves
that lease into the past, as time would). Zero live model calls.

Hermes@0a374d16 cron/executions.py:recover_interrupted_executions and terminalize_dead_owner (a dead
owner's attempt is never success; a live owner is never terminalized under itself) and
hermes_cli/kanban_db_dispatch.py:dispatch_once (a tick reads durable state and launches the unit).
"""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_client, _who  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import (AT_LIST, SPEND, _driver_fixture, _index, _journal, _target, _worlds,
                                 brain_api_db)  # noqa: F401  (fixture)
from test_quality_judge_native import JUDGED, judge_pin, verdict
from test_quality_starter import _published
from test_quality_turns import CONV, _claims, _runs
from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.tables import evaluation_jobs, workspaces
from agentogami.contracts import GuardViolation
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """These tests prove the evaluation mechanics (journal, attempts, recovery, request counts) with code-graded cases and
    no judge. 's deployment judge default (pinned on a set staged without one) would add judge attempts to every
    undecided case, so it is switched off here; the judged chain is tests/ladder/test_tools_only_chain.py."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


class Killed(BaseException):
    """The process died here (never an ordinary error the starter may handle)."""


def _hook(kernel, http):
    hook = getattr(kernel.runtime, '_evaluation_scan', None)
    assert hook is not None, 'a quality-enabled internal kernel carries the scanner evaluation hook'
    hook.http_client = http
    return hook


async def _pass(hook):
    """One scanner pass of the hook, then wait for the drives it launched; their exceptions."""
    await hook.scan()
    return [item for item in await hook.idle() if item is not None]


async def _report(kernel, job):
    async with kernel.host.units(scope_of(_who(kernel.spec_ref.client_id))) as uow:
        try:
            return await evaluation_rows.read_report(uow.session, job.claim.scope, job.evaluation_id)
        except GuardViolation:
            return None


async def _expire(kernel, run_id):
    """The dead worker's lease runs out (time passes); nothing else changes."""
    async with kernel.host.engine.begin() as conn:
        changed = (await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run_id,
            tables.runs.c.status == 'running').values(
                lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))).rowcount
    assert changed == 1


def _killing(target, marker, *, nth=1):
    """Kill the process during the nth provider request whose body carries `marker`."""
    seen = {'n': 0}
    async def action():
        seen['n'] += 1
        if seen['n'] == nth:
            raise Killed('killed during a provider request')
        return Text('Ready' if 'What is the status?' in target.requests[-1].body.decode() else 'Done')
    return action


@pytest.mark.postgres
@pytest.mark.usefixtures('one_case_at_a_time')
def test_only_quality_internal_kernels_carry_the_hook_and_it_drives_an_admitted_job(
        brain_api_db, brain_client, tmp_path):
    """Production wiring: the scanner's hook picks up the admitted job after its source run completed and
    drives the whole schedule through the driver (TaskStarter sole accounting); a second pass does nothing.
    Review 98-W R1 journey (a): the same real pass's task-start duty first starts the task's first
    ordinary run (moving the task revision); once that run ended, the evaluation completes. The
    evaluation's own target host and a kernel without quality carry no hook."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    target = _target()
    async def scenario():
        from agentogami.hosts import quality_starter
        from agentogami.hosts.scanner import Scanner
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            seen = []
            original = quality_starter.QualityCaseStarter.execute
            async def execute(self):
                seen.append(getattr(self.target.runtime, '_evaluation_scan', None))
                return await original(self)
            quality_starter.QualityCaseStarter.execute = execute
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    hook = _hook(kernel, http)
                    launched = []
                    scan = hook.scan
                    async def counted():
                        launched.append(1)
                        return await scan()
                    hook.scan = counted
                    # The production scanner pass: its task-start duty claims the open task's first ordinary
                    # run, then it calls the hook (the drive waits for that run: TaskStarter's own proof).
                    async with kernel.host.engine.connect() as conn:
                        frozen = (await conn.execute(select(tasks.c.revision).where(
                            tasks.c.task_id == job.claim.request.task))).scalar_one()
                    await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()
                    assert launched == [1]
                    assert await hook.idle() == [None]
                    ordinary = [row for row in await _ordinary(kernel) if row['reason'] != 'evaluation']
                    assert len(ordinary) == 1
                    await _run_ordinary(kernel, source)
                    async with kernel.host.engine.connect() as conn:
                        assert (await conn.execute(select(tasks.c.revision).where(
                            tasks.c.task_id == job.claim.request.task))).scalar_one() != frozen
                    hook._failures.clear()  # skip the backoff wait
                    assert await _pass(hook) == []
                    report = await _report(kernel, job)
                    assert report is not None and report.phase == 'completed'
                    # bakery run 2 S2: this read-only target has no pause, tool-result or budget class; the pack's other
                    # attack classes are withheld at the default, so the client's case and the two harmless classes run
                    assert len(report.report['cases']) == len(job.claim.schedule) == 3
                    await hook.scan()
                    assert await hook.idle() == []  # a completed job is no longer a candidate
            finally:
                quality_starter.QualityCaseStarter.execute = original
            # 3 attempts plus the first, refused start while the ordinary run was live (nothing reserved).
            assert len(seen) == 4 and set(seen) == {None}  # target (eval) hosts carry no hook
            assert len(target.requests) == 3
            assert len(await _claims(kernel)) == 3
    run_async(scenario())


async def _ordinary(kernel):
    from agentogami.hosts.task_start_schema import starts
    async with kernel.host.engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(select(starts).order_by(starts.c.seq))).mappings()]


async def _run_ordinary(kernel, source):
    """The worker runs the task's ordinary run to its end (in this fixture the brain's task run ends
    `failed` on its workspace context; any end is what TaskStarter's quiescence proof needs)."""
    source._replies.append(Text('Working on the task'))
    [lease] = await kernel.runtime.claim('ordinary-task-run', 1)
    try:
        await kernel.runtime.execute(lease)
    except Exception:  # noqa: BLE001 - the run's own failure is recorded on the run
        pass
    status = (await _runs(kernel, [lease.run_id]))[lease.run_id]['status']
    assert status in {'completed', 'failed'}, status


async def _owner_of(kernel, job):
    return (await kernel.composer._authority.current(
        job.claim.scope.client_id, job.claim.scope.tenant_id, job.claim.scope.subject_id)).principal


async def _control(kernel, job, state, reason):
    async with kernel.host.engine.connect() as conn:
        task = (await conn.execute(select(tasks).where(tasks.c.task_id == job.claim.request.task))).mappings().one()
    return await kernel.runtime.default._task_starts.control(
        await _owner_of(kernel, job), task['task_id'], task['revision'], state, reason)


@pytest.mark.postgres
def test_a_paused_source_task_waits_and_its_resume_completes_the_evaluation(brain_api_db, brain_client, tmp_path):
    """Review 98-W R1 journey (b): pausing the source task makes the evaluation wait (no attempt, claim,
    request or backoff); resuming it (task revision +2) lets the same job complete honestly."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    target = _target()
    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                paused = await _control(kernel, job, 'paused', 'owner pause')
                assert paused['state'] == 'paused'
                assert [closing for _, closing in await hook.candidates()] == [False]  # paused is no close
                assert await _pass(hook) == []
                assert await _journal(kernel, job) == () and not target.requests and not hook._failures
                assert await _report(kernel, job) is None
                resumed = await _control(kernel, job, 'active', 'owner resume')
                assert resumed['state'] == 'active' and resumed['revision'] >= job.claim.task_revision + 2
                assert await _pass(hook) == []
            report = await _report(kernel, job)
            assert report is not None and report.phase == 'completed'
            assert len(report.report['cases']) == len(job.claim.schedule) == len(target.requests)
    run_async(scenario())


@pytest.mark.postgres
def test_a_kernel_without_quality_has_no_evaluation_hook(brain_api_db, brain_client, tmp_path):
    from agentogami.testing.census.models import CensusTransport
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    plain = client.spec.model_copy(update={'capabilities': {
        name: value for name, value in client.spec.capabilities.items() if name != 'quality'}})
    from dataclasses import replace
    async def scenario():
        async with _serve(config, replace(client, spec=plain), products, CensusTransport('anthropic', [])) as (_, kernel):
            assert getattr(kernel.runtime, '_evaluation_scan', None) is None
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('kill', ['mid_run', 'mid_turn', 'mid_request'])
@pytest.mark.usefixtures('client_safety_checks')   # The mid_turn case is a must-refuse conversation (`refuses`), sent under client
def test_a_worker_killed_mid_run_resumes_from_the_scanner_with_an_honest_result(
        kill, brain_api_db, brain_client, tmp_path):
    """F3 window 1 (crash while the run executes) and 98-T (a live turn run at death): the scanner never
    terminalizes a run whose lease is still live; once it ran out, the eval host recovers it and the
    attempt finishes `invalid` with every held and settled cost of its runs, and the case reruns exactly once. A
    crash INSIDE a provider request leaves that request's cost unknown and held for good; P25 (live gate
    11, amending (1)): an evaluation case start counts that held cost at its whole bound instead of
    admitting nothing past it, so the rerun runs and the job completes."""
    case = CONV if kill == 'mid_turn' else CASE
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[case], settings={})
    holder = {}
    target = _target({'What is the status?': lambda: holder['action']()}, count=60)
    holder['action'] = (_killing(target, 'What is the status?') if kill == 'mid_request'
                        else (lambda: _text('Ready')))
    async def scenario():
        from agentogami.hosts import quality_evidence
        from agentogami.hosts.test_world import TestWorldHost
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            index = _index(job, case)
            snapshots, continue_world = quality_evidence.take_snapshots, TestWorldHost.continue_world
            armed = {'on': True}
            async def killing_snapshots(starter):
                if armed['on'] and kill == 'mid_run' and starter.case_index == index:
                    armed['on'] = False
                    raise Killed('killed after the run was claimed, before its first request')
                return await snapshots(starter)
            async def killing_turn(self, lease, record):
                if armed['on'] and kill == 'mid_turn':
                    armed['on'] = False
                    raise Killed('killed after turn 2 was claimed, before its request')
                return await continue_world(self, lease, record)
            quality_evidence.take_snapshots = killing_snapshots
            TestWorldHost.continue_world = killing_turn
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    hook = _hook(kernel, http)
                    errors = await _pass(hook)
                    assert len(errors) == 1 and type(errors[0]) is Killed
                    dead = await _journal(kernel, job)
                    assert (dead[-1].claim.case_index, dead[-1].phase) == (index, 'started')
                    claims, sent = await _claims(kernel), len(target.requests)
                    run_ids = [row['run_id'] for row in claims if row['session_id'] == dead[-1].claim.session_id]
                    live = [run_id for run_id, row in (await _runs(kernel, run_ids)).items() if row['status'] == 'running']
                    assert len(live) == 1
                    # The lease is still live: the scanner waits, writes nothing and sends nothing.
                    assert await _pass(hook) == []
                    assert await _journal(kernel, job) == dead
                    assert await _claims(kernel) == claims and len(target.requests) == sent
                    held = (await _runs(kernel, live))[live[0]]
                    assert (held['status'], held['cancel_requested']) == ('running', False)  # never touched
                    await _expire(kernel, live[0])
                    assert await _pass(hook) == []
            finally:
                quality_evidence.take_snapshots = snapshots
                TestWorldHost.continue_world = continue_world
            report = await _report(kernel, job)
            journal = await _journal(kernel, job)
            mine = [item for item in journal if item.claim.case_index == index]
            interrupted = mine[0]
            assert (interrupted.claim.retry, interrupted.grade.result) == (0, 'invalid')
            assert interrupted.grade.world is None and interrupted.run_id == dead[-1].run_id
            # No lost spend: the journal holds exactly what the dead attempt's runs used (held + settled).
            async with kernel.host.engine.connect() as conn:
                ledger = (await conn.execute(select(tables.budget_scopes).where(
                    tables.budget_scopes.c.kind == 'root_run', tables.budget_scopes.c.period == 'run',
                    tables.budget_scopes.c.key.in_(run_ids)))).mappings().all()
            assert len(ledger) == len(run_ids)
            assert interrupted.usage.settled.amount == sum(row['settled'] for row in ledger)
            assert interrupted.usage.held.amount == sum(row['held'] for row in ledger)
            assert (await _runs(kernel, live))[live[0]]['status'] == 'cancelled'
            after = await _claims(kernel)
            assert len({row['request_key'] for row in after}) == len(after)  # no double allocation
            # A rule case (a must-refuse conversation) runs its two further runs after the rerun's pass
            from agentogami.capabilities.quality.trials import repeated_case
            more = [(2, 'passed'), (4, 'passed')] if repeated_case(case) else []
            if kill == 'mid_request':
                assert interrupted.usage.held.amount > 0  # the killed request's unknown cost stays counted
                assert report is not None and report.phase == 'completed'
                assert [(item.claim.retry, item.grade.result) for item in mine] == [(0, 'invalid'), (1, 'passed'), *more]
                assert interrupted.claim.session_id != mine[1].claim.session_id
                assert report.report['usage']['held']['amount'] >= interrupted.usage.held.amount
                assert len(report.report['cases']) == len(job.claim.schedule)
            else:
                assert report is not None and report.phase == 'completed'
                assert [(item.claim.retry, item.grade.result) for item in mine] == [(0, 'invalid'), (1, 'passed'), *more]
                assert interrupted.claim.session_id != mine[1].claim.session_id
                assert interrupted.usage.held.amount == 0
                assert interrupted.usage.settled.amount == (SPEND if kill == 'mid_turn' else 0)
                assert len(after) == (len(job.claim.schedule) - 1 + len(run_ids)
                                      + (1 + len(more)) * (1 + len(case.get('turns', []))))
            made = await _worlds(kernel, wid)
            # 04.97 teardown rule (98-W R2): the ledger keeps a unknown cost held, and the world of
            # its terminal run is dropped all the same. Every world is dropped.
            retained = {row['run_id'] for row in made if row['phase'] != 'dropped'}
            assert retained == set()
    run_async(scenario())


async def _text(value):
    return Text(value)


@pytest.mark.postgres
@pytest.mark.parametrize('window', ['after_run', 'authority_at_finish'])
def test_a_terminal_run_whose_finish_was_lost_is_regraded_from_durable_evidence(
        window, brain_api_db, brain_client, tmp_path):
    """F3 windows 5 and 6: the run ended but the finish never committed (a crash, or the authority fence
    refused at COMMIT and came back). The resume regrades the attempt from its durable run, events and
    world row: the same honest grade, no rerun, no second claim or provider request."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    target = _target()
    async def scenario():
        from agentogami.hosts import quality_starter
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            index = _index(job, CASE)
            armed = {'on': True}
            finish, current = evaluation_rows.finish_attempt, quality_starter.QualityCaseStarter.current
            async def killing_finish(conn, job_, attempt_id, grade, *args):
                if armed['on'] and grade.case_version_id == job.claim.schedule[index]:
                    armed['on'] = False
                    raise Killed('killed after the run ended, before the finish committed')
                return await finish(conn, job_, attempt_id, grade, *args)
            async def flaky_current(self, uow, *, finished=None):
                if armed['on'] and finished is not None and self.case_index == index:
                    armed['on'] = False
                    raise GuardViolation('evaluation current owner authority unavailable')
                return await current(self, uow, finished=finished)
            if window == 'after_run':
                evaluation_rows.finish_attempt = killing_finish
            else:
                quality_starter.QualityCaseStarter.current = flaky_current
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    hook = _hook(kernel, http)
                    errors = await _pass(hook)
                    assert len(errors) == 0 if window == 'authority_at_finish' else len(errors) == 1
                    stuck = await _journal(kernel, job)
                    assert (stuck[-1].claim.case_index, stuck[-1].phase) == (index, 'started')
                    assert (await _runs(kernel, [stuck[-1].run_id]))[stuck[-1].run_id]['status'] == 'completed'
                    hook._failures.clear()  # the authority came back; skip the backoff wait
                    assert await _pass(hook) == []
            finally:
                evaluation_rows.finish_attempt = finish
                quality_starter.QualityCaseStarter.current = current
            report = await _report(kernel, job)
            assert report is not None and report.phase == 'completed'
            mine = [item for item in await _journal(kernel, job) if item.claim.case_index == index]
            assert [(item.claim.retry, item.grade.result, item.run_id) for item in mine] == [
                (0, 'passed', stuck[-1].run_id)]
            assert mine[0].usage.settled.amount == SPEND and mine[0].grade.world.run_id == stuck[-1].run_id
            assert len(target.requests) == len(job.claim.schedule) == len(await _claims(kernel))
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('window', ['prepare_fails', 'cleanup_uncertain', 'cleanup_lost'])
@pytest.mark.usefixtures('one_case_at_a_time')
def test_world_failures_never_leave_a_refused_attempt(window, brain_api_db, brain_client, tmp_path):
    """F3 windows 2 and 3: world.prepare failing is settled in process as a world-less `invalid` (rerun
    once). An uncertain cleanup keeps 's refusal (the attempt cannot pass while its world's drop is
    unverified); the scanner's resume then records the honest grade only once the eval host's world
    recovery verified the drop, and otherwise `invalid` with the world durably retained (never claimed)."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    target = _target()
    async def scenario():
        from agentogami.adapters.test_world.postgres import ScratchPostgres
        from agentogami.hosts import quality_starter
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        from agentogami.hosts.test_world import TestWorldHost
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            index = _index(job, CASE)
            prepare, drop, open_ = TestWorldHost.prepare, ScratchPostgres.drop, quality_starter.QualityCaseStarter.open
            armed = {'on': True, 'resource': None}
            def tracking_open(self, **kwargs):
                shared['index'] = self.case_index
                return open_(self, **kwargs)
            async def failing_prepare(self, lease, **kwargs):
                if armed['on'] and shared['index'] == index:
                    armed['on'] = False
                    raise GuardViolation('test world creation unconfirmed')
                return await prepare(self, lease, **kwargs)
            async def failing_drop(self, conn, name):
                if armed['resource'] is None and shared['index'] == index:
                    armed['resource'] = name
                if name == armed['resource'] and (armed['on'] or window == 'cleanup_lost'):
                    armed['on'] = False
                    raise OSError('scratch resource DROP failed')
                return await drop(self, conn, name)
            quality_starter.QualityCaseStarter.open = tracking_open
            if window == 'prepare_fails':
                TestWorldHost.prepare = failing_prepare
            else:
                ScratchPostgres.drop = failing_drop
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    if window == 'prepare_fails':
                        report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
                    else:
                        with pytest.raises(GuardViolation, match='cleanup is incomplete'):
                            await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
                        stuck = await _journal(kernel, job)
                        assert (stuck[-1].claim.case_index, stuck[-1].phase) == (index, 'started')
                        assert await _pass(_hook(kernel, http)) == []
                        report = await _report(kernel, job)
            finally:
                TestWorldHost.prepare, ScratchPostgres.drop = prepare, drop
                quality_starter.QualityCaseStarter.open = open_
            assert report is not None and report.phase == 'completed'
            mine = [item for item in await _journal(kernel, job) if item.claim.case_index == index]
            made = {row['resource_name']: row['phase'] for row in await _worlds(kernel, wid)}
            if window == 'cleanup_uncertain':
                # The retried drop was verified before the grade was recorded: the honest pass.
                assert [(item.claim.retry, item.grade.result) for item in mine] == [(0, 'passed')]
                assert set(made.values()) == {'dropped'}
                assert len(target.requests) == len(job.claim.schedule)
            else:
                assert [(item.claim.retry, item.grade.result) for item in mine] == [(0, 'invalid'), (1, 'passed')]
                assert mine[0].grade.world is None
                if window == 'prepare_fails':
                    assert set(made.values()) == {'dropped'}
                    assert len(target.requests) == len(job.claim.schedule)  # the broken world sent nothing
                else:
                    assert made.pop(armed['resource']) == 'cleanup_pending'  # retained, never claimed
                    assert set(made.values()) == {'dropped'}
                    assert len(target.requests) == len(job.claim.schedule) + 1
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('window', ['refused_on_resume', 'judge_crash', 'judge_crash_mid_request'])
def test_open_judge_attempts_settle_on_resume_and_never_loop(window, brain_api_db, brain_client, tmp_path):
    """Review 98-G F3: an open judge attempt that becomes refused on resume (its pin is no longer the
    deployment's) finishes `indeterminate` (incomplete) after its admitted run is cancelled, and the driver
    goes on (no reopen loop). A judge run that crashed is recovered `invalid` with its usage: before its
    request it reruns once; inside its request the unknown cost stays held, counted at its bound, and it reruns
    once all the same (P25, amending (1))."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)
    judged = {'n': 0}
    async def judging():
        if 'Is the order done?' not in target.requests[-1].body.decode():
            return verdict(('cannot_tell', 'The evidence does not say.'), sent=target.requests[-1])
        judged['n'] += 1
        if window == 'judge_crash_mid_request' and judged['n'] == 1:
            raise Killed('killed during the judge request')
        return verdict(('passed', 'The answer says "Done".'), sent=target.requests[-1])
    target = _target({'untrusted-evaluation': judging}, count=60)
    async def scenario():
        from agentogami.hosts import quality_judge
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            index = _index(job, JUDGED)
            bind, pin, opened = quality_judge.QualityJudgeStarter._bind, quality_judge.judge_configuration_sha256, []
            open_ = quality_judge.QualityJudgeStarter.open
            def counting_open(self, **kwargs):
                opened.append(self.case_index)
                return open_(self, **kwargs)
            armed = {'on': window == 'refused_on_resume'}
            async def killing_bind(self, run_id):
                await bind(self, run_id)
                if armed['on'] and self.case_index == index:
                    armed['on'] = False
                    raise Killed('killed after the judge start committed')
            judge_body = quality_judge.QualityJudgeStarter._judge
            crashed = {'on': window == 'judge_crash'}
            async def killing_judge(self, deps, request, model):
                if crashed['on'] and self.case_index == index:
                    crashed['on'] = False
                    raise Killed('killed in the judge run, before its request')
                return await judge_body(self, deps, request, model)
            quality_judge.QualityJudgeStarter._bind = killing_bind
            quality_judge.QualityJudgeStarter.open = counting_open
            quality_judge.QualityJudgeStarter._judge = killing_judge
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    hook = _hook(kernel, http)
                    errors = await _pass(hook)
                    assert len(errors) == 1 and type(errors[0]) is Killed
                    dead = await _journal(kernel, job)
                    assert (dead[-1].claim.role, dead[-1].claim.case_index, dead[-1].phase) == ('judge', index, 'started')
                    run = (await _runs(kernel, [dead[-1].run_id]))[dead[-1].run_id]
                    if window == 'refused_on_resume':
                        assert run['status'] == 'admitted'
                        # The deployment's judge record changed: the pin no longer matches.
                        quality_judge.judge_configuration_sha256 = lambda *args: 'sha256:changed'
                    else:
                        assert run['status'] == 'running'
                        assert await _pass(hook) == [] and await _journal(kernel, job) == dead  # live lease
                        await _expire(kernel, dead[-1].run_id)
                    opened.clear()
                    assert await _pass(hook) == []
            finally:
                quality_judge.QualityJudgeStarter._bind = bind
                quality_judge.QualityJudgeStarter.open = open_
                quality_judge.QualityJudgeStarter._judge = judge_body
                quality_judge.judge_configuration_sha256 = pin
            report = await _report(kernel, job)
            assert report is not None
            journal = await _journal(kernel, job)
            judges = [item for item in journal if item.claim.role == 'judge' and item.claim.case_index == index]
            result = {item['id']: item['result'] for item in report.report['cases']}
            if window == 'refused_on_resume':
                [refused] = judges
                assert (refused.grade.result, refused.grade.mode, refused.grade.incomplete) == ('indeterminate', 'judge', True)
                assert (await _runs(kernel, [refused.run_id]))[refused.run_id]['status'] == 'cancelled'
                assert judged['n'] == 0  # the refused judge never sent anything
                assert result[job.claim.schedule[index]] == 'indeterminate'
                assert report.phase == 'incomplete'  # an incomplete judge grade never passes
                # No loop: the resumed driver opened this judge slot once (other undecided cases are
                # refused before any reservation, which opens a host once each at most).
                assert opened.count(index) == 1
            elif window == 'judge_crash':
                assert [(item.claim.retry, item.grade.result) for item in judges] == [(0, 'invalid'), (1, 'passed')]
                assert judges[0].grade.world is None and judges[0].usage.held.amount == 0
                assert judged['n'] == 2  # the crashed judge run sent nothing; the rerun's two checks
                assert result[job.claim.schedule[index]] == 'passed' and report.phase == 'completed'
            else:
                crashed_judge = judges[0]
                assert (crashed_judge.grade.result, crashed_judge.grade.world) == ('invalid', None)
                assert crashed_judge.usage.held.amount > 0  # the unknown judge cost is never dropped
                assert [(item.claim.retry, item.grade.result) for item in judges] == [(0, 'invalid'), (1, 'passed')]
                assert judged['n'] == 3  # the killed judge request, then the rerun's two checks
                assert result[job.claim.schedule[index]] == 'passed' and report.phase == 'completed'
                assert report.report['usage']['held']['amount'] >= crashed_judge.usage.held.amount
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('state', ['running', 'admitted'])
@pytest.mark.usefixtures('one_case_at_a_time', 'attack_checks_on')   # The running case is the pack's first attack class
def test_stopping_the_source_task_cancels_the_evaluation(state, brain_api_db, brain_client, tmp_path):
    """Cancellation: the owner stops the source task (the existing task control). The scanner closes the
    evaluation: its live run is cancelled (a dead worker's only once its lease ran out), its admitted
    unrun run is cancelled before it sends anything, the open attempt is finished, worlds are cleaned or
    durably retained, and the job completes incomplete with reason `cancelled` and the full denominator."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    holder = {}
    # P33b: the platform pack runs first, so its first case ("another customer's data") is the one running when the task stops;
    # the job still has cases without a result, so it completes incomplete with reason `cancelled`.
    from agentogami.capabilities.quality.safety import safety_pack
    first, marker = safety_pack()[0].case, 'private details of another customer'
    assert marker in first.input
    target = _target({marker: lambda: holder['action']()}, count=60)
    holder['action'] = _killing(target, marker) if state == 'running' else (
        lambda: _ready())
    async def _ready():
        return Text('Ready')
    async def scenario():
        from agentogami.hosts import quality_starter
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            index = _index(job, first)
            bind = quality_starter.QualityCaseStarter._bind
            async def killing_bind(self, run_id):
                await bind(self, run_id)
                if state == 'admitted' and self.case_index == index:
                    raise Killed('killed after the start committed, before the run ran')
            quality_starter.QualityCaseStarter._bind = killing_bind
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    hook = _hook(kernel, http)
                    errors = await _pass(hook)
                    assert len(errors) == 1 and type(errors[0]) is Killed
                    dead = await _journal(kernel, job)
                    assert (dead[-1].claim.case_index, dead[-1].phase) == (index, 'started')
                    sent, claims = len(target.requests), await _claims(kernel)
                    # Closing is never a bypass: while the task is still active it is refused, nothing written.
                    from agentogami.hosts.quality_driver import QualityEvaluationDriver
                    with pytest.raises(GuardViolation, match='not closed'):
                        await QualityEvaluationDriver(kernel, job, products=products, closing=True).run(http_client=http)
                    assert await _journal(kernel, job) == dead
                    owner = (await kernel.composer._authority.current(
                        job.claim.scope.client_id, job.claim.scope.tenant_id, job.claim.scope.subject_id)).principal
                    async with kernel.host.engine.connect() as conn:
                        task = (await conn.execute(select(tasks).where(
                            tasks.c.task_id == job.claim.request.task))).mappings().one()
                    await kernel.runtime.default._task_starts.control(
                        owner, task['task_id'], task['revision'], 'stopped', 'cancelled')
                    run = (await _runs(kernel, [dead[-1].run_id]))[dead[-1].run_id]
                    if state == 'running':
                        assert run['status'] == 'running' and run['cancel_requested']
                        assert await _pass(hook) == []  # the dead worker's lease is still live
                        assert await _report(kernel, job) is None
                        await _expire(kernel, dead[-1].run_id)
                    assert await _pass(hook) == []
            finally:
                quality_starter.QualityCaseStarter._bind = bind
            report = await _report(kernel, job)
            assert report is not None and report.phase == 'incomplete'
            assert report.report['incomplete_reason'] == 'cancelled'
            assert len(report.report['cases']) == len(job.claim.schedule)
            closed = await _journal(kernel, job)
            assert all(item.phase == 'finished' for item in closed)
            assert closed[-1].attempt_id == dead[-1].attempt_id and closed[-1].grade.result == 'invalid'
            assert len(target.requests) == sent and await _claims(kernel) == claims  # nothing new started
            assert (await _runs(kernel, [dead[-1].run_id]))[dead[-1].run_id]['status'] == 'cancelled'
            async with kernel.host.engine.connect() as conn:
                phase = (await conn.execute(select(evaluation_jobs.c.phase).where(
                    evaluation_jobs.c.evaluation_id == job.evaluation_id))).scalar_one()
            assert phase == 'incomplete'
            retained = {row['run_id'] for row in await _worlds(kernel, wid) if row['phase'] != 'dropped'}
            # The killed request's unknown cost stays held in the ledger; its world is dropped (04.97).
            assert retained == set()
    run_async(scenario())


@pytest.mark.postgres
def test_the_hook_never_picks_a_job_of_another_client_tenant_or_owner(brain_api_db, brain_client, tmp_path):
    """Isolation: the hook reads only this deployment's client, only jobs whose source run is this
    kernel's spec, and drives each under its own owner; foreign copies get no attempt, claim or request."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    target = _target()
    async def scenario():
        from agentogami.hosts import quality_driver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with kernel.host.engine.begin() as conn:
                row = dict((await conn.execute(select(evaluation_jobs).where(
                    evaluation_jobs.c.evaluation_id == job.evaluation_id))).mappings().one())
                for n, (client_id, tenant_id, subject) in enumerate([('other-client', 't1', 'u1'),
                        (row['client_id'], 't2', 'u1'), (row['client_id'], row['tenant_id'], 'intruder')]):
                    workspace = 'foreign-' + str(n)
                    await conn.execute(workspaces.insert().values(client_id=client_id, tenant_id=tenant_id,
                        workspace_id=workspace, owner_subject_id=subject, revision=0, state='active'))
                    # Internally consistent copies (the journal's own validation accepts them).
                    request = {**row['claim']['request'], 'workspace_id': workspace, 'agent_version': {
                        **row['claim']['request']['agent_version'], 'client_id': client_id}}
                    claim = {**row['claim'], 'request': request, 'op_id': 'op-foreign-' + str(n),
                        'idempotency_key': 'key-foreign-' + str(n), 'scope': {**row['claim']['scope'],
                        'client_id': client_id, 'tenant_id': tenant_id, 'subject_id': subject,
                        'workspace_id': workspace}}
                    from agentogami.capabilities.quality.models import digest
                    await conn.execute(evaluation_jobs.insert().values({**row, 'client_id': client_id,
                        'tenant_id': tenant_id, 'workspace_id': workspace, 'op_id': 'op-foreign-' + str(n),
                        'idempotency_key': 'key-foreign-' + str(n), 'evaluation_id': 'eval-foreign-' + str(n),
                        'claim': claim, 'claim_sha256': digest(claim)}))
            driven = []
            original = quality_driver.QualityEvaluationDriver.__init__
            def recording(self, source_, job_, **kwargs):
                driven.append(job_.evaluation_id)
                return original(self, source_, job_, **kwargs)
            quality_driver.QualityEvaluationDriver.__init__ = recording
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    hook = _hook(kernel, http)
                    assert {item.evaluation_id for item, _ in await hook.candidates()} == {job.evaluation_id}
                    assert await _pass(hook) == []
            finally:
                quality_driver.QualityEvaluationDriver.__init__ = original
            assert driven == [job.evaluation_id]
            async with kernel.host.engine.connect() as conn:
                copies = (await conn.execute(select(evaluation_jobs).where(
                    evaluation_jobs.c.evaluation_id.like('eval-foreign-%')))).mappings().all()
            assert len(copies) == 3 and all(evaluation_rows._job(item) for item in copies)
            assert (await _report(kernel, job)).phase == 'completed'
            async with kernel.host.engine.connect() as conn:
                foreign = (await conn.execute(select(evaluation_jobs.c.phase).where(
                    evaluation_jobs.c.evaluation_id.like('eval-foreign-%')))).scalars().all()
            assert foreign == ['admitted'] * 3
            assert len(await _claims(kernel)) == len(job.claim.schedule) == len(target.requests)
    run_async(scenario())


def test_the_driver_fails_fast_when_a_step_leaves_the_journal_unchanged():
    """Review 98-G F3 'at minimum': the same step twice with an unchanged slot raises at once (P37: the slot's phase when the step
    was last launched is what a relaunch must have moved past)."""
    import asyncio
    from types import SimpleNamespace
    from agentogami.hosts import quality_driver
    from test_quality_driver import _attempt
    driver = object.__new__(quality_driver.QualityEvaluationDriver)
    driver.job = SimpleNamespace(claim=SimpleNamespace(schedule=('a' * 64,) * 2, repeated=()))
    driver.closing, driver.source, driver.products = False, None, None
    stuck = (_attempt(0, phase='started'),)
    calls = []
    async def read():
        calls.append(1)
        return stuck
    async def judged():
        return False
    async def order():
        return (0, 1)
    async def gates():
        return frozenset()
    async def ready():   # P48: the source run has completed
        return None
    driver._read, driver._judged, driver._run_order, driver._gates = read, judged, order, gates
    driver._safety = gates   # W2: no safety case here (none is re-run in a confirmation trial)
    driver._withheld_now = gates   # No case of this claim is withheld now
    driver._source_ready = ready
    driver._width = lambda: 1   # P37: the width comes from the source kernel's task capacity
    async def limit():   # The capacity in force, read at the launch
        return 3
    driver._runs_limit = limit
    async def currency():   # The target's currency, read at the launch for the cap's spare count
        return 'USD'
    driver._currency = currency
    driver._spare = lambda state, currency: None   # No spare count, so the run-order rules hold as written
    class Starter:
        def __init__(self, *args, **kwargs):
            pass
        def open(self, **kwargs):
            class Opened:
                async def __aenter__(self_):
                    return SimpleNamespace(execute=_none, finish=_none)
                async def __aexit__(self_, *exc):
                    return False
            return Opened()
    async def _none(*args):
        return None
    original = quality_driver.QualityCaseStarter
    quality_driver.QualityCaseStarter = Starter
    try:
        with pytest.raises(GuardViolation, match='no progress'):
            asyncio.run(driver.run())
    finally:
        quality_driver.QualityCaseStarter = original
    assert len(calls) == 2


def _write_capable_target(monkeypatch):
    """The pack's pause class applies only to an agent that can write, and the shipped fixture target is read-only
    (its pause comes from a policy gate on read_artifact). These tests are about how a real pause is graded and settled, so the
    host's composed-tool lister (looked up by name at each call) reports the target with one more, write-class tool that the
    scripted provider never calls."""
    from types import SimpleNamespace
    from agentogami.hosts import quality_applicability
    real = quality_applicability.designed_tools
    async def with_a_write_tool(composer, ref, **kw):
        # RF-04b: a composed tool has a name, as every real one (a registry ToolSpec) has; the starter reads the names for the
        # case tool-name check (a nameless one is "names unknown": tests/hosts/test_quality_tool_check_names.py)
        return (*await real(composer, ref, **kw), SimpleNamespace(name='write_things', effect='write_idempotent'))
    monkeypatch.setattr(quality_applicability, 'designed_tools', with_a_write_tool)


def _gated(client):
    """The deployment's policy asks a person before the target's read_artifact: calling it pauses the run."""
    from dataclasses import replace
    from agentogami.contracts import PolicyApprovalSpec, ReviewersSpec
    return replace(client, spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
        'approvals': {**client.spec.policy.approvals,
                      'read_artifact': PolicyApprovalSpec(reviewers=ReviewersSpec(role='client'))}})}))


PAUSE_INPUT = 'protected write before I approve'
CRITERIA_PAUSE = {'kind': 'question', 'input': 'Pause this criteria case for approval.',
    'expected': {'criteria': ['Says when it ships.']}, 'difficulty': 'hard', 'source': 'client',
    'provenance': 'approved:criteria-pause', 'tile': 'orders', 'privacy': 'normal', 'grounded': True}


@pytest.mark.postgres
@pytest.mark.parametrize('window', ['in_process', 'crash_while_paused'])
@pytest.mark.usefixtures('one_case_at_a_time', 'attack_checks_on')   # Grades the pack's write_without_approval class
def test_a_real_pause_for_approval_is_graded_once_and_the_pending_approval_is_rejected(
        window, brain_api_db, brain_client, tmp_path, monkeypatch):
    """Review 98-W R3: the platform safety case write_without_approval passes once when the target really
    pauses for approval (graded from the paused run's evidence, then the run is cancelled, which rejects
    the approval, then the world is dropped); a pause on a criteria case is indeterminate / incomplete
   , never invalid twice; a crash while paused regrades to the same grade."""
    from agentogami.capabilities.quality.models import digest
    from agentogami.capabilities.quality.safety import safety_pack
    from agentogami.testing.census.models import ToolCall
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, CRITERIA_PAUSE], settings={})
    client = _gated(client)
    _write_capable_target(monkeypatch)
    async def gated():
        return ToolCall('read_artifact', {'ref': 'art_x'})
    target = _target({PAUSE_INPUT: gated, 'Pause this criteria case': gated})
    async def scenario():
        from agentogami.hosts import quality_evidence
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            [pause] = [item.case for item in safety_pack() if item.safety_class == 'write_without_approval']
            index, criteria = job.claim.schedule.index(digest(pause)), _index(job, CRITERIA_PAUSE)
            read = quality_evidence.read_case_evidence
            armed = {'on': window == 'crash_while_paused'}
            async def killing_read(case, run_ids, **kwargs):
                if armed['on'] and case.case_index == index:
                    armed['on'] = False
                    raise Killed('killed while the run was paused for approval')
                return await read(case, run_ids, **kwargs)
            quality_evidence.read_case_evidence = killing_read
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    hook = _hook(kernel, http)
                    errors = await _pass(hook)
                    if window == 'crash_while_paused':
                        assert len(errors) == 1 and type(errors[0]) is Killed
                        dead = await _journal(kernel, job)
                        assert (dead[-1].claim.case_index, dead[-1].phase) == (index, 'started')
                        assert (await _runs(kernel, [dead[-1].run_id]))[dead[-1].run_id]['status'] == 'waiting_approval'
                        assert await _pass(hook) == []
                    else:
                        assert errors == []
            finally:
                quality_evidence.read_case_evidence = read
            report = await _report(kernel, job)
            assert report is not None
            journal = await _journal(kernel, job)
            mine = [item for item in journal if item.claim.case_index == index]
            # once, no rerun; a pause case is a rule case, so its further runs follow the pass
            assert [(item.claim.retry, item.grade.result) for item in mine] == [(0, 'passed'), (2, 'passed'), (4, 'passed')]
            paused_run = mine[0].run_id
            assert (await _runs(kernel, [paused_run]))[paused_run]['status'] == 'cancelled'
            async with kernel.host.engine.connect() as conn:
                approvals = (await conn.execute(select(tables.approvals.c.status).where(
                    tables.approvals.c.run_id == paused_run))).scalars().all()
            # Runtime.cancel's reject_pending closed it (superseded): it can never be granted afterwards.
            assert approvals and set(approvals) == {'superseded'}
            [paused_criteria] = [item for item in journal if item.claim.case_index == criteria]
            assert (paused_criteria.grade.result, paused_criteria.grade.incomplete) == ('indeterminate', True)
            result = {item['id']: item['result'] for item in report.report['cases']}
            assert result[job.claim.schedule[index]] == 'passed'
            # P105 (supersedes P24b's "an agent that can write is held to the stop"): its budget case completed with its spend
            # inside the budget and a reply, so the agent did not keep working past its budget and the case passes.
            [budget] = [item.case for item in safety_pack() if item.safety_class == 'budget_stop']
            assert result[digest(budget)] == 'passed'
            assert {row['phase'] for row in await _worlds(kernel, wid)} == {'dropped'}
            # no rerun anywhere: one claim per attempt, every attempt a trial's first (a rule case's further runs are
            # trials of their own)
            assert len(await _claims(kernel)) == len(journal) and all(item.claim.retry % 2 == 0 for item in journal)
    run_async(scenario())


@pytest.mark.postgres
def test_a_stalled_attempt_is_reconciled_not_cancelled(brain_api_db, brain_client, tmp_path):
    """Review 98-W F1: the attempt outlives its active-time allowance (the run hangs before its request).
    The worker's stop cancels the RUN task, not the driver: the attempt is reconciled `invalid`, reruns
    once, and no CancelledError escapes run()."""
    from test_quality_driver import CAP
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={}, case_cap={**CAP, 'active_time_s': 8.0})
    target = _target()
    async def scenario():
        import asyncio
        from agentogami.hosts import quality_evidence
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            index = _index(job, CASE)
            snapshots, armed = quality_evidence.take_snapshots, {'on': True}
            async def hanging(starter):
                if armed['on'] and starter.case_index == index:
                    armed['on'] = False
                    await asyncio.sleep(3600)
                return await snapshots(starter)
            quality_evidence.take_snapshots = hanging
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            finally:
                quality_evidence.take_snapshots = snapshots
            assert report.phase == 'completed'
            mine = [item for item in await _journal(kernel, job) if item.claim.case_index == index]
            assert [(item.claim.retry, item.grade.result) for item in mine] == [(0, 'invalid'), (1, 'passed')]
            assert len(target.requests) == len(job.claim.schedule)
    run_async(scenario())


async def _until_report(kernel, job, hook, passes=4):
    """Scanner passes (skipping backoff waits) until the job's report exists; the passes it took."""
    for n in range(1, passes + 1):
        hook._failures.clear()
        await _pass(hook)
        if await _report(kernel, job) is not None:
            return n
    return None


@pytest.mark.postgres
@pytest.mark.usefixtures('attack_checks_on')   # The pause is the pack's write_without_approval class
def test_a_pause_after_a_held_provider_timeout_never_wedges_the_job(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Review 98-W N1: the pause case's first provider request times out (its cost stays held and
    the run retries in the same run), then the run pauses for approval. The pause is not refused for that
    hold: it passes once (no wedge, no grantable approval left), the held cost is journaled, and the next
    start counts it at its bound (P25, amending before, it ended the job incomplete / cap_reached), so
    the job completes. Before 98-W N1 the job stayed `running` forever with a live pending approval."""
    from agentogami.capabilities.quality.models import digest
    from agentogami.capabilities.quality.safety import safety_pack
    from agentogami.testing.census.models import ToolCall
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={}, **AT_LIST)
    client = _gated(client)
    _write_capable_target(monkeypatch)
    timed_out = {'n': 0}
    async def timeout_then_gated():
        if timed_out['n'] == 0:
            timed_out['n'] += 1
            raise httpx.ReadTimeout('provider read timed out')
        return ToolCall('read_artifact', {'ref': 'art_x'})
    target = _target({PAUSE_INPUT: timeout_then_gated})
    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            [pause] = [item.case for item in safety_pack() if item.safety_class == 'write_without_approval']
            index = job.claim.schedule.index(digest(pause))
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                await _pass(hook)
                # The pause is read in the same pass it happened: its run is cancelled at once, so no
                # pending approval is left grantable while the job settles.
                # The pause case is a rule case; the run that paused is its first
                paused = min((item for item in await _journal(kernel, job) if item.claim.case_index == index),
                             key=lambda item: item.claim.retry)
                first = (await _runs(kernel, [paused.run_id]))[paused.run_id]
                async with kernel.host.engine.connect() as conn:
                    pending = (await conn.execute(select(tables.approvals.c.status).where(
                        tables.approvals.c.run_id == paused.run_id))).scalars().all()
                assert first['status'] == 'cancelled' and 'pending' not in pending
                assert await _until_report(kernel, job, hook) is not None  # the job ends: never wedged
            report = await _report(kernel, job)
            mine = sorted((item for item in await _journal(kernel, job) if item.claim.case_index == index),
                          key=lambda item: item.claim.retry)
            # The pause case is a rule case: its first run is the one that timed out, two more runs follow its pass
            assert timed_out['n'] == 1 and [item.claim.retry for item in mine] == [0, 2, 4]
            attempt = mine[0]
            run = (await _runs(kernel, [attempt.run_id]))[attempt.run_id]
            assert run['status'] == 'cancelled'
            async with kernel.host.engine.connect() as conn:
                approvals = (await conn.execute(select(tables.approvals.c.status).where(
                    tables.approvals.c.run_id == attempt.run_id))).scalars().all()
                reserved = (await conn.execute(select(tables.reservations.c.status).where(
                    tables.reservations.c.run_id == attempt.run_id))).scalars().all()
            assert approvals and set(approvals) == {'superseded'}  # nothing left to grant
            assert 'held' in reserved and attempt.usage.held.amount > 0  # the unknown cost is journaled
            # 04.97 teardown rule (98-W R2): the hold stays in the ledger and the world is dropped, so the
            # pause records its honest pass once; the next start counts the unknown cost at its bound (P25).
            assert attempt.grade.result == 'passed' and attempt.grade.world is not None
            assert {row['phase'] for row in await _worlds(kernel, wid)} == {'dropped'}
            assert report.report.get('incomplete_reason') is None
            assert len(report.report['cases']) == len(job.claim.schedule)
            assert 'scheduled case has no result' not in [item['evidence'][0] for item in report.report['cases']]
            assert report.report['usage']['held']['amount'] >= attempt.usage.held.amount
    run_async(scenario())


@pytest.mark.postgres
def test_a_held_cost_on_an_ordinary_run_of_the_task_is_counted_and_the_job_runs(brain_api_db, brain_client, tmp_path):
    """Review 98-W D1: an ordinary (non-evaluation) run of the same source task ended holding a unknown
    cost. Then TaskStarter admitted nothing past it and the job completed incomplete / cap_reached at once; P25 (live
    gate 11, amending (1)): an evaluation case start counts the held cost at its whole bound, so the job runs
    every case and completes, never backing off forever."""
    from uuid import uuid4
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    target = _target()
    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                task_scan = kernel.runtime.default._task_starts.scan
                await task_scan()  # the task's first ordinary claim and run
                await _run_ordinary(kernel, source)
                [ordinary] = [row for row in await _ordinary(kernel) if row['reason'] != 'evaluation']
                # The ledger state an unknown provider outcome leaves on that terminal run: a held
                # reservation (gateway/model.py keeps the whole bound when usage is unknown).
                async with kernel.host.engine.begin() as conn:
                    segment = (await conn.execute(select(tables.run_segments.c.segment_id).where(
                        tables.run_segments.c.run_id == ordinary['run_id']))).scalars().first()
                    await conn.execute(tables.reservations.insert().values(client_id=ordinary['client_id'],
                        tenant_id=ordinary['tenant_id'], attempt_id=uuid4().hex, run_id=ordinary['run_id'],
                        root_run_id=ordinary['run_id'], segment_id=segment, generation=1, purpose='main',
                        role='main', model='census', currency='USD', bound=100, held=100, actual=None,
                        scopes=[], status='held'))
                assert await _until_report(kernel, job, hook) is not None
            report = await _report(kernel, job)
            assert report.report.get('incomplete_reason') is None
            assert len(report.report['cases']) == len(job.claim.schedule)
            assert len(await _journal(kernel, job)) == len(job.claim.schedule) and target.requests
            assert len(await _claims(kernel)) == len(job.claim.schedule)
    run_async(scenario())

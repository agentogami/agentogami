"""04.99 (1)-(6) T04.99a/f: a seeded failure is fixed in a candidate only, on the real native host.

Real approved design, publication, tasks, evaluations (baseline of the committed build, then of a stored
candidate), driver, runs and report cards; the provider is the only fake. The loop has no state of its own:
every step is read back from stored rows.
"""
import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client, _headers  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve, _turn
from test_quality_driver import (CAP, TOTAL, _case, _driver_fixture, brain_api_db)  # noqa: F401  (fixture)
from test_quality_driver import _no_deployment_judge  # noqa: F401  (autouse: code-graded mechanics, no judge)
from test_quality_starter import _approve, _published
from agentogami.capabilities.quality import build_task_rows, improvement
from agentogami.capabilities.quality.candidate_rows import candidates
from agentogami.capabilities.quality.tables import evaluation_jobs
from agentogami.contracts import GuardViolation, SpecRef
from agentogami.hosts.task_schema import tasks
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

SEEDED = _case('seeded', {'answer': 'Shipped'}, kind='question', text='Has it shipped?')
FIX = 'CANDIDATE_FIX: state the shipping status.'


def _seeded_target():
    """The seeded failure: the committed instructions answer 'Done'; the candidate's say 'Shipped'."""
    async def reply(sent):
        body = sent.body.decode()
        if 'What is the status?' in body:
            return Text('Ready')
        return Text('Shipped' if FIX in body and 'Has it shipped?' in body else 'Done')
    return CensusTransport('anthropic', [reply] * 80)


async def _owner(kernel):
    return (await kernel.composer._authority.current(kernel.spec_ref.client_id, 't1', 'u1')).principal


async def _drive(kernel, job, products, target):
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    async with httpx.AsyncClient(transport=target) as http:
        return await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)


async def _task(kernel, client_id):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tasks).where(tasks.c.client_id == client_id,
            tasks.c.objective == 'SOURCE_TASK_ORACLE_NEVER_VISIBLE'))).mappings().one()


async def _candidate(api, kernel, source, products, wid, task_id, text=FIX):
    base = products.store().status(wid)['spec_ref']
    source._replies.extend([ToolCall('edit_candidate', dict(workspace_id=wid, task=task_id, base=base, parent=None,
        operations=[dict(kind='instructions', text=text, reason='The seeded failure never states the status.')])),
        Text('Edited')])
    await _turn(api, kernel, wid, 'improve-edit-' + str(abs(hash(text))))
    async with kernel.host.engine.connect() as conn:
        [row] = [row for row in (await conn.execute(select(candidates).where(
            candidates.c.workspace_id == wid))).mappings().all() if row['payload']['spec']['instructions'] == text]
    return SpecRef(client_id=row['client_id'], name=row['payload']['spec']['name'],
                   version=row['payload']['spec']['version'], spec_hash=row['payload']['spec_hash'])


async def _evaluate(api, kernel, source, wid, task_id, job, ref):
    request = job.claim.request
    source._replies.extend([ToolCall('eval_run', dict(workspace_id=wid, task=task_id,
        set_version=request.set_version, set_sha256=request.set_sha256, fixture_version=request.fixture_version,
        fixture_sha256=request.fixture_sha256, agent_version=ref.model_dump(mode='json'),
        total_limits=request.total_limits.model_dump(mode='json'),
        case_limits=request.case_limits.model_dump(mode='json'))), Text('Admitted')])
    run = await _turn(api, kernel, wid, 'improve-eval')   # No eval card; the build approval authorizes it
    from agentogami.capabilities.quality import evaluation_rows
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).mappings().all()
    [second] = [evaluation_rows._job(row) for row in rows if row['evaluation_id'] != job.evaluation_id]
    return second


def _host(kernel, products):
    from agentogami.hosts.quality_improvement import QualityImprovement
    from agentogami.hosts.report_card_routes import quality_evaluation
    evaluation = quality_evaluation(kernel, products, kernel.composer._authority)
    return QualityImprovement(evaluation, units=kernel.host.units), evaluation


async def _live(products, wid):
    store = products.store()
    return {str(path.relative_to(store._find(wid))): path.read_bytes()
            for path in store._find(wid).rglob('*') if path.is_file()}


@pytest.mark.postgres
def test_seeded_failure_fixed_in_candidate_only(brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, SEEDED], settings={}, task_tools=('eval_run', 'edit_candidate'))
    target = _seeded_target()
    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            baseline_job = await _published(api, kernel, wid)
            baseline = await _drive(kernel, baseline_job, products, target)
            seeded = baseline_job.claim.schedule[[c for c in baseline_job.claim.schedule].index(
                next(i for i in baseline_job.claim.schedule if i in {r['id'] for r in baseline.report['cases']
                     if r['name'] == SEEDED['input']}))]
            assert {r['id']: r['result'] for r in baseline.report['cases']}[seeded] == 'indeterminate'
            actor, task = await _owner(kernel), await _task(kernel, kernel.spec_ref.client_id)
            committed, live = products.store().status(wid)['spec_ref'], await _live(products, wid)
            improvement_host, evaluation = _host(kernel, products)
            # Before any candidate: the first step is the critic.
            assert (await improvement_host.step(actor, wid, task['task_id'], baseline_job.evaluation_id)).kind == 'critique'
            ref = await _candidate(api, kernel, source, products, wid, task['task_id'])
            # The candidate exists but is not evaluated: the next step is its evaluation (resumable from rows).
            pending = await improvement_host.step(actor, wid, task['task_id'], baseline_job.evaluation_id)
            assert pending.kind == 'evaluate' and pending.candidate_id is not None
            job = await _evaluate(api, kernel, source, wid, task['task_id'], baseline_job, ref)
            assert job.claim.request.agent_version == ref
            report = await _drive(kernel, job, products, target)
            assert report.phase == 'completed'
            result = {r['id']: r['result'] for r in report.report['cases']}
            assert result[seeded] == 'passed'                                   # the seeded failure is fixed ...
            [round_] = await improvement_host.rounds(actor, wid, task['task_id'])
            assert round_.card['comparison']['net_passes'] == 1 and round_.card['comparison']['regressions'] == 0
            [verdict] = improvement.verdicts([round_], await improvement_host.baseline_pins(
                actor, wid, baseline_job.evaluation_id))
            assert verdict.kept and verdict.net_passes == 1
            # The safety pack still fails in this fixture, so the threshold is not met: the loop goes on.
            after = await improvement_host.step(actor, wid, task['task_id'], baseline_job.evaluation_id)
            assert after.kind == 'critique' and after.best == round_.candidate_id
            # A fresh host instance reads the same step: no in-memory loop state.
            again, _ = _host(kernel, products)
            assert await again.step(actor, wid, task['task_id'], baseline_job.evaluation_id) == after
            # ... and the live version never changed.
            assert products.store().status(wid)['spec_ref'] == committed
            assert await _live(products, wid) == live
            spec = await kernel.composer._snapshot(baseline_job.claim.request.agent_version)
            assert spec.instructions != FIX
    run_async(scenario())


@pytest.mark.postgres
def test_the_host_marks_the_build_task_before_the_model_is_started(brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={}, task_tools=('eval_run', 'edit_candidate'))
    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _drive(kernel, job, products, _seeded_target())
            actor, task = await _owner(kernel), await _task(kernel, kernel.spec_ref.client_id)
            ref = await _candidate(api, kernel, source, products, wid, task['task_id'])
            improvement_host, _ = _host(kernel, products)
            base = job.evaluation_id
            seen = []

            async def marker():
                async with kernel.host.engine.connect() as conn:
                    return await build_task_rows.read(conn, actor.client_id, actor.tenant_id, task['task_id'])

            async def start_model(plan):
                seen.append((plan, await marker()))
                return 'started'
            # A committed build, a foreign candidate or a missing task never reaches the model, and writes no marker.
            committed = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
            for bad in (committed, ref.model_copy(update={'spec_hash': 'f' * 64})):
                with pytest.raises(GuardViolation):
                    await improvement_host.begin_round(actor, wid, task['task_id'], base, bad, start_model)
            with pytest.raises(GuardViolation):
                await improvement_host.begin_round(actor, wid, 'no-such-task', base, ref, start_model)
            assert seen == [] and await marker() is None
            assert await improvement_host.begin_round(actor, wid, task['task_id'], base, ref, start_model) == 'started'
            [(plan, marked)] = seen
            assert marked is not None and marked.candidate == ref and marked.task_id == task['task_id']   # marker first
            assert plan.candidate == ref and plan.task_id == task['task_id']
            # A replay is the same marker; the model is started again only because the caller asks again.
            await improvement_host.begin_round(actor, wid, task['task_id'], base, ref, start_model)
            assert (await marker()) == marked
            # F3: the cap is a bound, not a derivation. Candidates 2 and 3 are rounds; a 4th is never marked or started.
            for number in (2, 3, 4):
                later = await _candidate(api, kernel, source, products, wid, task['task_id'], text=FIX + str(number))
                if number < 4:
                    continue
                before = len(seen)
                with pytest.raises(GuardViolation, match='first 3 rounds'):
                    await improvement_host.begin_round(actor, wid, task['task_id'], base, later, start_model)
                assert len(seen) == before and (await marker()) == marked
            from agentogami.capabilities.quality.improvement import MAX_ROUNDS
            assert len(await improvement_host.rounds(actor, wid, task['task_id'])) == 4 > MAX_ROUNDS
    run_async(scenario())

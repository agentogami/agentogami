"""04.98 concrete activation findings, using the authentic native fixture.

Only provider/identity-clock/resource-I/O seams are controlled. Task, operation,
approval, case claim, run binding, budget and world remain their actual writers.
"""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _who
from test_api import no_network
from test_brain_mounting_union import _serve
from test_quality_starter import _fixture, _published
from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.tables import evaluation_attempts, evaluation_jobs, versions, worlds
from agentogami.contracts import Cost, GuardViolation, ReservationPurpose, RunStatus, Scope, VerificationStatus
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import isolated_schema, run_async


@pytest.fixture
def brain_api_db(pg_schema):
    # Each attack uses one authentic task/job. Avoid sharing persisted source
    # tasks across parametrized native fixtures in this module.
    from agentogami.kernel.state.migrate import upgrade
    with isolated_schema(pg_schema.url) as schema:
        async def migrate():
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()
        run_async(migrate())
        yield schema


async def _empty_case(kernel, job):
    async with kernel.host.engine.connect() as conn:
        assert not (await conn.execute(select(evaluation_attempts).where(
            evaluation_attempts.c.evaluation_id == job.evaluation_id))).first()
        assert not (await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).first()
        current = (await conn.execute(select(evaluation_jobs).where(
            evaluation_jobs.c.evaluation_id == job.evaluation_id))).mappings().one()
        assert evaluation_rows._job(current) == job


@pytest.mark.postgres
def test_quality_review_active_source_defers_without_claim_and_completed_source_is_immutable(
        brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    target_model = CensusTransport('anthropic', [Text('Ready')])
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            # Pause only the provider reply AFTER the successful eval operation;
            # its source run is still RUNNING at this actual native boundary.
            async def source_finishes(_):
                from agentogami.hosts.quality_starter import QualityCaseStarter, EvaluationSourcePending
                async with kernel.host.engine.connect() as conn:
                    row = (await conn.execute(select(evaluation_jobs).where(
                        evaluation_jobs.c.workspace_id == wid))).mappings().one()
                job = evaluation_rows._job(row)
                async with kernel.host.units(scope_of(_who(settings.client_id))) as uow:
                    assert (await uow.runs.get(job.claim.run_id)).status is RunStatus.RUNNING
                async with httpx.AsyncClient(transport=target_model) as http:
                    with pytest.raises(EvaluationSourcePending, match='completion is pending'):
                        async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as active:
                            await active.start()
                            pytest.fail('active source admitted a case')
                await _empty_case(kernel, job)
                assert not target_model.requests
                return Text('Admitted')
            source._replies[-1] = source_finishes
            job = await _published(api, kernel, wid)
            async with kernel.host.units(scope_of(_who(settings.client_id))) as uow:
                before = await uow.runs.get(job.claim.run_id)
            assert before.status is RunStatus.COMPLETED
            await kernel.runtime.cancel(job.claim.run_id, _who(settings.client_id))
            assert await kernel.runtime.recover(job.claim.run_id) is None
            async with kernel.host.units(scope_of(_who(settings.client_id))) as uow:
                assert await uow.runs.get(job.claim.run_id) == before
            from agentogami.hosts.quality_starter import QualityCaseStarter
            async with httpx.AsyncClient(transport=target_model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    evidence = await case.execute()
                    assert evidence.result.status is RunStatus.COMPLETED
                    assert evidence.result.verification_status is VerificationStatus.NOT_REQUESTED
            assert len(target_model.requests) == 1
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('transition', ['cancel', 'recover'])
def test_quality_review_pending_source_cancel_or_recovery_never_becomes_case_authority(
        brain_api_db, brain_client, tmp_path, transition, monkeypatch):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter, EvaluationSourcePending
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            entered, finish = asyncio.Event(), asyncio.Event()
            async def source_pauses(_):
                entered.set()
                await finish.wait()
                return Text('Admitted')
            source._replies[-1] = source_pauses
            publication = asyncio.create_task(_published(api, kernel, wid))
            ready = asyncio.create_task(entered.wait())
            try:
                # Native build/task/set/fixture approvals precede this pause.
                # Surface their real failure instead of hiding it as an event
                # timeout; allow setup margin under concurrent lane activity.
                done, _ = await asyncio.wait({publication, ready}, timeout=120,
                    return_when=asyncio.FIRST_COMPLETED)
                if publication in done:
                    await publication
                    pytest.fail('source publication ended before its provider pause')
                assert ready in done, 'native source setup did not reach its provider pause'
                await ready
                async with kernel.host.engine.connect() as conn:
                    row = (await conn.execute(select(evaluation_jobs).where(
                        evaluation_jobs.c.workspace_id == wid))).mappings().one()
                job = evaluation_rows._job(row)
                async with httpx.AsyncClient(transport=model) as http:
                    with pytest.raises(EvaluationSourcePending):
                        async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as active:
                            await active.start()
                            pytest.fail('active source admitted a case')
                    if transition == 'cancel':
                        await kernel.runtime.cancel(job.claim.run_id, _who(settings.client_id))
                    else:
                        runtime = await kernel.runtime._for_run(job.claim.run_id)
                        async with kernel.host.units(scope_of(_who(settings.client_id))) as uow:
                            run = await uow.runs.get(job.claim.run_id)
                        with monkeypatch.context() as patch:
                            patch.setattr(runtime, '_clock', lambda: run.lease_expires_at + timedelta(seconds=1))
                            assert await runtime.recover(run.run_id) is RunStatus.INTERRUPTED
                    with pytest.raises(GuardViolation, match='source run changed|exact consumed build approval|did not complete'):
                        async with QualityCaseStarter(kernel, job, products=products).open(http_client=http):
                            pytest.fail('cancelled/recovered source admitted a case')
                    await _empty_case(kernel, job)
                    assert not model.requests
            finally:
                finish.set()
                if not publication.done():
                    publication.cancel()
                if not ready.done():
                    ready.cancel()
                await asyncio.gather(ready, return_exceptions=True)
                await asyncio.gather(publication, return_exceptions=True)
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('kind,state', [('set','quarantined'), ('case','retired'), ('fixture','retired')])
def test_quality_review_live_quality_versions_refuse_after_open_without_allocating(
        brain_api_db, brain_client, tmp_path, kind, state):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    # Corrupt only the live visibility flag after the immutable
                    # pins have been read. Neither payload nor hash changes.
                    async with kernel.host.engine.begin() as conn:
                        await conn.execute(update(versions).where(versions.c.workspace_id == wid,
                            versions.c.kind == kind).values(state=state))
                    with pytest.raises(GuardViolation, match='approved quality'):
                        await case.start()
                    await _empty_case(kernel, job)
            assert not model.requests
    run_async(scenario())


@pytest.mark.postgres
def test_quality_review_operation_generation_pin_and_system_scope_keep_exact_tenant(
        brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    async with kernel.host.units(Scope.system(settings.client_id)) as uow:
                        scoped = case.scoped(uow)
                        assert scoped.session is uow.session
                        assert scoped.scope == scope_of(case.principal)
                        assert await case.current(uow) == case.principal
                    async with kernel.host.engine.begin() as conn:
                        await conn.execute(update(tables.operations).where(tables.operations.c.op_id == job.claim.op_id)
                            .values(generation=job.claim.generation + 1))
                    with pytest.raises(GuardViolation, match='exact consumed build approval'):   # The job's approval is the build's
                        await case.start()
                    await _empty_case(kernel, job)
                    async with kernel.host.engine.begin() as conn:
                        await conn.execute(update(tables.operations).where(tables.operations.c.op_id == job.claim.op_id)
                            .values(generation=job.claim.generation))
                    run_id = await case.start()
                    async with kernel.host.engine.connect() as conn:
                        row = dict((await conn.execute(select(starts).where(starts.c.run_id == run_id))).mappings().one())
                    # Keep the fingerprint internally valid: tenant refusal must
                    # come from the exact job binding, not a malformed digest.
                    from agentogami.hosts.task_starter import _digest
                    row['tenant_id'] = 'other-review-tenant'
                    frozen = {key:value for key,value in row.items() if key not in
                        {'fingerprint','retired_by','retired_at','retirement_reason'}}
                    frozen.update(status='pending',run_id=None,context_exhausted_generation=None)
                    row['fingerprint'] = _digest(frozen)
                    async with kernel.host.units(Scope.system(settings.client_id)) as uow:
                        with pytest.raises(GuardViolation, match='claim tenant changed'):
                            await case.check_claim(uow, row)
                    await case.target.runtime.cancel(run_id, case.principal)
            assert not model.requests
    run_async(scenario())


@pytest.mark.postgres
def test_quality_review_replay_rechecks_owner_after_workspace_verification(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter
        from agentogami.kernel.runtime import workspace_reads
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    run_id = await case.start()
                    actual = workspace_reads.verified_workspace
                    authority = case.authority
                    revoked = False
                    class Authority:
                        async def current(self, *args):
                            return None if revoked else await authority.current(*args)
                    case.authority = Authority()
                    async def verified(*args, **kwargs):
                        nonlocal revoked
                        result = await actual(*args, **kwargs)
                        revoked = True
                        return result
                    with monkeypatch.context() as patch:
                        patch.setattr(workspace_reads, 'verified_workspace', verified)
                        with pytest.raises(GuardViolation, match='current owner authority'):
                            await case.start()
                    revoked = False
                    assert await case.start() == run_id
                    await case.target.runtime.cancel(run_id, case.principal)
            assert not model.requests
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('limit', ['deadline', 'active_time'])
def test_quality_review_final_authority_wait_expiry_rolls_back_real_budget(
        brain_api_db, brain_client, tmp_path, limit):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter
        from agentogami.kernel.budget import Admitted
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    run_id = await case.start()
                    runtime = case.target.runtime.default
                    moment = [runtime._clock()]
                    runtime._clock = lambda: moment[0]
                    runtime._budget._clock = runtime._clock
                    [lease] = await case.target.runtime.claim('review-expiry', 1)
                    async with kernel.host.engine.begin() as conn:
                        row = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
                        scope = dict(row['scope'])
                        if limit == 'deadline':
                            deadline = moment[0] + timedelta(seconds=1)
                            scope['deadline'] = deadline.isoformat()
                            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run_id)
                                .values(scope=scope, deadline=deadline))
                        else:
                            scope['limits'] = {**scope['limits'], 'active_time_s': 1.0}
                            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(scope=scope))
                    authority, calls = case.target_authority, []
                    class Authority:
                        async def current(self, *args):
                            result = await authority.current(*args)
                            calls.append(1)
                            if len(calls) == 3:
                                # Pair1 is guard.current; pair2 is its final hook,
                                # after actual budget rows/reservation are written.
                                moment[0] += timedelta(seconds=2)
                            return result
                    case.target_authority = Authority()
                    async with kernel.host.units(lease.scope) as uow:
                        run = await uow.runs.get(run_id)
                        deps = runtime._recovery_deps(run, lease.segment_id)
                    with pytest.raises(GuardViolation, match='target time allowance ended'):
                        async with kernel.host.units(lease.scope) as uow:
                            outcome = await runtime._budget.admit(uow, 'review-expired-attempt',
                                runtime._budget.scope_keys(deps.identity), Cost(amount=1, currency='USD'),
                                ReservationPurpose.MAIN, fence=lease.fence, segment_id=lease.segment_id,
                                role='main', model='anthropic:claude')
                            assert isinstance(outcome, Admitted)
                    assert len(calls) >= 4
                    async with kernel.host.engine.connect() as conn:
                        assert not (await conn.execute(select(tables.reservations).where(
                            tables.reservations.c.attempt_id == 'review-expired-attempt'))).first()
                        budget = (await conn.execute(select(tables.budget_scopes).where(
                            tables.budget_scopes.c.key == run_id))).mappings().one()
                        assert (budget['held'], budget['model_requests']) == (0, 0)
                    assert not model.requests
                    await case.target.runtime.release(lease)
                    await case.target.runtime.recover(run_id)
                    await case.target.runtime.cancel(run_id, case.principal)
    run_async(scenario())


@pytest.mark.postgres
def test_quality_review_real_world_drop_failure_retains_pending_and_cannot_pass(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [Text('Ready')])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    async def drop_fails(*args):
                        raise OSError('review resource DROP failed')
                    try:
                        with monkeypatch.context() as patch:
                            patch.setattr(case.world.resources, 'drop', drop_fails)
                            with pytest.raises(GuardViolation, match='cleanup is incomplete'):
                                await case.execute()
                        async with kernel.host.engine.connect() as conn:
                            row = (await conn.execute(select(worlds).where(
                                worlds.c.world_id == case.record.world_id))).mappings().one()
                            assert row['phase'] == 'cleanup_pending'
                        async with case.world.resources.locked(case.record.resource_name) as conn:
                            assert await case.world.resources.exists(conn, case.record.resource_name)
                    finally:
                        # Also remove the REAL resource when a causal plant
                        # makes pytest.raises fail before the assertions above.
                        if case.record is not None:
                            assert await case.world.close(case.record)
                    async with kernel.host.engine.connect() as conn:
                        assert (await conn.execute(select(worlds.c.phase).where(
                            worlds.c.world_id == case.record.world_id))).scalar_one() == 'dropped'
            assert len(model.requests) == 1
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('tamper', ['not_the_build', 'eval_card'])
def test_quality_review_a_job_runs_only_under_the_clients_build_approval(brain_api_db, brain_client, tmp_path, tamper):
    """The job's approval is the client's build approval (no eval card). The starter refuses a case when that
    approval's operation is not the workspace's brain.build_agent, or when the admitting eval operation carries an
    approval of its own, and nothing reaches the target model."""
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with kernel.host.engine.connect() as conn:
                build_op = (await conn.execute(select(tables.approvals.c.op_id).where(
                    tables.approvals.c.approval_id == job.claim.approval_id))).scalar_one()
            async with kernel.host.engine.begin() as conn:   # the planted record, written as data
                if tamper == 'not_the_build':
                    await conn.execute(update(tables.operations).where(tables.operations.c.op_id == build_op)
                        .values(tool='brain.not_a_build'))
                else:
                    await conn.execute(update(tables.operations).where(tables.operations.c.op_id == job.claim.op_id)
                        .values(approval_id=job.claim.approval_id))
            async with httpx.AsyncClient(transport=model) as http:
                with pytest.raises(GuardViolation, match='exact consumed build approval'):
                    async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                        await case.start()
            assert not model.requests
    run_async(scenario())

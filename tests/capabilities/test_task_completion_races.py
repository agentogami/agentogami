"""T04.92: real completion/dispatch transactions and event-controlled races."""
import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update

from agentogami.contracts import GuardViolation, NotFound, PolicyApprovalSpec, StateUnavailable, StaleGeneration
from agentogami.kernel.dispatch.ask_unit import FencedApproval
from agentogami.testing import tasks
from test_task_completion import completion_harness, verifying_task


async def blocked_by_lock(engine, pid, finished):
    async def poll():
        while not finished.is_set():
            async with engine.connect() as conn:
                blocked = (await conn.execute(text('SELECT cardinality(pg_blocking_pids(:pid))'),
                                               {'pid': pid})).scalar_one()
            if blocked:
                return True
        return False
    return await asyncio.wait_for(poll(), 10)


@pytest.mark.postgres
@pytest.mark.parametrize('expire', [False, True])
def test_t0492_pending_verification_cannot_enter_completion_commit_window(pg_schema, monkeypatch, expire):
    harness = completion_harness(pg_schema)
    original_client = harness._client
    policy = original_client.spec.policy.model_copy(update={'approvals': {
        'verify_task': PolicyApprovalSpec(reviewers={'role': 'supervisor'})}})
    harness._client = replace(original_client, spec=original_client.spec.model_copy(update={'policy': policy}))
    async def scenario(kernel):
        session, task_id = await verifying_task(harness, kernel)
        run = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                session=session+'-pending', key=uuid4().hex)
        [lease] = await kernel.runtime.claim('completion-pending-race', 1)
        requested, enter_request, owns_run, returned = [asyncio.Event() for _ in range(4)]
        reading, release = asyncio.Event(), asyncio.Event()
        observed = {}
        original_request = FencedApproval.request
        async def request(self, deps, prepared, ask, **kwargs):
            requested.set()
            await enter_request.wait()
            async def fenced(uow, fence):
                record = await self.fence(uow, fence)
                observed['pid'] = (await uow.session.execute(text('SELECT pg_backend_pid()'))).scalar_one()
                owns_run.set()
                return record
            result = await original_request(replace(self, fence=fenced), deps, prepared, ask, **kwargs)
            returned.set()
            return result
        monkeypatch.setattr(FencedApproval, 'request', request)
        raw = kernel.composer._verification.artifacts
        original_open = raw.open
        async def open_blob(ref):
            value = await original_open(ref)
            if asyncio.current_task().get_name() == 'completion-pending-owner':
                reading.set()
                await release.wait()
            return value
        monkeypatch.setattr(raw, 'open', open_blob)
        pending = asyncio.create_task(kernel.runtime.execute(lease))
        await asyncio.wait_for(requested.wait(), 10)
        completion = asyncio.create_task(kernel.runtime._task_starts.complete(harness.principal, task_id, 2),
                                         name='completion-pending-owner')
        try:
            await asyncio.wait_for(reading.wait(), 10)
            enter_request.set()
            await asyncio.wait_for(owns_run.wait(), 10)
            assert await blocked_by_lock(kernel.host.engine, observed['pid'], returned), (
                'pending verification committed between completion evidence read and COMMIT')
            assert not returned.is_set()
            if expire:
                harness.clock.advance(31)
        finally:
            release.set()
            enter_request.set()
            completed, pending_result = await asyncio.wait_for(asyncio.gather(completion, pending, return_exceptions=True), 15)
        assert completed['state'] == 'done'
        if expire:
            from agentogami.kernel.state import tables
            assert isinstance(pending_result, StaleGeneration)
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run))).all(), 'expired pending request committed after the policy wait'
        else:
            assert pending_result is None
            assert returned.is_set(), 'request must resume after completion releases policy lock'
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0492_concurrent_completions_have_one_terminal_cas(pg_schema):
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        complete = kernel.runtime._task_starts.complete
        results = await asyncio.gather(*(complete(harness.principal, task_id, 2) for _ in range(2)),
                                       return_exceptions=True)
        assert sum(isinstance(result, dict) and result['state'] == 'done' for result in results) == 1
        assert sum(isinstance(result, GuardViolation) for result in results) == 1
        row = (await tasks.rows(kernel, harness))['tasks'][0]
        assert (row['state'], row['revision']) == ('done', 3)
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0492_authority_revoked_during_evidence_rolls_back_completion(pg_schema, monkeypatch):
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        authority = kernel.composer._authority
        original_current = authority.current
        revoked = []
        async def current(client, tenant, subject):
            return None if revoked and subject == harness.principal.subject_id else await original_current(client, tenant, subject)
        monkeypatch.setattr(authority, 'current', current)
        raw = kernel.composer._verification.artifacts
        original_open = raw.open
        async def revoke(ref):
            value = await original_open(ref)
            revoked.append(True)
            return value
        monkeypatch.setattr(raw, 'open', revoke)
        with pytest.raises(GuardViolation, match='authority'):
            await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        assert revoked
        row = (await tasks.rows(kernel, harness))['tasks'][0]
        assert (row['state'], row['revision']) == ('verifying', 2)
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('landed', [False, True])
def test_t0492_uncertain_completion_commit_never_replays_itself(pg_schema, monkeypatch, landed):
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.ext.asyncio import AsyncSession
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        original = AsyncSession.commit
        commits = []
        async def commit(session):
            if asyncio.current_task().get_name() == 'uncertain-task-completion':
                commits.append(True)
                if landed:
                    await original(session)
                raise OperationalError('COMMIT', {}, OSError('lost acknowledgement'))
            return await original(session)
        monkeypatch.setattr(AsyncSession, 'commit', commit)
        with pytest.raises(StateUnavailable) as raised:
            await asyncio.create_task(kernel.runtime._task_starts.complete(harness.principal, task_id, 2),
                                       name='uncertain-task-completion')
        assert raised.value.commit_unknown and len(commits) == 1
        row = (await tasks.rows(kernel, harness))['tasks'][0]
        assert (row['state'], row['revision']) == (('done', 3) if landed else ('verifying', 2))
        # Explicit caller recovery reads durable state; the service never retries.
        if landed:
            with pytest.raises(GuardViolation, match='revision'):
                await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        else:
            assert (await kernel.runtime._task_starts.complete(harness.principal, task_id, 2))['revision'] == 3
        assert len(commits) == 1
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('winner', ['revoke', 'completion'])
def test_t0492_task_membership_and_completion_serialize(pg_schema, monkeypatch, winner):
    from agentogami.hosts.task_schema import tasks as task_table
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        async def revoke(conn):
            await conn.execute(update(task_table).where(task_table.c.client_id == harness.client_id,
                task_table.c.task_id == task_id).values(owner_subject_id='new-owner', members=[], revision=3))
        if winner == 'revoke':
            async with kernel.host.engine.begin() as conn:
                await revoke(conn)
            with pytest.raises(NotFound):
                await kernel.runtime._task_starts.complete(harness.principal, task_id, 3)
            assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'verifying'
            return
        reading, release, writing, written = [asyncio.Event() for _ in range(4)]
        raw = kernel.composer._verification.artifacts
        original = raw.open
        async def open_blob(ref):
            value = await original(ref)
            reading.set()
            await release.wait()
            return value
        monkeypatch.setattr(raw, 'open', open_blob)
        observed = {}
        async def writer():
            async with kernel.host.engine.begin() as conn:
                observed['pid'] = (await conn.execute(text('SELECT pg_backend_pid()'))).scalar_one()
                writing.set()
                await revoke(conn)
            written.set()
        completion = asyncio.create_task(kernel.runtime._task_starts.complete(harness.principal, task_id, 2))
        await asyncio.wait_for(reading.wait(), 10)
        mutation = asyncio.create_task(writer())
        try:
            await asyncio.wait_for(writing.wait(), 10)
            assert await blocked_by_lock(kernel.host.engine, observed['pid'], written)
            assert not written.is_set(), 'ACL revocation crossed the held completion task lock'
        finally:
            release.set()
            completed, _ = await asyncio.wait_for(asyncio.gather(completion, mutation), 15)
        assert completed['state'] == 'done' and written.is_set()
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('control', [None, 'verify_task', 'set_task_state'])
def test_t0492_current_policy_blocks_completion(pg_schema, control):
    from agentogami.contracts import PolicyControlSpec
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        policy = kernel.spec.policy.model_copy(update={'controls': (PolicyControlSpec(mode='read_only', tool=control),)})
        await kernel.composer.register(kernel.spec.model_copy(update={'policy': policy}))
        with pytest.raises(GuardViolation):
            await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'verifying'
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0492_scheduled_policy_effective_during_evidence_refuses_completion(pg_schema, monkeypatch):
    from datetime import timedelta
    from sqlalchemy import func, select
    from agentogami.contracts import PolicyControlSpec
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.revisions import record_revision
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        policy = kernel.spec.policy.model_copy(update={'controls': (PolicyControlSpec(mode='read_only'),)})
        async with kernel.host.units(scope_of(harness.principal)) as uow:
            now = (await uow.session.execute(select(func.clock_timestamp()))).scalar_one()
            effective = now + timedelta(seconds=1)
            await record_revision(uow, harness.client_id, policy, author='scheduled-operator', effective_at=effective)
        raw = kernel.composer._verification.artifacts
        original = raw.open
        reached = []
        async def open_blob(ref):
            value = await original(ref)
            reached.append(True)
            async def until_effective():
                async with kernel.host.engine.connect() as conn:
                    while (await conn.execute(select(func.clock_timestamp()))).scalar_one() < effective:
                        pass
            await asyncio.wait_for(until_effective(), 5)
            return value
        monkeypatch.setattr(raw, 'open', open_blob)
        with pytest.raises(GuardViolation):
            await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        assert reached, 'policy must become effective after the initial authority check'
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'verifying'
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0492_native_admission_holds_run_while_completion_commits_without_deadlock(pg_schema, monkeypatch):
    import agentogami.kernel.dispatch.admission as admission_module
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        session, task_id = await verifying_task(harness, kernel)
        run = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                session=session+'-admission', key=uuid4().hex)
        [lease] = await kernel.runtime.claim('completion-admission-race', 1)
        ready, enter, owns_run, admitted, reading, release = [asyncio.Event() for _ in range(6)]
        observed = {}
        original_transaction = admission_module.Admission._transaction
        async def transaction(self, deps, prepared, tool, *args):
            if deps.identity.run_id == run:
                observed['sdk_task'] = asyncio.current_task()
                ready.set()
                await enter.wait()
            value = await original_transaction(self, deps, prepared, tool, *args)
            if deps.identity.run_id == run:
                admitted.set()
            return value
        original_revision = admission_module.current_revision
        async def current(uow):
            if asyncio.current_task() is observed.get('sdk_task'):
                observed['pid'] = (await uow.session.execute(text('SELECT pg_backend_pid()'))).scalar_one()
                owns_run.set()
            return await original_revision(uow)
        monkeypatch.setattr(admission_module.Admission, '_transaction', transaction)
        monkeypatch.setattr(admission_module, 'current_revision', current)
        raw = kernel.composer._verification.artifacts
        original_open = raw.open
        async def open_blob(ref):
            value = await original_open(ref)
            if asyncio.current_task().get_name() == 'completion-admission-owner':
                reading.set()
                await release.wait()
            return value
        monkeypatch.setattr(raw, 'open', open_blob)
        worker = asyncio.create_task(kernel.runtime.execute(lease), name='completion-racing-admission')
        await asyncio.wait_for(ready.wait(), 10)
        completion = asyncio.create_task(kernel.runtime._task_starts.complete(harness.principal, task_id, 2),
                                         name='completion-admission-owner')
        try:
            await asyncio.wait_for(reading.wait(), 10)
            enter.set()
            await asyncio.wait_for(owns_run.wait(), 10)
            assert await blocked_by_lock(kernel.host.engine, observed['pid'], admitted)
            assert not admitted.is_set()
        finally:
            release.set()
            enter.set()
            completed, outcome = await asyncio.wait_for(asyncio.gather(completion, worker, return_exceptions=True), 15)
        assert completed['state'] == 'done'
        assert admitted.is_set()
        # The operation was prepared before the completion revision changed;
        # its publication cannot reinterpret that old task snapshot.
        assert isinstance(outcome, GuardViolation)
    harness._drive(scenario)

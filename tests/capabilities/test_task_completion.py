"""T04.92: trusted completion consumes native durable verification evidence."""
from uuid import uuid4
import hashlib
import json

import pytest

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import GuardViolation, NotFound, VerificationStatus
from agentogami.testing import tasks
from agentogami.testing.reference.harness import ReferenceKernel
from test_verification_native import client, report_task


def completion_harness(pg_schema):
    harness = ReferenceKernel(pg_schema, client=client(), catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={
        'scopes': frozenset({'tasks.read', 'tasks.write'})})
    return harness


async def verifying_task(harness, kernel, *, verify=True):
    session, task_id = await report_task(harness, kernel)
    if verify:
        checked = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                    session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, checked)
    for revision, state in enumerate(('active', 'verifying')):
        await kernel.runtime._task_starts.control(harness.principal, task_id, revision, state, 'review')
    return session, task_id


@pytest.mark.postgres
def test_t0492_trusted_completion_requires_native_evidence_and_current_cas(pg_schema):
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        complete = getattr(kernel.runtime._task_starts, 'complete', None)
        assert callable(complete), 'tasks needs its trusted evidence-gated completion entry'
        with pytest.raises(GuardViolation, match='revision'):
            await complete(harness.principal, task_id, 1)
        result = await complete(harness.principal, task_id, 2)
        assert result == {'task_id': task_id, 'state': 'done', 'revision': 3, 'passed': 1, 'total': 1}
        with pytest.raises(GuardViolation, match='revision'):
            await complete(harness.principal, task_id, 2)
        row = (await tasks.rows(kernel, harness))['tasks'][0]
        assert (row['state'], row['revision']) == ('done', 3)
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['missing', 'failed', 'unsupported', 'empty', 'mixed',
                                 'same-bytes', 'criteria', 'missing-row', 'missing-receipt',
                                 'mismatched-receipt', 'origin', 'unknown', 'admitted', 'awaiting_approval'])
def test_t0492_incomplete_or_stale_evidence_cannot_finish_task(pg_schema, case):
    from sqlalchemy import delete, update
    from agentogami.hosts.verification_evidence_reader import task_evidence
    from agentogami.hosts.verification_schema import results
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        session, task_id = await report_task(harness, kernel)
        revision = 0
        if case in {'failed', 'unsupported', 'empty', 'mixed'}:
            task = (await tasks.rows(kernel, harness))['tasks'][0]
            criteria = {'failed': [json.dumps({'gate': 'artifact', 'path': 'missing.txt', 'sha256': '0'*64})],
                'unsupported': ['{"gate":"check"}'], 'empty': [],
                'mixed': [*task['done_criteria'], '{"gate":"check"}']}[case]
            run = await tasks.admit(harness, kernel, (('revise_task', {'task': task_id,
                'expected_revision': 0, 'done_criteria': criteria, 'reason': 'clarify acceptance',
                'source_message': task['source_message']}),), session=session, key=uuid4().hex)
            await tasks.execute(harness, kernel, run)
            revision = 1
        if case != 'missing':
            run = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                    session=session, key=uuid4().hex)
            await tasks.execute(harness, kernel, run)
        for state in ('active', 'verifying'):
            await kernel.runtime._task_starts.control(harness.principal, task_id, revision, state, 'review')
            revision += 1
        if case == 'same-bytes':
            rewrite = (('ws_read', {'task': task_id, 'path': 'report.txt'}),
                ('ws_write', {'task': task_id, 'path': 'report.txt', 'content': 'report\n',
                              'base_hash': hashlib.sha256(b'report\n').hexdigest()}))
            run = await tasks.admit(harness, kernel, rewrite, session=session, key=uuid4().hex)
            await tasks.execute(harness, kernel, run)
        elif case == 'criteria':
            task = (await tasks.rows(kernel, harness))['tasks'][0]
            run = await tasks.admit(harness, kernel, (('revise_task', {'task': task_id,
                'expected_revision': revision, 'done_criteria': [*task['done_criteria'], 'new acceptance'],
                'reason': 'update acceptance', 'source_message': task['source_message']}),),
                session=session, key=uuid4().hex)
            await tasks.execute(harness, kernel, run)
            revision += 1
        elif case in {'missing-row', 'missing-receipt', 'mismatched-receipt', 'origin', 'unknown', 'admitted', 'awaiting_approval'}:
            # Negative durable-store faults only; the real producer first wrote
            # valid evidence. No test seeds a successful receipt or completion.
            async with kernel.host.engine.begin() as conn:
                if case == 'missing-row':
                    await conn.execute(delete(results).where(results.c.task_id == task_id))
                elif case == 'origin':
                    await conn.execute(update(results).where(results.c.task_id == task_id).values(op_id='missing-origin'))
                else:
                    values = ({'receipt': None} if case == 'missing-receipt' else
                        {'receipt': {'version': 1, 'destination': {'forged': True}, 'model_result': None, 'omitted': {}}}
                        if case == 'mismatched-receipt' else {'status': case})
                    await conn.execute(update(tables.operations).where(tables.operations.c.client_id == harness.client_id,
                        tables.operations.c.tool == 'verify_task').values(**values))
        async with kernel.host.units(scope_of(harness.principal)) as uow:
            observed = await task_evidence(kernel.composer._verification, uow, harness.principal, task_id,
                                           required_spec_ref=kernel.spec_ref)
        assert observed.status is not VerificationStatus.PASSED
        if case == 'mixed':
            assert (observed.passed, observed.total) == (1, 2), 'unsupported criteria stay in denominator'
        if case == 'empty':
            assert (observed.status, observed.passed, observed.total) == (VerificationStatus.UNVERIFIED, 0, 0)
        with pytest.raises(GuardViolation, match='verification'):
            await kernel.runtime._task_starts.complete(harness.principal, task_id, revision)
        row = (await tasks.rows(kernel, harness))['tasks'][0]
        assert (row['state'], row['revision']) == ('verifying', revision)
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('verified', [False, True])
@pytest.mark.parametrize('terminal', ['done', 'partial'])
def test_t0492_model_terminal_claims_are_denied_even_after_verification(pg_schema, verified, terminal):
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    from agentogami.testing.census.tools import Minted, Ran, Redeemed
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        session, task_id = await verifying_task(harness, kernel, verify=verified)
        start = len(harness.census.events)
        run = await tasks.admit(harness, kernel, (('set_task_state', {'task': task_id, 'expected_revision': 2,
            'state': terminal, 'reason': 'I verified everything'}),), session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, run)
        # W8 (B2-07): set_task_state's schema no longer offers done or partial, so the claim is refused at
        # argument validation, before dispatch: the model gets a retry naming the states it may set, and the call is
        # never authorized, never run and never recorded as an operation.
        events = harness.census.events[start:]
        assert not any(isinstance(event, (Minted, Redeemed, Ran)) for event in events)
        async with kernel.host.engine.connect() as conn:
            ops = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().all()
            payloads = (await conn.execute(select(tables.messages.c.payload).where(
                tables.messages.c.run_id == run))).scalars().all()
        assert not ops
        retries = [part for message in payloads for part in message.get('parts', [])
                   if part.get('part_kind') == 'retry-prompt' and part.get('tool_name') == 'set_task_state']
        assert len(retries) == 1 and "'verifying'" in str(retries[0]['content'])
        row = (await tasks.rows(kernel, harness))['tasks'][0]
        assert (row['state'], row['revision']) == ('verifying', 2)
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('identity', [{'client_id': 'another-client'}, {'tenant_id': 'another-tenant'},
                                     {'subject_id': 'nonmember'}, {'scopes': frozenset({'tasks.read'})}])
def test_t0492_completion_requires_current_scoped_task_authority(pg_schema, identity):
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        with pytest.raises((GuardViolation, NotFound)):
            await kernel.runtime._task_starts.complete(harness.principal.model_copy(update=identity), task_id, 2)
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'verifying'
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0492_completion_cannot_skip_verifying_state(pg_schema):
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        session, task_id = await report_task(harness, kernel)
        checked = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                    session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, checked)
        for revision in (0, 1):
            with pytest.raises(GuardViolation, match='verifying'):
                await kernel.runtime._task_starts.complete(harness.principal, task_id, revision)
            if revision == 0:
                await kernel.runtime._task_starts.control(harness.principal, task_id, 0, 'active', 'work')
        row = (await tasks.rows(kernel, harness))['tasks'][0]
        assert (row['state'], row['revision']) == ('active', 1)
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0492_new_current_member_can_complete_original_immutable_evidence(pg_schema):
    from dataclasses import replace
    from sqlalchemy import select, update
    from agentogami.hosts.task_schema import tasks as task_table
    from agentogami.hosts.verification_schema import results
    harness = completion_harness(pg_schema)
    original = harness._client
    identity = original.deploy.identity.model_copy(update={'tokens': tuple(token.model_copy(update={
        'scopes': frozenset({'tasks.read', 'tasks.write'})}) for token in original.deploy.identity.tokens)})
    harness._client = replace(original, deploy=original.deploy.model_copy(update={'identity': identity}))
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        async with kernel.host.engine.begin() as conn:
            before = dict((await conn.execute(select(results).where(results.c.task_id == task_id))).mappings().one())
            await conn.execute(update(task_table).where(task_table.c.task_id == task_id,
                task_table.c.client_id == harness.client_id).values(members=['reviewer-1'], revision=3))
        actor = (await kernel.composer._authority.current(harness.client_id, 't1', 'reviewer-1')).principal
        completed = await kernel.runtime._task_starts.complete(actor, task_id, 3)
        assert completed['state'] == 'done' and completed['revision'] == 4
        async with kernel.host.engine.connect() as conn:
            after = dict((await conn.execute(select(results).where(results.c.task_id == task_id))).mappings().one())
        assert after == before and before['members'] == ['u1']
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('binding', ['missing', 'judge-required'])
def test_t0492_completion_uses_current_registered_specification(pg_schema, binding):
    harness = completion_harness(pg_schema)
    async def scenario(kernel):
        _, task_id = await verifying_task(harness, kernel)
        # The host routes multiple specs; change the actual completing runtime,
        # rather than placing a shadow attribute on its routing facade.
        runtime = kernel.runtime._task_starts.runtime
        if binding == 'missing':
            runtime._spec_ref = kernel.spec_ref.model_copy(update={'spec_hash': '0'*64})
        else:
            spec = kernel.spec.model_copy(update={'models': {
                **kernel.spec.models, 'judge': kernel.spec.models['main']}})
            runtime._spec_ref = await kernel.composer.register(spec)
        with pytest.raises(GuardViolation, match='verification|specification'):
            await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'verifying'
    harness._drive(scenario)

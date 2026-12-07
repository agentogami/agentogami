"""04.91/04.92: native counted judge evidence is authority for trusted completion."""
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from agentogami.contracts import AgentSpec, GuardViolation, NotFound, VerificationStatus
from agentogami.hosts.verification_evidence_reader import task_evidence
from agentogami.hosts.verification_schema import results
from agentogami.kernel.state import tables
from agentogami.kernel.policy import scope_of
from agentogami.testing import tasks
from agentogami.testing.census import Text
from test_verification_judge import judge_client, judge_harness, judge_transport
from test_verification_native import client, independent_run, report_task


@pytest.mark.postgres
def test_joint_counted_judge_evidence_finishes_native_task(pg_schema, monkeypatch):
    harness = judge_harness(pg_schema)
    judges = judge_transport(monkeypatch, [Text('{"result":"passed"}')])

    async def scenario(kernel):
        session, task_id = await report_task(harness, kernel)
        run = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                session=session, key=uuid4().hex)
        result = await harness._to_the_end(kernel, run)
        assert result.verification_status is VerificationStatus.PASSED
        async with kernel.host.units(scope_of(harness.principal)) as uow:
            evidence = await task_evidence(kernel.composer._verification, uow, harness.principal,
                                          task_id, required_spec_ref=kernel.spec_ref)
        assert evidence.status is VerificationStatus.PASSED, 'exact counted judge receipt must be consumable'
        assert (evidence.passed, evidence.total) == (1, 1)
        async with kernel.host.engine.connect() as conn:
            original = dict((await conn.execute(select(results).where(results.c.task_id == task_id))).mappings().one())
        for revision, state in enumerate(('active', 'verifying')):
            await kernel.runtime._task_starts.control(harness.principal, task_id, revision, state, 'review')
        completed = await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        assert completed == {'task_id': task_id, 'state': 'done', 'revision': 3, 'passed': 1, 'total': 1}
        async with kernel.host.engine.connect() as conn:
            assert dict((await conn.execute(select(results).where(results.c.task_id == task_id))).mappings().one()) == original
        assert len(judges.requests) == 1
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('restart', [False, True])
def test_joint_designed_spec_binds_native_judge_status_and_completion(pg_schema, monkeypatch, restart):
    harness = judge_harness(pg_schema, client())
    judges = judge_transport(monkeypatch, [Text('{"result":"passed"}')])
    saved = {}

    async def complete(kernel, selected, ref):
        task_id, run = saved['task'], saved['run']
        assert selected._spec_ref == ref and ref.spec_hash != kernel.spec_ref.spec_hash
        assert (await selected.result(run, harness.principal)).verification_status is VerificationStatus.PASSED, \
            'designed runtime must read its exact frozen verification specification'
        result = await selected._task_starts.complete(harness.principal, task_id, 2)
        assert result == {'task_id': task_id, 'state': 'done', 'revision': 3, 'passed': 1, 'total': 1}
        async with kernel.host.engine.connect() as conn:
            assert dict((await conn.execute(select(results).where(results.c.task_id == task_id))).mappings().one()) == saved['receipt']
        assert len(judges.requests) == 1

    async def initial(kernel):
        session, task_id = await report_task(harness, kernel)
        candidate = kernel.spec.model_copy(update={'name': 'designed-judged',
            'models': {**kernel.spec.models, 'judge': kernel.spec.models['main']}})
        ref = await kernel._spec_routes.register(candidate)
        selected = await kernel._spec_routes.runtime_for(ref)
        native = replace(kernel, runtime=selected, spec=candidate, spec_ref=ref)
        run = await tasks.admit(harness, native, (('verify_task', {'task': task_id}),),
                                session=session, key=uuid4().hex)
        await harness._to_the_end(kernel, run)
        for revision, state in enumerate(('active', 'verifying')):
            await selected._task_starts.control(harness.principal, task_id, revision, state, 'review')
        async with kernel.host.engine.connect() as conn:
            receipt = dict((await conn.execute(select(results).where(results.c.task_id == task_id))).mappings().one())
        assert receipt['judge_attempt'] == judges.requests[0].attempt_ids[0]
        saved.update(task=task_id, run=run, ref=ref, receipt=receipt,
                     routes=kernel._spec_routes, runtime=selected)
        if not restart:
            await complete(kernel, selected, ref)
    harness._drive(initial)
    if restart:
        async def reopened(kernel):
            assert kernel._spec_routes is not saved['routes']
            selected = await kernel._spec_routes.runtime_for(saved['ref'])
            assert selected is not saved['runtime'], 'fresh host reconstructs the persisted designed runtime'
            await complete(kernel, selected, saved['ref'])
        harness._drive(reopened)


@pytest.mark.postgres
def test_joint_runtime_and_completion_reject_extra_immutable_receipt_keys(pg_schema):
    harness = judge_harness(pg_schema, client())

    async def scenario(kernel):
        session, task_id = await report_task(harness, kernel)
        run = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, run)
        assert (await kernel.runtime.result(run, harness.principal)).verification_status is VerificationStatus.PASSED
        async with kernel.host.engine.begin() as conn:
            row = (await conn.execute(select(results).where(results.c.task_id == task_id))).mappings().one()
            operation = (await conn.execute(select(tables.operations).where(tables.operations.c.op_id == row['op_id']))).mappings().one()
            receipt = {**row['receipt'], 'untrusted_extra': True}
            await conn.execute(update(results).where(results.c.result_id == row['result_id']).values(receipt=receipt))
            await conn.execute(update(tables.operations).where(tables.operations.c.op_id == row['op_id']).values(
                receipt={**operation['receipt'], 'destination': receipt, 'model_result': receipt}))
        assert (await kernel.runtime.result(run, harness.principal)).verification_status is VerificationStatus.UNVERIFIED, \
            'runtime must apply the same exact immutable receipt shape as completion'
        for revision, state in enumerate(('active', 'verifying')):
            await kernel.runtime._task_starts.control(harness.principal, task_id, revision, state, 'review')
        with pytest.raises(GuardViolation, match='verification'):
            await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('verdict', ['failed', 'unverified'])
def test_joint_deterministic_counts_cannot_override_judge_verdict(pg_schema, monkeypatch, verdict):
    harness = judge_harness(pg_schema)
    judges = judge_transport(monkeypatch, [Text('{"result":"' + verdict + '"}')])

    async def scenario(kernel):
        session, task_id = await report_task(harness, kernel)
        run = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                session=session, key=uuid4().hex)
        result = await harness._to_the_end(kernel, run)
        assert result.verification_status is VerificationStatus(verdict)
        async with kernel.host.units(scope_of(harness.principal)) as uow:
            evidence = await task_evidence(kernel.composer._verification, uow, harness.principal,
                                          task_id, required_spec_ref=kernel.spec_ref)
        assert (evidence.status, evidence.passed, evidence.total) == (VerificationStatus(verdict), 1, 1)
        for revision, state in enumerate(('active', 'verifying')):
            await kernel.runtime._task_starts.control(harness.principal, task_id, revision, state, 'review')
        with pytest.raises(GuardViolation, match='passing verification'):
            await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'verifying'
        assert len(judges.requests) == 1
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('tamper', ['attempt-only', 'attempt-and-row-receipt'])
def test_joint_completion_refuses_another_tasks_settled_attempt_in_same_run(pg_schema, monkeypatch, tamper):
    harness = judge_harness(pg_schema)
    judges = judge_transport(monkeypatch, [Text('{"result":"passed"}'), Text('{"result":"passed"}')])

    async def scenario(kernel):
        targets = [await report_task(harness, kernel), await report_task(harness, kernel)]
        run = await tasks.admit(harness, kernel, tuple(('verify_task', {'task': task_id}) for _, task_id in targets),
                                session='joint-attempts', key=uuid4().hex)
        assert (await harness._to_the_end(kernel, run)).verification_status is VerificationStatus.PASSED
        async with kernel.host.engine.begin() as conn:
            first, second = (await conn.execute(select(results).where(results.c.run_id == run)
                .order_by(results.c.task_id))).mappings().all()
            assert first['judge_attempt'] != second['judge_attempt']
            changed = {'judge_attempt': second['judge_attempt']}
            if tamper == 'attempt-and-row-receipt':
                changed['receipt'] = {**first['receipt'], 'judge_attempt': second['judge_attempt']}
            await conn.execute(update(results).where(results.c.result_id == first['result_id']).values(**changed))
        assert (await kernel.runtime.result(run, harness.principal)).verification_status is VerificationStatus.UNVERIFIED
        for revision, state in enumerate(('active', 'verifying')):
            await kernel.runtime._task_starts.control(harness.principal, first['task_id'], revision, state, 'review')
        with pytest.raises(GuardViolation, match='passing verification'):
            await kernel.runtime._task_starts.complete(harness.principal, first['task_id'], 2)
        assert len(judges.requests) == 2, 'validation cannot spend to repair a substituted immutable attempt'
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('original_judge', [False, True])
def test_joint_fresh_host_cannot_complete_evidence_from_another_frozen_spec(pg_schema, monkeypatch, original_judge):
    harness = judge_harness(pg_schema, judge_client() if original_judge else client())
    judges = judge_transport(monkeypatch, [Text('{"result":"passed"}')])
    saved = {}

    async def initial(kernel):
        session, task_id = await report_task(harness, kernel)
        run = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                session=session, key=uuid4().hex)
        assert (await harness._to_the_end(kernel, run)).verification_status is VerificationStatus.PASSED
        for revision, state in enumerate(('active', 'verifying')):
            await kernel.runtime._task_starts.control(harness.principal, task_id, revision, state, 'review')
        async with kernel.host.engine.connect() as conn:
            original = dict((await conn.execute(select(results).where(results.c.task_id == task_id))).mappings().one())
        saved.update(task=task_id, session=session, run=run, receipt=original, ref=kernel.spec_ref)
    harness._drive(initial)
    raw = harness._client.spec.model_dump(mode='json')
    raw.update(name='changed-frozen-spec', models={**raw['models'], 'judge': raw['models']['main']})
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw))

    async def reopened(kernel):
        task_id = saved['task']
        assert kernel.spec_ref.spec_hash != saved['ref'].spec_hash
        assert (await kernel.runtime.result(saved['run'], harness.principal)).verification_status is VerificationStatus.PASSED, \
            'historical runtime status follows the original run spec, even after a host changes its default'
        with pytest.raises(GuardViolation, match='passing verification'):
            await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        replay = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                   session=saved['session'], key=uuid4().hex)
        if original_judge:
            await tasks.execute(harness, kernel, replay)
        else:
            with pytest.raises(GuardViolation, match='predates the configured judge'):
                await tasks.execute(harness, kernel, replay)
        assert (await kernel.runtime.result(replay, harness.principal)).verification_status is VerificationStatus.UNVERIFIED
        with pytest.raises(GuardViolation, match='passing verification'):
            await kernel.runtime._task_starts.complete(harness.principal, task_id, 2)
        async with kernel.host.engine.connect() as conn:
            rows = (await conn.execute(select(results).where(results.c.task_id == task_id))).mappings().all()
        assert [dict(row) for row in rows] == [saved['receipt']], 'spec changes never rewrite old evidence or invent a new result key'
        assert len(judges.requests) == int(original_judge)
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'verifying'
    harness._drive(reopened)


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['files', 'criteria', 'access'])
def test_joint_current_changes_refuse_previously_passing_judged_completion(pg_schema, monkeypatch, change):
    from agentogami.hosts.task_schema import tasks as task_table
    import hashlib
    harness = judge_harness(pg_schema)
    judges = judge_transport(monkeypatch, [Text('{"result":"passed"}')])

    async def scenario(kernel):
        session, task_id = await report_task(harness, kernel)
        run = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
                                session=session, key=uuid4().hex)
        assert (await harness._to_the_end(kernel, run)).verification_status is VerificationStatus.PASSED
        for revision, state in enumerate(('active', 'verifying')):
            await kernel.runtime._task_starts.control(harness.principal, task_id, revision, state, 'review')
        task = (await tasks.rows(kernel, harness))['tasks'][0]
        revision = 2
        if change == 'access':
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(task_table).where(task_table.c.task_id == task_id).values(
                    owner_subject_id='revoked', members=[]))
        else:
            script = (('ws_read', {'task': task_id, 'path': 'report.txt'}),
                ('ws_write', {'task': task_id, 'path': 'report.txt', 'content': 'report\n',
                              'base_hash': hashlib.sha256(b'report\n').hexdigest()})) if change == 'files' else (
                ('revise_task', {'task': task_id, 'expected_revision': 2, 'done_criteria': ['new acceptance'],
                    'reason': 'change acceptance', 'source_message': task['source_message']}),)
            await independent_run(harness, kernel, script, session)
            if change == 'criteria':
                revision = 3
            changed = (await tasks.rows(kernel, harness))['tasks'][0]
            if change == 'criteria':
                assert changed['done_criteria'] == ['new acceptance']
            else:
                assert (await tasks.rows(kernel, harness))['workspaces'][0]['files_revision'] == 2
        assert (await kernel.runtime.result(run, harness.principal)).verification_status is VerificationStatus.UNVERIFIED
        if change == 'access':
            with pytest.raises(NotFound, match='no owned task'):
                await kernel.runtime._task_starts.complete(harness.principal, task_id, revision)
        else:
            with pytest.raises(GuardViolation, match='verification|unavailable'):
                await kernel.runtime._task_starts.complete(harness.principal, task_id, revision)
        assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'verifying'
        assert len(judges.requests) == 1
    harness._drive(scenario)

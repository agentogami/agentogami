"""D272 private provenance proofs against the canonical migration chain."""
import asyncio
import pytest
from uuid import uuid4
from pydantic import ValidationError
from runtime_harness import NOW, Ports, make_runtime, principal, run_values
from sqlalchemy import event, insert, text

from agentogami.contracts import GuardViolation, NotFound, PrincipalKind, Run, Scope
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.state import SqlUnitOfWorkFactory, repositories, tables
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.hosts.workspace_binding import binding_guard


def test_d272_run_projection_strips_only_private_origin_and_keeps_public_contract():
    row = run_values('ordinary', 'completed')
    row.update(created_at=NOW, stop_reason=None)
    expected = Run.model_validate(row)
    stored = dict(row, workspace_id='ws_0123456789ab', workspace_owner_subject_id='u1')
    project = getattr(repositories, 'run_from_row', None)
    assert project is not None, 'private run origin has no exact storage projection'
    assert project(stored) == expected
    assert project(dict(row, workspace_id=None, workspace_owner_subject_id=None)) == expected
    assert project(row) == expected
    assert stored['workspace_id'] == 'ws_0123456789ab'
    with pytest.raises(ValidationError):
        project(dict(stored, unexpected_storage_field='must refuse'))
    with pytest.raises(ValidationError):
        Run.model_validate(stored)
    for name in ('workspace_id', 'workspace_owner_subject_id'):
        assert tables.runs.c[name].nullable and name not in Run.model_fields
    assert set(tables.runs.c.keys()) - set(Run.model_fields) == {
        'workspace_id', 'workspace_owner_subject_id'}
    assert set(tables.workspace_lifecycle.c.keys()) == {
        'client_id', 'tenant_id', 'workspace_id', 'owner_subject_id', 'revision', 'state',
        'contract_version', 'retirement_id', 'manifest_digest', 'manifest',
        'custodian_receipts', 'retiring_at', 'erased_at', 'created_at'}


@pytest.fixture(scope='module')
def origin_db(runtime_db):
    # runtime_db applies the real forward migrations; never fabricate columns.
    return runtime_db


def workspace():
    return WorkspaceAttribution(workspace_id='ws_' + uuid4().hex[:12],
        client_id='c1', tenant_id='t1', subject_id='u1', kind='user')


async def register(engine, binding):
    async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
        await lifecycle.register_workspace(uow, binding)


@pytest.mark.postgres
def test_d272_authenticated_origin_is_in_the_actual_admission_insert(origin_db):
    binding = workspace()
    inserted = []
    async def scenario(engine):
        await register(engine, binding)
        def observe(conn, cursor, statement, params, context, executemany):
            if context.isinsert and context.compiled is not None and getattr(context.compiled.statement, 'table', None) is tables.runs:
                inserted.extend(context.compiled_parameters)
        event.listen(engine.sync_engine, 'after_cursor_execute', observe)
        runtime = make_runtime(engine, Ports())
        return await runtime._start_authenticated(principal(), 'brain:' + binding.workspace_id,
            'synthetic payload', uuid4().hex, _workspace=binding)
    run_id = origin_db.run(scenario)
    [values] = inserted
    assert values.get('workspace_id') == binding.workspace_id, 'admission INSERT omitted immutable workspace origin'
    assert values.get('workspace_owner_subject_id') == binding.subject_id
    row = origin_db.run_row(run_id)
    assert (row['workspace_id'], row['workspace_owner_subject_id']) == (binding.workspace_id, binding.subject_id)
    assert repositories.run_from_row(row).run_id == run_id


@pytest.mark.postgres
@pytest.mark.parametrize('state', ['missing', 'retiring'])
def test_d272_admission_final_origin_guard_rolls_back_all_payloads(origin_db, state):
    binding, request_key = workspace(), uuid4().hex
    async def scenario(engine):
        if state == 'retiring':
            await register(engine, binding)
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"),
                    {'w': binding.workspace_id})
        runtime = make_runtime(engine, Ports())
        return await runtime._start_authenticated(principal(), 'brain:' + binding.workspace_id,
            'must never publish', request_key, _workspace=binding)
    with pytest.raises(GuardViolation, match='unavailable|retiring'):
        origin_db.run(scenario)
    assert origin_db.runs_in('brain:' + binding.workspace_id) == []
    assert origin_db.execute('SELECT run_id FROM run_requests WHERE request_key=:key', {'key': request_key_digest(request_key)}) == []
    assert origin_db.execute('SELECT event_id FROM outbox_events WHERE session_id=:s',
        {'s': 'brain:' + binding.workspace_id}) == []


@pytest.mark.postgres
def test_d272_eventless_origin_collection_is_complete_and_sealed(origin_db):
    stage = getattr(lifecycle, 'stage_publication', None)
    assert stage is not None, 'runtime has no deferred origin publication guard'
    bindings = [workspace(), workspace()]
    async def scenario(engine):
        for binding in bindings:
            await register(engine, binding)
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            stage(uow, [bindings[1]])
            async def ordinary():
                assert getattr(uow, '_workspace_publication_keys', None) is None
                stage(uow, bindings)
            uow.before_commit(ordinary)
            async def final():
                assert uow._workspace_publication_keys == frozenset(
                    (w.client_id, w.tenant_id, w.workspace_id) for w in bindings)
                with pytest.raises(RuntimeError, match='sealed'):
                    stage(uow, [bindings[0]])
            uow._set_event_flush(final)
    origin_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('commit_retirement', [False, True])
def test_d272_native_late_admission_waits_then_obeys_retirement_outcome(origin_db, commit_retirement):
    binding, request_key = workspace(), uuid4().hex
    class AbortDecision(Exception):
        pass
    async def scenario(engine):
        await register(engine, binding)
        units = SqlUnitOfWorkFactory(engine)
        units._binding_units = SqlUnitOfWorkFactory(engine)
        pending = None
        backend = asyncio.get_running_loop().create_future()
        ports = Ports()
        ordinary_emit = ports.emit
        def emit_with_observer(uow, draft):
            async def report_business_done():
                # This ordinary hook runs after the run/budget INSERTs, before
                # lifecycle and event sequence locks. It replaces no SQL/fence.
                backend.set_result(await uow.session.scalar(text('SELECT pg_backend_pid()')))
            uow.before_commit(report_business_done)
            ordinary_emit(uow, draft)
        ports.emit = emit_with_observer
        runtime = make_runtime(engine, ports)
        async def wait_blocked(pid):
            async with engine.connect() as conn:
                while not pending.done():
                    if await conn.scalar(text('SELECT cardinality(pg_blocking_pids(:pid)) > 0'), {'pid': pid}):
                        return
            raise AssertionError('native admission did not wait at lifecycle')
        try:
            try:
                async with binding_guard(units, principal(), binding.workspace_id) as decision:
                    permit = await lifecycle.lock_retirement(decision, binding)
                    pending = asyncio.create_task(runtime._start_authenticated(principal(),
                        'brain:' + binding.workspace_id, 'late synthetic input', request_key, _workspace=binding))
                    pid = await asyncio.wait_for(backend, 10)
                    await asyncio.wait_for(wait_blocked(pid), 10)
                    # Plain custody read must neither wait on the pending run
                    # nor include its uncommitted payload in the frozen state.
                    assert await decision.session.scalar(text('SELECT count(*) FROM runs WHERE workspace_id=:w'), {'w': binding.workspace_id}) == 0
                    assert await decision.session.scalar(text('SELECT count(*) FROM outbox_events WHERE session_id=:s'), {'s': 'brain:' + binding.workspace_id}) == 0
                    await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex,
                        manifest=lifecycle.ErasureManifest(workspace=binding, coverage_digest='a' * 64,
                            custodians=('runtime',), members=()))
                    if not commit_retirement:
                        raise AbortDecision()
            except AbortDecision:
                pass
            if commit_retirement:
                with pytest.raises(GuardViolation, match='retiring'):
                    await asyncio.wait_for(pending, 10)
            else:
                assert await asyncio.wait_for(pending, 10)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    origin_db.run(scenario)
    assert len(origin_db.runs_in('brain:' + binding.workspace_id)) == (0 if commit_retirement else 1)
    assert len(origin_db.execute('SELECT run_id FROM run_requests WHERE request_key=:key', {'key': request_key_digest(request_key)})) == (0 if commit_retirement else 1)


async def legacy_chain(engine, binding):
    """Actual authenticated/fresh admissions; NULL only simulates old storage."""
    await register(engine, binding)
    runtime = make_runtime(engine, Ports())
    session = 'brain:' + binding.workspace_id
    first = await runtime._start_authenticated(principal(), session, 'first', uuid4().hex, _workspace=binding)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET status='completed' WHERE run_id=:r"), {'r': first})
    second = await runtime._start_authenticated(principal(), session, 'second', uuid4().hex, _workspace=binding)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET status='failed' WHERE run_id=:r"), {'r': second})
        await conn.execute(insert(tables.messages).values(client_id='c1', tenant_id='t1',
            run_id=second, session_id=session, segment_id='synthetic-segment', idx=0,
            sdk_version='synthetic-future', payload={'kind': 'request', 'parts': [
                {'part_kind': 'future-part', 'content': 'synthetic unreadable history'}]}))
    fresh = await runtime._continue_fresh(second, principal(), 'fresh', uuid4().hex)
    async with engine.begin() as conn:
        fresh_session = await conn.scalar(text('SELECT session_id FROM runs WHERE run_id=:r'), {'r': fresh})
        await conn.execute(text("UPDATE runs SET status='completed' WHERE run_id=:r"), {'r': fresh})
    follow = await runtime._start_authenticated(principal(), fresh_session, 'follow', uuid4().hex, _workspace=binding)
    ids = (first, second, fresh, follow)
    async with engine.begin() as conn:
        for run_id in ids:
            await conn.execute(text('UPDATE runs SET workspace_id=NULL, workspace_owner_subject_id=NULL WHERE run_id=:r'), {'r': run_id})
    return ids


@pytest.mark.postgres
@pytest.mark.parametrize('damage', ['none', 'fingerprint', 'existing_origin', 'partial_origin', 'retiring'])
def test_d272_verified_legacy_adoption_closes_fresh_sessions_or_changes_nothing(origin_db, damage):
    adopt = getattr(lifecycle, 'adopt_verified_origins', None)
    assert adopt is not None, 'legacy origin has no full-verifier adoption transaction'
    binding = workspace()
    async def scenario(engine):
        ids = await legacy_chain(engine, binding)
        async with engine.begin() as conn:
            if damage == 'fingerprint':
                await conn.execute(text("UPDATE run_requests SET fingerprint=:bad WHERE run_id=:r"),
                    {'r': ids[0], 'bad': '0' * 64})
            elif damage in ('existing_origin', 'partial_origin'):
                await conn.execute(text('UPDATE runs SET workspace_id=:w, workspace_owner_subject_id=:owner WHERE run_id=:r'),
                    {'r': ids[0], 'w': workspace().workspace_id if damage == 'existing_origin' else binding.workspace_id,
                     'owner': binding.subject_id if damage == 'existing_origin' else None})
            elif damage == 'retiring':
                await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"), {'w': binding.workspace_id})
        before = {}
        async with engine.connect() as conn:
            for r in ids:
                before[r] = tuple((await conn.execute(text('SELECT workspace_id, workspace_owner_subject_id FROM runs WHERE run_id=:r'), {'r': r})).one())
        order = []
        def observe(conn, cursor, statement, params, context, executemany):
            if 'pg_advisory_xact_lock' in statement:
                order.append('conversation')
            elif 'FROM runs' in statement and 'FOR UPDATE' in statement:
                order.append('run')
            elif 'workspace_lifecycle' in statement and 'FOR KEY SHARE' in statement:
                order.append('lifecycle')
        event.listen(engine.sync_engine, 'after_cursor_execute', observe)
        units = SqlUnitOfWorkFactory(engine)
        if damage == 'none':
            assert set(await adopt(units, principal(), ids[-1])) == set(ids)
            assert set(await adopt(units, principal(), ids[-1])) == set(ids)
            assert order[:2] == ['conversation', 'conversation']
            assert order.index('run') > 1 and order.index('lifecycle') > order.index('run')
        else:
            with pytest.raises(GuardViolation, match='provenance|origin|retiring'):
                await adopt(units, principal(), ids[-1])
        async with engine.connect() as conn:
            for r in ids:
                actual = tuple((await conn.execute(text('SELECT workspace_id, workspace_owner_subject_id FROM runs WHERE run_id=:r'), {'r': r})).one())
                assert actual == ((binding.workspace_id, binding.subject_id) if damage == 'none' else before[r])
    origin_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['unbound', 'subject', 'tenant', 'client', 'service'])
def test_d272_origin_adoption_never_derives_authority_from_null_or_foreign_scope(origin_db, case):
    async def scenario(engine):
        run_id = await make_runtime(engine, Ports()).start(principal(), uuid4().hex, 'unbound', uuid4().hex)
        actor = principal()
        if case in ('subject', 'tenant', 'client'):
            actor = actor.model_copy(update={case + '_id': 'foreign'})
        elif case == 'service':
            actor = actor.model_copy(update={'kind': PrincipalKind.SERVICE})
        with pytest.raises(GuardViolation if case in ('unbound', 'service') else NotFound):
            await lifecycle.adopt_verified_origins(SqlUnitOfWorkFactory(engine), actor, run_id)
        async with engine.connect() as conn:
            assert tuple((await conn.execute(text('SELECT workspace_id, workspace_owner_subject_id FROM runs WHERE run_id=:r'),
                {'r': run_id})).one()) == (None, None)
    origin_db.run(scenario)

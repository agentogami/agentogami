"""04.90 F2: current task membership controls immutable receipt replay."""
from dataclasses import replace
from uuid import uuid4

import pytest

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import VerificationStatus
from agentogami.testing import tasks
from agentogami.testing.reference.harness import ReferenceKernel
from test_verification_native import client, report_task


@pytest.mark.postgres
def test_verification_new_current_member_replays_immutable_receipt_then_revocation_refuses(pg_schema):
    import json
    from sqlalchemy import select,update
    from agentogami.hosts.task_schema import tasks as task_table
    from agentogami.hosts.verification_schema import results
    from agentogami.kernel.state import tables
    from agentogami.testing.census.tools import Denied,Minted
    original = client()
    identity = original.deploy.identity.model_copy(update={'tokens':tuple(
        token.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
        for token in original.deploy.identity.tokens)})
    configured = replace(original,deploy=original.deploy.model_copy(update={'identity':identity}))
    harness = ReferenceKernel(pg_schema,client=configured,catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        first = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,first)
        async with kernel.host.engine.connect() as conn:
            prior = dict((await conn.execute(select(results).where(results.c.task_id==task_id))).mappings().one())
        assert prior['members']==['u1']
        async with kernel.host.engine.begin() as conn:
            await conn.execute(update(task_table).where(task_table.c.task_id==task_id,
                task_table.c.client_id==harness.client_id).values(members=['reviewer-1'],revision=1))
        harness.principal = harness.principal.model_copy(update={'subject_id':'reviewer-1'})
        replay = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),
            session=session+'-member',key=uuid4().hex)
        await tasks.execute(harness,kernel,replay)
        assert (await kernel.runtime.result(replay,harness.principal)).verification_status is VerificationStatus.PASSED
        async with kernel.host.engine.connect() as conn:
            saved = [dict(row) for row in (await conn.execute(select(results).where(
                results.c.task_id==task_id))).mappings()]
        assert saved==[prior], 'new membership must replay the original immutable row'
        async with kernel.host.engine.begin() as conn:
            await conn.execute(update(task_table).where(task_table.c.task_id==task_id,
                task_table.c.client_id==harness.client_id).values(members=[],revision=2))
        assert (await kernel.runtime.result(replay,harness.principal)).verification_status is VerificationStatus.UNVERIFIED
        refused = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),
            session=session+'-revoked',key=uuid4().hex)
        observed = len(harness.census.events)
        await tasks.execute(harness,kernel,refused)
        denied = [event for event in harness.census.events[observed:] if isinstance(event,Denied)]
        assert len(denied)==1 and denied[0].tool_name=='verify_task'
        assert json.loads(denied[0].reason)=={'error':'This call could not be authorized.'}
        assert not any(isinstance(event,Minted) for event in harness.census.events[observed:])
        assert (await kernel.runtime.result(refused,harness.principal)).verification_status is VerificationStatus.NOT_REQUESTED
        async with kernel.host.engine.connect() as conn:
            assert not (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==refused))).all()
            assert [dict(row) for row in (await conn.execute(select(results).where(
                results.c.task_id==task_id))).mappings()]==[prior]
    harness._drive(scenario)


def test_verification_receipt_store_requires_exact_service_publication_fence():
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.verification import VerificationService
    from agentogami.hosts.verification_schema import verification_tables
    from agentogami.kernel.dispatch.namespaces import namespace_context
    from agentogami.kernel.state.namespaces import NamespaceStore
    service = VerificationService(units=None,fence=object(),authority=None,artifacts=None)
    other = VerificationService(units=None,fence=object(),authority=None,artifacts=None)
    expected = service.mutation_fence(None)
    for fence in (service.fence,other.mutation_fence(None)):
        namespace = NamespaceStore('ver',verification_tables(),units=None,fence=fence,
            authority=namespace_context,_fence_reads=True)
        with pytest.raises(GuardViolation,match='host-fenced namespace'):
            service.store(namespace)
    namespace = NamespaceStore('ver',verification_tables(),units=None,fence=expected,
        authority=namespace_context,_fence_reads=True)
    store = service.store(namespace)
    # Replacing a retained wrapper's own fence cannot change its service identity.
    wrong = other.mutation_fence(None)
    object.__setattr__(store,'_fence',wrong)
    object.__setattr__(namespace,'_fence',wrong)
    with pytest.raises(GuardViolation,match='exact host publication fence'):
        _ = store.current
    object.__setattr__(store,'_fence',expected)
    object.__setattr__(namespace,'_fence',expected)
    with pytest.raises(GuardViolation,match='current capability authority'):
        _ = store.current


@pytest.mark.postgres
def test_verification_receipt_lookup_keeps_scope_binding_and_call_lifetime(pg_schema,monkeypatch):
    import asyncio
    from sqlalchemy import select
    from agentogami.capabilities.ver.tool import result_key
    from agentogami.contracts import GuardViolation,RunStatus
    from agentogami.hosts.verification import VerificationService,_VerificationTransaction
    from agentogami.hosts.verification_schema import results
    from agentogami.kernel.dispatch.capability import authorized_action
    harness = ReferenceKernel(pg_schema,client=client(),catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    active,retained = {},[]
    original_get = _VerificationTransaction.get

    async def probe(tx,table,key):
        action = authorized_action()
        if action.prepared.call_key[0]!=active.get('run'):
            return await original_get(tx,table,key)
        retained.append((tx,key))
        store,namespace = tx._store,tx._store._namespace
        service,expected = store._service,store._fence
        other = VerificationService(units=service.units,fence=service.fence,
            authority=service.authority,artifacts=service.artifacts)
        # Neither ordinary run authority nor another service may replace the
        # exact fence, at entry or during the original transaction.
        for wrong in (service.fence,other.mutation_fence(None)):
            object.__setattr__(namespace,'_fence',wrong)
            try:
                with pytest.raises(GuardViolation,match='host-fenced namespace'):
                    service.store(namespace)
                with pytest.raises(GuardViolation,match='exact host publication fence'):
                    async with store.transaction():
                        pytest.fail('substituted fence entered a receipt transaction')
                with pytest.raises(GuardViolation,match='exact host publication fence'):
                    await original_get(tx,table,key)
            finally:
                object.__setattr__(namespace,'_fence',expected)
        with pytest.raises(GuardViolation,match='locked current task'):
            await original_get(tx,'operations',key)
        for field,value in (('task_id',active['foreign_task']),('files_revision',999),('criteria_hash','0'*64)):
            foreign = dict(action.prepared.preconditions)
            foreign[field] = value
            foreign_key = result_key(foreign)
            assert foreign_key!=key
            with pytest.raises(GuardViolation,match='locked current task'):
                await original_get(tx,table,foreign_key)
            with pytest.raises(GuardViolation,match='locked current task'):
                await tx.insert(table,{'result_id':foreign_key})
        with pytest.raises(GuardViolation,match='locked current task'):
            await original_get(replace(tx,_action=object()),table,key)
        # Fault only the host UoW scope to prove both exact SQL predicates.
        # No caller can supply this value through the receipt port.
        unit = tx._transaction._unit
        scope = unit.scope
        run = await unit.runs.get(action.prepared.call_key[0])
        for update in ({'client_id':'foreign-client'},{'tenant_id':'foreign-tenant'}):
            unit.scope = scope.model_copy(update=update)
            try:
                assert await original_get(tx,table,key) is None
                with pytest.raises(GuardViolation,match='task is unavailable'):
                    await service.snapshot(unit,run,active['task'],locked=True)
            finally:
                unit.scope = scope
        async def inherited():
            with pytest.raises(GuardViolation,match='same-task guarded call'):
                await original_get(tx,table,key)
        await asyncio.create_task(inherited())
        current = await original_get(tx,table,key)
        assert current is not None and current['task_id']==active['task']
        with pytest.raises(TypeError):
            current['result'] = 'failed'
        return current

    monkeypatch.setattr(_VerificationTransaction,'get',probe)
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        first = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,first)
        async with kernel.host.engine.connect() as conn:
            prior = dict((await conn.execute(select(results).where(results.c.task_id==task_id))).mappings().one())
        _,foreign_task = await report_task(harness,kernel)
        replay = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        active.update(run=replay,task=task_id,foreign_task=foreign_task)
        await tasks.execute(harness,kernel,replay)
        outcome = await kernel.runtime.result(replay,harness.principal)
        assert outcome.status is RunStatus.COMPLETED
        assert outcome.verification_status is VerificationStatus.PASSED
        assert len(retained)==1
        tx,key = retained[0]
        with pytest.raises(GuardViolation,match='same-task guarded call'):
            await original_get(tx,'results',key)
        async with kernel.host.engine.connect() as conn:
            assert [dict(row) for row in (await conn.execute(select(results).where(
                results.c.task_id==task_id))).mappings()]==[prior]
    harness._drive(scenario)

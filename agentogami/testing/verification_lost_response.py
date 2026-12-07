"""04.90 F3: adapted from task_lost_response's exact callback/COMMIT witness.

The real namespace commits before a separate connection witnesses it and the
transport acknowledgement is lost. No gate success or destination is fabricated.
"""
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
from uuid import uuid4

from sqlalchemy import select

from agentogami.contracts import RunStatus, VerificationStatus
from agentogami.hosts.verification_schema import results
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.state import tables
from agentogami.testing import tasks
from agentogami.testing.fakes.connector import ResponseLost
from agentogami.testing.task_fixture import TaskLostResponseFixture
from agentogami.testing.fixture_harness import fixture_setup


def verification_lost_response(composition,schema,fixture,*,cancel,_conformance=False,_positive_artifact=False):
    from agentogami.testing.lost_response import (_checked_contributions,registered_fixtures,
        ToolLostResponseEvidence,_PROOF_AUTHORITY,_proof_facts)
    from agentogami.testing.conformance.capabilities import schema_rows
    from agentogami.testing.conformance.tasks import _check_fixture_control
    harness = tasks.harness_for(composition,schema)
    async def scenario(kernel):
        surface = kernel.composer._assembled_surface(kernel.spec_ref)
        assert any(f is fixture for f in surface.fixtures)
        assert surface.callbacks['verify_task'] is fixture.callback
        active = {'run':None,'lost':False}
        actions,calls,witnesses = [],[],[]
        async def rows():
            async with kernel.host.engine.connect() as conn:
                return [dict(r) for r in (await conn.execute(select(results).where(
                    results.c.client_id==harness.client_id))).mappings()]
        @asynccontextmanager
        async def losing_units(scope):
            action = authorized_action()
            target = action is not None and action.prepared.call_key[0]==active['run']
            if target and not any(action is previous for previous in actions):
                async with kernel.host.engine.connect() as conn:
                    operation = (await conn.execute(select(tables.operations).where(
                        tables.operations.c.op_id==action.prepared.op_id))).mappings().one()
                assert operation['status']=='admitted' and operation['idempotency_key']==action.idempotency_key
                assert any(r[4].prepared==action.prepared and r[4].idempotency_key==action.idempotency_key
                           for r in redemptions), 'effect lacks its redeemed token'
                actions.append(action)
                calls.append('send')
            async with kernel.host.units(scope) as uow:
                yield uow
            if target and not active['lost']:
                witnessed = await rows()
                assert len(witnessed)==1 and witnessed[0]['op_id']==action.prepared.op_id
                assert witnessed[0]['result']==('passed' if _positive_artifact else 'unverified')
                witnesses.append(witnessed)
                active['lost'] = True
                if cancel:
                    from agentogami.hosts.wiring import open_kernel
                    async with open_kernel(kernel.host,kernel.client,http_client=kernel.http_client,
                                           clock=harness.clock,products=kernel._products) as remote:
                        await remote.runtime.cancel(active['run'],harness.principal)
                raise ResponseLost('verification reply lost after independently witnessed COMMIT')
        with ExitStack() as stack:
            for item in surface.fixtures:
                if type(item) is TaskLostResponseFixture:
                    stack.enter_context(fixture_setup(item, units=kernel.host.units,
                        fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults),
                        artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
            stack.enter_context(fixture_setup(fixture, units=losing_units,
                fence=kernel.composer._verification.mutation_fence(surface.registry)))
            session = 'ver-f3-'+uuid4().hex
            create = dict(tasks.CREATE)
            if _positive_artifact:
                import hashlib
                import json
                create['done_criteria'] = [json.dumps({'gate':'artifact','path':'report.txt',
                    'sha256':hashlib.sha256(b'report\n').hexdigest()},sort_keys=True,separators=(',',':'))]
            created = await tasks.admit(harness,kernel,(('create_task',create),),session=session,key=uuid4().hex)
            await tasks.execute(harness,kernel,created)
            setup_runs = [created]
            task_id = (await tasks.rows(kernel,harness))['tasks'][0]['task_id']
            if _positive_artifact:
                written = await tasks.admit(harness,kernel,(('ws_write',{'task':task_id,
                    'path':'report.txt','content':'report\n'}),),session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,written)
                setup_runs.append(written)
                assert (await kernel.runtime.result(written,harness.principal)).status is RunStatus.COMPLETED
            before = await schema_rows(kernel.host.engine)
            run_id = active['run'] = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
            await tasks.execute(harness,kernel,run_id)
            result = await kernel.runtime.result(run_id,harness.principal)
            async with kernel.host.engine.connect() as conn:
                operation = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run_id))).mappings().one()
                attempts = (await conn.execute(select(tables.outbox_events).where(tables.outbox_events.c.run_id==run_id,
                    tables.outbox_events.c.type=='operation.attempt').order_by(tables.outbox_events.c.seq))).mappings().all()
            assert len(witnesses)==1 and await rows()==witnesses[0], (calls,operation['status'],operation['receipt'])
            assert tuple(calls)==(('send',) if cancel else ('send','send'))
            assert all(a.prepared.op_id==operation['op_id'] for a in actions)
            ids = tuple(a['attempt_id'] for a in attempts)
            assert len(ids)==len(set(ids))==len(calls)
            assert operation['status']==('unknown' if cancel else 'succeeded')
            assert result.status is (RunStatus.NEEDS_RECONCILIATION if cancel else RunStatus.COMPLETED)
            assert result.verification_status is (VerificationStatus.PASSED
                if _positive_artifact and not cancel else VerificationStatus.UNVERIFIED)
            after = await schema_rows(kernel.host.engine)
            # Remove only the witnessed immutable row, never a namespace/table
            # exemption. Every other table, row and schema must pass the census.
            witnessed = witnesses[0][0]
            delta = set(after['cap_ver.results'])-set(before['cap_ver.results'])
            assert len(delta)==1
            key = next(iter(delta))
            assert after['cap_ver.results'][key]==witnessed
            after['cap_ver.results'] = {k:v for k,v in after['cap_ver.results'].items() if k!=key}
            op_delta = set(after['operations'])-set(before['operations'])
            assert len(op_delta)==1
            op_key = next(iter(op_delta))
            assert after['operations'][op_key]==dict(operation)
            after['operations'] = {k:v for k,v in after['operations'].items() if k!=op_key}
            inspected = await kernel.runtime.inspect(run_id,harness.operator)
            budget_keys = frozenset((k.kind.value,k.key,k.period,
                '*' if k.kind.value=='deployment' else harness.principal.tenant_id)
                for k in kernel.budget.scope_keys(inspected.run))
            _check_fixture_control(before,after,runs=(*setup_runs,run_id),client_id=harness.client_id,
                tenant_id=harness.principal.tenant_id,budget_keys=budget_keys)
            proof = ToolLostResponseEvidence(fixture.spec.effect.name,operation['status'],tuple(calls),1,
                ids,run_id,result.status.value,cancel,composition,fixture)
            return replace(proof,_seal=(_PROOF_AUTHORITY,_proof_facts(proof)))
    assert any(item is fixture for item in registered_fixtures(composition))
    with _checked_contributions(composition) as redemptions:
        proof = harness._drive(scenario)
    if _conformance:
        from agentogami.testing.conformance.capabilities import CapabilityEvidence
        model = harness.model_census(proof.run_id)
        assert model.http_requests and model.mismatches()==[]
        return CapabilityEvidence('ver',proof.run_id,len(model.http_requests),('verify_task',),
            checks=('native callback','lost response','control isolation','census'))
    return proof

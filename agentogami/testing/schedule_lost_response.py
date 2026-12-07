"""04.80 F3: port the real namespace transaction/redeemed-token proof from Tasks.

No production callback is replaced and no approval/effect count is seeded.
"""

# with changes: schedule receipts and mandatory creation approval.
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
from uuid import uuid4
from sqlalchemy import select
from agentogami.contracts import RunStatus
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.state import tables
from agentogami.testing import schedules
from agentogami.testing.fakes.connector import ResponseLost
from agentogami.testing.schedule_fixture import ScheduleLostResponseFixture
from agentogami.testing.fixture_harness import fixture_setup


def schedule_lost_response(composition, schema, fixture, *, cancel):
    from agentogami.testing.lost_response import (_checked_contributions, registered_fixtures,
        ToolLostResponseEvidence, _PROOF_AUTHORITY, _proof_facts)
    harness = schedules.harness_for(composition,schema)

    async def scenario(kernel):
        surface = kernel.composer._assembled_surface(kernel.spec_ref)
        assert any(item is fixture for item in surface.fixtures)
        _, callbacks = kernel.composer._assembled_fixtures(kernel.spec_ref)
        assert callbacks[fixture.spec.name] is fixture.callback
        fence = kernel.composer._triggers.mutation_fence(surface.registry)
        active = {'run': None, 'lost': False}
        calls, actions, witnesses = [], [], []
        baseline = None

        @asynccontextmanager
        async def losing_units(scope):
            action = authorized_action()
            target = action is not None and action.prepared.call_key[0] == active['run'] and action.prepared.tool == fixture.spec.name
            if target and not any(action is previous for previous in actions):
                async with kernel.host.engine.connect() as conn:
                    op = (await conn.execute(select(tables.operations).where(
                        tables.operations.c.op_id == action.prepared.op_id))).mappings().one()
                assert op['status'] == 'admitted' and op['idempotency_key'] == action.idempotency_key
                assert op['args'] == action.prepared.model_dump(mode='json')['args']
                assert any(item[2] == fixture.spec.name and item[4].prepared == action.prepared
                           and item[4].idempotency_key == action.idempotency_key for item in redemptions)
                calls.append('send')
                actions.append(action)
            async with kernel.host.units(scope) as unit:
                yield unit
            if target and not active['lost']:
                snapshot = await schedules.rows(kernel,harness)  # independent post-COMMIT connection.
                assert len(snapshot['schedules']) == 1 and snapshot['occurrences'] == []
                assert len(snapshot['receipts']) - len(baseline['receipts']) == 1
                row = snapshot['schedules'][0]
                assert row['state'] == {'create_schedule':'active','pause_schedule':'paused','cancel_schedule':'cancelled'}[fixture.spec.name]
                assert row['revision'] == int(fixture.spec.name != 'create_schedule')
                receipt = next(row for row in snapshot['receipts'] if row['mutation_key'] == action.idempotency_key)
                assert receipt['tool'] == fixture.spec.name
                witnesses.append(snapshot)
                active['lost'] = True
                if cancel:
                    from agentogami.hosts.wiring import open_kernel
                    async with open_kernel(kernel.host,kernel.client,http_client=kernel.http_client,
                                           clock=harness.clock,products=kernel._products) as remote:
                        await remote.runtime.cancel(active['run'],harness.principal)
                raise ResponseLost('schedule reply lost after acknowledged destination COMMIT')

        with ExitStack() as stack:
            for item in surface.fixtures:
                if type(item) is ScheduleLostResponseFixture:
                    stack.enter_context(fixture_setup(item, units=losing_units,fence=fence))
            session = 'schedule-fixture-' + uuid4().hex
            args = schedules.create_args(harness)
            if fixture.spec.name != 'create_schedule':
                seed = await schedules.admit(harness,kernel,(('create_schedule',dict(args)),),
                    session=session,key=uuid4().hex)
                await schedules.execute(harness,kernel,seed)
                assert len((await schedules.rows(kernel,harness))['schedules']) == 1
                args = {'schedule_id': args['schedule_id'], 'expected_revision': 0}
            baseline = await schedules.rows(kernel,harness)
            active['run'] = run_id = await schedules.admit(harness,kernel,((fixture.spec.name,args),),
                session=session,key=uuid4().hex)
            await schedules.execute(harness,kernel,run_id)
            result = await kernel.runtime.result(run_id,harness.principal)
            async with kernel.host.engine.connect() as conn:
                op = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run_id))).mappings().one()
                attempts = (await conn.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == 'operation.attempt')
                    .order_by(tables.outbox_events.c.seq))).mappings().all()
            after = await schedules.rows(kernel,harness)
            assert len(witnesses) == 1 and after == witnesses[0], 'reply loss duplicated or changed schedule state'
            assert tuple(calls) == (('send',) if cancel else ('send','send'))
            assert {action.prepared.op_id for action in actions} == {op['op_id']}
            ids = tuple(row['attempt_id'] for row in attempts)
            assert len(set(ids)) == len(ids) == len(calls)
            assert op['status'] == ('unknown' if cancel else 'succeeded')
            assert result.status is (RunStatus.NEEDS_RECONCILIATION if cancel else RunStatus.COMPLETED)
            proof = ToolLostResponseEvidence(fixture.spec.effect.name,op['status'],tuple(calls),1,
                ids,run_id,result.status.value,cancel,composition,fixture)
            return replace(proof,_seal=(_PROOF_AUTHORITY,_proof_facts(proof)))

    assert any(item is fixture for item in registered_fixtures(composition))
    with _checked_contributions(composition) as redemptions:
        return harness._drive(scenario)

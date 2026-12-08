"""04.80: live grants confer no schedule-creation authority; exact owner scopes."""
from dataclasses import replace
from copy import deepcopy
from uuid import uuid4
import pytest
from sqlalchemy import select
from agentogami.contracts import GuardViolation
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.state import tables
from agentogami.testing import schedules
from agentogami.testing.reference.harness import ReferenceKernel
from execute_harness import Call, StreamCensus, Turn
from test_dispatch_admission import resume
from test_tasks import task_decide
from test_schedules import schedule_rig, schedule_rows, schedule_start


@pytest.mark.postgres
def test_schedule_creation_never_uses_a_real_live_session_grant(runtime_db, monkeypatch):
    rig, authority, args = schedule_rig(runtime_db, monkeypatch)
    first = schedule_start(rig)
    task_decide(rig, authority, first, decision='approve_for_session')
    resume(rig, first)
    assert rig.result(first).status.value == 'completed'
    [grant] = runtime_db.rows('session_grants','session_id=:s',{'s':rig.session_id})
    assert grant['tool'] == 'create_schedule' and grant['ended_at'] is None
    second_args = dict(args, schedule_id='second-report', prompt='Check the second report.', missed_policy='run_once')
    rig.census = StreamCensus([Turn(calls=(Call('create_schedule',second_args),)),Turn(text='Waiting for exact approval.')])
    second = schedule_start(rig)
    assert rig.result(second).status.value == 'waiting_approval'
    assert len(schedule_rows(rig)) == 1, 'the live grant must not create the second schedule'
    [old] = runtime_db.rows('approvals','run_id=:r',{'r':first})
    [new] = runtime_db.rows('approvals','run_id=:r',{'r':second})
    [operation] = runtime_db.rows('operations','run_id=:r',{'r':second})
    assert old['digest'] != new['digest'] and new['status'] == 'pending'
    assert new['digest'] == operation['digest'] and operation['grant_id'] is None


@pytest.mark.postgres
def test_schedule_requested_scope_cannot_widen_before_approval(runtime_db, monkeypatch):
    from pydantic_ai.messages import ToolReturnPart
    rig, authority, args = schedule_rig(runtime_db, monkeypatch)
    args['scope'] = ['admin.delete']
    rig.census = StreamCensus([Turn(calls=(Call('create_schedule',args),)),Turn(text='Scope refused.')])
    run_id = schedule_start(rig)
    assert schedule_rows(rig) == []
    assert runtime_db.rows('approvals','run_id=:r',{'r':run_id}) == []
    assert runtime_db.rows('operations','run_id=:r',{'r':run_id}) == []
    assert any(isinstance(p,ToolReturnPart) and p.tool_name == 'create_schedule'
        and 'This call could not be authorized.' in str(p.content) for m in rig.stored(run_id) for p in m.parts)


@pytest.mark.postgres
@pytest.mark.parametrize('boundary',['subject','tenant'])
@pytest.mark.parametrize('tool',['pause_schedule','cancel_schedule'])
def test_schedule_other_subject_and_tenant_cannot_read_or_narrow(pg_schema, boundary, tool):
    from agentogami.kernel.policy import scope_of
    from pydantic_ai.messages import ModelMessagesTypeAdapter, ToolReturnPart
    client = schedules.fixture_client()
    deploy = client.deploy.model_dump(mode='json')
    other = deepcopy(deploy['identity']['tokens'][0])
    other['user'] = 'other-scheduler' if boundary == 'subject' else deploy['identity']['tokens'][0]['user']
    other['account'] = 't1' if boundary == 'subject' else 't2'
    other['token']['secret'] = 'TRG_OTHER_' + boundary.upper()
    deploy['identity']['tokens'].append(other)
    client = replace(client,deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(pg_schema,client=client)
    async def go(kernel):
        owner = await kernel.composer._authority.current(harness.client_id,'t1',harness.principal.subject_id)
        assert owner is not None
        harness.principal = owner.principal
        args = schedules.create_args(harness)
        created = await schedules.admit(harness,kernel,(('create_schedule',args),),session='owner-'+uuid4().hex,key=uuid4().hex)
        await schedules.execute(harness,kernel,created)
        before = await schedules.rows(kernel,harness)
        assert len(before['schedules']) == 1
        actor = await kernel.composer._authority.current(harness.client_id,other['account'],other['user'])
        assert actor is not None and actor.principal.scopes == frozenset({'schedules.read','schedules.write'})
        listed = await kernel.runtime._start_authenticated(actor.principal,'foreign-read-'+uuid4().hex,'List schedules.',uuid4().hex)
        harness._scripts[listed] = (('list_schedules',{}),)
        [lease] = await kernel.runtime.claim('foreign-reader',1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as conn:
            payloads = (await conn.execute(select(tables.messages.c.payload).where(
                tables.messages.c.client_id == harness.client_id,tables.messages.c.tenant_id == other['account'],
                tables.messages.c.run_id == listed).order_by(tables.messages.c.idx))).scalars().all()
        messages = ModelMessagesTypeAdapter.validate_python(payloads)
        assert [p.content for m in messages for p in m.parts if isinstance(p,ToolReturnPart)
                and p.tool_name == 'list_schedules'] == [[]], 'the real READ exposed another owner schedule'
        attempted = await kernel.runtime._start_authenticated(actor.principal,'foreign-write-'+uuid4().hex,
            'Narrow this schedule.',uuid4().hex)
        harness._scripts[attempted] = ((tool,{'schedule_id':args['schedule_id'],'expected_revision':0}),)
        [lease] = await kernel.runtime.claim('foreign-narrower',1)
        with pytest.raises(GuardViolation,match='schedule not found'):
            await kernel.runtime.execute(lease)
        async with kernel.host.units(scope_of(actor.principal)) as uow:
            [operation] = (await uow.session.execute(select(tables.operations).where(
                tables.operations.c.run_id == attempted))).mappings().all()
            assert operation['tool'] == tool and operation['status'] != 'succeeded'
            assert operation['tenant_id'] == actor.principal.tenant_id
        assert await schedules.rows(kernel,harness) == before
    harness._drive(go)


@pytest.mark.postgres
@pytest.mark.parametrize('target_owner', [True, False])
def test_schedule_task_target_requires_real_current_owned_task(pg_schema, target_owner):
    from agentogami.contracts import AgentSpec, RunStatus
    from agentogami.testing import tasks
    client = tasks.fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw['capabilities']['trg'] = {'idempotency_window_s':600.0}
    raw['audience'] = 'internal'  # the creator also approves here
    raw['policy']['approvals'] = {'create_schedule':{'reviewers':{'role':'supervisor'}}}
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'] += ['schedules.read','schedules.write']
    peer = deepcopy(deploy['identity']['tokens'][0])
    peer['user'],peer['token']['secret'] = 'schedule-task-peer','TRG_TASK_PEER'
    deploy['identity']['tokens'].append(peer)
    client = replace(client,spec=AgentSpec.model_validate(raw),deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(pg_schema,client=client)
    async def go(kernel):
        owner = await kernel.composer._authority.current(harness.client_id,'t1',harness.principal.subject_id)
        assert owner is not None
        harness.principal = owner.principal
        seeded = await tasks.admit(harness,kernel,(('create_task',dict(tasks.CREATE)),),
            session='seed-owned-task-'+uuid4().hex,key=uuid4().hex)
        await tasks.execute(harness,kernel,seeded)
        before = await tasks.rows(kernel,harness)
        [task] = before['tasks']
        if not target_owner:
            actor = await kernel.composer._authority.current(harness.client_id,'t1',peer['user'])
            assert actor is not None
            harness.principal = actor.principal
        args = dict(schedules.create_args(harness),task=task['task_id'],prompt=None)
        run_id = await schedules.admit(harness,kernel,(('create_schedule',args),),
            session='schedule-task-'+uuid4().hex,key=uuid4().hex)
        if target_owner:
            await schedules.execute(harness,kernel,run_id)
            assert (await kernel.runtime.result(run_id,harness.principal)).status is RunStatus.COMPLETED
            [row] = (await schedules.rows(kernel,harness))['schedules']
            assert row['task'] == task['task_id'] and row['prompt'] is None
        else:
            with pytest.raises(GuardViolation,match='scheduled task is not owned'):
                await schedules.execute(harness,kernel,run_id)
            assert (await schedules.rows(kernel,harness))['schedules'] == []
        assert await tasks.rows(kernel,harness) == before
    harness._drive(go)

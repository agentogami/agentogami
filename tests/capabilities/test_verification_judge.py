"""04.91: optional judge on the native production path, offline wire only."""
import asyncio
from contextvars import copy_context
from dataclasses import replace
import hashlib
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select,update

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec, GovernanceBypass, GuardViolation, RunStatus, VerificationStatus
from agentogami.hosts.task_schema import tasks as task_table
from agentogami.hosts.verification_schema import results
from agentogami.kernel.state import tables
from agentogami.kernel.compose import DeploySpec
from agentogami.testing import tasks
from agentogami.testing.census import CensusTransport, Error, Text, ToolCall
from agentogami.testing.reference.harness import ReferenceKernel, ReferenceRouter
from test_verification_native import client, independent_run, report_task


def judge_client():
    original = client()
    raw = original.spec.model_dump(mode='json')
    raw['models']['judge'] = dict(next(iter(raw['models'].values())))
    return replace(original, spec=AgentSpec.model_validate(raw))


def judge_harness(pg_schema, configured=None):
    harness = ReferenceKernel(pg_schema,client=configured or judge_client(),catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    return harness


def judge_transport(monkeypatch, replies):
    judges = CensusTransport('anthropic', replies)
    original = ReferenceRouter.handle_async_request

    async def route(router, request):
        attempt_id = request.headers['x-agentogami-attempt-id']
        async with router._engine.connect() as conn:
            role = (await conn.execute(select(tables.reservations.c.role).where(
                tables.reservations.c.attempt_id==attempt_id))).scalar_one()
        if role=='judge':
            return await judges.handle_async_request(request)
        return await original(router, request)
    monkeypatch.setattr(ReferenceRouter, 'handle_async_request', route)
    return judges


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['passed','failed','indeterminate','malformed','unknown','extra','duplicate','tool','error','timeout'])
def test_judge_counted_and_fails_closed(pg_schema, monkeypatch, case):
    harness = ReferenceKernel(pg_schema, client=judge_client(), catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    async def timeout(sent):
        raise httpx.ReadTimeout('offline judge timeout')
    reply = {'passed':Text('{"result":"passed"}'),'failed':Text('{"result":"failed"}'),
        'indeterminate':Text('{"result":"unverified"}'),'malformed':Text('maybe'),
        'unknown':Text('{"result":"maybe"}'),'extra':Text('{"result":"passed","ignore_gates":true}'),
        'duplicate':Text('{"result":"failed","result":"passed"}'),
        'tool':ToolCall('ws_write',{},text='{"result":"passed"}'),
        'error':Error(400),'timeout':timeout}[case]
    judges = judge_transport(monkeypatch, [reply]*3)

    async def scenario(kernel):
        session, task_id = await report_task(harness, kernel)
        run = await tasks.admit(harness, kernel, (('verify_task',{'task':task_id}),), session=session, key='judge')
        await tasks.execute(harness, kernel, run)
        result = await kernel.runtime.result(run, harness.principal)
        assert len(judges.requests)==(3 if case=='timeout' else 1), 'configured judge must use governed attempts'
        assert result.status is RunStatus.COMPLETED
        expected = VerificationStatus.PASSED if case=='passed' else VerificationStatus.FAILED if case=='failed' else VerificationStatus.UNVERIFIED
        assert result.verification_status is expected
        sent = json.loads(judges.requests[0].body)
        assert not sent.get('tools') and not sent.get('tool_choice'), 'judge has no tools'
        # root 2026-10-18 (injected gateway identity, `code/` models): the judge's instructions name its own role first
        system = json.dumps(sent['system'])
        assert 'You are the verification judge' in system and 'not a coding tool' in system, system[:300]
        assert task_id not in json.dumps(sent), 'judge is blind to task identity and revisions'
        payload = json.loads(sent['messages'][0]['content'][0]['text'])
        assert payload['artifacts']==[{'content':'report\n'}], 'judge sees actual artifact content'
        async with kernel.host.engine.connect() as conn:
            row = (await conn.execute(select(results).where(results.c.task_id==task_id))).mappings().one()
            attempt = (await conn.execute(select(tables.reservations).where(
                tables.reservations.c.attempt_id==row['judge_attempt']))).mappings().one()
        assert row['judge_attempt']==judges.requests[-1].attempt_ids[0]
        assert attempt['run_id']==run and attempt['role']=='judge'
        if case in {'error','timeout'}:
            assert attempt['actual'] is None and attempt['held']==attempt['bound'], 'unknown billing retains its hold'
        else:
            assert attempt['actual'] is not None, 'received judge response is settled in the shared budget'
        replay = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key='replay')
        await tasks.execute(harness,kernel,replay)
        assert (await kernel.runtime.result(replay,harness.principal)).verification_status is expected
        assert len(judges.requests)==(3 if case=='timeout' else 1), 'immutable judge replay never calls model again'
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('leg',['retry','fallback'])
@pytest.mark.parametrize('revoke',[False,True])
def test_t0491_retry_and_fallback_bind_each_judge_attempt(pg_schema,monkeypatch,leg,revoke):
    configured = judge_client()
    raw = configured.spec.model_dump(mode='json')
    deploy = configured.deploy.model_dump(mode='json')
    if leg=='fallback':
        provider,primary = raw['models']['judge']['model'].split(':',1)
        deploy['providers'][provider]['models']['judge-backup'] = dict(deploy['providers'][provider]['models'][primary])
        raw['models']['judge']['fallback'] = [provider+':judge-backup']
        configured = replace(configured,spec=AgentSpec.model_validate(raw),deploy=DeploySpec.model_validate(deploy))
    harness = judge_harness(pg_schema,configured)
    active = {}
    async def first(sent):
        if revoke:
            async with active['kernel'].host.engine.begin() as conn:
                await conn.execute(update(task_table).where(task_table.c.task_id==active['task']).values(
                    members=[],owner_subject_id='revoked',revision=1))
        return Error(429 if leg=='fallback' else 529)
    judges = judge_transport(monkeypatch,[first,Text('{"result":"passed"}')])
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key='verify')
        active.update(kernel=kernel,task=task_id)
        if revoke:
            with pytest.raises(GuardViolation): await tasks.execute(harness,kernel,run)
            assert len(judges.requests)==1, 'revocation before next attempt must prevent another send/admission'
        else:
            await tasks.execute(harness,kernel,run)
            assert len(judges.requests)==2
            assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.PASSED
        async with kernel.host.engine.connect() as conn:
            attempts = (await conn.execute(select(tables.reservations).where(
                tables.reservations.c.run_id==run,tables.reservations.c.role=='judge')
                .order_by(tables.reservations.c.created_at))).mappings().all()
            saved = (await conn.execute(select(results).where(results.c.task_id==task_id))).mappings().all()
        assert len(attempts)==(1 if revoke else 2)
        assert attempts[0]['actual'] is None and attempts[0]['held']==attempts[0]['bound']
        if revoke:
            assert saved==[]
        else:
            assert attempts[1]['purpose']==leg and attempts[1]['actual'] is not None
            assert saved[0]['judge_attempt']==judges.requests[1].attempt_ids[0]
            assert saved[0]['judge_attempt']==attempts[1]['attempt_id']
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0491_judge_requirement_never_reuses_deterministic_only_receipt(pg_schema,monkeypatch):
    harness = judge_harness(pg_schema,client())
    judges = judge_transport(monkeypatch,[Text('{"result":"passed"}')])
    saved = {}
    async def original_host(kernel):
        session,task_id = await report_task(harness,kernel)
        original = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key='old')
        await tasks.execute(harness,kernel,original)
        async with kernel.host.engine.connect() as conn:
            before = [dict(row) for row in (await conn.execute(select(results).where(results.c.task_id==task_id))).mappings()]
        saved.update(session=session,task=task_id,before=before)
    harness._drive(original_host)
    # Reopen the real host on the newly configured spec; keep its checked ceiling.
    raw = harness._client.spec.model_dump(mode='json')
    raw['models']['judge'] = dict(raw['models']['main'])
    harness._client = replace(harness._client,spec=AgentSpec.model_validate(raw))
    async def configured_host(kernel):
        session,task_id = saved['session'],saved['task']
        run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key='new')
        with pytest.raises(GuardViolation,match='predates the configured judge'):
            await tasks.execute(harness,kernel,run)
        assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.UNVERIFIED
        assert judges.requests==[]
        async with kernel.host.engine.connect() as conn:
            assert [dict(row) for row in (await conn.execute(select(results).where(results.c.task_id==task_id))).mappings()]==saved['before']
    harness._drive(configured_host)


def test_t0491_expired_binding_survives_context_copy():
    from agentogami.kernel.gateway.judge import current_judge_request,judge_request
    from agentogami.testing.db import run_async
    async def scenario():
        model,deps = object(),object()
        async def preflight(): pass
        with judge_request(model,deps,preflight):
            copied = copy_context()
        with pytest.raises(GovernanceBypass,match='live exact request binding'):
            copied.run(current_judge_request,model,deps)
    run_async(scenario())


@pytest.mark.postgres
def test_t0491_failed_gate_never_reaches_passing_judge(pg_schema,monkeypatch):
    harness = judge_harness(pg_schema)
    judges = judge_transport(monkeypatch,[Text('{"result":"passed"}')])
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        edit = await tasks.admit(harness,kernel,(('ws_read',{'task':task_id,'path':'report.txt'}),
            ('ws_write',{'task':task_id,'path':'report.txt','content':'broken',
             'base_hash':hashlib.sha256(b'report\n').hexdigest()})),session=session,key='break')
        await tasks.execute(harness,kernel,edit)
        run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key='verify')
        await tasks.execute(harness,kernel,run)
        assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.FAILED
        assert judges.requests==[], 'judge cannot override a failed gate'
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('change',['file','criteria','membership','scope','policy'])
@pytest.mark.parametrize('when',['inflight','admission'])
def test_t0491_current_authority_bound_across_judge(pg_schema,monkeypatch,change,when):
    from agentogami.kernel.gateway.model import GovernedModel
    harness = judge_harness(pg_schema)
    active = {}
    async def revoke(kernel):
        task_id,run = active['task'],active['run']
        if change=='file':
            changed = await independent_run(harness,kernel,(('ws_write',{'task':task_id,'path':'new.txt','content':'edit'}),),
                                            active['session']+'-writer')
            assert (await kernel.runtime.result(changed,harness.principal)).status is RunStatus.COMPLETED
        else:
            async with kernel.host.engine.begin() as conn:
                if change=='criteria':
                    await conn.execute(update(task_table).where(task_table.c.task_id==task_id).values(
                        done_criteria=['changed criterion'],revision=1))
                elif change=='membership':
                    await conn.execute(update(task_table).where(task_table.c.task_id==task_id).values(
                        owner_subject_id='revoked',members=[],revision=1))
                elif change=='scope':
                    scope = (await conn.execute(select(tables.runs.c.scope).where(tables.runs.c.run_id==run))).scalar_one()
                    await conn.execute(update(tables.runs).where(tables.runs.c.run_id==run).values(
                        scope={**scope,'allowed_tools':[]}))
                else:
                    policy = (await conn.execute(select(tables.policy_revisions.c.content).where(
                        tables.policy_revisions.c.client_id==harness.client_id))).scalar_one()
                    await conn.execute(update(tables.policy_revisions).where(
                        tables.policy_revisions.c.client_id==harness.client_id).values(
                            content={**policy,'controls':[{'mode':'emergency_stop','tool':'verify_task'}]}))
        active['revoked'] = True
    async def answer(sent):
        if when=='inflight': await revoke(active['kernel'])
        return Text('{"result":"passed"}')
    judges = judge_transport(monkeypatch,[answer])
    original = GovernedModel._admitted
    async def admitted(model,*args,**kwargs):
        result = await original(model,*args,**kwargs)
        if when=='admission' and model.role=='judge' and not active.get('revoked'):
            await revoke(active['kernel'])
        return result
    monkeypatch.setattr(GovernedModel,'_admitted',admitted)
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key='verify')
        active.update(kernel=kernel,session=session,task=task_id,run=run)
        with pytest.raises(GuardViolation): await tasks.execute(harness,kernel,run)
        assert active.get('revoked')
        assert len(judges.requests)==(1 if when=='inflight' else 0), 'revoked admission must never send'
        async with kernel.host.engine.connect() as conn:
            assert not (await conn.execute(select(results).where(results.c.task_id==task_id))).all()
            attempts = (await conn.execute(select(tables.reservations).where(
                tables.reservations.c.run_id==run,tables.reservations.c.role=='judge'))).mappings().all()
        assert len(attempts)==1
        if when=='admission':
            assert attempts[0]['actual'] is None and attempts[0]['held']==attempts[0]['bound']
        else:
            assert attempts[0]['actual'] is not None, 'received response settles despite later revoked publication'
        assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.UNVERIFIED
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0491_copied_expired_judge_context_never_reopens_authority(pg_schema,monkeypatch):
    from pydantic_ai.messages import ModelRequest,UserPromptPart
    from pydantic_ai.models import ModelRequestParameters
    from agentogami.kernel.gateway.guard import guarded_run
    harness = judge_harness(pg_schema)
    captured = {}
    async def answer(sent):
        captured.update(context=copy_context(),model=guarded_run().model)
        return Text('{"result":"passed"}')
    judges = judge_transport(monkeypatch,[answer])
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key='verify')
        await tasks.execute(harness,kernel,run)
        async def delayed():
            return await captured['model'].request([ModelRequest(parts=[UserPromptPart('stale request')])],
                                                    None,ModelRequestParameters())
        with pytest.raises(GovernanceBypass,match='live exact request binding'):
            await captured['context'].run(asyncio.create_task,delayed())
        assert len(judges.requests)==1
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0491_concurrent_judges_keep_separate_attempts(pg_schema,monkeypatch):
    harness = judge_harness(pg_schema)
    pending = []
    both = None
    async def answer(sent):
        pending.append(sent)
        if len(pending)==2: both.set()
        await asyncio.wait_for(both.wait(),10)
        return Text('{"result":"passed"}')
    judges = judge_transport(monkeypatch,[answer,answer])
    async def scenario(kernel):
        nonlocal both
        both = asyncio.Event()
        targets = [await report_task(harness,kernel),await report_task(harness,kernel)]
        runs = [await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
                for session,task_id in targets]
        leases = await kernel.runtime.claim('judge-concurrency',2)
        assert {lease.run_id for lease in leases}==set(runs)
        await asyncio.gather(*(kernel.runtime.execute(lease) for lease in leases))
        assert len(judges.requests)==2
        async with kernel.host.engine.connect() as conn:
            rows = (await conn.execute(select(results).where(results.c.run_id.in_(runs)))).mappings().all()
        assert {row['judge_attempt'] for row in rows}=={request.attempt_ids[0] for request in judges.requests}
        for row in rows:
            async with kernel.host.engine.connect() as conn:
                owner = (await conn.execute(select(tables.reservations.c.run_id).where(
                    tables.reservations.c.attempt_id==row['judge_attempt']))).scalar_one()
            assert owner==row['run_id']
        for run in runs:
            assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.PASSED
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('fault',['missing','wrong-role','wrong-run','unsettled'])
def test_t0491_judge_receipt_requires_exact_counted_origin(pg_schema,monkeypatch,fault):
    harness = judge_harness(pg_schema)
    judge_transport(monkeypatch,[Text('{"result":"passed"}')])
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key='verify')
        await tasks.execute(harness,kernel,run)
        assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.PASSED
        async with kernel.host.engine.begin() as conn:
            row = (await conn.execute(select(results).where(results.c.task_id==task_id))).mappings().one()
            if fault=='missing':
                await conn.execute(update(results).where(results.c.task_id==task_id).values(judge_attempt='absent'))
            elif fault=='wrong-role':
                await conn.execute(update(tables.reservations).where(
                    tables.reservations.c.attempt_id==row['judge_attempt']).values(role='main'))
            elif fault=='wrong-run':
                await conn.execute(update(tables.reservations).where(
                    tables.reservations.c.attempt_id==row['judge_attempt']).values(run_id='other'))
            else:
                await conn.execute(update(tables.reservations).where(
                    tables.reservations.c.attempt_id==row['judge_attempt']).values(actual=None,status='held'))
        assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.UNVERIFIED
    harness._drive(scenario)


@pytest.mark.postgres
def test_t0491_same_run_judges_reuse_model_without_reusing_attempts(pg_schema,monkeypatch):
    from agentogami.kernel.gateway.guard import guarded_run
    harness = judge_harness(pg_schema)
    arrived = []
    async def answer(sent):
        arrived.append(guarded_run())
        return Text('{"result":"passed"}')
    judges = judge_transport(monkeypatch,[answer,answer])
    async def scenario(kernel):
        targets = [await report_task(harness,kernel),await report_task(harness,kernel)]
        script = tuple(('verify_task',{'task':task_id}) for _,task_id in targets)
        run = await tasks.admit(harness,kernel,script,session='parallel-judge',key='verify-both')
        harness._transports[run] = CensusTransport('anthropic',[
            ToolCall('verify_task',script[0][1],also=(('verify_task',script[1][1]),)),Text('Done.')])
        await tasks.execute(harness,kernel,run)
        assert len(arrived)==2 and len(judges.requests)==2
        assert arrived[0].model is arrived[1].model, 'one governed model serves both calls in this batch'
        assert arrived[0].deps is arrived[1].deps, 'the calls share this run segment'
        async with kernel.host.engine.connect() as conn:
            saved = (await conn.execute(select(results).where(results.c.run_id==run))).mappings().all()
        assert len(saved)==2
        assert {row['judge_attempt'] for row in saved}=={request.attempt_ids[0] for request in judges.requests}
        assert len({row['judge_attempt'] for row in saved})==2
        assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.PASSED
    harness._drive(scenario)


def test_t0491_same_model_concurrent_bindings_have_separate_lifetimes():
    from agentogami.kernel.gateway.judge import current_judge_request,judge_request
    from agentogami.testing.db import run_async
    async def scenario():
        model,deps = object(),object()
        both,left_done = asyncio.Event(),asyncio.Event()
        entered = []
        async def preflight(): pass
        async def worker(label):
            with judge_request(model,deps,preflight) as binding:
                binding.attempt_id = label
                entered.append(binding)
                if len(entered)==2: both.set()
                await asyncio.wait_for(both.wait(),5)
                assert current_judge_request(model,deps) is binding
                if label=='right':
                    await asyncio.wait_for(left_done.wait(),5)
                    assert entered[0].active is False
                    assert binding.active and binding.attempt_id=='right'
                    await binding.check(model,deps)
            if label=='left': left_done.set()
        await asyncio.gather(worker('left'),worker('right'))
        assert entered[0] is not entered[1] and all(not binding.active for binding in entered)
    run_async(scenario())


@pytest.mark.postgres
def test_f0491_expired_judge_cannot_stream_while_same_run_verifies_again(pg_schema,monkeypatch):
    from pydantic_ai.messages import ModelRequest,UserPromptPart
    from pydantic_ai.models import ModelRequestParameters
    from agentogami.kernel.gateway.guard import guarded_run
    from agentogami.kernel.gateway.judge import current_judge_request
    harness = judge_harness(pg_schema)
    captured = {}
    async def first(sent):
        run = guarded_run()
        captured.update(context=copy_context(),model=run.model,binding=current_judge_request(run.model,run.deps))
        return Text('{"result":"passed"}')
    async def second(sent):
        assert not captured['binding'].active
        async def delayed():
            async with captured['model'].request_stream(
                    [ModelRequest(parts=[UserPromptPart('expired judge')])],None,ModelRequestParameters()) as stream:
                async for event in stream:
                    pass
        with pytest.raises(GovernanceBypass,match='judge'):
            await captured['context'].run(asyncio.create_task,delayed())
        return Text('{"result":"passed"}')
    judges = judge_transport(monkeypatch,[first,second,Text('{"result":"passed"}')])
    async def scenario(kernel):
        targets = [await report_task(harness,kernel),await report_task(harness,kernel)]
        script = tuple(('verify_task',{'task':task_id}) for _,task_id in targets)
        run = await tasks.admit(harness,kernel,script,session='expired-stream',key='verify-both')
        await tasks.execute(harness,kernel,run)
        assert len(judges.requests)==2, 'expired judge context must not open another wire request'
        async with kernel.host.engine.connect() as conn:
            attempts = (await conn.execute(select(tables.reservations).where(
                tables.reservations.c.run_id==run,tables.reservations.c.role=='judge'))).mappings().all()
        assert len(attempts)==2, 'judge streaming is refused before admission'
        assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.PASSED
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('tamper',['attempt-only','attempt-and-row-receipt','missing-attestation'])
def test_f0491_same_run_judge_attempt_requires_immutable_operation_attestation(pg_schema,monkeypatch,tamper):
    harness = judge_harness(pg_schema)
    judges = judge_transport(monkeypatch,[Text('{"result":"passed"}'),Text('{"result":"passed"}')])
    async def scenario(kernel):
        targets = [await report_task(harness,kernel),await report_task(harness,kernel)]
        script = tuple(('verify_task',{'task':task_id}) for _,task_id in targets)
        run = await tasks.admit(harness,kernel,script,session='attempt-substitution',key='verify-both')
        await tasks.execute(harness,kernel,run)
        assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.PASSED
        async with kernel.host.engine.begin() as conn:
            saved = (await conn.execute(select(results).where(results.c.run_id==run))).mappings().all()
            assert len(saved)==2 and saved[0]['judge_attempt']!=saved[1]['judge_attempt']
            first,second = saved
            changed = {'judge_attempt':second['judge_attempt']}
            if tamper=='attempt-and-row-receipt':
                changed['receipt'] = {**first['receipt'],'judge_attempt':second['judge_attempt']}
            elif tamper=='missing-attestation':
                changed = {'receipt':{k:v for k,v in first['receipt'].items() if k!='judge_attempt'}}
                operation = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.op_id==first['op_id']))).mappings().one()
                # Simulate a legacy judged receipt with no durable attestation.
                envelope = {**operation['receipt'],'destination':changed['receipt'],'model_result':changed['receipt']}
                await conn.execute(update(tables.operations).where(
                    tables.operations.c.op_id==first['op_id']).values(receipt=envelope))
            await conn.execute(update(results).where(results.c.result_id==first['result_id']).values(**changed))
        assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.UNVERIFIED
        replay = await tasks.admit(harness,kernel,(('verify_task',{'task':first['task_id']}),),
            session=targets[0][0],key='tampered-replay')
        with pytest.raises(GuardViolation,match='counted origin'):
            await tasks.execute(harness,kernel,replay)
        assert len(judges.requests)==2, 'tampered judge evidence is refused without another paid request'
    harness._drive(scenario)

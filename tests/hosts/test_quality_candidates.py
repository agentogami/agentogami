"""04.99: real native candidate publication and authority counterexamples."""
import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select

from agentogami.contracts import GuardViolation
from agentogami.capabilities.quality import candidate_rows as rows
from agentogami.capabilities.quality.models import QualityScope
from agentogami.testing.quality_candidates import native_candidates


@pytest.mark.postgres
def test_shared_candidate_native_owned_append_leaves_live_workspace_bytes_unchanged(pg_schema,tmp_path,monkeypatch):
    native_candidates(pg_schema,tmp_path,monkeypatch)


@pytest.mark.postgres
def test_shared_candidate_native_final_validation_cannot_retain_revoked_owner(pg_schema,tmp_path,monkeypatch):
    async def exercise(kernel,harness,products,store,wid,args,start,before):
        service = kernel.composer._quality.candidates
        original_validate, original_current = service._validate, kernel.composer._quality.authority.current
        original_publish = service.publish
        calls, revoked, refused = [], [], []
        def validate(spec):
            original_validate(spec)
            calls.append(spec)
            if len(calls)==2:
                revoked.append(True)
        async def current(*identity):
            answer = await original_current(*identity)
            if answer is not None and revoked:
                return replace(answer,principal=answer.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})}))
            return answer
        monkeypatch.setattr(service,'_validate',validate)
        monkeypatch.setattr(kernel.composer._quality.authority,'current',current)
        async def publish(*inputs):
            try:
                return await original_publish(*inputs)
            except Exception as error:
                refused.append(type(error).__name__)
                raise
        monkeypatch.setattr(service,'publish',publish)
        await start('edit_candidate',args)
        async with kernel.host.engine.connect() as conn:
            assert not (await conn.execute(select(rows.candidates).where(rows.candidates.c.workspace_id==wid))).all()
        assert len(calls)==2 and revoked and refused==['PolicyRefusal']
    native_candidates(pg_schema,tmp_path,monkeypatch,exercise=exercise)


@pytest.mark.postgres
def test_shared_candidate_native_parent_append_and_concurrent_exact_replay_are_immutable(pg_schema,tmp_path,monkeypatch):
    async def exercise(kernel,harness,products,store,wid,args,start,before):
        await start('edit_candidate',args)
        async with kernel.host.engine.connect() as conn:
            first = dict((await conn.execute(select(rows.candidates).where(rows.candidates.c.workspace_id==wid))).mappings().one())
        record = rows._record(first)
        async def replay():
            async with kernel.host.engine.begin() as conn:
                return await rows.append(conn,record)
        one,two = await asyncio.gather(replay(),replay())
        assert one==two==record
        async with kernel.host.engine.begin() as conn:
            assert await rows.append(conn,record.model_copy(update={'generation':record.generation+1})) == record
        with pytest.raises((TypeError,ValueError)):
            one.spec.models['main'] = one.spec.models['main']
        copy = one.model_dump(mode='json')
        copy['spec']['instructions'] = 'A caller mutated its returned JSON.'
        await start('edit_candidate',{**args,'parent':record.candidate_id,'operations':[
            dict(kind='model_role',role='main',value={'model':record.spec.models['main'].model,'max_output_tokens':512},reason='Review the target role.') ]})
        async with kernel.host.engine.connect() as conn:
            found = [dict(item) for item in (await conn.execute(select(rows.candidates).where(rows.candidates.c.workspace_id==wid))).mappings()]
        assert len(found)==2 and first in found
        child = next(item for item in found if item['candidate_id']!=record.candidate_id)
        assert child['parent_id']==record.candidate_id
        assert child['payload']['spec']['instructions']==args['operations'][0]['text']
        assert child['payload']['spec']['models']['main']['max_output_tokens']==512
        for field in ('client_id','tenant_id','workspace_id','subject_id'):
            foreign = record.scope.model_copy(update={field:'foreign'})
            async with kernel.host.engine.begin() as conn:
                with pytest.raises(GuardViolation):
                    await rows.append(conn,record.model_copy(update={'scope':foreign}))
    native_candidates(pg_schema,tmp_path,monkeypatch,exercise=exercise)


@pytest.mark.postgres
@pytest.mark.parametrize('cancel',[False,True])
def test_shared_candidate_registered_native_fixture_keeps_one_receipt_after_reply_loss(pg_schema,tmp_path,monkeypatch,cancel):
    from agentogami.testing.lost_response import checked_evidence,lost_response,registered_fixtures
    composition = native_candidates(pg_schema,tmp_path,monkeypatch,compose_only=True)
    [fixture] = [item for item in registered_fixtures(composition) if item.spec.name=='edit_candidate']
    proof = lost_response(composition,pg_schema,fixture,cancel=cancel)
    assert checked_evidence(proof) and proof.effects==1
    assert proof.calls == (('send',) if cancel else ('send','send'))


@pytest.mark.postgres
def test_shared_candidate_native_revocation_while_waiting_on_root_rolls_back(pg_schema,tmp_path,monkeypatch):
    async def exercise(kernel,harness,products,store,wid,args,start,before):
        from sqlalchemy import text
        service = kernel.composer._quality.candidates
        original_guard,original_current = service.guard_before_root,kernel.composer._quality.authority.current
        waiting,revoked = asyncio.Event(),[]
        pid=[]
        async def guard(binding,uow,run,action):
            await original_guard(binding,uow,run,action)
            pid.append((await uow.session.execute(text('select pg_backend_pid()'))).scalar_one())
            waiting.set()
        async def current(*identity):
            answer=await original_current(*identity)
            return (replace(answer,principal=answer.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})}))
                if answer is not None and revoked else answer)
        monkeypatch.setattr(service,'guard_before_root',guard)
        monkeypatch.setattr(kernel.composer._quality.authority,'current',current)
        scope=QualityScope(client_id=harness.client_id,tenant_id='t1',workspace_id=wid,subject_id='u1')
        async with kernel.host.engine.begin() as blocker:
            await rows._root(blocker,scope)
            attempt=asyncio.create_task(start('edit_candidate',args))
            try:
                await asyncio.wait_for(waiting.wait(),5)
                async def blocked():
                    async with kernel.host.engine.connect() as probe:
                        while True:
                            if (await probe.execute(text('select cardinality(pg_blocking_pids(:pid))'),{'pid':pid[0]})).scalar_one():
                                return
                await asyncio.wait_for(blocked(),5)
                revoked.append(True)
            except BaseException:
                attempt.cancel()
                await asyncio.gather(attempt,return_exceptions=True)
                raise
        await asyncio.wait_for(attempt,10)
        async with kernel.host.engine.connect() as conn:
            assert not (await conn.execute(select(rows.candidates).where(rows.candidates.c.workspace_id==wid))).all()
        assert revoked
    native_candidates(pg_schema,tmp_path,monkeypatch,exercise=exercise)


@pytest.mark.postgres
@pytest.mark.parametrize('attack',['client','base','workspace','parent','task','composer','deleting'])
def test_shared_candidate_native_invalid_target_or_composition_appends_nothing(pg_schema,tmp_path,monkeypatch,attack):
    async def exercise(kernel,harness,products,store,wid,args,start,before):
        from agentogami.capabilities.quality.tables import workspaces,drafts,versions
        from sqlalchemy import update
        proposed = {**args}
        if attack in {'client','base'}:
            proposed['base'] = {**args['base'],('client_id' if attack=='client' else 'spec_hash'):'foreign' if attack=='client' else 'f'*64}
        elif attack=='workspace':
            proposed['workspace_id'] = products.create(harness.principal)
        elif attack=='parent':
            proposed['parent'] = 'f'*64
        elif attack=='task':
            proposed['task'] = 'task-foreign'
        elif attack=='composer':
            proposed['operations'] = [dict(kind='model_role',role='main',value={
                'model':'anthropic:not-in-the-deployment-catalog','max_output_tokens':512},reason='An unconfigured model must fail.')]
        else:
            scope = QualityScope(client_id=harness.client_id,tenant_id='t1',workspace_id=wid,subject_id='u1')
            async with kernel.host.engine.begin() as conn:
                await rows._root(conn,scope)
                await conn.execute(update(workspaces).where(workspaces.c.workspace_id==wid).values(state='deleting'))
        # P20 (live s-gate8-faq): refused before its commit, so a no-effect failure the run reads, never a GuardViolation
        # that ends the run or an uncertain outcome that sticks it
        run = await start('edit_candidate',proposed)
        from agentogami.kernel.state import tables as kernel_tables
        async with kernel.host.engine.connect() as conn:
            for table in (rows.candidates,drafts,versions):
                assert not (await conn.execute(select(table).where(table.c.workspace_id==wid))).all()
            status = (await conn.execute(select(kernel_tables.runs.c.status).where(
                kernel_tables.runs.c.run_id==run))).scalar_one()
            outcomes = (await conn.execute(select(kernel_tables.operations.c.status).where(
                kernel_tables.operations.c.run_id==run,kernel_tables.operations.c.tool=='edit_candidate'))).scalars().all()
        if attack=='workspace':
            # Another agent's id is refused by name when the call is prepared, so no operation is admitted at all, and
            # nothing is written for the named workspace either
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(rows.candidates).where(
                    rows.candidates.c.workspace_id==proposed['workspace_id']))).all()
            assert status == 'completed' and outcomes == [], (status, outcomes)
            return
        assert status == 'completed' and outcomes and set(outcomes) <= {'failed'}, (status, outcomes)
    native_candidates(pg_schema,tmp_path,monkeypatch,exercise=exercise)

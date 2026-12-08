"""04.98: real native invocation lifetime and current authority counterexamples."""
import asyncio

import pytest
from sqlalchemy import select

from agentogami.contracts import GuardViolation, LookupAbsent, PolicyApprovalSpec, ReviewersSpec, ToolOutcome
from agentogami.capabilities.quality.tables import evaluation_jobs
from agentogami.hosts.quality_evaluation import _BoundEvaluation
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import record_revision
from agentogami.testing.quality_evaluation import native_case
from agentogami.testing.reference.harness import ReferenceKernel


@pytest.mark.postgres
def test_eval_native_late_original_is_fenced_but_fresh_same_operation_retry_commits(pg_schema,tmp_path,monkeypatch):
    from agentogami.kernel.dispatch import live
    original_admit,original_lookup=_BoundEvaluation.admit,_BoundEvaluation.lookup
    bounded=live.run_bounded
    state={'calls':0,'late_refused':False,'absent':False}
    release=asyncio.Event()
    refused=asyncio.Event()
    async def quick(awaitable,timeout_s,*,label,**kwargs):
        # Only shorten the original waiter's bound; retain real handler/lookup,
        # namespace lifetime, cancellation and separately admitted retry.
        return await bounded(awaitable,0.05 if label=='eval_run' and state['calls']==0 else timeout_s,
            label=label,**kwargs)
    async def delayed(self,action):
        state['calls']+=1
        if state['calls']==1:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
                try:
                    await original_admit(self,action)
                except GuardViolation:
                    state['late_refused']=True
                    refused.set()
                    return ToolOutcome.no_effect_failure(model_result='old invocation refused')
                refused.set()
                raise AssertionError('late original admission retained authority')
        return await original_admit(self,action)
    async def observe(self,key):
        answer=await original_lookup(self,key)
        assert isinstance(answer,LookupAbsent)
        state['absent']=True
        release.set()
        await asyncio.wait_for(refused.wait(),3)
        return answer
    monkeypatch.setattr(live,'run_bounded',quick)
    monkeypatch.setattr(_BoundEvaluation,'admit',delayed)
    monkeypatch.setattr(_BoundEvaluation,'lookup',observe)
    native_case(pg_schema,tmp_path,monkeypatch)
    assert state=={'calls':2,'late_refused':True,'absent':True}


@pytest.mark.postgres
@pytest.mark.parametrize('revocation',['policy','cancel'])
def test_eval_native_current_authority_change_after_approval_prevents_job(pg_schema,tmp_path,monkeypatch,revocation):
    active={}
    original_drive=ReferenceKernel._drive
    def capture(harness,step):
        async def drive(kernel):
            active['kernel']=kernel
            return await step(kernel)
        return original_drive(harness,drive)
    monkeypatch.setattr(ReferenceKernel,'_drive',capture)
    original=_BoundEvaluation.admit
    checked=[]
    async def revoke(self,action):
        kernel=active['kernel']
        authority=self.live(action)
        principal=authority.deps.identity.principal
        if revocation=='policy':
            spec=await self.host.snapshot(self.spec_ref)
            policy=spec.policy.model_copy(update={'approvals':{**spec.policy.approvals,
                action.prepared.tool:PolicyApprovalSpec(reviewers=ReviewersSpec(role='revoked'))}})
            async with self.host.units(scope_of(principal)) as uow:
                await record_revision(uow,principal.client_id,policy,author='offline-policy-owner',
                    effective_at=self.host.clock())
        else:
            # A second real runtime commits cancellation without cancelling the
            # local test graph before this callback reaches its persisted fence.
            from agentogami.hosts.wiring import open_kernel
            async with open_kernel(kernel.host,kernel.client,http_client=kernel.http_client,
                    clock=self.host.clock,products=self.host.products) as remote:
                await remote.runtime.cancel(action.prepared.call_key[0],principal)
        try:
            return await original(self,action)
        finally:
            async with kernel.host.engine.connect() as conn:
                checked.append((await conn.execute(select(evaluation_jobs).where(
                    evaluation_jobs.c.client_id==principal.client_id,
                    evaluation_jobs.c.tenant_id==principal.tenant_id,
                    evaluation_jobs.c.op_id==action.prepared.op_id))).first())
    monkeypatch.setattr(_BoundEvaluation,'admit',revoke)
    if revocation=='policy':
        # P10b: a policy that now asks is a named refusal with no effect (QualityRefused), never an uncertain outcome;
        # the driver, which expects an admitted evaluation, reports the refusal it got instead.
        with pytest.raises(AssertionError,match="QualityRefused.*evaluation policy refused"):
            native_case(pg_schema,tmp_path,monkeypatch)
    else:
        with pytest.raises(GuardViolation,match='evaluation'):
            native_case(pg_schema,tmp_path,monkeypatch)
    assert checked==[None]


@pytest.mark.postgres
@pytest.mark.parametrize('expiry',['lease','invocation'])
def test_eval_native_final_authority_await_cannot_commit_expired_admission(pg_schema,tmp_path,monkeypatch,expiry):
    from agentogami.contracts import StaleGeneration
    from agentogami.kernel.dispatch.namespaces import namespace_context
    active={}
    original_drive=ReferenceKernel._drive
    def capture(harness,step):
        async def drive(kernel):
            active.update(kernel=kernel,clock=harness.clock)
            return await step(kernel)
        return original_drive(harness,drive)
    monkeypatch.setattr(ReferenceKernel,'_drive',capture)
    original=_BoundEvaluation.admit
    checked=[]
    seam=[]
    async def expire(self,action):
        authority=self.live(action)
        principal=authority.deps.identity.principal
        current=self.host.authority.current
        reads=0
        async def final_read(*args):
            nonlocal reads
            answer=await current(*args)
            reads+=1
            if reads==4:
                # Initial requester/reviewer, then the owning UOW's final
                # requester/reviewer. Keep real authority reads and stored
                # approval/generation unchanged; expire only at the last await.
                async with active['kernel'].host.engine.connect() as conn:
                    from agentogami.kernel.state.tables import approvals,runs
                    run=(await conn.execute(select(runs).where(
                        runs.c.run_id==action.prepared.call_key[0]))).mappings().one()
                    # The admission's authority is the client's build approval (the action has none)
                    from agentogami.kernel.state.tables import operations
                    approval=(await conn.execute(select(approvals).where(approvals.c.op_id.in_(
                        select(operations.c.op_id).where(operations.c.tool=='brain.build_agent',
                            operations.c.client_id==principal.client_id,
                            operations.c.tenant_id==principal.tenant_id))))).mappings().one()
                assert run['lease_expires_at']>self.host.clock()
                if expiry=='lease':
                    active['clock'].advance((run['lease_expires_at']-self.host.clock()).total_seconds())
                    assert approval['expires_at']>self.host.clock()
                else:
                    _,call=namespace_context()
                    assert call.active and call.authority is authority
                    call.active=False
                seam.append((run['generation'],approval['status']))
            return answer
        monkeypatch.setattr(self.host.authority,'current',final_read)
        try:
            return await original(self,action)
        finally:
            monkeypatch.setattr(self.host.authority,'current',current)
            async with active['kernel'].host.engine.connect() as conn:
                checked.append((await conn.execute(select(evaluation_jobs).where(
                    evaluation_jobs.c.client_id==principal.client_id,
                    evaluation_jobs.c.tenant_id==principal.tenant_id,
                    evaluation_jobs.c.op_id==action.prepared.op_id))).first())
    monkeypatch.setattr(_BoundEvaluation,'admit',expire)
    with pytest.raises((GuardViolation,StaleGeneration)):
        native_case(pg_schema,tmp_path,monkeypatch)
    assert len(seam)==1 and seam[0][1]=='consumed'
    assert checked==[None], 'expired final authority committed an evaluation job'


@pytest.mark.postgres
@pytest.mark.parametrize('expiry',['lease','invocation'])
def test_eval_native_final_owner_await_cannot_return_expired_observation(pg_schema,tmp_path,monkeypatch,expiry):
    from agentogami.contracts import StaleGeneration
    from agentogami.kernel.dispatch.namespaces import namespace_context
    active={}
    original_drive=ReferenceKernel._drive
    def capture(harness,step):
        async def drive(kernel):
            active['clock']=harness.clock
            return await step(kernel)
        return original_drive(harness,drive)
    monkeypatch.setattr(ReferenceKernel,'_drive',capture)
    original=_BoundEvaluation.lookup
    seam=[]
    refused=[]
    returned=[]
    async def expire(self,key):
        authority=self.live(observation=True)
        async with self.host.units(scope_of(authority.deps.identity.principal)) as uow:
            run=await uow.runs.get(authority.deps.identity.run_id)
        owned=self.host.products.owned
        reads=0
        def final_owner(*args):
            nonlocal reads
            answer=owned(*args)
            reads+=1
            if reads==2:
                # to_thread retains the real invocation context. Expire during
                # its final owner read, after the initial scope owner check.
                if expiry=='lease':
                    assert run.lease_expires_at>self.host.clock()
                    active['clock'].advance((run.lease_expires_at-self.host.clock()).total_seconds())
                else:
                    _,call=namespace_context()
                    assert call.active and call.authority is authority
                    call.active=False
                seam.append(expiry)
            return answer
        monkeypatch.setattr(self.host.products,'owned',final_owner)
        try:
            answer=await original(self,key)
            returned.append(answer)
            return answer
        except (GuardViolation,StaleGeneration) as error:
            refused.append(type(error))
            raise
        finally:
            monkeypatch.setattr(self.host.products,'owned',owned)
    monkeypatch.setattr(_BoundEvaluation,'lookup',expire)
    try:
        native_case(pg_schema,tmp_path,monkeypatch,lost=True)
    except (GuardViolation,StaleGeneration):
        pass
    assert seam==[expiry]
    assert len(refused)==1 and not returned, 'expired final authority returned an evaluation observation'

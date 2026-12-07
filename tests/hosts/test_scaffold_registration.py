"""04.95 / 05.38: source-only registration on exact native human approval."""
from types import SimpleNamespace

import pytest
from test_api import api_db, no_network


def test_0495_scaffold_registration_declares_only_reviewed_data():
    from agentogami.capabilities.quality.descriptor import QualityConfig, QualityDescriptor
    from agentogami.contracts import ApprovalAlways, EffectClass
    # the real model's defaults: 's carry (off) and 's older evaluation name (offered)
    defaults = {name: QualityConfig.model_fields[name].default for name in ('carry_unchanged_for_build', 'older_evaluation_name')}
    context = SimpleNamespace(config=SimpleNamespace(idempotency_window_s=600.0, **defaults),
        store=object(), _quality=SimpleNamespace(store=lambda namespace: namespace,
            scaffold_registration_available=lambda:True,
            # the descriptor also asks the publication binding for the optional evaluation, candidate and feedback tools
            evaluation=lambda:None, candidates_available=lambda:False, feedback_available=lambda:False))
    bindings = {item.spec.name:item for item in QualityDescriptor().build(context).tools}
    assert 'approve_scaffold_tool' in bindings, 'native exact-hash scaffold registration is absent'
    spec = bindings['approve_scaffold_tool'].spec
    assert spec.effect is EffectClass.WRITE_IDEMPOTENT
    assert spec.scopes == frozenset({'workspace.propose'})
    assert isinstance(spec.approval, ApprovalAlways)
    assert spec.idempotency_window_s == 600.0
    fields = {'workspace_id','name','version','approval_hash','test_op_id'}
    assert set(spec.input_model.model_fields) == fields
    with pytest.raises(ValueError):
        spec.input_model.model_validate(dict(workspace_id='w',name='example',version=1,
            approval_hash='sha256:'+'a'*64,test_op_id='test',user_confirmed=True))
    context._quality.scaffold_registration_available=lambda:False
    assert 'approve_scaffold_tool' not in {item.spec.name for item in QualityDescriptor().build(context).tools}


from agentogami.testing.scaffold_registration import native_registration

@pytest.mark.postgres
def test_0495_scaffold_registration_consumes_real_native_approval(pg_schema,tmp_path,monkeypatch):
    native_registration(pg_schema,tmp_path,monkeypatch)


@pytest.mark.postgres
@pytest.mark.parametrize('attack',['hash','bytes','version','foreign','wrong-test','new-start','new-failed',
    'legacy','journal','digest','snapshot','nonstaff','revoked','policy'])
def test_0495_scaffold_registration_refuses_stale_foreign_revoked_or_unproven(pg_schema,tmp_path,monkeypatch,attack):
    native_registration(pg_schema,tmp_path,monkeypatch,attack=attack)


@pytest.mark.postgres
@pytest.mark.parametrize('cancel',[False,True])
def test_0495_scaffold_registered_callback_lost_response_keeps_one_exact_pointer(pg_schema,tmp_path,monkeypatch,cancel):
    from agentogami.testing.lost_response import registered_fixtures,lost_response,checked_evidence
    composition=native_registration(pg_schema,tmp_path,monkeypatch,attack='composition')
    [fixture]=[item for item in registered_fixtures(composition) if item.spec.name=='approve_scaffold_tool']
    proof=lost_response(composition,pg_schema,fixture,cancel=cancel)
    assert checked_evidence(proof)
    assert proof.effects==1 and proof.calls==(('send',) if cancel else ('send','send'))


@pytest.mark.postgres
def test_0495_scaffold_revocation_during_last_evidence_await_refuses_pointer(pg_schema,tmp_path,monkeypatch):
    native_registration(pg_schema,tmp_path,monkeypatch,attack='staff-after-evidence')


@pytest.mark.postgres
@pytest.mark.parametrize('expiry',['lease','deadline','invocation'])
def test_scaffold_final_pointer_recheck_refuses_expired_native_authority_without_later_publication(
        pg_schema,tmp_path,monkeypatch,expiry):
    import threading
    from datetime import timedelta
    from sqlalchemy import select
    from agentogami.contracts import GuardViolation, StaleGeneration
    from agentogami.hosts import scaffold_registration as registration
    from agentogami.kernel.dispatch.namespaces import namespace_context
    from agentogami.kernel.state import tables
    from agentogami.testing.reference.harness import ReferenceKernel
    active,seam,refused = {},[],[]
    final,finished = threading.Event(),threading.Event()
    drive = ReferenceKernel._drive
    def capture(harness,step):
        async def scenario(kernel):
            active.update(kernel=kernel,clock=harness.clock)
            if expiry=='deadline':
                runtime = getattr(kernel.runtime,'default',kernel.runtime)
                root_scope = runtime._root_scope
                starts = 0
                async def registration_deadline(uow,principal,now,**kwargs):
                    nonlocal starts
                    scope,revision = await root_scope(uow,principal,now,**kwargs)
                    starts+=1
                    # Keep task creation/execution setup unchanged; narrow only
                    # the third real root admission, the registration itself.
                    if starts==3:
                        scope=scope.narrow(deadline=now+timedelta(seconds=15))
                    return scope,revision
                monkeypatch.setattr(runtime,'_root_scope',registration_deadline)
            return await step(kernel)
        return drive(harness,scenario)
    monkeypatch.setattr(ReferenceKernel,'_drive',capture)
    atomic = registration._atomic_write
    def mark_final(path,text,**kwargs):
        before = kwargs.get('pre_replace')
        if path.name=='status.json' and before is not None:
            def checked():
                final.set()
                try:
                    before()
                finally:
                    final.clear()
            kwargs['pre_replace']=checked
        return atomic(path,text,**kwargs)
    monkeypatch.setattr(registration,'_atomic_write',mark_final)
    publish,worker = registration.ScaffoldRegistrationHost.publish,registration.ScaffoldRegistrationHost._publish
    def retained_worker(self,*args):
        try:
            return worker(self,*args)
        except (GuardViolation,StaleGeneration) as error:
            # Deadline cancellation can retain/suppress this worker exception
            # while propagating SDK cancellation. Observe the real writer.
            refused.append(type(error).__name__)
            raise
        finally:
            finished.set()
    monkeypatch.setattr(registration.ScaffoldRegistrationHost,'_publish',retained_worker)
    async def expire_final(self,binding,action):
        active.update(products=self.products,principal=binding.live(action).deps.identity.principal,
            wid=action.prepared.args['workspace_id'])
        current = binding.host.authority.current
        reads = 0
        async def last_reviewer(*keys):
            nonlocal reads
            result = await current(*keys)
            if final.is_set():
                reads+=1
                # pre_replace's two native checks each read initial and final
                # requester/reviewer. Expire in the very last reviewer await.
                if reads==8:
                    async with active['kernel'].host.engine.connect() as conn:
                        run = (await conn.execute(select(tables.runs).where(
                            tables.runs.c.run_id==action.prepared.call_key[0]))).mappings().one()
                        approval = (await conn.execute(select(tables.approvals).where(
                            tables.approvals.c.approval_id==action.approval_id))).mappings().one()
                    assert run['lease_expires_at']>self.clock() and approval['status']=='consumed'
                    if expiry=='invocation':
                        _,call = namespace_context()
                        assert call.active
                        call.active=False
                    else:
                        boundary = run['lease_expires_at'] if expiry=='lease' else run['deadline']
                        assert boundary>self.clock()
                        active['clock'].advance((boundary-self.clock()).total_seconds())
                        if expiry=='deadline':
                            assert run['lease_expires_at']>self.clock(), 'deadline test also expired its lease'
                    if expiry=='deadline':
                        # Real approvals cannot outlive the stored run deadline.
                        assert approval['expires_at']==run['deadline']
                    else:
                        assert approval['expires_at']>self.clock(), 'approval expiry masked the final run/invocation check'
                    seam.append(expiry)
            return result
        monkeypatch.setattr(binding.host.authority,'current',last_reviewer)
        return await publish(self,binding,action)
    monkeypatch.setattr(registration.ScaffoldRegistrationHost,'publish',expire_final)
    try:
        native_registration(pg_schema,tmp_path,monkeypatch)
    except (GuardViolation,StaleGeneration):
        pass
    except AssertionError:
        # The existing happy-path driver also asserts registration success;
        # only the independently captured native refusal permits that failure.
        if not refused:
            raise
    assert seam==[expiry]
    assert finished.is_set(), 'native call returned while a retained filesystem worker could still publish'
    store = active['products'].owned(active['principal'],active['wid'])
    with store.writer(active['wid']):
        status = store.status(active['wid'])
        assert not status.get('scaffold_registry'), 'expired final authority published a registry pointer'
        assert not status.get('scaffold_receipts'), 'expired final authority published an idempotent receipt'
    assert refused, 'expired final native authority was not refused'


@pytest.mark.postgres
def test_0495_scaffold_cancel_retains_sql_fence_until_filesystem_worker_finishes(pg_schema,tmp_path,monkeypatch):
    native_registration(pg_schema,tmp_path,monkeypatch,attack='cancel-worker')


@pytest.mark.postgres
def test_0495_scaffold_registration_accepts_authenticated_owner_api_decisions(pg_schema,tmp_path,monkeypatch):
    native_registration(pg_schema,tmp_path,monkeypatch,entry='api')


@pytest.mark.postgres
def test_0495_quality_only_composition_keeps_registration_out_of_cached_surface(pg_schema,tmp_path,monkeypatch):
    from agentogami.testing.quality import native_quality_case
    composition=native_quality_case(pg_schema,tmp_path,monkeypatch)
    declarations,_=composition.composer._assembled_tools(composition.spec_ref,engine=composition.engine)
    assert 'approve_scaffold_tool' not in {tool.name for tool in declarations}
    again,_=composition.composer._assembled_tools(composition.spec_ref,engine=composition.engine)
    assert again==declarations


@pytest.mark.postgres
def test_0495_scaffold_older_completion_cannot_supersede_a_newer_failed_attempt(pg_schema,tmp_path,monkeypatch):
    native_registration(pg_schema,tmp_path,monkeypatch,attack='older-completion')

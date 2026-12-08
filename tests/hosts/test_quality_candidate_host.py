"""04.99 bounded host completion: normal open_kernel, no candidate injection."""
import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec, EffectClass, SpecRejected
from agentogami.capabilities.quality.candidate_rows import candidates
from agentogami.kernel.compose import Composer
from agentogami.testing.quality_candidates import native_candidates


@pytest.mark.postgres
def test_candidate_normal_host_advertises_editor_from_initial_composer_assembly(pg_schema,tmp_path,monkeypatch):
    original=Composer.__init__
    composition=native_candidates(pg_schema,tmp_path,monkeypatch,compose_only=True,hosted=True)
    [tool]=[item for item in composition.bindings if item.name=='edit_candidate']
    assert tool.effect is EffectClass.WRITE_IDEMPOTENT
    assert tool.scopes==frozenset({'workspace.propose'})
    assert Composer.__init__ is original


@pytest.mark.postgres
def test_candidate_normal_host_publishes_exact_candidate_and_preserves_live_oracle_bytes(pg_schema,tmp_path,monkeypatch):
    original=Composer.__init__
    row=native_candidates(pg_schema,tmp_path,monkeypatch,hosted=True)
    assert row['payload']['spec']['instructions']=='Ask for the order identifier before looking up an order.'
    assert row['payload']['request']['parent'] is None
    assert row['payload']['request']['operations']==[dict(kind='instructions',
        text='Ask for the order identifier before looking up an order.',
        reason='The observed failure omitted the identifier.')]
    assert Composer.__init__ is original


@pytest.mark.postgres
def test_candidate_normal_host_enforces_real_current_ceiling_after_admission(pg_schema,tmp_path,monkeypatch):
    async def exercise(kernel,harness,products,store,wid,args,start,before):
        from agentogami.kernel.dispatch.capability import authorized_action
        service=kernel.composer._quality.candidates
        routes=kernel._spec_routes
        assert service.routes is routes and service.composer is kernel.composer
        original_spec=routes.spec
        raw=original_spec.model_dump(mode='json')
        raw['limits']['per_run']['tool_calls']=9
        narrowed=AgentSpec.model_validate(raw)
        real_base,real_validate=service._base,service._validate
        admitted,refused=[],[]
        def capture(*inputs):
            result=real_base(*inputs)
            action=authorized_action()
            assert action is not None and action.prepared.tool=='edit_candidate'
            admitted.append(action.prepared.op_id)
            # Change trusted deployment data only after real native admission.
            # Keep the existing SpecRoutes instance and validator unchanged.
            routes.spec=narrowed
            return result
        def observe(spec):
            try:
                return real_validate(spec)
            except SpecRejected as error:
                refused.append(str(error))
                raise
        monkeypatch.setattr(service,'_base',capture)
        monkeypatch.setattr(service,'_validate',observe)
        try:
            try:
                await start('edit_candidate',args)
            except SpecRejected:
                pass
        finally:
            routes.spec=original_spec
        assert admitted and len(set(admitted))==1
        assert len(refused)==len(admitted)
        assert all('candidate exceeds trusted deployment run ceiling' in error for error in refused)
        async with kernel.host.engine.connect() as conn:
            assert not (await conn.execute(select(candidates).where(candidates.c.workspace_id==wid))).all()
        assert Composer.__init__ is original
    original=Composer.__init__
    native_candidates(pg_schema,tmp_path,monkeypatch,hosted=True,exercise=exercise)

"""UNEXECUTED activation-v4 tests. Require owner approval before installation/run.

This is an inert text artifact, not an importable test module in a product tree.
Neutral e01ed8e8/702e2132 evidence does not prove these activation cases.
"""
from dataclasses import replace

import pytest

from agentogami.contracts import AgentSpec, Profile, SpecRef, SpecRejected
from agentogami.hosts.client import load_client
from agentogami.hosts.delegation import ResearchChildren, _ResearchPlan
from agentogami.hosts.requirements import profile_requirements
from agentogami.kernel.compose import DeploySpec, load_profile, validate
from agentogami.kernel.compose.load import spec_hash
from agentogami.testing.conformance.composition import CLIENT_ID, assembled, migrate
from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
from agentogami.testing.reference.harness import CLIENT_ROOT, ENV


def _v3_inputs(*, depth=1, cap=1):
    client = load_client(CLIENT_ROOT, ENV)
    raw = client.spec.model_dump(mode='json')
    raw.update(name='activation-v3-child', version='1.0.0')
    raw.setdefault('limits', {})['max_depth'] = 0
    child = AgentSpec.model_validate(raw)
    ref = SpecRef(client_id=CLIENT_ID, name=child.name, version=child.version, spec_hash=spec_hash(child))
    parent = client.spec.model_dump(mode='json')
    parent.update(name='activation-v3-parent', profile='research')
    parent.setdefault('limits', {})['max_depth'] = depth
    parent['capabilities'] = {'delegation': {'allowed_specs': [ref.model_dump(mode='json')],
        'max_concurrent': 1, 'sublimit': {'model_requests': 4, 'tool_calls': 4,
            'active_time_s': 120.0, 'policy_denials': 2, 'spend': 10000}}}
    parent = AgentSpec.model_validate(parent)
    deployment = client.deploy.model_dump(mode='json')
    if cap is not None:
        deployment.setdefault('capabilities', {})['delegation'] = {'max_depth': cap}
    deployment['identity'] = {'tokens': [{'token': {'secret': 'offline-v3-user'},
        'account': 't1', 'user': 'u1', 'kind': 'user', 'scopes': ['orders.read'], 'roles': []}]}
    deployment = DeploySpec.model_validate(deployment)
    return replace(client, spec=parent, deploy=deployment), ResearchChildren(
        specs={ref: child}, blocked_keys={ref: ()}, inherited_denies=())


@pytest.mark.parametrize('bad', ['mcp__x__ordinary', b'mcp__x__ordinary', '', [''], [1], [None]])
@pytest.mark.parametrize('field', ['blocked_keys', 'inherited_denies'])
def test_v3_raw_deny_values_are_refused_before_freezing(bad, field):
    client, inputs = _v3_inputs()
    [ref] = inputs.specs
    kwargs = {'specs': inputs.specs, 'blocked_keys': inputs.blocked_keys,
              'inherited_denies': inputs.inherited_denies}
    kwargs[field] = {ref: bad} if field == 'blocked_keys' else bad
    with pytest.raises((TypeError, ValueError)):
        ResearchChildren(**kwargs)


def test_v3_full_denied_alias_remains_one_immutable_key():
    client, inputs = _v3_inputs()
    [ref] = inputs.specs
    denied = ['mcp__custom__ordinary_name']
    made = ResearchChildren(specs=inputs.specs, blocked_keys={ref: denied}, inherited_denies=denied)
    denied.clear()
    assert made.blocked_keys[ref] == made.inherited_denies == frozenset({'mcp__custom__ordinary_name'})


def test_v3_full_denied_alias_is_refused_by_real_child_scope():
    from datetime import datetime, timedelta, timezone
    from pydantic import BaseModel
    from agentogami.capabilities.delegation.config import DelegationConfig
    from agentogami.capabilities.delegation.scope import child_scope
    from agentogami.contracts import ApprovalNever, EffectClass, GuardViolation, Limits, RunScope, ToolSpec
    client, inputs = _v3_inputs()
    [ref] = inputs.specs
    alias = 'mcp__custom__ordinary_name'
    inputs = ResearchChildren(specs=inputs.specs, blocked_keys={ref: [alias]}, inherited_denies=())
    class Args(BaseModel):
        pass
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    limits = Limits(model_requests=4, tool_calls=4, active_time_s=30.0, policy_denials=2, spend=100)
    parent = RunScope(allowed_tools={alias}, limits=limits, depth=0, deadline=now+timedelta(seconds=30))
    requested = parent.model_copy(update={'depth': 1})
    declaration = ToolSpec(name=alias, version='1', input_model=Args, effect=EffectClass.READ,
        scopes=frozenset(), approval=ApprovalNever())
    config = DelegationConfig(allowed_specs=(ref,), max_concurrent=1, sublimit=limits)
    with pytest.raises(GuardViolation, match='forbidden authority'):
        child_scope(config, parent, requested, ref, client_id=ref.client_id, max_depth=1,
            child_max_depth=0, final_tools=(declaration,), blocked_keys=inputs.blocked_keys[ref],
            inherited_denies=inputs.inherited_denies, now=now)


@pytest.mark.parametrize('cap', [None, 0])
def test_v3_parent_depth_cannot_supply_its_own_deployment_ceiling(cap):
    client, inputs = _v3_inputs(cap=cap)
    from agentogami.capabilities.catalog import CATALOG
    report = validate(client.spec, client.deploy, catalog=CATALOG,
                      act_requirements=profile_requirements(client.spec.profile))
    assert any(item.rule == 'delegation-depth' and 'deployment' in item.message for item in report.refusals)
    with pytest.raises(SpecRejected, match='deployment'):
        _ResearchPlan(CLIENT_ID, client.spec, inputs, client.deploy)


@pytest.mark.parametrize('bad', [True, -1, 1.0, '1'])
def test_v3_deployment_depth_requires_strict_nonnegative_integer(bad):
    client, inputs = _v3_inputs()
    raw = client.deploy.model_dump(mode='json')
    raw['capabilities']['delegation']['max_depth'] = bad
    with pytest.raises(ValueError):
        DeploySpec.model_validate(raw)


def test_v3_empty_deployment_delegation_binding_defaults_to_zero():
    client, inputs = _v3_inputs()
    raw = client.deploy.model_dump(mode='json')
    raw['capabilities']['delegation'] = {}
    assert DeploySpec.model_validate(raw).capabilities['delegation'].max_depth == 0


@pytest.mark.parametrize('environment', ['test', 'prod'])
def test_v3_verified_research_still_requires_dev_and_explicit_delegation(environment):
    client, inputs = _v3_inputs()
    from agentogami.capabilities.catalog import CATALOG
    deploy = client.deploy.model_copy(update={'environment': environment})
    report = validate(client.spec, deploy, catalog=CATALOG,
                      act_requirements=profile_requirements(client.spec.profile))
    assert not report.ok
    assert any(item.rule == 'delegation-depth' and 'explicit dev research' in item.message for item in report.refusals)
    assert load_profile(Profile.RESEARCH).verified is True


def test_v3_candidate_defaults_preserve_depth_zero_and_packaged_brain_act():
    client, inputs = _v3_inputs(depth=0, cap=0)
    raw = client.spec.model_dump(mode='json')
    raw['limits'].pop('max_depth')
    assert load_profile(Profile.RESEARCH).run_limits(AgentSpec.model_validate(raw)).max_depth == 0
    from brain.kernel import brain_agentspec
    brain = brain_agentspec()
    assert brain.profile.value == 'operator' and 'delegation' not in brain.capabilities
    assert brain.limits.max_depth == 0
    assert brain.tools.modules == ('brain.kernel',)
    assert load_profile(Profile.ACT).verified is True
    assert load_profile(Profile.ACT).run_limits(load_client(CLIENT_ROOT, ENV).spec).max_depth == 0


@pytest.mark.postgres
@pytest.mark.parametrize('cancel', [False, True])
def test_v3_current_native_delegate_fixture_retains_exact_callback_and_truth(pg_schema, cancel):
    client, inputs = _v3_inputs()
    migrate(pg_schema)
    with assembled(client, pg_schema, _research=inputs) as composition:
        [fixture] = [item for item in registered_fixtures(composition) if item.spec.name == 'delegate']
        _, callbacks = composition.composer._assembled_fixtures(composition.spec_ref, engine=composition.engine)
        assert callbacks['delegate'] is fixture.callback
        proof = lost_response(composition, pg_schema, fixture, cancel=cancel)
        assert checked_evidence(proof)
        assert proof.calls == ('send', 'lookup') and proof.effects == 1
        assert proof.status == 'succeeded'
        assert proof.result_status == ('cancelled' if cancel else 'completed')
        assert len(set(proof.attempt_ids)) == len(proof.attempt_ids) == 2
        assert not checked_evidence(replace(proof, effects=2))
        assert fixture.plan.runtime is None, 'fresh host binding leaked beyond proof'


@pytest.mark.postgres
def test_v3_standalone_observations_do_not_become_checked_delegate_evidence(pg_schema):
    from agentogami.testing.lost_response import ToolLostResponseEvidence
    client, inputs = _v3_inputs()
    migrate(pg_schema)
    with assembled(client, pg_schema, _research=inputs) as composition:
        [fixture] = registered_fixtures(composition)
        copied = ToolLostResponseEvidence('WRITE_RECONCILABLE', 'succeeded', ('send', 'lookup'),
            1, ('attempt-a', 'attempt-b'), 'prior-run', 'completed', False, composition, fixture)
        assert not checked_evidence(copied)
        with pytest.raises(AssertionError, match='not from this assembly'):
            lost_response(composition, pg_schema, replace(fixture, callback=lambda: None))


@pytest.mark.postgres
@pytest.mark.parametrize('defect', ['missing', 'callback', 'declaration'])
def test_v3_final_kernel_delegate_fixture_gate_has_no_exemption(pg_schema, monkeypatch, defect):
    client, inputs = _v3_inputs()
    original = _ResearchPlan.tool_for
    def altered(plan, ref):
        result = original(plan, ref)
        if result is None:
            return None
        declaration, tool, fixtures = result
        [fixture] = fixtures
        if defect == 'missing':
            fixtures = ()
        elif defect == 'callback':
            fixtures = (replace(fixture, callback=lambda: None),)
        else:
            fixtures = (replace(fixture, spec=declaration.model_copy(update={'version': 'changed'})),)
        return declaration, tool, fixtures
    monkeypatch.setattr(_ResearchPlan, 'tool_for', altered)
    migrate(pg_schema)
    with pytest.raises(SpecRejected) as caught:
        with assembled(client, pg_schema, _research=inputs):
            pytest.fail('inherited final kernel write fixture check accepted the defect')
    assert any(item['where'] == 'tools.delegate.fixtures' for item in caught.value.report['refusals'])


@pytest.mark.postgres
def test_v3_fresh_host_rejects_replaced_pins_before_binding(pg_schema):
    from agentogami.contracts import GuardViolation
    client, inputs = _v3_inputs()
    migrate(pg_schema)
    with assembled(client, pg_schema, _research=inputs) as composition:
        [fixture] = registered_fixtures(composition)
        copy = ResearchChildren(specs=inputs.specs, blocked_keys=inputs.blocked_keys,
                                inherited_denies=inputs.inherited_denies)
        with pytest.raises(GuardViolation, match='differs'):
            fixture.plan.check_inputs(CLIENT_ID, client.spec, copy, client.deploy)


def test_v3_check_supplies_inherited_services_without_verification():
    from agentogami.hosts.check import check_agent
    client, inputs = _v3_inputs(depth=0, cap=0)
    report = check_agent(client.spec, client.deploy)
    assert report.validation.ok
    assert not any(item.rule == 'profile-unverified' for item in report.validation.warnings)
    delegating, _ = _v3_inputs()
    outside_dev = check_agent(delegating.spec, delegating.deploy.model_copy(update={'environment':'prod'}))
    assert not outside_dev.validation.ok
    assert any(item.rule == 'delegation-depth' and 'explicit dev research' in item.message
        for item in outside_dev.validation.refusals)
    required = profile_requirements(client.spec.profile)
    assert all(callable(getattr(required, name)) for name in (
        'postgres', 'approval_endpoint', 'scanner', 'reconciler', 'operator_queue'))


@pytest.mark.postgres
def test_v4_delegate_authorizes_actual_parent_and_preserves_child_routing(pg_schema):
    from agentogami.kernel.runtime import Runtime
    from agentogami.kernel.dispatch.children import ChildAdmissionAuthorization
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.reference.harness import ReferenceKernel
    client, inputs = _v3_inputs()
    migrate(pg_schema)
    with assembled(client, pg_schema, _research=inputs) as composition:
        [fixture] = registered_fixtures(composition)
        harness = ReferenceKernel(pg_schema, client=client,
            catalog=composition.composer._catalog, _research_plan=fixture.plan)
        harness.client_id = CLIENT_ID
        async def inspect(kernel):
            routed = kernel.runtime
            parent = routed.default
            assert type(parent) is Runtime
            assert type(parent._child_authorize) is ChildAdmissionAuthorization
            assert routed.start_child.__self__ is parent
            assert routed._claim_child.__self__ is routed
            assert '_child_authorize' not in vars(routed), 'authorization shadowed the actual Runtime'
            assert routed._child_authorize is parent._child_authorize
            assert fixture.plan.runtime is routed
        with _checked_contributions(composition):
            harness._drive(inspect)
        assert fixture.plan.runtime is fixture.plan.policy is fixture.plan._owner is None


@pytest.mark.postgres
def test_v4_rejected_competing_host_never_overwrites_claimed_plan_policy(pg_schema, monkeypatch):
    """Pause A's real preparation; let B contend; resume A then any B work.

    The wrapper supplies only interleaving events. Every policy comes from the
    real builder/Composer/Postgres. No fake policy or own-service result is used.
    """
    import asyncio
    from contextlib import AsyncExitStack
    import httpx
    from agentogami.contracts import GuardViolation
    from agentogami.hosts import delegation
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport
    from agentogami.testing.db import run_async
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.reference.harness import ReferenceKernel, _store_for

    client, inputs = _v3_inputs()
    migrate(pg_schema)
    with assembled(client, pg_schema, _research=inputs) as composition:
        [fixture] = registered_fixtures(composition)
        plan = fixture.plan
        harness = ReferenceKernel(pg_schema, client=client, catalog=composition.composer._catalog)
        harness.client_id = CLIENT_ID
        store = _store_for(pg_schema)  # migrate outside run_async, as ReferenceKernel._drive does.
        original = delegation.build_delegation_policy

        async def race():
            a_preparing, b_preparing, b_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
            allow_a, allow_b = asyncio.Event(), asyncio.Event()
            prepared_by = []
            async def gated(*args, **kwargs):
                prepared_by.append(asyncio.current_task())
                if len(prepared_by) == 1:
                    a_preparing.set()
                    await allow_a.wait()
                else:
                    b_preparing.set()
                    await allow_b.wait()
                return await original(*args, **kwargs)
            monkeypatch.setattr(delegation, 'build_delegation_policy', gated)
            transport = CensusTransport('anthropic', ())  # assembly makes no model request.
            async with httpx.AsyncClient(transport=transport) as http:
                async with bootstrap(harness._settings(store), secrets=harness._secrets()) as host:
                    def opening():
                        return open_kernel(host, client, http_client=http, clock=harness.clock,
                                           _research=inputs, _research_plan=plan)
                    async with AsyncExitStack() as stack:
                        a_task = asyncio.create_task(stack.enter_async_context(opening()))
                        b_task = None
                        waiters = []
                        try:
                            await asyncio.wait_for(a_preparing.wait(), 15)
                            async def contender():
                                try:
                                    async with opening():
                                        pytest.fail('a competing host acquired the same checked callback plan')
                                finally:
                                    b_finished.set()
                            b_task = asyncio.create_task(contender())
                            waiters = [asyncio.create_task(b_preparing.wait()), asyncio.create_task(b_finished.wait())]
                            done, pending = await asyncio.wait(waiters, timeout=15,
                                                               return_when=asyncio.FIRST_COMPLETED)
                            assert done, 'contender neither refused nor reached controlled preparation'
                            allow_a.set()
                            kernel_a = await asyncio.wait_for(a_task, 15)
                            policy_a = plan.policy
                            authorization_a = kernel_a.runtime.default._child_authorize
                            allow_b.set()
                            with pytest.raises(GuardViolation):
                                await asyncio.wait_for(b_task, 15)
                            assert plan.policy is policy_a, 'rejected host replaced active host policy'
                            assert plan.runtime is kernel_a.runtime
                            assert kernel_a.runtime.default._child_authorize is authorization_a
                            assert authorization_a.scope_policy is policy_a
                            assert len(prepared_by) == 1, 'rejected contender entered policy preparation'
                            assert transport.requests == []
                        finally:
                            allow_a.set()
                            allow_b.set()
                            tasks = [a_task, *waiters, *([] if b_task is None else [b_task])]
                            for task in tasks:
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
            assert plan.runtime is plan.policy is plan._owner is None

        with _checked_contributions(composition):
            run_async(race())


@pytest.mark.postgres
def test_research_retained_fresh_host_keeps_checked_deployment_and_native_certification(pg_schema):
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.reference.harness import ReferenceKernel
    client, inputs = _v3_inputs()
    deployment = client.deploy
    original = deployment.model_dump(mode='json')
    assert 'claude-haiku-5' not in original['providers']['anthropic']['models']
    migrate(pg_schema)
    with assembled(client, pg_schema, _research=inputs) as composition:
        [fixture] = registered_fixtures(composition)
        harness = ReferenceKernel(pg_schema, client=client,
            catalog=composition.composer._catalog, _research_plan=fixture.plan)
        harness.client_id = CLIENT_ID
        async def inspect(kernel):
            assert kernel.client.deploy is deployment
            assert kernel.client.deploy.model_dump(mode='json') == original
            assert kernel._research_plan is fixture.plan
        with _checked_contributions(composition):
            harness._drive(inspect)
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof)
        assert proof.calls == ('send', 'lookup') and proof.effects == 1
        assert proof.status == 'succeeded' and proof.result_status == 'completed'
        assert fixture.plan.deploy is deployment
        assert deployment.model_dump(mode='json') == original
        assert fixture.plan.runtime is fixture.plan.policy is fixture.plan._owner is None


@pytest.mark.postgres
@pytest.mark.parametrize('phase', ['cancel_prepare', 'failed_bind'])
def test_research_exclusive_claim_is_reusable_after_interrupted_host_construction(pg_schema, monkeypatch, phase):
    import asyncio
    import httpx
    from agentogami.hosts import delegation
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport
    from agentogami.testing.db import run_async
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.reference.harness import ReferenceKernel, _store_for
    client, inputs = _v3_inputs()
    migrate(pg_schema)
    with assembled(client, pg_schema, _research=inputs) as composition:
        [fixture] = registered_fixtures(composition)
        plan = fixture.plan
        harness = ReferenceKernel(pg_schema, client=client, catalog=composition.composer._catalog)
        harness.client_id = CLIENT_ID
        store = _store_for(pg_schema)
        original_build, original_bind = delegation.build_delegation_policy, _ResearchPlan.bind
        async def scenario():
            entered, release = asyncio.Event(), asyncio.Event()
            async def gated(*args, **kwargs):
                entered.set()
                await release.wait()
                return await original_build(*args, **kwargs)
            def failed_bind(current, *args, **kwargs):
                assert current is plan and plan.policy is not None and plan._owner is not None
                raise RuntimeError('controlled bind failure')
            transport = CensusTransport('anthropic', ())
            async with httpx.AsyncClient(transport=transport) as http:
                async with bootstrap(harness._settings(store), secrets=harness._secrets()) as host:
                    def opening():
                        return open_kernel(host, client, http_client=http, clock=harness.clock,
                                           _research=inputs, _research_plan=plan)
                    if phase == 'cancel_prepare':
                        monkeypatch.setattr(delegation, 'build_delegation_policy', gated)
                        context = opening()
                        task = asyncio.create_task(context.__aenter__())
                        try:
                            await asyncio.wait_for(entered.wait(), 15)
                            assert plan._owner is not None and plan.policy is plan.runtime is None
                            task.cancel()
                            with pytest.raises(asyncio.CancelledError):
                                await asyncio.wait_for(task, 15)
                        finally:
                            release.set()
                            if not task.done():
                                task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                        monkeypatch.setattr(delegation, 'build_delegation_policy', original_build)
                    else:
                        monkeypatch.setattr(_ResearchPlan, 'bind', failed_bind)
                        with pytest.raises(RuntimeError, match='controlled bind failure'):
                            async with opening():
                                pytest.fail('controlled binding failure was swallowed')
                        monkeypatch.setattr(_ResearchPlan, 'bind', original_bind)
                    assert plan.runtime is plan.policy is plan._owner is None
                    async with opening() as kernel:
                        assert plan.runtime is kernel.runtime
                        assert plan.policy is not None and plan._owner is not None
                    assert plan.runtime is plan.policy is plan._owner is None
                    assert transport.requests == []
        with _checked_contributions(composition):
            run_async(scenario())


@pytest.mark.postgres
def test_research_task_parent_executes_taskless_pinned_child_without_task_start_authority(research_task_schema):
    pg_schema = research_task_schema
    from agentogami.contracts import Cost
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.reference.harness import ReferenceKernel
    client, inputs = _v3_inputs()
    raw = client.spec.model_dump(mode='json')
    raw['capabilities']['tasks'] = {'idempotency_window_s': 600.0,
        'max_active_tasks_per_principal': 2, 'max_task_runs_per_deployment': 3}
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=client.deploy.model_copy(update={
        'budget': client.deploy.budget.model_copy(update={
            'principal_day': Cost(amount=50_000_000, currency='USD')})}))
    [child] = inputs.specs
    assert 'tasks' not in inputs.specs[child].capabilities
    migrate(pg_schema)
    with assembled(client, pg_schema, _research=inputs) as composition:
        [fixture] = [item for item in registered_fixtures(composition) if item.spec.name == 'delegate']
        harness = ReferenceKernel(pg_schema, client=client,
            catalog=composition.composer._catalog, _research_plan=fixture.plan)
        harness.client_id = CLIENT_ID
        async def inspect(kernel):
            child_runtime = await kernel.runtime.runtime_for(child)
            assert kernel.runtime.default._task_starts is not None
            assert child_runtime._task_starts is None
            unpinned = inputs.specs[child].model_copy(update={'name': 'unpinned-taskless-child'})
            with pytest.raises(SpecRejected, match='outside pinned research deployment'):
                await kernel.runtime.register(unpinned)
        with _checked_contributions(composition):
            harness._drive(inspect)
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof)
        assert proof.calls == ('send', 'lookup') and proof.effects == 1
        assert proof.status == 'succeeded' and proof.result_status == 'completed'
        assert 'tasks' not in inputs.specs[child].capabilities
        assert fixture.plan.runtime is fixture.plan.policy is fixture.plan._owner is None


@pytest.mark.postgres
@pytest.mark.parametrize('mode', ['ordinary_taskless', 'pinned_different_controls'])
def test_research_taskless_exception_preserves_other_task_control_refusals(research_task_schema, mode):
    pg_schema = research_task_schema
    from agentogami.contracts import Cost
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.reference.harness import ReferenceKernel
    client, inputs = _v3_inputs()
    tasks = {'idempotency_window_s': 600.0,
        'max_active_tasks_per_principal': 2, 'max_task_runs_per_deployment': 3}
    raw = client.spec.model_dump(mode='json')
    raw['capabilities']['tasks'] = tasks
    if mode == 'ordinary_taskless':
        raw['profile'] = 'act'
        raw['limits']['max_depth'] = 0
        raw['capabilities'].pop('delegation')
        inputs = None
    else:
        [old_ref] = inputs.specs
        child_raw = inputs.specs[old_ref].model_dump(mode='json')
        child_raw['profile'] = 'act'  # This negative child declares task writes.
        child_raw['capabilities']['tasks'] = {**tasks, 'max_active_tasks_per_principal': 1}
        child_spec = AgentSpec.model_validate(child_raw)
        child = SpecRef(client_id=CLIENT_ID, name=child_spec.name, version=child_spec.version,
                        spec_hash=spec_hash(child_spec))
        raw['capabilities']['delegation']['allowed_specs'] = [child.model_dump(mode='json')]
        inputs = ResearchChildren(specs={child: child_spec}, blocked_keys={child: ()}, inherited_denies=())
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=client.deploy.model_copy(update={
        'budget': client.deploy.budget.model_copy(update={
            'principal_day': Cost(amount=50_000_000, currency='USD')})}))
    migrate(pg_schema)
    with assembled(client, pg_schema, _research=inputs) as composition:
        delegates = [item for item in registered_fixtures(composition) if item.spec.name == 'delegate']
        plan = None if not delegates else delegates[0].plan
        harness = ReferenceKernel(pg_schema, client=client,
            catalog=composition.composer._catalog, _research_plan=plan)
        harness.client_id = CLIENT_ID
        async def inspect(kernel):
            if mode == 'ordinary_taskless':
                candidate = client.spec.model_copy(update={'name': 'ordinary-taskless', 'capabilities': {}})
                await kernel.runtime.register(candidate)
            else:
                await kernel.runtime.runtime_for(child)
        with _checked_contributions(composition):
            with pytest.raises(SpecRejected, match='candidate task controls differ'):
                harness._drive(inspect)
        if plan is not None:
            assert plan.runtime is plan.policy is plan._owner is None


@pytest.fixture
def research_task_schema(pg_schema):
    # ReferenceKernel retains runs in a sibling store per schema. Different
    # trusted task deployments must not share that persisted client namespace.
    from agentogami.testing.db import isolated_schema
    with isolated_schema(pg_schema.url) as schema:
        yield schema

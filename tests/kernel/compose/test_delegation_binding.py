"""04.61 immutable resolved assembly and production depth refusal."""
from datetime import datetime, timedelta, timezone
from dataclasses import FrozenInstanceError
import importlib.util

import pytest

from agentogami.contracts import AgentSpec, GuardViolation, Limits, RunScope, SpecRejected
from agentogami.capabilities.delegation.config import DelegationConfig
from agentogami.kernel.compose import DeploySpec, load_agent_spec, load_deploy
from agentogami.kernel.state import SqlUnitOfWorkFactory
from compose_harness import AGENT_YAML, CLIENT_ID, DEV_YAML, EXAMPLE, composer


def configured_spec(name, *, depth=0, config=None):
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(name=name, instructions="Delegation binding fixture.", tools={"modules": []})
    raw["limits"]["max_depth"] = depth
    if config is not None:
        raw["capabilities"] = {"delegation": config}
    return AgentSpec.model_validate(raw)


@pytest.mark.postgres
def test_delegation_binding_uses_exact_detached_assembled_snapshot(compose_db):
    async def go(engine):
        assert importlib.util.find_spec("agentogami.hosts.delegation"), "immutable child assembly binding is missing"
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.hosts.delegation import build_delegation_policy, ResearchChildren, _ResearchPlan
        deployment = load_deploy(DEV_YAML).model_dump(mode="json")
        deployment["capabilities"] = {"delegation": {"max_depth": 1}}
        deploy = DeploySpec.model_validate(deployment)
        made = composer(SqlUnitOfWorkFactory(engine), deploy=deploy, catalog=CATALOG, client_root=EXAMPLE)
        child_ref = await made.register(configured_spec("delegation-child"))
        child = await made.assemble(child_ref)
        config = {"allowed_specs": [child_ref.model_dump(mode="json")], "max_concurrent": 2,
            "timeout_s": 30.0, "sublimit": {"model_requests": 10, "tool_calls": 10,
                "active_time_s": 60.0, "policy_denials": 1, "spend": 300_000}}
        # Use the accepted opt-in and its original kernel callback. Neither the
        # depth rule nor Composer's trusted-host binding guard is bypassed.
        raw = configured_spec("delegation-parent", depth=1, config=config).model_dump(mode="json")
        raw["profile"] = "research"
        parent_spec = AgentSpec.model_validate(raw)
        inputs = ResearchChildren(specs={child_ref: await made._snapshot(child_ref)},
                                  blocked_keys={child_ref: ()}, inherited_denies=())
        plan = _ResearchPlan(CLIENT_ID, parent_spec, inputs, deploy)
        made._delegate_for = plan.tool_for
        parent_ref = await made.register(parent_spec)
        parent = await made.assemble(parent_ref)
        assert made._assembled_surface(parent_ref).callbacks["delegate"] is plan._tool[1].function
        children, blocked = {child_ref: child.engine}, {child_ref: set()}
        policy = await build_delegation_policy(made, parent_ref, parent_engine=parent.engine,
            children=children, blocked_keys=blocked, inherited_denies=set())
        at = datetime(2026, 10, 14, tzinfo=timezone.utc)
        scope = RunScope(allowed_tools=frozenset(), depth=0, deadline=at+timedelta(hours=1),
            limits=Limits(model_requests=100, tool_calls=200, active_time_s=3600.0,
                policy_denials=10, spend=5_000_000))
        first = policy.prepare(scope, child_ref, at)
        assert first.scope.limits.spend == 300_000 and first.max_concurrent == 2
        assert first.scope.deadline == at + timedelta(seconds=30)
        config["sublimit"]["spend"] = 5_000_000
        children.clear()
        blocked[child_ref].add("anything")
        assert policy.prepare(scope, child_ref, at) == first
        with pytest.raises(GuardViolation):
            policy.prepare(scope, child_ref.model_copy(update={"version": "different"}), at)
        with pytest.raises(GuardViolation):
            policy.prepare(scope, child_ref, at, grant_id="invented-grant")
        with pytest.raises(FrozenInstanceError):
            policy.max_depth = 99
        with pytest.raises(SpecRejected):
            await build_delegation_policy(made, parent_ref, parent_engine=child.engine,
                children={child_ref: child.engine}, blocked_keys={child_ref: set()}, inherited_denies=set())
    compose_db.run(go)


@pytest.mark.parametrize("depth", [1, 3])
def test_delegation_positive_effective_depth_is_refused_until_0463(depth):
    made = composer(None)
    report = made.validate(configured_spec("positive-depth", depth=depth))
    assert "delegation-depth" in {refusal.rule for refusal in report.refusals}, "production accepted positive delegation depth before 04.63"
    assert made.validate(configured_spec("disabled-depth", depth=0)).ok


@pytest.mark.postgres
def test_deep_search_active_configuration_requires_trusted_composer_binding(compose_db):
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.contracts import SpecRef
    async def go(engine):
        raw = configured_spec("unbound-native-search", depth=1).model_dump(mode="json")
        raw["profile"] = "research"
        child = SpecRef(client_id=CLIENT_ID, name="web-leaf", version="1", spec_hash="pinned")
        raw["capabilities"] = {"web": {}, "deep_search": {
            "allowed_specs": [child.model_dump(mode="json")], "max_concurrent": 1,
            "sublimit": {"model_requests": 4, "tool_calls": 4, "active_time_s": 30.0,
                         "policy_denials": 1, "spend": 100_000}}}
        deployment = load_deploy(DEV_YAML).model_dump(mode="json")
        deployment["capabilities"] = {"delegation": {"max_depth": 1}}
        made = composer(SqlUnitOfWorkFactory(engine), deploy=DeploySpec.model_validate(deployment),
                        catalog=CATALOG, client_root=EXAMPLE)
        ref = await made.register(AgentSpec.model_validate(raw))
        with pytest.raises(SpecRejected, match="deep search requires trusted pinned host assembly"):
            await made.assemble(ref)
    compose_db.run(go)

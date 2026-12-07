"""04.59b / a trusted backend does not authorize customer execution."""

import pytest
import yaml

from compose_harness import EXAMPLE, composer, dev_secrets, tools_on_path
from test_capability_assembly import PartsDescriptor, _catalog, _spec, _tool_spec
from test_contributed_execution_union import UnionBackend
from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from agentogami.contracts import (
    AgentSpec, CapabilityParts, EffectClass, ExecLimits, Profile, SpecRejected,
    ToolBinding, ToolsetBinding,
)
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.state import SqlUnitOfWorkFactory


@pytest.mark.postgres
@pytest.mark.parametrize("source", ["native", "toolset"])
@pytest.mark.parametrize("audience", [None, "customer"])
def test_customer_facing_agent_refuses_execute(compose_db, monkeypatch, source, audience):
    declaration = _tool_spec(effect=EffectClass.EXECUTE,
                             resolve_resource=lambda args, context: "exec:report")

    async def native(action, context):
        raise AssertionError("customer execution body must never run")

    async def sdk_body():
        raise AssertionError("customer execution body must never run")

    parts = (CapabilityParts(tools=(ToolBinding(spec=declaration, fn=native),))
             if source == "native" else CapabilityParts(toolsets=(ToolsetBinding(
                 toolset=FunctionToolset([Tool(sdk_body, name=declaration.name)]),
                 specs=(declaration,)),)))
    catalog = _catalog(monkeypatch, alpha=PartsDescriptor("alpha", lambda context: parts))
    spec = _spec("alpha").model_copy(update={"profile": Profile.ACT})
    if audience is not None:
        spec = AgentSpec.model_validate({**spec.model_dump(mode="json"), "audience": audience})
    binding = _ExecutionBinding(UnionBackend(), "isolated", ExecLimits(
        cpus=1, memory_bytes=64, max_processes=1, wall_time_s=10, output_bytes=1024),
        {declaration.name: lambda action: None}, "dev")

    async def go(engine):
        made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE)
        made._execution = binding
        reference = await made.register(spec)
        # The build names the rule (it said "invalid build or capability parts" before)
        with pytest.raises(SpecRejected, match="capability alpha: cap.lookup requires an explicitly internal audience"):
            await made.assemble(reference)
        with pytest.raises(SpecRejected, match="unavailable or mismatched"):
            made._assembled_tools(reference)

    compose_db.run(go)


@pytest.mark.parametrize("audience", [None, "customer"])
@pytest.mark.parametrize("directory", ["scripts", "Scripts"])
def test_customer_scripted_skill_refused_at_verified_pin(tmp_path, audience, directory):
    from test_skill_pins import skill_client
    from agentogami.kernel.compose import load_agent_spec
    from agentogami.kernel.compose.skill_pins import skill_tree_pin

    root = skill_client(tmp_path / "client")
    skill = root / "skills" / "demo"
    scripts = skill / directory
    scripts.mkdir()
    (scripts / "report.py").write_bytes(b"print('report')\n")
    raw = load_agent_spec(root / "agent.yaml").model_dump(mode="json")
    raw["skills"][0]["hash"] = skill_tree_pin(skill)
    if audience is None:
        raw.pop("audience", None)
    else:
        raw["audience"] = audience
    spec = AgentSpec.model_validate(raw)
    (root / "agent.yaml").write_bytes(yaml.safe_dump(raw).encode())
    made = composer(None, client_root=root)
    with tools_on_path(root, "tools"):
        report = made.validate(spec)
    assert not report.ok, "a customer skill with scripts passed exact-pin validation"
    assert any(item.where == "skills.0" for item in report.refusals)
    from agentogami.hosts.check import check_client
    checked = check_client(root, "dev", dev_secrets())
    assert any(item.where == "skills.0" for item in checked.validation.refusals)
    assert checked.composition is None

    internal = AgentSpec.model_validate({**raw, "audience": "internal"})
    with tools_on_path(root, "tools"):
        report = made.validate(internal)
        assert any('execution capability' in item.message for item in report.refusals)


def test_execution_audience_default_is_customer_and_internal_is_explicit():
    raw = _spec().model_dump(mode="json")
    raw.pop("audience", None)
    assert AgentSpec.model_validate(raw).audience == "customer"
    assert AgentSpec.model_validate({**raw, "audience": "internal"}).audience == "internal"


@pytest.mark.parametrize("audience", [None, "customer", "internal"])
def test_execution_audience_checks_declared_module_before_registration(audience):
    from test_validate import _raw_deploy, _raw_spec, _deploy, validate
    raw = _raw_spec()
    raw.update(profile="act", tools={"modules": ["compose_probe_execute"]})
    if audience is not None:
        raw["audience"] = audience
    binding = _ExecutionBinding(UnionBackend(), "isolated", ExecLimits(
        cpus=1, memory_bytes=64, max_processes=1, wall_time_s=10, output_bytes=1024),
        {"probe.execute": lambda action: None}, "dev")
    report = validate(AgentSpec.model_validate(raw), _deploy(_raw_deploy("dev")), execution=binding)
    audience_refusals = [item for item in report.refusals if "internal audience" in item.message]
    assert bool(audience_refusals) == (audience != "internal")
    # An internal audience never waives the existing resource-key requirement.
    assert any(item.rule == "write-resource-key" for item in report.refusals)

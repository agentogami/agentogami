"""04.13: MCP declarations use the existing registry and composition refusal path."""

import pytest

from agentogami.contracts import AgentSpec, ToolBinding
from agentogami.kernel.compose import mcp as configuration
from agentogami.kernel.compose.deploy import DeploySpec
from agentogami.kernel.compose.validation import _contributed_tools, validate
from agentogami.kernel.dispatch.registry import ToolRegistry
from test_mcp_schemas import _entry, _raw_deploy, _spec


def test_mcp_registry_lists_reviewed_effects_without_runtime_activation():
    register = getattr(configuration, "register_mcp_tools", None)
    assert callable(register), "MCP declarations must populate the existing dispatch registry"
    spec = _spec(echo=_entry(), change=_entry("write_unsafe", resource="crm:{id}"))
    registry = ToolRegistry()
    register(registry, spec.mcp)
    assert [(tool.name, tool.effect.value) for tool in registry.specs] == [
        ("mcp__crm__change", "write_unsafe"), ("mcp__crm__echo", "read")]
    report = validate(spec, DeploySpec.model_validate(_raw_deploy()))
    assert any(item.rule == "mcp" for item in report.refusals), "04.14 still owns governed runtime activation"


def test_mcp_check_refuses_idempotent_entry_without_retention_window():
    spec = _spec(change=_entry("write_idempotent", resource="crm:{id}", idempotency_window_s=None))
    report = validate(spec, DeploySpec.model_validate(_raw_deploy()))
    assert ("mcp-idempotency-window", "mcp.crm.allow.change.idempotency_window_s") in [
        (item.rule, item.where) for item in report.refusals]


@pytest.mark.parametrize("servers", [
    {"crm-api": {"allow": {"echo": _entry()}}, "crm_api": {"allow": {"echo": _entry()}}},
    {"crm": {"allow": {"a__b": _entry()}}, "crm__a": {"allow": {"b": _entry()}}},
    {"s" * 60 + "-": {"allow": {"echo": _entry()}}, "s" * 60 + "_": {"allow": {"echo": _entry()}}},
])
def test_mcp_check_rejects_cross_server_final_name_collisions(servers):
    spec = _spec().model_copy(update={"mcp": AgentSpec.model_validate({
        **_spec().model_dump(), "mcp": servers}).mcp})
    report = validate(spec, DeploySpec.model_validate(_raw_deploy()))
    assert any(item.rule == "mcp-name" for item in report.refusals), "check must refuse ambiguous final MCP names"


def test_mcp_check_and_registration_refuse_native_and_capability_name_collision():
    spec = _spec(echo=_entry())
    registry = ToolRegistry()
    declaration = next(iter(configuration.register_mcp_tools(registry, spec.mcp)))
    binding = ToolBinding(spec=declaration, fn=lambda: None)
    report = _contributed_tools(spec, "dev", [binding])
    assert any(item.rule == "mcp-name" for item in report), "capability declarations must not shadow generated MCP names"
    native = _spec(echo=_entry()).model_copy(update={"tools": _spec().tools.model_copy(update={
        "modules": ("compose_probe_tools",)})})
    # The existing gather path is exercised with a module's reviewed declaration.
    import compose_probe_tools
    old = compose_probe_tools.deps_probe
    try:
        compose_probe_tools.deps_probe = binding
        assert any(item.rule == "mcp-name" for item in validate(native, DeploySpec.model_validate(_raw_deploy())).refusals)
    finally:
        compose_probe_tools.deps_probe = old
    before = registry.specs
    with pytest.raises(ValueError, match="collision"):
        configuration.register_mcp_tools(registry, spec.mcp)
    assert registry.specs == before

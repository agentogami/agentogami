"""04.03 conformance uses completed declarations and actual filtered visibility."""

from dataclasses import replace
from typing import Any

import pytest
from pydantic_ai import Agent, Tool
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import FunctionToolset

from compose_harness import EXAMPLE, composer
from test_capability_assembly import PartsDescriptor, _catalog, _spec, _tool_spec
from agentogami.contracts import CapabilityParts, ToolsetBinding
from agentogami.hosts.client import load_client
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry
from agentogami.testing.conformance import composition
from agentogami.testing.conformance.composition import assembled, dispatch_route_problems, migrate
from agentogami.testing.conformance.test_composition import test_conformance_tools_reach_the_model_only_through_dispatch as assert_conformance_dispatch


def test_conformance_empty_function_subclass_is_not_the_sdk_empty_toolset() -> None:
    reached: list[str] = []

    class AddsTools(FunctionToolset):
        async def get_tools(self, ctx: Any) -> Any:
            reached.append("get_tools")
            return await FunctionToolset([lambda: "undeclared"]).get_tools(ctx)

    kernel = KernelToolCapability(ToolRegistry())
    engine = Agent(TestModel(), toolsets=[AddsTools()], capabilities=[kernel])
    assert dispatch_route_problems(engine, ()), "an unsupported subclass cannot masquerade as the SDK's empty set"
    assert reached == []


@pytest.mark.postgres
def test_conformance_run_dependent_prepare_refuses_without_fabricating_authority(
    compose_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    contexts: list[Any] = []
    secret = "fake-run-dependent-preparation-secret-0403"

    async def lookup() -> str:
        pytest.fail("composition inspection cannot execute a tool body")

    async def needs_run(ctx: Any, definition: Any) -> Any:
        contexts.append(ctx.deps)
        if ctx.deps is None:
            raise RuntimeError(secret)
        return definition

    descriptor = PartsDescriptor("alpha", lambda ctx: CapabilityParts(toolsets=(ToolsetBinding(
        toolset=FunctionToolset([Tool(lookup, name="cap.lookup", prepare=needs_run)]), specs=(_tool_spec(),)),)))
    catalog = _catalog(monkeypatch, alpha=descriptor)

    async def go(engine: Any) -> Any:
        made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE)
        return (await made.assemble(await made.register(_spec("alpha")))).engine

    problems = dispatch_route_problems(compose_db.run(go), ())
    assert problems == ["tool preparation cannot be matched to ToolSpecs before a run",
                        "cap.lookup is declared, but no toolset behind the dispatch guard has it"]
    assert contexts == [None] and secret not in str(problems) and descriptor.calls == 1


@pytest.mark.postgres
@pytest.mark.parametrize("case", ["undeclared-filtered", "declared-missing"])
def test_conformance_matches_completed_capability_tools(
    compose_db: Any, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    async def lookup() -> str:
        return "read"

    functions = [Tool(lookup, name="cap.lookup"), Tool(lookup, name="undeclared")] if case == "undeclared-filtered" else []
    descriptor = PartsDescriptor("alpha", lambda ctx: CapabilityParts(toolsets=(ToolsetBinding(
        toolset=FunctionToolset(functions), specs=(_tool_spec(),)),)))
    catalog = _catalog(monkeypatch, alpha=descriptor)

    async def go(engine: Any) -> Any:
        made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE)
        result = await made.assemble(await made.register(_spec("alpha")))
        return result.engine

    engine = compose_db.run(go)
    problems = dispatch_route_problems(engine, ())
    if case == "undeclared-filtered":
        assert problems == [], "a safely filtered invisible extra tool is not an exposed undeclared tool"
    else:
        assert problems == ["cap.lookup is declared, but no toolset behind the dispatch guard has it"]
    assert descriptor.calls == 1


@pytest.mark.postgres
def test_actual_conformance_retains_complete_immutable_capability_authority(
    pg_schema: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    descriptor = PartsDescriptor("alpha", lambda ctx: CapabilityParts(toolsets=(ToolsetBinding(
        toolset=FunctionToolset([]), specs=(_tool_spec(),)),)))
    monkeypatch.setattr(composition, "CATALOG", _catalog(monkeypatch, alpha=descriptor))
    client = replace(load_client(EXAMPLE, "dev"), spec=_spec("alpha"))
    migrate(pg_schema)
    with assembled(client, pg_schema) as context:
        declarations, owners = context.composer._assembled_tools(context.spec_ref)
        supplied = tuple(getattr(binding, "spec", binding) for binding in context.bindings)
        assert supplied == declarations and {tool.name for tool in supplied} == {"cap.lookup"}
        assert dict(context.capability_of) == dict(owners) == {"cap.lookup": "alpha"}
        with pytest.raises(TypeError):
            context.capability_of["cap.lookup"] = "other"
        assert dispatch_route_problems(context.engine, context.bindings) == [
            "cap.lookup is declared, but no toolset behind the dispatch guard has it",
        ]
        assert context.census.requests == [] and descriptor.calls == 1
        with pytest.raises(AssertionError, match="cap.lookup is declared"):
            assert_conformance_dispatch(context)

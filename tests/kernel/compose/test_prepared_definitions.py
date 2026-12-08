"""04.03 final SDK definitions must stay on the kernel dispatch route."""

from dataclasses import replace
import json
from typing import Any

import httpx
import pytest
from pydantic_ai import Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.toolsets import FunctionToolset, PreparedToolset, ToolsetTool
from pydantic_ai.usage import UsageLimits

from compose_harness import EXAMPLE, ToolCallCensus, ToolUse, composer, fixed_ceiling, run_deps
from test_capability_assembly import PartsDescriptor, _catalog, _spec, _tool_spec
from agentogami.kernel.gateway.tool_names import wire_name
from agentogami.contracts import CapabilityParts, GovernanceBypass, GuardViolation, ToolsetBinding
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Minted, Redeemed, Text, ToolCensus
from agentogami.testing.conformance.composition import dispatch_route_problems_async


@pytest.mark.postgres
def test_retained_prepare_refusal_stops_real_agent_before_model_and_body(
    compose_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies: list[str] = []
    guards: list[GuardToolset] = []

    async def lookup() -> str:
        bodies.append("read")
        return "read"

    async def prepare(ctx: Any, definition: Any) -> Any:
        # A real direct-call guard refusal is swallowed by the callback, which
        # returns an otherwise valid definition. Model continuation must still
        # raise the retained refusal; enumeration itself grants nothing.
        candidate = ToolsetTool(toolset=offered, tool_def=definition, max_retries=0,
                               args_validator=tool.function_schema.validator)
        try:
            await guards[0].call_tool("cap.lookup", {}, replace(ctx, tool_call_id="forged-prepare-call"), candidate)
        except GuardViolation:
            pass
        return definition

    tool = Tool(lookup, name="cap.lookup", prepare=prepare)
    offered = FunctionToolset([tool])
    descriptor = PartsDescriptor("alpha", lambda ctx: CapabilityParts(toolsets=(ToolsetBinding(
        toolset=offered, specs=(_tool_spec(),)),)))
    catalog = _catalog(monkeypatch, alpha=descriptor)
    census = ToolCallCensus("anthropic", [ToolUse("cap.lookup"), Text("must not continue")])
    tools = ToolCensus()
    run = compose_db.seed_run()

    async def go(engine: Any) -> None:
        async with httpx.AsyncClient(transport=census) as http:
            made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE, observer=tools,
                            ceiling=fixed_ceiling(["cap.lookup"]), http_client=http)
            assembled = await made.assemble(await made.register(_spec("alpha")))
            guards.extend(candidate for candidate in assembled.engine.toolsets if isinstance(candidate, GuardToolset))
            deps = run_deps(run, assembled.ceiling, scopes=("probe.read",))
            with pytest.raises(GuardViolation, match="no dispatch token"):
                await assembled.engine.run("hi", deps=deps, usage_limits=UsageLimits(count_tokens_before_request=False))
            assert census.requests == [] and bodies == []
            assert tools.of(Minted) == [] and tools.of(Redeemed) == []
            assert deps.tally.drain_audits() == () and deps.tally.denials == 0

    compose_db.run(go)


@pytest.mark.postgres
@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("timing", ["at-build", "after-assembly"])
@pytest.mark.parametrize("kind", ["external", "unapproved"])
def test_prepared_sdk_kind_refuses_before_dispatch(
    compose_db: Any, monkeypatch: pytest.MonkeyPatch, allowed: bool, timing: str, kind: str,
) -> None:
    _refused_definition(compose_db, monkeypatch, allowed=allowed, timing=timing, source="tool", changes={"kind": kind})


@pytest.mark.postgres
@pytest.mark.parametrize("source", ["tool", "wrapper", "capability"])
@pytest.mark.parametrize("changes", [
    {"kind": "external"}, {"kind": "unapproved"}, {"kind": "output"}, {"defer_loading": True}, {"with_native": "tool_search"},
    {"unless_native": "web_search"}, {"tool_kind": "tool-search"}, {"name": "cap.alias"},
])
def test_final_prepared_definition_shapes_cannot_bypass_kernel(
    compose_db: Any, monkeypatch: pytest.MonkeyPatch, source: str, changes: dict[str, Any],
) -> None:
    _refused_definition(compose_db, monkeypatch, allowed=True, timing="at-build", source=source, changes=changes)


@pytest.mark.postgres
@pytest.mark.parametrize("source", ["tool", "wrapper", "capability"])
def test_prepared_definition_rechecked_before_next_model_step(
    compose_db: Any, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    _refused_definition(compose_db, monkeypatch, allowed=True, timing="next-step", source=source,
                        changes={"kind": "external"})


@pytest.mark.postgres
def test_prepared_name_cannot_reuse_a_hidden_registered_tool_name(
    compose_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _refused_definition(compose_db, monkeypatch, allowed=True, timing="at-build", source="tool",
                        changes={"name": "cap.alias"}, shadow_target=True)


def _refused_definition(compose_db: Any, monkeypatch: pytest.MonkeyPatch, *, allowed: bool,
                        timing: str, source: str, changes: dict[str, Any], shadow_target: bool = False) -> None:
    bodies: list[str] = []
    preparations: list[int] = []
    secret = "fake-prepared-definition-secret-0403"

    async def lookup() -> str:
        bodies.append("read")
        return "read"

    async def prepare(ctx: Any, definition: Any) -> Any:
        preparations.append(ctx.run_step)
        if timing == "next-step" and len(preparations) == 1:
            return replace(definition, description="safe first step")
        return replace(definition, description=secret, **changes)

    async def prepare_all(ctx: Any, definitions: list[Any]) -> list[Any]:
        return [await prepare(ctx, definition) for definition in definitions]

    class PrepareCapability(AbstractCapability[Any]):
        async def prepare_tools(self, ctx: Any, tool_defs: list[Any]) -> list[Any]:
            return await prepare_all(ctx, tool_defs)

    tool = Tool(lookup, name="cap.lookup", prepare=prepare if source == "tool" and timing != "after-assembly" else None)
    offered = FunctionToolset([tool])
    if shadow_target:
        async def hide(ctx: Any, definition: Any) -> None:
            return None
        offered.add_tool(Tool(lookup, name="cap.alias", prepare=hide))
    supplied = PreparedToolset(offered, prepare_all) if source == "wrapper" else offered
    descriptor = PartsDescriptor("alpha", lambda ctx: CapabilityParts(
        toolsets=(ToolsetBinding(toolset=supplied, specs=(_tool_spec(), _tool_spec("cap.alias"))
                                if "name" in changes else (_tool_spec(),)),),
        sdk_capabilities=(PrepareCapability(),) if source == "capability" else (),
    ))
    catalog = _catalog(monkeypatch, alpha=descriptor)
    census = ToolCallCensus("anthropic", [ToolUse("cap.lookup"), Text("must not continue")])
    tools = ToolCensus()
    run = compose_db.seed_run()

    async def go(engine: Any) -> None:
        async with httpx.AsyncClient(transport=census) as http:
            made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE, observer=tools,
                            ceiling=fixed_ceiling(["cap.lookup"] if allowed else []), http_client=http)
            assembled = await made.assemble(await made.register(_spec("alpha")))
            if timing == "after-assembly":
                tool.prepare = prepare
            made.check(assembled.engine)
            deps = run_deps(run, assembled.ceiling, scopes=("probe.read",) if allowed else ())
            with pytest.raises(GovernanceBypass) as refused:
                await assembled.engine.run("hi", deps=deps, usage_limits=UsageLimits(count_tokens_before_request=False))
            assert secret not in str(refused.value)
            prior = 1 if timing == "next-step" else 0
            assert len(census.requests) == prior
            assert bodies == ["read"] * prior
            assert len(tools.of(Minted)) == len(tools.of(Redeemed)) == prior
            assert len(deps.tally.drain_audits()) == prior
            assert deps.tally.denials == 0
            kernel = next(cap for cap in assembled.engine.root_capability.capabilities if isinstance(cap, KernelToolCapability))
            assert kernel.ledger._refused  # refusal survives an inner SDK error/recovery path

    compose_db.run(go)


@pytest.mark.postgres
@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("source", ["tool", "wrapper", "capability"])
def test_safe_description_preparation_preserves_scope_and_exact_dispatch(
    compose_db: Any, monkeypatch: pytest.MonkeyPatch, allowed: bool, source: str,
) -> None:
    bodies: list[str] = []

    async def lookup() -> str:
        bodies.append("read")
        return "read"

    async def description(ctx: Any, definition: Any) -> Any:
        return replace(definition, description="prepared safe description")

    async def describe_all(ctx: Any, definitions: list[Any]) -> list[Any]:
        return [await description(ctx, definition) for definition in definitions]

    class DescribeCapability(AbstractCapability[Any]):
        async def prepare_tools(self, ctx: Any, tool_defs: list[Any]) -> list[Any]:
            return await describe_all(ctx, tool_defs)

    offered = FunctionToolset([Tool(lookup, name="cap.lookup", prepare=description if source == "tool" else None)])
    supplied = PreparedToolset(offered, describe_all) if source == "wrapper" else offered
    descriptor = PartsDescriptor("alpha", lambda ctx: CapabilityParts(
        toolsets=(ToolsetBinding(toolset=supplied, specs=(_tool_spec(),)),),
        sdk_capabilities=(DescribeCapability(),) if source == "capability" else (),
    ))
    catalog = _catalog(monkeypatch, alpha=descriptor)
    census = ToolCallCensus("anthropic", [ToolUse("cap.lookup"), Text("done")])
    tools = ToolCensus()
    run = compose_db.seed_run()

    async def go(engine: Any) -> None:
        async with httpx.AsyncClient(transport=census) as http:
            made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE, observer=tools,
                            ceiling=fixed_ceiling(["cap.lookup"] if allowed else []), http_client=http)
            assembled = await made.assemble(await made.register(_spec("alpha")))
            made.check(assembled.engine)
            assert await dispatch_route_problems_async(assembled.engine, ()) == []
            deps = run_deps(run, assembled.ceiling, scopes=("probe.read",))
            result = await assembled.engine.run("hi", deps=deps, usage_limits=UsageLimits(count_tokens_before_request=False))
            assert result.output == "done"
            definitions = json.loads(census.requests[0].body).get("tools", [])
            # Issue #103 / a customer agent (the default audience) is offered no question card, so what the
            # model sees is exactly the scope's function tools. This test is about those, not the card.
            assert {definition["name"] for definition in definitions} == ({wire_name("cap.lookup")} if allowed else set())   # The wire form
            assert bodies == (["read"] if allowed else [])
            assert len(tools.of(Minted)) == len(tools.of(Redeemed)) == (1 if allowed else 0)
            assert len(deps.tally.drain_audits()) == (1 if allowed else 0)
            assert deps.tally.denials == (0 if allowed else 1)

    compose_db.run(go)

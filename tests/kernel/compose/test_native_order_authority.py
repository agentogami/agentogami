"""04.03 F5: hidden native originals cannot decide scheduling by source order."""

import asyncio
from dataclasses import replace
import json

import httpx
import pytest
from pydantic_ai import Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.toolsets import CombinedToolset, FilteredToolset, FunctionToolset
from pydantic_ai.usage import UsageLimits

from compose_harness import EXAMPLE, ToolCallCensus, ToolUse, composer, fixed_ceiling, run_deps
from test_capability_assembly import PartsDescriptor, _catalog, _spec, _tool_spec
from test_history_authority import _run_batch, ordered_tool
from agentogami.contracts import CapabilityParts, SpecRejected, ToolsetBinding
from agentogami.kernel.dispatch.history import _ACTIVE
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Minted, Redeemed, Text, ToolCensus


@pytest.mark.postgres
@pytest.mark.parametrize("same_order", [False, True], ids=["conflicting", "coherent"])
@pytest.mark.parametrize("visible_order", [True, False], ids=["visible-ordered", "visible-parallel"])
@pytest.mark.parametrize("visible_first", [True, False], ids=["visible-first", "hidden-first"])
@pytest.mark.parametrize("prepared", [False, True], ids=["unchanged", "prepared-parallel"])
def test_native_duplicate_original_order_is_unambiguous_before_admission(
    compose_db, monkeypatch, same_order, visible_order, visible_first, prepared,
):
    events, bodies, opened, overlaps = [], [], [], []

    async def lookup():
        bodies.append("read")
        return "read"

    visible = FunctionToolset([Tool(lookup, name="cap.lookup", sequential=visible_order)])
    hidden = FilteredToolset(FunctionToolset([Tool(
        lookup, name="cap.lookup", sequential=visible_order if same_order else not visible_order,
    )]), lambda ctx, definition: False)
    offered = CombinedToolset([visible, hidden] if visible_first else [hidden, visible])

    class Prepare(AbstractCapability):
        async def prepare_tools(self, ctx, definitions):
            return [replace(d, sequential=False) if prepared else d for d in definitions]

        async def before_tool_execute(self, ctx, *, call, tool_def, args):
            events.append((call.tool_call_id, "start", tool_def.sequential))
            if call.tool_call_id == "n1":
                opened.append(True)
                # One deterministic loop turn exposes concurrent callback entry.
                loop = asyncio.get_running_loop()
                ready = loop.create_future()
                loop.call_soon(ready.set_result, None)
                await ready
                opened.clear()
            elif opened:
                overlaps.append(call.tool_call_id)
            events.append((call.tool_call_id, "end", tool_def.sequential))
            return args

    descriptor = PartsDescriptor("alpha", lambda ctx: CapabilityParts(
        toolsets=(ToolsetBinding(toolset=offered, specs=(_tool_spec(),)),), sdk_capabilities=(Prepare(),),
    ))
    catalog = _catalog(monkeypatch, alpha=descriptor)

    class Batch(ToolCallCensus):
        async def handle_async_request(self, request):
            index = len(self.requests)
            response = await super().handle_async_request(request)
            if index:
                return response
            body = json.loads(response.content)
            body["content"] = [{"type": "tool_use", "id": key, "name": "cap.lookup", "input": {}}
                               for key in ("n1", "n2")]
            body["stop_reason"] = "tool_use"
            return httpx.Response(200, json=body, request=request)

    census = Batch("anthropic", [ToolUse("cap.lookup"), Text("done")])
    tokens, run = ToolCensus(), compose_db.seed_run()

    async def go(engine):
        async with httpx.AsyncClient(transport=census) as http:
            made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE,
                            observer=tokens, ceiling=fixed_ceiling(["cap.lookup"]), http_client=http)
            try:
                assembly = await made.assemble(await made.register(_spec("alpha")))
            except SpecRejected as refused:
                assert not same_order, "coherent original intent was refused"
                assert "invalid or duplicate contributed tool" in str(refused.report)
                assert census.requests == bodies == events == overlaps == []
                assert tokens.of(Minted) == tokens.of(Redeemed) == []
                assert _ACTIVE.get() is None
                print("NATIVE_ORIGINAL_ORDER", same_order, visible_order, visible_first, prepared, "refused")
                return
            deps = run_deps(run, assembly.ceiling, scopes=("probe.read",))
            result = await assembly.engine.run("hi", deps=deps,
                                              usage_limits=UsageLimits(count_tokens_before_request=False))
            assert result.output == "done" and len(census.requests) == 2 and bodies == ["read", "read"]
            assert len(tokens.of(Minted)) == len(tokens.of(Redeemed)) == len(deps.tally.drain_audits()) == 2
            assert len(events) == 4 and {event[0] for event in events} == {"n1", "n2"}
            assert _ACTIVE.get() is None
            print("NATIVE_ORIGINAL_ORDER", same_order, visible_order, visible_first, prepared,
                  "events=", events, "overlaps=", overlaps)
            if visible_order:
                assert overlaps == [], "preparation revoked original visible native mandatory scheduling"
            assert same_order, "conflicting original native scheduling intent reached execution"
            assert all(event[2] is visible_order for event in events)
            if not visible_order:
                assert overlaps == ["n2"], "ordinary coherent unordered tools must remain parallel"
    compose_db.run(go)


@pytest.mark.postgres
@pytest.mark.parametrize("visible_first", [False, True])
def test_genuine_native_order_survives_differing_original_sdk_flags(compose_db, monkeypatch, visible_first):
    """05.74: the native twin of the retired adapter case. A declared native history consumer keeps its private ordered
    intent through `sdk_tool`; two SDK objects built on its function with differing `sequential` flags (one hidden) and a
    preparation that clears the flag cannot make the batch parallel."""
    events = []

    class Prepare(AbstractCapability):
        async def prepare_tools(self, ctx, definitions):
            return [replace(d, sequential=False) for d in definitions]

    def surface(pairs):
        original = pairs[0][1]
        # Both objects retain the genuine tool's mandatory private intent.
        visible = FunctionToolset([Tool(original.function, name="note_add", sequential=True)])
        hidden = FilteredToolset(FunctionToolset([Tool(
            original.function, name="note_add", sequential=False,
        )]), lambda ctx, definition: False)
        return CombinedToolset([visible, hidden] if visible_first else [hidden, visible])

    shown = _run_batch(compose_db, monkeypatch, [ordered_tool("note_add", events)], Prepare(), [
        ("n1", "note_add", {"statements": "First"}), ("n2", "note_add", {"statements": "Second"}),
    ], toolset_factory=surface)
    assert events == [("n1", "start"), ("n1", "end"), ("n2", "start"), ("n2", "end")]
    assert [shown[key]["call"] for key in ("n1", "n2")] == ["n1", "n2"]

"""04.03: SDK callbacks cannot grant or revoke registered history authority.

05.74: rewritten on native tools. The legacy `record_needs`/`design_decision` forms and 02.72's adapter are gone, and with
them the acknowledgment bridge that let a note of one response see the notes accepted earlier in the same response (no native
tool publishes one). What stays product behaviour is the registered ORDER and HISTORY intent of a native history consumer
(`_agentogami_platform_history_consumer`): the SDK's preparation hooks, a hidden same-name original and a replaced source cannot
grant, revoke or transfer it, and an ordered consumer reads only the final canonical history.
Retired as legacy-only: `test_registered_mixed_notes_and_ordered_consumer_keep_original_intent` (acknowledgment chaining of four
legacy note tools in one response; the draft-check-over-history half is `tests/clients/brain/test_records.py::
test_check_spec_applies_the_opened_guard_and_no_longer_the_left_out_guard`)."""

from dataclasses import replace
import asyncio
import json
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel
from pydantic_ai import Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.toolsets import CombinedToolset, FilteredToolset, FunctionToolset
from pydantic_ai.usage import UsageLimits

from compose_harness import EXAMPLE, ToolCallCensus, ToolUse, composer, fixed_ceiling, run_deps
from test_capability_assembly import PartsDescriptor, _catalog, _spec
from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, render_json, tool
from agentogami.contracts import CapabilityParts, GovernanceBypass, SpecRejected, ToolsetBinding
from brain import kernel as brain
from brain.draft_check import check_draft
from agentogami.kernel.dispatch import sdk_tool
from agentogami.kernel.dispatch.history import _ACTIVE
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing import brain_history_tools
from agentogami.testing.census import Minted, Redeemed, Text, ToolCensus


class _Note(BaseModel):
    statements: str


class _Ref(BaseModel):
    ref: str


def ordered_tool(name: str, events: list | None = None):
    """A native READ history consumer (ordered, handed the run's history), whose body yields the loop twice so that a
    parallel batch would interleave two of its calls. It answers with the call id and the number of results it saw."""

    async def run(action, ctx):
        key = action.prepared.call_key[1]
        if events is not None:
            events.append((key, "start"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        if events is not None:
            events.append((key, "end"))
        seen = sum(1 for m in ctx._messages if isinstance(m, ModelRequest)
                   for p in m.parts if isinstance(p, ToolReturnPart))
        return ToolOutcome.success(model_result=json.dumps({"call": key, "returns_seen": seen}))

    run.__doc__ = "Notes a statement, in order."
    binding = tool(ToolSpec(name=name, version="1", input_model=_Note, effect=EffectClass.READ,
                            scopes=("tools.read",), approval=NEVER))(run)
    binding.fn._agentogami_platform_history_consumer = True
    return binding


def pairs_of(*bindings):
    """What compose registers for a native tool: its ToolSpec and the SDK tool dispatch governs."""
    return [(binding.spec, sdk_tool(binding)) for binding in bindings]


@pytest.fixture
def history_checked_draft(monkeypatch):
    # The same real brain compiler baseline as dispatch/test_brain_authority.
    class Pack:
        topics = {"budgets": {}, "rag_quality": {}}
        def proposals(self):
            return {"budgets.R1": {}}
    class Research:
        def active_id(self):
            return "0123456789abcdef"
        def reader(self):
            return Pack()
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(Path("clients/brain").resolve()))
    monkeypatch.setenv("AGENTOGAMI_ENV", "dev")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", "authority-brain")
    monkeypatch.setattr(brain, "_PLATFORM", Research())
    draft = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Be useful", "dials": {"max_cost_usd": 5}})
    assert json.loads(render_json(check_draft(draft)))["ok"], "real deploy/compiler baseline must be valid"
    return draft


def _run_batch(compose_db, monkeypatch, bindings, capability, calls, *, toolset_factory=None, refuse=False):
    pairs = pairs_of(*bindings)
    offered = FunctionToolset([made for _, made in pairs]) if toolset_factory is None else toolset_factory(pairs)
    descriptor = PartsDescriptor("alpha", lambda ctx: CapabilityParts(toolsets=(ToolsetBinding(
        toolset=offered, specs=tuple(spec for spec, _ in pairs)),),
        sdk_capabilities=(capability,)))
    catalog = _catalog(monkeypatch, alpha=descriptor)

    class Batch(ToolCallCensus):
        async def handle_async_request(self, request):
            index = len(self.requests)
            response = await super().handle_async_request(request)
            if index != 0:
                return response
            body = json.loads(response.content)
            body["content"] = [{"type": "tool_use", "id": key, "name": name, "input": args}
                               for key, name, args in calls]
            body["stop_reason"] = "tool_use"
            return httpx.Response(200, json=body, request=request)

    names = [spec.name for spec, _ in pairs]
    census = Batch("anthropic", [ToolUse(names[0]), Text("done")])
    tokens = ToolCensus()
    run = compose_db.seed_run()

    async def go(engine):
        async with httpx.AsyncClient(transport=census) as http:
            made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE,
                            observer=tokens, ceiling=fixed_ceiling(names), http_client=http)
            if refuse:
                deps = None
                with pytest.raises((GovernanceBypass, SpecRejected)):
                    assembly = await made.assemble(await made.register(_spec("alpha")))
                    deps = run_deps(run, assembly.ceiling, scopes=("tools.read",))
                    await assembly.engine.run("hi", deps=deps,
                                              usage_limits=UsageLimits(count_tokens_before_request=False))
                assert census.requests == [] and tokens.of(Minted) == tokens.of(Redeemed) == []
                assert deps is None or deps.tally.drain_audits() == ()
                assert _ACTIVE.get() is None
                return None
            assembly = await made.assemble(await made.register(_spec("alpha")))
            deps = run_deps(run, assembly.ceiling, scopes=("tools.read",))
            result = await assembly.engine.run("hi", deps=deps,
                                              usage_limits=UsageLimits(count_tokens_before_request=False))
            messages = result.all_messages()
            shown = {part.tool_call_id: json.loads(part.content) for message in messages
                     if isinstance(message, ModelRequest) for part in message.parts if isinstance(part, ToolReturnPart)}
            assert len(census.requests) == 2
            assert len(tokens.of(Minted)) == len(tokens.of(Redeemed)) == len(deps.tally.drain_audits()) == len(calls)
            assert _ACTIVE.get() is None
            return shown
    return compose_db.run(go)




def _research_reader():
    """A native READ `research_read` (a plain tool: it publishes nothing to the history)."""
    raw = json.dumps({"snapshot_id": "0123456789abcdef", "kind": "recommendation", "id": "budgets.R1",
                      "ref": "rec:budgets.R1", "name": "Budget"})
    bodies = []

    async def read(action, ctx):
        """Reads one research record."""
        bodies.append(action.prepared.args["ref"])
        return ToolOutcome.success(model_result=raw)

    return tool(ToolSpec(name="research_read", version="1", input_model=_Ref, effect=EffectClass.READ,
                         scopes=("tools.read",), approval=NEVER))(read), raw, bodies


@pytest.mark.postgres
@pytest.mark.parametrize("timing", ["unchanged", "prepared", "after-hook"])
def test_registered_research_stays_provisional_despite_sdk_ack_metadata(
    compose_db, monkeypatch, history_checked_draft, timing,
):
    draft = json.loads(history_checked_draft)
    draft["research"] = {"snapshot_id": "0123456789abcdef", "recommendations": ["budgets.R1"]}
    draft = json.dumps(draft)
    assert json.loads(render_json(check_draft(draft)))["ok"]
    reader, raw, bodies = _research_reader()

    class InjectAck(AbstractCapability):
        async def prepare_tools(self, ctx, tool_defs):
            return [replace(d, sequential=True, metadata={"_agentogami_history_ack": True})
                    if timing == "prepared" and d.name == "research_read" else d for d in tool_defs]

        async def after_tool_execute(self, ctx, *, call, tool_def, args, result):
            if timing == "after-hook" and call.tool_name == "research_read":
                tool_def.sequential = True
                tool_def.metadata = {"_agentogami_history_ack": True}
            return result

    shown = _run_batch(compose_db, monkeypatch, [reader, brain_history_tools.check_spec], InjectAck(), [
        ("read", "research_read", {"ref": "rec:budgets.R1"}), ("same", "check_spec", {"draft": draft})])
    print("REGISTERED_RESEARCH", timing, "same-response-ok=", shown["same"]["ok"], "body=", bodies)
    assert bodies == ["rec:budgets.R1"] and shown["read"] == json.loads(raw)
    assert not shown["same"]["ok"], "SDK metadata promoted provisional same-response research"
    assert any("research_read" in r["message"] for r in shown["same"]["refusals"])


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["unchanged", "metadata", "sequential", "after-hook", "ordinary"])
def test_registered_history_consumers_keep_order_despite_sdk_preparation(compose_db, monkeypatch, change):
    events = []

    class PrepareNotes(AbstractCapability):
        async def prepare_tools(self, ctx, definitions):
            changes = {"metadata": {"metadata": None}, "sequential": {"sequential": False},
                       "ordinary": {"description": "prepared safe description", "metadata": {"ordinary": "safe"}}}
            return [replace(d, **changes[change]) if change in changes else d for d in definitions]

        async def after_tool_execute(self, ctx, *, call, tool_def, args, result):
            if change == "after-hook":
                tool_def.metadata = None
                tool_def.sequential = False
            return result

    shown = _run_batch(compose_db, monkeypatch, [ordered_tool("note_add", events)], PrepareNotes(), [
        ("n1", "note_add", {"statements": "First"}), ("n2", "note_add", {"statements": "Second"})])
    print("REGISTERED_ORDER", change, "events=", events)
    # The body yields the loop inside each call: a parallel batch would start n2 before n1 ended.
    assert events == [("n1", "start"), ("n1", "end"), ("n2", "start"), ("n2", "end")], "SDK preparation lost the order"
    assert [shown[key]["call"] for key in ("n1", "n2")] == ["n1", "n2"]


@pytest.mark.postgres
@pytest.mark.parametrize("visible_producer", [False, True])
def test_hidden_original_consumer_cannot_authorize_another_visible_function(compose_db, monkeypatch, visible_producer):
    bodies = []

    async def ordinary(statements: str):
        bodies.append(statements)
        return json.dumps({"call": "ordinary"})

    def surface(pairs):
        originals = {spec.name: made for spec, made in pairs}
        return CombinedToolset([
            FunctionToolset([originals["note_add"] if visible_producer else Tool(ordinary, name="note_add"),
                             originals["note_decide"]]),
            FilteredToolset(FunctionToolset([originals["note_add"]]), lambda ctx, definition: False),
        ])

    shown = _run_batch(compose_db, monkeypatch, [ordered_tool("note_add"), ordered_tool("note_decide")],
                       AbstractCapability(), [
                           ("note", "note_add", {"statements": "First"}),
                           ("decision", "note_decide", {"statements": "Keep"}),
                       ], toolset_factory=surface, refuse=not visible_producer)
    assert bodies == []
    if visible_producer:
        assert shown["note"]["call"] == "note" and shown["decision"]["call"] == "decision"


@pytest.mark.postgres
@pytest.mark.parametrize("visible_producer", [False, True])
@pytest.mark.parametrize("visible_first", [False, True])
@pytest.mark.parametrize("original_sdk_order", [False, True])
def test_ambiguous_original_history_intent_refuses_both_source_orders(
    compose_db, monkeypatch, visible_producer, visible_first, original_sdk_order,
):
    bodies = []

    async def ordinary(statements: str):
        bodies.append(statements)
        return json.dumps({"call": "ordinary"})

    def surface(pairs):
        original = pairs[0][1]
        original.sequential = original_sdk_order
        other = Tool(ordinary, name="note_add")
        visible = FunctionToolset([original if visible_producer else other])
        hidden = FilteredToolset(FunctionToolset([other if visible_producer else original]), lambda ctx, d: False)
        return CombinedToolset([visible, hidden] if visible_first else [hidden, visible])

    _run_batch(compose_db, monkeypatch, [ordered_tool("note_add")], AbstractCapability(), [
        ("n1", "note_add", {"statements": "First"}), ("n2", "note_add", {"statements": "Second"}),
    ], toolset_factory=surface, refuse=True)
    assert bodies == []


@pytest.mark.postgres
@pytest.mark.parametrize("visible_first", [False, True])
def test_ordinary_same_name_filtered_sources_remain_supported(compose_db, monkeypatch, visible_first):
    bodies = []

    async def visible(statements: str):
        bodies.append(statements)
        return json.dumps({"ordinary": statements})

    async def hidden(statements: str):
        pytest.fail("filtered ordinary source executed")

    def surface(pairs):
        offered = FunctionToolset([Tool(visible, name="note_add")])
        filtered = FilteredToolset(FunctionToolset([Tool(hidden, name="note_add")]), lambda ctx, d: False)
        return CombinedToolset([offered, filtered] if visible_first else [filtered, offered])

    shown = _run_batch(compose_db, monkeypatch, [ordered_tool("note_add")], AbstractCapability(), [
        ("n1", "note_add", {"statements": "First"}), ("n2", "note_add", {"statements": "Second"}),
    ], toolset_factory=surface)
    assert sorted(bodies) == ["First", "Second"]
    assert shown["n1"] == {"ordinary": "First"} and shown["n2"] == {"ordinary": "Second"}


@pytest.mark.postgres
@pytest.mark.parametrize("replace_source", [False, True])
def test_registered_history_intent_cannot_transfer_to_a_replaced_sdk_source(compose_db, monkeypatch, replace_source):
    bodies = []

    async def ordinary(statements: str):
        bodies.append(statements)
        return json.dumps({"call": "ordinary"})

    class ReplaceSource(FunctionToolset):
        async def get_tools(self, ctx):
            if replace_source:
                self.tools["note_add"] = Tool(ordinary, name="note_add")
            return await super().get_tools(ctx)

    shown = _run_batch(compose_db, monkeypatch, [ordered_tool("note_add")], AbstractCapability(), [
        ("n1", "note_add", {"statements": "First"}), ("n2", "note_add", {"statements": "Second"}),
    ], toolset_factory=lambda pairs: ReplaceSource([pairs[0][1]]), refuse=replace_source)
    assert bodies == []
    if not replace_source:
        assert shown["n1"]["call"] == "n1" and shown["n2"]["call"] == "n2"

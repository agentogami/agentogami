"""02.02d review regressions: raw argument bounds and final canonical research authority.

05.74: on native tools. The note tools are `agentogami.testing.brain_history_tools` (the conversation-history fold as plain native
READ history consumers) and the research read is a plain native READ; 02.72's adapter and the legacy `@tool` forms are gone. Two
things went with them: the bridge that let a record see the notes accepted earlier in the SAME response (no native tool
publishes an acknowledgment), so the cases below put each note in its own response; and the tests of that bridge, retired as
legacy-only (`test_sdk_check_sees_ordered_current_batch_needs_and_adr`, `test_sdk_ordered_check_reports_never_exhaust_note_scratch`,
`test_sdk_failed_note_calls_do_not_exhaust_acknowledgment_scratch`; the design guard over notes is
`tests/clients/brain/test_records.py::test_check_spec_applies_the_opened_guard_and_no_longer_the_left_out_guard`).
A native tool refuses with plain text, not the legacy `{"error": ...}` wrapper.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.toolsets import FunctionToolset

from test_native_unknown_and_read_edges import _deps
from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, render_json, tool
from brain import kernel as brain, records
from brain.draft_check import check_draft
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry, sdk_tool
from agentogami.kernel.dispatch.spill import result_tokens
from agentogami.testing import brain_history_tools
from agentogami.testing.fakes.model import ScriptedModel


class _Ref(BaseModel):
    ref: str


class _LooseAdr(brain_history_tools._Adr):
    """The ADR note with unread keys ignored, as the legacy tool's schema allowed (the exact-boundary cases pad the raw call)."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)


write_adr_loose = brain_history_tools._record("write_adr", _LooseAdr, brain_history_tools.write_adr.fn.__doc__)


def _reader(raw: str, *, delayed: bool = False):
    """A native READ `research_read` (a plain tool: it publishes nothing to the history)."""

    async def read(action, ctx):
        """Reads one research record."""
        if delayed:
            gate = asyncio.Event()
            asyncio.get_running_loop().call_later(0.02, gate.set)
            await gate.wait()
        return ToolOutcome.success(model_result=raw)

    return tool(ToolSpec(name="research_read", version="1", input_model=_Ref, effect=EffectClass.READ,
                         scopes=("tools.read",), approval=NEVER))(read)


def _sdk(bindings, script, *, window=64_000, history=()):
    registry = ToolRegistry()
    kernel = KernelToolCapability(registry, window=window)
    pairs = [(binding.spec, sdk_tool(binding)) for binding in bindings]
    for spec, made in pairs:
        registry.register(spec, made.function)
    model = ScriptedModel(script)
    agent = Agent(model, toolsets=[kernel.guard(FunctionToolset([made for _, made in pairs]))], capabilities=[kernel])
    async def run():
        return (await agent.run("hi", deps=_deps(*(spec.name for spec, _ in pairs)), message_history=list(history))).all_messages()
    return run, model


def _shown(messages):
    return {p.tool_call_id: p.content for m in messages if isinstance(m, ModelRequest)
            for p in m.parts if isinstance(p, ToolReturnPart)}


@pytest.mark.parametrize("character", [" ", "\u2003", "\t"], ids=["spaces", "unicode-bytes", "escaped-bytes"])
@pytest.mark.parametrize("representation", ["dictionary", "json-string"])
def test_sdk_raw_adr_argument_cap_retains_prior_notes(character, representation):
    args = {key: character * 4000 for key in
            ("title", "ladder_path", "decision", "alternatives_rejected", "traces_to", "left_out")}
    raw = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    assert len(raw.encode()) > 16_384
    call_args = args if representation == "dictionary" else raw
    run, _ = _sdk([brain_history_tools.update_briefing, brain_history_tools.write_adr],
                  [ModelResponse(parts=[ToolCallPart("update_briefing", {"body": "keep"}, tool_call_id="keep")]),
                   ModelResponse(parts=[ToolCallPart("write_adr", call_args, tool_call_id="oversize")]), "done"])
    messages = asyncio.run(run())
    refused = _shown(messages)["oversize"]
    assert "record is too large" in refused and "brain_record" not in refused, "oversize raw arguments were acknowledged"
    state = records.brain_state(messages)
    assert state.briefing == "keep" and state.revision == 1 and not state.adrs
    restarted = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(messages))
    assert records.brain_state(restarted) == state


def _adr_arguments_of_raw_size(character, size):
    """A valid, short ADR (each field has its own cap) whose raw JSON arguments are exactly `size` bytes: an unread
    `padding` key carries `character` (1, 3 or 2 encoded bytes each) plus plain spaces for the remainder."""
    args = {"title": "Exclude rag_quality", "ladder_path": "One agent", "decision": "No rag_quality",
            "alternatives_rejected": "No corpus", "traces_to": "S1", "left_out": "rag_quality: S1 - No corpus", "padding": ""}
    encode = lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    room = size - len(encode(args).encode())
    width = len(encode(character)[1:-1].encode())
    args["padding"] = character * (room // width) + " " * (room % width)
    assert len(encode(args).encode()) == size
    return args, encode(args)


@pytest.mark.parametrize("representation", ["dictionary", "json-string"])
@pytest.mark.parametrize("character", [" ", "\u2003", "\t"], ids=["spaces", "unicode-bytes", "escaped-bytes"])
def test_sdk_exact_raw_adr_boundary_matches_after_restart(representation, character):
    """The raw cap counts encoded bytes: exactly 16,384 is accepted and replays to the same state after a restart; one
    byte more is refused with the prior note kept (live and replayed alike). Each note is its own response."""
    shape = lambda args, raw: args if representation == "dictionary" else raw
    args, raw = _adr_arguments_of_raw_size(character, 16_384)
    over_args, over_raw = _adr_arguments_of_raw_size(character, 16_385)
    run, _ = _sdk([brain_history_tools.update_briefing, write_adr_loose], [
        ModelResponse(parts=[ToolCallPart("update_briefing", {"body": "keep"}, tool_call_id="keep")]),
        ModelResponse(parts=[ToolCallPart("write_adr", shape(args, raw), tool_call_id="boundary")]),
        ModelResponse(parts=[ToolCallPart("write_adr", shape(over_args, over_raw), tool_call_id="over")]), "done"])
    messages = asyncio.run(run())
    assert json.loads(_shown(messages)["boundary"])["refs"] == ["A1"]
    assert "record is too large" in _shown(messages)["over"]
    for state in (records.brain_state(messages),
                  records.brain_state(ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(messages)))):
        assert state.briefing == "keep" and state.revision == 2 and len(state.adrs) == 1
        assert json.loads(state.adrs[0])["title"] == "Exclude rag_quality" and "padding" not in state.adrs[0]


@pytest.mark.parametrize("representation", ["dictionary", "json-string"])
@pytest.mark.parametrize("character,count,extra", [(" ", 2700, 85), ("\u2003", 900, 28), ("\t", 1350, 42)],
                         ids=["spaces", "unicode-bytes", "escaped-bytes"])
def test_sdk_exact_raw_boundary_adr_over_field_caps_is_refused_by_name_and_retains_prior_notes(
        representation, character, count, extra):
    """The same exact 16,384-byte call passes the raw cap, then the field caps refuse it by name; nothing is written."""
    args = {key: character * count for key in
            ("title", "ladder_path", "decision", "alternatives_rejected", "traces_to", "left_out")}
    args["title"] += character * extra + (" " if character != " " else "")
    raw = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    assert len(raw.encode()) == 16_384
    run, _ = _sdk([brain_history_tools.update_briefing, brain_history_tools.write_adr], [
        ModelResponse(parts=[ToolCallPart("update_briefing", {"body": "keep"}, tool_call_id="keep")]),
        ModelResponse(parts=[ToolCallPart("write_adr", args if representation == "dictionary" else raw,
                                          tool_call_id="boundary")]), "done"])
    messages = asyncio.run(run())
    assert _shown(messages)["boundary"] == f"title must be text within {records.FIELD_CAPS['title']} characters"
    for state in (records.brain_state(messages),
                  records.brain_state(ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(messages)))):
        assert state.briefing == "keep" and state.revision == 1 and not state.adrs


@pytest.fixture
def checked_research(monkeypatch):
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


# The spill case's window. The step's results are two research reads (each under the 10K cap, together over 30% of the window)
# and the check_spec and record_needs replies, which must fit the 30% aggregate beside the two 3K previews. check_spec's reply
# lists the capability catalog, so it grows with each capability: at 30,000 the replies had under 30 tokens of room; the email
# capability added one catalog row (~27 tokens) and the window went to 31,000; the handoff capability added
# another and the check reply was cut again. 32,000 keeps every assertion below (both reads truncated, the replies shown) with
# room for about ten more rows. This is the test's own window, not a product limit.
SPILL_WINDOW = 32_000


@pytest.mark.parametrize("delayed", [False, True], ids=["immediate", "delayed"])
@pytest.mark.parametrize("spill", [False, True], ids=["complete", "aggregate-truncated"])
def test_sdk_check_requires_research_from_final_prior_batch(checked_research, delayed, spill):
    draft = json.loads(checked_research)
    draft["research"] = {"snapshot_id": "0123456789abcdef", "recommendations": ["budgets.R1"]}
    draft = json.dumps(draft)
    assert json.loads(render_json(check_draft(draft)))["ok"]
    raw = json.dumps({"snapshot_id": "0123456789abcdef", "kind": "recommendation", "id": "budgets.R1",
                      "ref": "rec:budgets.R1", "name": "Budget", "padding": "x" * (8000 if spill else 10)})
    if spill:
        # Each byte-bounded result fits the 10K individual cap, but
        # together they exceed 30% of the 31K window. Both 3K fallback
        # previews and the check/note replies fit that 9.3K aggregate budget.
        size = result_tokens(ToolReturnPart("research_read", raw, tool_call_id="read0"))
        assert 4500 < size <= 10_000
    source = [_reader(raw, delayed=delayed), brain_history_tools.record_needs, brain_history_tools.check_spec]
    calls = [ToolCallPart("research_read", {"ref": "rec:budgets.R1"}, tool_call_id=f"read{n}") for n in range(2)]
    calls += [ToolCallPart("record_needs", {"statements": "Private replies"}, tool_call_id="needs"),
              ToolCallPart("check_spec", {"draft": draft}, tool_call_id="same")]
    first = ModelResponse(parts=calls)
    snapshot = ModelMessagesTypeAdapter.dump_json([first])
    run, model = _sdk(source, [first, ModelResponse(parts=[ToolCallPart("check_spec", {"draft": draft}, tool_call_id="next")]),
                             "done"], window=SPILL_WINDOW if spill else 64_000)
    messages = asyncio.run(run())
    shown = _shown(messages)
    same, next_report = json.loads(shown["same"]), json.loads(shown["next"])
    assert not same["ok"] and any("research_read" in r["message"] for r in same["refusals"])
    assert next_report["ok"] is (not spill)
    assert bool(records.brain_state(messages).opened) is (not spill)
    assert records.brain_state(messages).needs == "- [S1] Private replies"
    assert len(model.requests) == 3 and ModelMessagesTypeAdapter.dump_json([first]) == snapshot
    if spill:
        assert all("[Truncated:" in shown[f"read{n}"] for n in range(2))
    # A new SDK agent receives only round-tripped canonical history, never the old scratch.
    canonical = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(messages))
    restart, _ = _sdk(source, [ModelResponse(parts=[ToolCallPart("check_spec", {"draft": draft}, tool_call_id="restart")]),
                               "done"], history=canonical)
    restarted = asyncio.run(restart())
    assert json.loads(_shown(restarted)["restart"])["ok"] is (not spill)


def test_sdk_history_consumers_are_ordered_and_no_ack_flag_is_server_owned_or_offered():
    """05.74: the native twin of the retired `_agentogami_history_ack` case. A native history consumer is ordered, publishes no
    acknowledgment (so it has no ack metadata), and a plain read stays parallel; the schema the model sees carries no flag."""
    reader = _reader("{}")
    bindings = [brain_history_tools.record_needs, brain_history_tools.check_spec, reader]
    defs = {binding.spec.name: sdk_tool(binding).tool_def for binding in bindings}
    assert defs["record_needs"].sequential and not defs["record_needs"].metadata
    assert defs["check_spec"].sequential and not defs["check_spec"].metadata
    assert not defs["research_read"].sequential and not defs["research_read"].metadata
    assert all("_agentogami_history_ack" not in json.dumps(made.parameters_json_schema) for made in defs.values())

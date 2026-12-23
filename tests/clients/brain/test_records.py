"""Canonical pairs, bounded immutable notes, and no file-backed brain records."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart, UserPromptPart

from brain.ext import research_limits
from brain import limits
from brain import records
from agentogami.contracts import OutcomeKind
from agentogami.testing import brain_history_tools


def _call(name, args, messages, call_id):
    """The native conversation-fold tool, run as dispatch would: an action naming the call and the run's history."""
    action = SimpleNamespace(prepared=SimpleNamespace(args=args, call_key=("run", call_id)))
    return asyncio.run(getattr(brain_history_tools, name).fn(action, SimpleNamespace(_messages=tuple(messages))))


def landed(history, name, args, call_id="one"):
    history = [*history, ModelResponse(parts=[ToolCallPart(name, args, tool_call_id=call_id)])]
    outcome = _call(name, args, history, call_id)
    result = (outcome.model_result if outcome.kind is OutcomeKind.SUCCESS
              else json.dumps({"error": outcome.model_result}))
    return [*history, ModelRequest(parts=[ToolReturnPart(name, result, tool_call_id=call_id)])]


def test_notes_replay_stable_refs_dedupe_and_latest_clear():
    history = landed([], "record_needs", {"statements": "Fast replies\nPrivate records"})
    history = landed(history, "record_needs", {"statements": " FAST  replies\nFaster replies (supersedes: S1)"}, "two")
    history = landed(history, "design_decision", {"line": "Use planning_tools", "why": "Client request", "kind": "you-said", "traces_to": "S3"}, "three")
    history = landed(history, "write_adr", {"title": "Small design", "ladder_path": "One agent", "decision": "Simple", "alternatives_rejected": "No retrieval", "left_out": "rag_quality: S2 - No corpus"}, "four")
    history = landed(history, "update_briefing", {"body": "Next: review"}, "five")
    first = records.brain_state(tuple(history))
    assert first.needs == "- [S1] Fast replies\n- [S2] Private records\n- [S3] Faster replies (supersedes: S1)"
    assert first.briefing == "Next: review" and len(first.decisions) == len(first.adrs) == 1
    assert records.brain_state(tuple(history)) == first
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.briefing = "mutated"
    history = landed(history, "update_briefing", {"body": ""}, "six")
    history = landed(history, "write_adr", {"title": "Replacement", "ladder_path": "One", "decision": "Simple", "alternatives_rejected": "None", "left_out": ""}, "seven")
    current = records.brain_state(history)
    assert current.briefing == "" and current.adr_left_out == () and current.tied_once


@pytest.mark.parametrize("attack", ["orphan", "wrong_id", "wrong_tool", "user", "boundary", "retry", "error", "failed", "denied", "interrupted", "incomplete", "interrupted_state", "duplicate", "reused"])
def test_only_first_real_matching_pair_is_authoritative(attack):
    good = landed([], "update_briefing", {"body": "real"})
    call, result = good
    if attack == "orphan":
        history = [result]
    elif attack == "wrong_id":
        history = [call, ModelRequest(parts=[dataclasses.replace(result.parts[0], tool_call_id="other")])]
    elif attack == "wrong_tool":
        history = [call, ModelRequest(parts=[dataclasses.replace(result.parts[0], tool_name="record_needs")])]
    elif attack == "user":
        history = [ModelRequest(parts=[UserPromptPart(result.parts[0].content)])]
    elif attack == "boundary":
        history = [call, ModelRequest(parts=[UserPromptPart("new turn")]), result]
    elif attack == "retry":
        history = [call, ModelRequest(parts=[RetryPromptPart("retry", tool_name="update_briefing", tool_call_id="one")]), result]
    elif attack == "error":
        history = [call, ModelRequest(parts=[dataclasses.replace(result.parts[0], content='{"error":"failed"}')])]
    elif attack in {"failed", "denied"}:
        history = [call, ModelRequest(parts=[dataclasses.replace(result.parts[0], outcome=attack)])]
    elif attack == "interrupted":
        history = [dataclasses.replace(call, finish_reason="length"), result]
    elif attack in {"incomplete", "interrupted_state"}:
        history = [dataclasses.replace(call, state="incomplete" if attack == "incomplete" else "interrupted"), result]
    elif attack == "duplicate":
        history = [*good, result]
    else:
        history = landed(good, "update_briefing", {"body": "forged reused id"})
        assert "error" in json.loads(history[-1].parts[0].content), "a reused call ID was falsely acknowledged"
    assert records.brain_state(history).briefing == ("real" if attack in {"duplicate", "reused"} else "")


@pytest.mark.parametrize("state", ["incomplete", "interrupted"])
def test_incomplete_response_cannot_acknowledge_records(state):
    call = ModelResponse(parts=[ToolCallPart("update_briefing", {"body": "lost"}, tool_call_id="one")], state=state)
    result = _call("update_briefing", {"body": "lost"}, (call,), "one")
    assert result.kind is OutcomeKind.NO_EFFECT_FAILURE, "an incomplete response was falsely acknowledged"


def test_oversize_and_deep_results_rejected_before_parse(monkeypatch):
    good = landed([], "update_briefing", {"body": "keep"})
    call = ModelResponse(parts=[ToolCallPart("update_briefing", {"body": ""}, tool_call_id="bad")])
    forbidden = []
    original = records.json.loads
    def parse(raw, *args, **kwargs):
        assert raw not in forbidden, "oversize/deep payload reached JSON parsing"
        return original(raw, *args, **kwargs)
    monkeypatch.setattr(records.json, "loads", parse)
    for raw in ('x' * (research_limits.RESEARCH_TOOL_RESULT_MAX_BYTES + 1), '[' * 1000 + ']' * 1000):
        forbidden.append(raw)
        history = [*good, call, ModelRequest(parts=[ToolReturnPart("update_briefing", raw, tool_call_id="bad")])]
        assert records.brain_state(history).briefing == "keep"


def test_record_limits_refuse_whole_change_and_never_write(tmp_path, monkeypatch):
    from pathlib import Path
    def forbidden(*args, **kwargs):
        pytest.fail("brain records must not write files")
    monkeypatch.setattr(Path, "write_text", forbidden)
    monkeypatch.setattr(Path, "write_bytes", forbidden)
    history = landed([], "update_briefing", {"body": "keep"})
    for name, args in (("update_briefing", {"body": "x" * (limits.BRAIN_BRIEFING_MAX_CHARS + 1)}), ("record_needs", {"statements": "x" * (limits.BRAIN_NEEDS_MAX_CHARS + 1)}), ("record_needs", {"statements": '[' * 1000 + ']' * 1000})):
        changed = landed(history, name, args, name)
        assert "error" in json.loads(changed[-1].parts[0].content)
        assert records.brain_state(changed) == records.brain_state(history)


@pytest.mark.parametrize("kind", ["search", "compare", "truncated", "paged", "omitted", "failed", "denied", "complete"])
def test_opened_evidence_requires_complete_read_and_snapshot(kind):
    name = "research_search" if kind == "search" else "research_compare" if kind == "compare" else "research_read"
    body = {"snapshot_id": "0123456789abcdef", "kind": "recommendation", "id": "rag_quality.R1", "ref": "rec:rag_quality.R1", "name": "Retrieve", "confidence_label": "strong", "basis": "evidence"}
    if kind == "truncated": body["truncated"] = True
    if kind == "paged": body["paging"] = {"pages": 2}
    if kind == "omitted": body["omitted"] = True
    outcome = kind if kind in {"failed", "denied"} else "success"
    history = [ModelResponse(parts=[ToolCallPart(name, {"ref": "rec:rag_quality.R1"}, tool_call_id="read")]), ModelRequest(parts=[ToolReturnPart(name, json.dumps(body), tool_call_id="read", outcome=outcome)])]
    state = records.brain_state(history)
    assert bool(state.opened) == (kind == "complete")
    if state.opened:
        assert state.opened[0].snapshot_id == "0123456789abcdef"


def test_state_projection_requires_real_pairs_for_future_compaction():
    history = landed([], "record_needs", {"statements": "Private"})
    projection = records.brain_state(history).projection()
    assert "S1" in projection and "Private" in projection
    assert records.brain_state([ModelRequest(parts=[UserPromptPart(projection)])]).needs == ""


def test_raw_call_args_are_bounded_before_decode_and_acceptance_is_exact(monkeypatch):
    good = landed([], "update_briefing", {"body": "keep"})
    malicious = '[' * 1000 + ']' * 1000
    original = records.json.loads
    def parse(raw, *args, **kwargs):
        assert raw != malicious
        return original(raw, *args, **kwargs)
    monkeypatch.setattr(records.json, "loads", parse)
    ack = '{"brain_record":1,"tool":"update_briefing","revision":2,"refs":[]}'
    for args, result in ((malicious, ack), ({"body": ""}, ack.replace('"revision":2', '"revision":true')), ({"body": ""}, ack[:-1] + ',"unexpected":1}')):
        history = [*good, ModelResponse(parts=[ToolCallPart("update_briefing", args, tool_call_id="bad")]), ModelRequest(parts=[ToolReturnPart("update_briefing", result, tool_call_id="bad")])]
        assert records.brain_state(history).briefing == "keep"


@pytest.mark.parametrize("attack", ["cycle", "depth", "non-json", "non-string-key", "non-finite", "surrogate", "huge-integer", "encoded-expansion"])
def test_raw_dictionary_refuses_malformed_or_expanding_json_before_materialization(attack):
    value = {}
    if attack == "cycle":
        value["cycle"] = value
    elif attack == "depth":
        for _ in range(65):
            value = {"nested": value}
    elif attack == "non-json":
        value = {"opaque": object()}
    elif attack == "non-string-key":
        value = {1: "not a JSON key"}
    elif attack == "non-finite":
        value = {"number": float("nan")}
    elif attack == "surrogate":
        value = {"body": "\ud800"}
    elif attack == "huge-integer":
        value = {"number": 1 << 100_000}
    else:
        value = {"body": "\0" * 3000}
    with pytest.raises(records.RecordRefused):
        records._call_args(ToolCallPart("update_briefing", value, tool_call_id="malformed"))


def test_maximum_needs_ack_is_complete_and_cannot_be_spilled():
    from agentogami.kernel.dispatch.spill import presented, shrinks
    history = landed([], "record_needs", {"statements": "\n".join(f"Need {n}" for n in range(records.MAX_RECORDS))})
    result = history[-1].parts[0].content
    assert len(json.loads(result)["refs"]) == 256
    assert not shrinks(presented(result))
    assert records.brain_state(history).needs.count("- [S") == 256
    rejected = landed(history, "record_needs", {"statements": "One more"}, "more")
    assert "error" in json.loads(rejected[-1].parts[0].content)
    assert records.brain_state(rejected) == records.brain_state(history)


def test_total_materialized_state_is_bounded_without_losing_earlier_records():
    history = landed([], "record_needs", {"statements": "Keep"})
    for index in range(10):
        next_history = landed(history, "design_decision", {"line": "x" * 3000, "why": "y" * 3000, "kind": "designer-added"}, str(index))
        if "error" in json.loads(next_history[-1].parts[0].content):
            assert records.brain_state(next_history) == records.brain_state(history)
            assert "Keep" in records.brain_state(next_history).needs
            break
        history = next_history
    else:
        pytest.fail("materialized note state grew past its total byte cap")


def test_kernel_availability_does_not_promote_legacy_cards():
    from types import SimpleNamespace
    from brain.kernel import research_what_is_built
    action = SimpleNamespace(prepared=SimpleNamespace(args={}))
    result = asyncio.run(research_what_is_built.fn(action, None))        # the native declaration, run as dispatch would
    body = json.loads(result.model_result)
    assert "skills" in body["optional"]["legacy_built"]
    # The legacy card's own status is unchanged (legacy_built, above); the kernel's list now names skills
    # because a design selects them by operation, add_skill, as W11b did for schedules (proactive_triggers)
    assert "skills" in body["optional"]["built"]
    assert body["kernel_availability"]["skills"]["status"] == "usable" and body["kernel_availability"]["skills"]["capability"] is None
    assert "add_skill" in body["kernel_availability"]["skills"]["reason"]
    assert all(word in body["rule"] for word in ("catalog", "deployment", "check_spec"))
    assert "assembly remains blocked" not in body["rule"] and "until 04.03" not in body["rule"]


def test_p10_kernel_prompt_uses_governed_workspace_notes_and_keeps_p9_default():
    import brain as package
    from brain import kernel, prompt
    from clients.brain.host_states import with_p13_tools, without_p12_tools
    own = without_p12_tools(kernel.brain_tool_names())   # the three tools only p12 offers are not p10's (or p11's)
    rendered = prompt.render_static_prompt(prompt_version="p10", tools=[*own, *kernel.KNOWLEDGE_TOOLS])
    expected = ("research_read", "check_spec", "research_search", "research_compare", "research_what_is_built",
                "record_needs", "update_lessons", "update_knowledge_map",
                "update_project", "record_connection_need", "test_connection", "introspect_database", "try_named_query", "try_connector_read", "propose_spec", "propose_agent_ops", "get_page_selection", "suggest_pages",
                "propose_connector", "propose_domain_tool", "brain.build_agent", "search_sessions",
                "improvement_step", "ask_critic", "record_weekly_check", "get_sample_world", "propose_named_query",
                "list_my_agents", "read_inbox_summary", "read_agent_quality",   # BF.2: the home reads
                "offer_actions") + tuple(with_p13_tools(["update_checklist", "find_connection"]))   # The Home hand-off card
    assert tuple(own) == expected
    inventory = rendered.split("You have: ", 1)[1].split(".\n", 1)[0]
    assert tuple(" ".join(inventory.split()).split(", ")) == expected + tuple(kernel.KNOWLEDGE_TOOLS)
    assert "status.json" not in rendered and "decision-log.md" not in rendered and "connections.md" not in rendered
    assert "write no files" not in rendered and "WRITE_IDEMPOTENT" in rendered and "Work mode" in rendered
    assert "authenticated workspace receipts" in rendered
    assert "write-only credential card" in rendered and "vault form" not in rendered
    assert all(word in rendered for word in ("catalog", "deployment", "check_spec"))
    assert "assembly is blocked" not in rendered and "until 04.03" not in rendered
    # The kernel brain runs p13 by default (p12 from the owner's 2026-11-19, p11 before); p10 stays renderable for
    # the rollback (AGENTOGAMI_BRAIN_PROMPT=p10).
    assert prompt.PROMPT_VERSION == "p9" and kernel.PROMPT_VERSION == "p13"
    assert prompt.PROMPT_VERSIONS == ("p5", "p6", "p7", "p8", "p9")
    assert not hasattr(package, "BrainHost")
    assert prompt.render_system_prompt(stage="understand", prompt_version="p10", tools=[*own, *kernel.KNOWLEDGE_TOOLS]).startswith(rendered)


def test_check_spec_applies_the_opened_guard_and_no_longer_the_left_out_guard():
    from brain.records import design_refusal
    class Pack:
        topics = {"rag_quality": {}}
        def proposals(self): return {"rag_quality.R1": {}}
    class Research:
        def active_id(self): return "0123456789abcdef"
        def reader(self): return Pack()
    history = landed([], "record_needs", {"statements": "Use documents"})
    history = landed(history, "write_adr", {"title": "Decide", "ladder_path": "Simple", "decision": "No rag_quality", "alternatives_rejected": "No corpus", "left_out": "rag_quality: S1 - No corpus"}, "adr")
    state = records.brain_state(history)
    assert state.adr_left_out, "the note is kept"
    assert design_refusal(state, {"enabled_cards": [], "research": None}, Research()) == "", " (G1): a left-out capability needs no reading"
    assert "research_read" in design_refusal(state, {"enabled_cards": ["rag_quality"], "research": {"snapshot_id": "0123456789abcdef", "recommendations": ["rag_quality.R1"]}}, Research())


def test_research_guard_does_not_echo_private_store_errors():
    class Broken:
        def reader(self):
            raise ValueError("private-path/private-pack-content")
    refusal = records.design_refusal(records.BrainState(), {"enabled_cards": [], "research": {"snapshot_id": "0123456789abcdef", "recommendations": ["budgets.R1"]}}, Broken())
    assert "private" not in refusal and "cannot be read" in refusal


def test_record_needs_splits_a_json_array_into_separate_statements():
    """Live-smoke regression (2026-07-09), ported from the retired legacy factory test: a model passed `statements` as a
    JSON array; each item must become its own [Sn], never one malformed blob."""
    arr = json.dumps(["answer order emails", "use our help pages", "check order status via Shopify", "keep costs low"])
    state, refs = records._transition(records.BrainState(), "record_needs", {"statements": arr})
    assert refs["refs"] == ["S1", "S2", "S3", "S4"]
    assert "[S4] keep costs low" in state.needs
    assert "[" not in state.needs.split("[S1]")[1].split("\n")[0]


def test_record_needs_skips_verbatim_duplicates_but_records_a_supersedes_revision():
    """Live-smoke ratchet (2026-07-09), ported: a normalized-verbatim duplicate is skipped, never renumbered; a
    '(supersedes: Sn)' revision still records."""
    state = records.BrainState()
    state, _ = records._transition(state, "record_needs", {"statements": "I want help chasing clients.\nReminders mostly."})
    again, _ = records._transition(state, "record_needs", {"statements": "I want help chasing clients.\nReminders mostly."})
    assert again.needs == state.needs
    same, _ = records._transition(state, "record_needs", {"statements": "  reminders   MOSTLY. "})
    assert same.needs == state.needs
    mixed, _ = records._transition(state, "record_needs", {"statements": "Reminders mostly.\nFriendly tone."})
    assert "[S3] Friendly tone." in mixed.needs
    revised, _ = records._transition(mixed, "record_needs", {"statements": "Reminders weekly (supersedes: S2)"})
    assert "[S4] Reminders weekly (supersedes: S2)" in revised.needs
    assert revised.needs.count("Reminders mostly.") == 1


def test_the_purpose_row_sent_with_a_kind_is_recorded_without_it_and_the_result_says_so():
    """The first record_needs call of a real build gives the purpose row a kind. It is recorded: the kind is left out of S1 only,
    the needs after it keep theirs, and the acknowledgement says what was left out, so a replay folds to the same notes."""
    state, ack = records._transition(records.BrainState(), "record_needs",
                                     {"statements": "Answer shop customers\nLook up an order", "kind": "live_data"})
    assert state.needs == "- [S1] Answer shop customers\n- [S2] Look up an order {kind: live_data}"
    assert ack["refs"] == ["S1", "S2"] and ack["left_out"] == records.PURPOSE_KIND_LEFT_OUT
    # a purpose reworded with a kind, and a kind sent for S1 alone, are taken the same way
    reworded, ack = records._transition(state, "record_needs", {"action": "replace", "id": "S1", "kind": "behavior",
                                                                "statements": "Answer shop customers by chat"})
    assert reworded.needs.splitlines()[0] == "- [S1] Answer shop customers by chat" and ack["left_out"]
    same, ack = records._transition(state, "record_needs", {"action": "replace", "id": "S1", "kind": "action",
                                                            "covered_by": "lookup_order"})
    assert same.needs == state.needs and ack["left_out"]
    # a call that gives the purpose no kind is acknowledged as before
    assert "left_out" not in records._transition(records.BrainState(), "record_needs", {"statements": "Answer customers"})[1]


def test_the_governed_write_of_a_purpose_sent_with_a_kind_lands_and_its_result_says_the_kind_was_left_out(tmp_path):
    from brain.build_destination import BrainBuildDestination
    from brain.document_tools import BrainNoteDestination
    from brain.ext.workspace import WorkspaceStore
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    action = SimpleNamespace(idempotency_key="first", prepared=SimpleNamespace(
        tool="record_needs", tool_version="1", resource_key=destination.resource("record_needs"),
        args={"statements": "Answer shop customers", "kind": "behavior"}, preconditions=destination.preconditions("record_needs")))
    result = destination.execute(action)
    assert result.kind is OutcomeKind.SUCCESS
    assert result.model_result == f"recorded S1. {records.PURPOSE_KIND_LEFT_OUT}."
    assert store.read_file(wid, "needs/user-needs.md") == "- [S1] Answer shop customers\n"


def test_a_bare_toggle_that_needs_a_binding_is_needs_configuration_not_unavailable(monkeypatch):
    """D3: the live brain read "unavailable" for every capability (a bare toggle is refused for lack of a binding the
    design supplies) and designed prompt-only with no connected data."""
    from types import SimpleNamespace
    from brain import kernel_facts
    refusal = lambda rule, message: SimpleNamespace(rule=rule, message=message)
    bare = SimpleNamespace(ok=False, refusals=(refusal("compile",
        "toggles.rag_quality: retrieval requires trusted deployment configuration; no binding or default is invented"),))
    nope = SimpleNamespace(ok=False, refusals=(refusal("design", "mcp_auth is not usable in this build"),))
    assert kernel_facts._probe(bare, "retrieval")["status"] == "needs_configuration"
    assert "add_knowledge" in kernel_facts._probe(bare, "retrieval")["reason"]
    assert kernel_facts._probe(bare, "memory")["status"] == "unavailable"       # only the operator's deployment can bind memory
    assert kernel_facts._probe(nope) == {"status": "unavailable", "reason": "design: mcp_auth is not usable in this build"}
    assert kernel_facts._probe(SimpleNamespace(ok=True, refusals=()))["status"] == "usable"

"""The brain's notes are living notes. record_needs, design_decision and write_adr add, replace or remove an entry by
its stable id inside the same tool (Hermes memory tool shape: tools/memory_tool.py action add/replace/remove, with
tools/memory_tool_store.py MemoryStore.replace/remove). The old text does not stay."""
import json
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from brain import records
from brain.build_destination import BrainBuildDestination
from brain.document_tools import BrainNoteDestination
from brain.ext.workspace import WorkspaceStore


def _apply(state, name, **args):
    state, ack = records._transition(state, name, args)
    return state, ack


def _pair(history, name, args, call_id):
    """A real paired call/result whose result is the exact acknowledgement the tool returns."""
    _, ack = records._transition(records.brain_state(history), name, args)
    return [*history, ModelResponse(parts=[ToolCallPart(name, args, tool_call_id=call_id)]),
            ModelRequest(parts=[ToolReturnPart(name, records._json(ack), tool_call_id=call_id)])]


DECISION = {"line": "Answer in detail", "why": "client asked", "kind": "designer-added"}
ADR = {"title": "One agent", "decision": "Single assistant"}


# -- records: replace and remove, ids stable ------------------------------------------------------------------------------

def test_needs_replace_and_remove_keep_other_ids_and_drop_the_old_text():
    state, _ = _apply(records.BrainState(), "record_needs", statements="Answer briefly\nKeep records private\nWork in Persian")
    state, ack = _apply(state, "record_needs", action="replace", id="S1", statements="Answer in detail", was="brief answers")
    assert ack["refs"] == ["S1"] and ack["action"] == "replace"
    state, ack = _apply(state, "record_needs", action="remove", id="S2")
    assert ack["refs"] == ["S2"]
    assert state.needs == "- [S1] Answer in detail (was: brief answers)\n- [S3] Work in Persian"
    assert "briefly" not in state.projection() and "private" not in state.projection()
    state, ack = _apply(state, "record_needs", statements="Ask before refunds")
    assert ack["refs"] == ["S4"] and state.needs.endswith("- [S4] Ask before refunds")   # S3 keeps its id


def test_replace_without_was_leaves_no_trace_and_unknown_ids_are_refused():
    state, _ = _apply(records.BrainState(), "record_needs", statements="Answer briefly")
    state, _ = _apply(state, "record_needs", action="replace", id="S1", statements="Answer in detail")
    assert state.needs == "- [S1] Answer in detail"
    for bad in ({"action": "replace", "id": "S9", "statements": "x"}, {"action": "remove", "id": "S9"},
                {"action": "remove", "id": ""}, {"action": "erase", "id": "S1"}):
        with pytest.raises(records.RecordRefused):
            records._transition(state, "record_needs", bad)


def test_decisions_and_adrs_replace_and_remove_by_stable_id():
    state, _ = _apply(records.BrainState(), "design_decision", **DECISION)
    state, _ = _apply(state, "design_decision", line="Ask before refunds", why="risk", kind="auto")
    state, _ = _apply(state, "write_adr", **ADR)
    state, ack = _apply(state, "design_decision", action="replace", id="D1", **{**DECISION, "line": "Answer briefly"})
    assert ack["refs"] == ["D1"]
    state, _ = _apply(state, "design_decision", action="remove", id="D2")
    state, _ = _apply(state, "write_adr", action="replace", id="A1", title="One agent", decision="Two assistants", was="single")
    lines = [json.loads(item) for item in state.decisions]
    assert [(r["id"], r["line"]) for r in lines] == [("D1", "Answer briefly")]
    assert [(json.loads(a)["id"], json.loads(a)["decision"]) for a in state.adrs] == [("A1", "Two assistants")]
    assert "Answer in detail" not in state.projection() and "refunds" not in state.projection()
    state, ack = _apply(state, "design_decision", line="New choice", why="because", kind="auto")
    assert ack["refs"] == ["D3"]
    with pytest.raises(records.RecordRefused):
        records._transition(state, "write_adr", {"action": "remove", "id": "A7"})


def test_removing_an_adr_drops_its_left_out_obligations():
    needs = records.BrainState(needs="- [S1] Search our documents")
    state, _ = _apply(needs, "write_adr", **ADR, left_out="rag_quality: none - no corpus")
    assert state.adr_left_out
    state, _ = _apply(state, "write_adr", action="remove", id="A1")
    assert state.adrs == () and state.adr_left_out == ()


# -- restore from paired results replays replace and remove in order -------------------------------------------------------

def test_restore_replays_replace_and_remove_in_order():
    history = _pair([], "record_needs", {"statements": "Answer briefly\nKeep records private"}, "c1")
    history = _pair(history, "design_decision", DECISION, "c2")
    history = _pair(history, "record_needs", {"action": "replace", "id": "S1", "statements": "Answer in detail"}, "c3")
    history = _pair(history, "record_needs", {"action": "remove", "id": "S2"}, "c4")
    history = _pair(history, "design_decision", {"action": "remove", "id": "D1"}, "c5")
    history = _pair(history, "record_needs", {"statements": "Ask before refunds"}, "c6")
    state = records.brain_state(history)
    assert state.needs == "- [S1] Answer in detail\n- [S3] Ask before refunds"   # a removed id is never reused
    assert state.decisions == ()
    assert state.revision == 6


def test_restore_ignores_a_replace_whose_result_does_not_match():
    history = _pair([], "record_needs", {"statements": "Answer briefly"}, "c1")
    forged = [*history, ModelResponse(parts=[ToolCallPart("record_needs", {"action": "remove", "id": "S1"}, tool_call_id="c2")]),
              ModelRequest(parts=[ToolReturnPart("record_needs", records._json({"brain_record": 1, "tool": "record_needs",
                  "revision": 9, "refs": ["S1"], "action": "remove"}), tool_call_id="c2")])]
    assert records.brain_state(forged).needs == "- [S1] Answer briefly"


# -- the full-records refusal now points at replace/remove, and a retry succeeds after a remove ----------------------------

def _full_state():
    decisions = tuple(records._json({"id": f"D{i}", "line": "d" * 200, "why": "r" * 150, "kind": "auto", "traces_to": []})
                      for i in range(1, 30))
    return records.BrainState(decisions=decisions, briefing="b" * 1500)


def test_full_refusal_says_replace_or_remove_and_the_retry_succeeds_after_a_remove():
    state = _full_state()
    filler = {"line": "l" * 200, "why": "w" * 150, "kind": "auto"}
    while True:
        try:
            state, _ = records._transition(state, "design_decision", filler)
        except records.RecordRefused as error:
            refusal = str(error)
            break
    assert "Nothing was written" in refusal and "replace or remove" in refusal and "append-only" not in refusal, refusal
    state, _ = records._transition(state, "design_decision", {"action": "remove", "id": "D1"})
    state, ack = records._transition(state, "design_decision", filler)           # the same write, retried
    assert ack["brain_record"] == 1


# -- per-entry caps: one entry cannot be a paragraph ------------------------------------------------------------------------

def test_one_entry_cannot_be_a_paragraph():
    for name, args in (("record_needs", {"statements": "n" * 600}),
                       ("design_decision", {**DECISION, "line": "l" * 600}),
                       ("design_decision", {**DECISION, "why": "w" * 600}),
                       ("write_adr", {**ADR, "ladder_path": "p" * 2400})):
        with pytest.raises(records.RecordRefused):
            records._transition(records.BrainState(), name, args)
    persian = "پاسخ را کوتاه و مودبانه بده و به مشتری احترام بگذار " * 3        # ~150 characters stay accepted
    records._transition(records.BrainState(), "record_needs", {"statements": persian})


# -- workspace files: the same operations through the governed destination ------------------------------------------------

def _action(destination, name, args, key):
    return SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(tool=name, tool_version="1",
        resource_key=destination.resource(name), args=args, preconditions=destination.preconditions(name)))


def _destination(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    return store, wid, BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))


def _run(destination, name, args, key):
    result = destination.execute(_action(destination, name, args, key))
    assert result.kind.value == "success", result.model_result
    return result.model_result


def test_workspace_files_edit_in_place_and_stay_readable_by_the_designer_facts(tmp_path):
    store, wid, destination = _destination(tmp_path)
    assert "recorded S1, S2" in _run(destination, "record_needs", {"statements": "Answer briefly\nKeep records private"}, "k1")
    _run(destination, "record_needs", {"action": "replace", "id": "S1", "statements": "Answer in detail", "was": "brief"}, "k2")
    _run(destination, "record_needs", {"action": "remove", "id": "S2"}, "k3")
    assert store.read_file(wid, "needs/user-needs.md") == "- [S1] Answer in detail (was: brief)\n"
    assert "D1" in _run(destination, "design_decision", {**DECISION, "traces_to": "S1", "kind": "you-said"}, "k4")
    assert "A1" in _run(destination, "write_adr", {**ADR, "left_out": "rag_quality: S1 - no corpus"}, "k5")
    _run(destination, "design_decision", {"line": "Second", "why": "because", "kind": "auto"}, "k6")
    _run(destination, "design_decision", {"action": "replace", "id": "D1", **{**DECISION, "line": "Answer in detail always",
        "traces_to": "S1", "kind": "you-said"}, "was": "detail on request"}, "k7")
    _run(destination, "design_decision", {"action": "remove", "id": "D2"}, "k8")
    log = store.read_file(wid, "decision-log.md")
    assert "### D1 — Answer in detail always" in log and "- was: detail on request" in log
    assert "Second" not in log and "### A1 ADR — One agent" in log
    _run(destination, "write_adr", {"action": "remove", "id": "A1"}, "k9")
    assert "ADR" not in store.read_file(wid, "decision-log.md")
    # a new decision still takes the next free id, and the evidence the designer quotes from comes from the live needs file
    assert "D2" in _run(destination, "design_decision", {"line": "Third", "why": "because", "kind": "auto"}, "k10")
    from brain.designer_destination import needs_reference
    _, text = needs_reference(store, wid)
    assert "Answer in detail" in text and "briefly" not in text and "private" not in text


# -- the prompt the model really sees (clients/brain/agent.yaml is generated from the same text) ------------------------

def test_the_brain_prompt_teaches_living_short_notes_and_no_prompt_only_for_live_data():
    """/ D3 at p11: the rules are still sent, each in its home. The core (agent.yaml) keeps notes optional,
    short and edited in place, says a new document refines the design, and asks once which system holds live records;
    the note tools' descriptions carry the bullet size, replace/remove and "never restate a need"; the connection tool
    says when to open its card. The p10 "NOT USABLE" ladder prose and "record only" wording are gone."""
    import inspect
    import yaml
    from pathlib import Path
    from brain import kernel
    text = yaml.safe_load((Path(__file__).resolve().parents[2] / "clients" / "brain" / "rollback" / "agent.p11.yaml").read_text())["instructions"]
    flat = " ".join(text.split())
    assert "Your notes are optional, except S1" in flat and "edited in place" in flat and "supersedes: S<n>" not in flat
    assert "A new document usually refines the design" in flat
    assert "ask once which system holds them; never assume it works without them" in flat
    assert "record only, never credentials" not in flat and "NOT USABLE" not in flat and "MECHANICAL" not in flat
    from brain.tool_text import P11_DESCRIPTIONS   # p11's own words, in any process (a p12 process sends its short texts instead)
    doc = lambda binding: " ".join(inspect.getdoc(binding.fn).split())
    p11 = lambda name: " ".join(inspect.cleandoc(P11_DESCRIPTIONS[name]).split())
    assert "about 15 words" in p11("record_needs") and "action replace (id + the new text) or remove (id)" in p11("record_needs")
    # RF-22: at p11 update_project replaces design_decision and write_adr, which keep their p10 texts for the rollback
    from brain import document_tools
    assert not hasattr(kernel, "design_decision") and not hasattr(kernel, "write_adr")
    assert "Never restate a need" in doc(document_tools.design_decision) and "one short ADR" in doc(document_tools.write_adr)
    assert "one decision with its reason" in p11("update_project") and "edits an entry by id" in p11("update_project")
    assert "ask which system holds them" in p11("record_connection_need")


# -- ids are never reused (follow-up) -----------------------------------------------------------------------------

def test_ids_are_never_reused_after_a_remove_in_the_fold_and_on_replay():
    state, _ = _apply(records.BrainState(), "record_needs", statements="One\nTwo")
    state, _ = _apply(state, "record_needs", action="remove", id="S2")
    state, ack = _apply(state, "record_needs", statements="Three")
    assert ack["refs"] == ["S3"] and state.needs == "- [S1] One\n- [S3] Three"
    state, _ = _apply(state, "design_decision", **DECISION)
    state, _ = _apply(state, "design_decision", action="remove", id="D1")
    state, ack = _apply(state, "design_decision", **DECISION)
    assert ack["refs"] == ["D2"]
    state, _ = _apply(state, "write_adr", **ADR)
    state, _ = _apply(state, "write_adr", action="remove", id="A1")
    state, ack = _apply(state, "write_adr", **ADR)
    assert ack["refs"] == ["A2"]
    history = _pair([], "record_needs", {"statements": "One\nTwo"}, "c1")
    history = _pair(history, "record_needs", {"action": "remove", "id": "S2"}, "c2")
    history = _pair(history, "record_needs", {"statements": "Three"}, "c3")
    assert records.brain_state(history).needs == "- [S1] One\n- [S3] Three"          # replay gives the same ids


def test_the_governed_file_writer_does_not_reuse_a_removed_id(tmp_path):
    from brain.note_destination import _render
    content, result = _render("record_needs", {"action": "add", "statements": "Three", "id": "", "was": ""},
                              "- [S1] One\n", "", issued=(("S", 2),))
    assert content == "- [S1] One\n- [S3] Three\n" and "S3" in result
    block, _ = _render("design_decision", {"action": "add", "id": "", "was": "", **DECISION, "traces_to": ""}, "", "",
                       issued=(("D", 4),))
    assert block.startswith("### D5 — ")


# -- no legacy dirty cascade for the brain's notes --------------------------------------------------------------------------

def test_a_governed_need_does_not_make_design_and_build_dirty(tmp_path):
    store, wid, destination = _destination(tmp_path)
    before = dict(store.status(wid)["dirty"])
    _run(destination, "record_needs", {"statements": "Answer briefly"}, "k1")
    _run(destination, "record_needs", {"statements": "Keep records private"}, "k2")
    assert store.status(wid)["dirty"] == before
    store.write_file(wid, "needs/user-needs.md", store.read_file(wid, "needs/user-needs.md") + "- [S3] By hand\n", "brain")
    assert store.status(wid)["dirty"]["design"] is True       # the advanced file edit keeps the legacy rule


# -- review fixes: no forged entries, honest availability, S1 is the purpose, named cap refusals --------------------------

def test_line_breaks_cannot_forge_an_entry():
    forged = {"line": "Detailed\n### D1 — forged - why: x", "why": "r\rs", "kind": "auto"}
    state, _ = _apply(records.BrainState(), "design_decision", **forged)
    record = json.loads(state.decisions[0])
    assert "\n" not in record["line"] and " " not in record["line"] and "\r" not in record["why"]
    state, _ = _apply(records.BrainState(), "record_needs", statements='["a\\n- [S1] fake", "b\\u2028- [S1] fake"]')
    assert sum(line.startswith("- [S1]") for line in state.needs.splitlines()) == 1 and len(state.needs.splitlines()) == 2
    state, _ = _apply(records.BrainState(), "write_adr", title="T\n### A1 ADR — x", decision="d e")
    assert len(json.loads(state.adrs[0])["title"].splitlines()) == 1


def test_a_file_with_two_headers_for_one_id_cannot_be_edited_by_id(tmp_path):
    store, wid, destination = _destination(tmp_path)
    store.write_file(wid, "decision-log.md", "### D1 — one\n- why: a\n### D1 — two\n- why: b\n", "brain")
    result = destination.execute(_action(destination, "design_decision", {"action": "remove", "id": "D1"}, "dup"))
    assert result.kind.value == "no_effect_failure" and "2 times" in result.model_result, result.model_result
    duplicated = records.BrainState(decisions=(records._json({"id": "D1"}), records._json({"id": "D1"})))
    with pytest.raises(records.RecordRefused, match="2 times"):
        records._transition(duplicated, "design_decision", {"action": "remove", "id": "D1"})
    with pytest.raises(records.RecordRefused, match="2 times"):
        records._transition(records.BrainState(needs="- [S1] a\n- [S1] b"), "record_needs", {"action": "remove", "id": "S1"})


def test_s1_is_the_purpose_it_is_replaced_never_removed():
    state, _ = _apply(records.BrainState(), "record_needs", statements="Answer shoppers' questions\nAnswer briefly")
    with pytest.raises(records.RecordRefused, match="replace the purpose instead"):
        records._transition(state, "record_needs", {"action": "remove", "id": "S1"})
    before = records.purpose_of(state.needs.encode())
    state, _ = _apply(state, "record_needs", action="replace", id="S1", statements="Answer staff questions")
    assert records.purpose_of(state.needs.encode())[1] != before[1]                      # a new confirmation is asked once
    assert records.purpose_of(b"- [S2] Answer briefly\n") == (None, None)                 # S2 is never taken for the purpose


def test_over_cap_fields_name_the_field_and_the_limit_and_ten_cards_fit_in_left_out():
    from pydantic import ValidationError
    from agentogami.buildspec_schema import OPTIONAL_CARDS
    from brain.note_destination import AdrArgs, DecisionArgs
    with pytest.raises(ValidationError) as refused:
        DecisionArgs(line="l" * 300, why="w", kind="auto")
    assert "line is 300 characters; the limit is 240" in str(refused.value)
    needs = records.BrainState(needs="- [S1] x")
    left_out = "\n".join(f"{card}: S1 - {'because it does not serve the stated need and costs more than it earns here' * 2}"
                         for card in sorted(OPTIONAL_CARDS))
    assert len(OPTIONAL_CARDS) >= 10 and len(left_out) <= records.FIELD_CAPS["left_out"]
    AdrArgs(title="T", decision="D", left_out=left_out)
    records._transition(needs, "write_adr", {"title": "T", "decision": "D", "left_out": left_out})


def test_availability_is_classified_on_every_refusal_and_against_the_real_deploy(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from brain import kernel_facts
    refusal = lambda rule, message: SimpleNamespace(rule=rule, message=message)
    both = SimpleNamespace(ok=False, refusals=(refusal("compile", "retrieval requires trusted deployment configuration; x"),
                                               refusal("design", "something else blocks it")))
    assert kernel_facts._probe(both, "retrieval")["status"] == "unavailable" and "something else" in kernel_facts._probe(both, "retrieval")["reason"]
    root = Path(__file__).resolve().parents[2] / "clients" / "brain"
    for name, value in {"AGENTOGAMI_CLIENT_ID": "brain", "AGENTOGAMI_CLIENT_ROOT": str(root), "AGENTOGAMI_ENV": "dev",
                        "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY": "x",
                        "AGENTOGAMI_SECRET_POSTGRES_DSN": "postgresql://x@127.0.0.1/x"}.items():
        monkeypatch.setenv(name, value)
    availability = kernel_facts.current_build()["kernel_availability"]
    assert availability["rag_quality"]["status"] == "needs_configuration"
    # ref (item P): memory is selected by operation (add_capability memory) and is usable in every door; the
    # legacy external_memory toggle's card says so. subagents still needs the deployment's own configuration, which a design
    # cannot supply: its fact says it is not available here (and sends nobody to an operator a client does not have).
    assert availability["external_memory"]["status"] == "usable" and availability["external_memory"]["capability"] == "memory", availability["external_memory"]
    assert (availability["subagents"]["status"] == "unavailable"
            and "not available on this installation" in availability["subagents"]["reason"]), availability["subagents"]

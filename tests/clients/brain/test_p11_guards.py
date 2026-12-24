"""Lane G: the brain's code guardians (clients/brain/src/brain/guards.py) and the smaller results.

Each guard is a refusal or a result with a named reason; none tells the brain which step comes next. A refusal before any
write intent is a known no-effect outcome (/D1); whatever the body returns after intent is passed on unchanged.

G1 optional notes   G2 per-turn tool-call guard   G3 once per turn   G4 refusal counter   G5 changes-nothing skip
G6 (skipped: no UI draft edit)   G7 compact check_spec   G8 ingest digest   G9 "Data sources: none" on the build card
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ConfigDict

from agentogami.api import EffectClass, NEVER, ToolSpec, tool
from agentogami.contracts import OutcomeKind, ToolOutcome
from brain import guards
from brain.build_destination import BrainBuildDestination
from brain.note_destination import BrainNoteDestination
from brain.ext.workspace import WorkspaceStore


# -- a probe tool and a dispatched-looking call ------------------------------------------------------------------------------

class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


def probe(name="probe", body=None, **kwargs):
    """A declared tool whose body answers from `body(action)` (default: success) and counts its runs."""
    calls = []

    @tool(ToolSpec(name=name, version="1", input_model=_Args, scopes=("tools.read",), effect=EffectClass.READ, approval=NEVER))
    async def run(action, ctx):
        calls.append(action.idempotency_key)
        return body(action) if body else ToolOutcome.success(model_result=f"ok {action.idempotency_key}")
    return guards.guarded(run, **kwargs), calls


def act(run, n, *, op=None, tool_name="probe", generation=0, **args):
    prepared = SimpleNamespace(call_key=(run, f"call-{n}"), tool=tool_name, args=args)
    return SimpleNamespace(prepared=prepared, idempotency_key=op or f"op-{run}-{n}", generation=generation)


def write_probe(name="write_x", **kwargs):
    """A declared write whose destination knows its own operations (`replay`), as the design tools are."""
    binding, calls = probe(name)
    spec = binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT})
    return guards.guarded(binding.model_copy(update={"fn": binding.fn.__wrapped__, "spec": spec}),
                          **{"replay": lambda action, ctx: False, **kwargs}), calls


def call(binding, action):
    return asyncio.run(binding.fn(action, SimpleNamespace(deps=None)))


@pytest.fixture(autouse=True)
def _clean():
    guards._TURNS.clear()
    yield
    guards._TURNS.clear()


# -- G2: the per-turn tool-call guard ----------------------------------------------------------------------------------------

def test_g2_warns_in_band_at_twelve_and_refuses_from_the_twenty_fifth_call():
    binding, calls = probe()
    outcomes = [call(binding, act("run-a", n)) for n in range(1, 27)]
    assert "turn_note" not in outcomes[10].model_result and outcomes[10].kind is OutcomeKind.SUCCESS
    assert outcomes[11].kind is OutcomeKind.SUCCESS
    assert outcomes[11].model_result.endswith("turn_note: 12 tool calls used this turn")
    assert all("turn_note" not in o.model_result for o in outcomes[12:24]), "the warning is given once"
    assert all(o.kind is OutcomeKind.SUCCESS for o in outcomes[:24]) and len(calls) == 24
    for refused in outcomes[24:]:
        assert refused.kind is OutcomeKind.NO_EFFECT_FAILURE, "a refusal before the body is a known no-effect result"
        assert refused.model_result.startswith("tool-call limit for this turn reached (24)")
        assert "continue" not in refused.model_result and "summarise" not in refused.model_result
    assert len(calls) == 24, "the body never ran past the budget"


def test_g2_a_note_never_rides_on_a_result_the_conversation_fold_reads_back_byte_for_byte():
    record, _ = probe("record_needs")
    other, _ = probe("check_spec")
    for n in range(1, 13):
        last = call(record, act("run-b", n, tool_name="record_needs"))
    assert last.model_result == f"ok op-run-b-{12}", "record_needs, design_decision, write_adr, update_briefing, research_read"
    assert "12 tool calls used this turn" in call(other, act("run-b", 13)).model_result, "the next other tool carries it"


def test_g2_json_results_carry_the_note_as_a_key_not_as_trailing_text():
    binding, _ = probe(body=lambda a: ToolOutcome.success(model_result=json.dumps({"ok": True})))
    for n in range(1, 12):
        call(binding, act("run-j", n))
    twelfth = json.loads(call(binding, act("run-j", 12)).model_result)
    assert twelfth == {"ok": True, "turn_note": guards.WARNING}
    as_dict, _ = probe(body=lambda a: ToolOutcome.success(model_result={"ok": True}))
    for n in range(1, 12):
        call(as_dict, act("run-d", n))
    assert call(as_dict, act("run-d", 12)).model_result == {"ok": True, "turn_note": guards.WARNING}


def test_g2_each_turn_counts_for_itself_and_a_replayed_call_is_never_refused():
    binding, calls = probe()
    for n in range(1, 25):
        call(binding, act("run-1", n))
    assert call(binding, act("run-1", 25)).kind is OutcomeKind.NO_EFFECT_FAILURE
    assert call(binding, act("run-2", 1)).kind is OutcomeKind.SUCCESS, "a new turn starts at zero"
    # the response of call 3 was lost and the dispatch sends it again (same operation key): the body answers it from its own
    # receipt; a guard cannot turn a write that landed into a refusal that says nothing happened
    replay = call(binding, act("run-1", 3, op="op-run-1-3"))
    assert replay.kind is OutcomeKind.SUCCESS and calls.count("op-run-1-3") == 2


def test_g2_the_persons_answer_on_a_card_opens_the_next_turn_of_the_same_run():
    """A card's answer resumes the run it parked. The calls made before the card are not calls of the answer's turn."""
    look, _ = probe()
    write, written = write_probe(once=lambda action: "draft")
    assert call(write, act("run-g", 0, generation=1)).kind is OutcomeKind.SUCCESS
    for n in range(1, 25):
        last = call(look, act("run-g", n, generation=1))
    assert last.kind is OutcomeKind.NO_EFFECT_FAILURE, "still one turn: the limit holds"
    assert json.loads(call(write, act("run-g", 25, generation=1)).model_result)["already_done"] is True
    resumed = call(write, act("run-g", 26, generation=2))
    assert resumed.model_result == "ok op-run-g-26" and written == ["op-run-g-0", "op-run-g-26"], "the change is applied"
    assert "turn_note" not in call(look, act("run-g", 27, generation=2)).model_result, "and the count starts again"
    for n in range(28, 50):
        last = call(look, act("run-g", n, generation=2))
    assert last.kind is OutcomeKind.SUCCESS
    assert call(look, act("run-g", 50, generation=2)).kind is OutcomeKind.NO_EFFECT_FAILURE, "which is a limit again"
    assert call(look, act("run-g", 51, generation=1)).kind is OutcomeKind.NO_EFFECT_FAILURE, "an old segment opens nothing"


def test_g2_past_the_limit_the_design_can_still_be_finished_up_to_twice_the_limit():
    """The limit ends the looking around, not the work: a design one call short of its card was left there."""
    look, looked = probe()
    write, written = write_probe()
    attempt, tried = probe("try_x", finishes=True)
    for n in range(1, 25):
        call(look, act("run-h", n))
    refused = call(look, act("run-h", 25))
    assert refused.kind is OutcomeKind.NO_EFFECT_FAILURE and "still run" in refused.model_result, "the refusal names what is open"
    for n in range(26, 50):
        assert call(write if n % 2 else attempt, act("run-h", n)).kind is OutcomeKind.SUCCESS, n
    assert len(looked) == 24 and len(written) + len(tried) == 24
    for binding in (write, attempt, look):
        last = call(binding, act("run-h", f"past-{binding.spec.name}"))
        assert last.kind is OutcomeKind.NO_EFFECT_FAILURE and last.model_result.startswith("tool-call limit for this turn reached (48)")
        assert "still run" not in last.model_result
    assert len(written) + len(tried) == 24, "nothing ran past the fuse"


def test_a_call_the_limit_refused_was_never_judged_so_it_is_no_repeat_in_the_next_turn():
    seen = []

    class Record:
        async def __call__(self, tool, code, detail=None, *, call=None, receipt=False):
            seen.append((code, call))
    look, _ = probe()
    ctx = SimpleNamespace(deps=SimpleNamespace(attempts=Record()))
    for n in range(1, 26):
        asyncio.run(look.fn(act("run-i", n), ctx))
    assert seen[0][1] is not None and seen[-1] == (guards.LIMIT_CODE, None)


def test_g2_keeping_on_calling_past_the_budget_gets_the_stop_on_the_second_refusal():
    binding, calls = probe()
    for n in range(1, 25):
        call(binding, act("run-f", n))
    first, second = call(binding, act("run-f", 25)), call(binding, act("run-f", 26))
    assert guards.REPEATED not in first.model_result and guards.REPEATED in second.model_result and len(calls) == 24


# -- G3: once per turn, counting applies only ---------------------------------------------------------------------------------

def test_g3_the_second_successful_apply_in_a_turn_is_already_done_and_not_run():
    binding, calls = probe(once=lambda action: "briefing")
    first = call(binding, act("run-o", 1))
    second = call(binding, act("run-o", 2))
    assert first.model_result == "ok op-run-o-1"
    body = json.loads(second.model_result)
    assert body["already_done"] is True and body["applied"] is False and calls == ["op-run-o-1"]
    assert body["reason"] == "already applied this turn: probe; this call was not applied" and "ok" not in body
    assert call(binding, act("run-p", 1)).model_result == "ok op-run-p-1", "the next turn opens it again"


def test_g3_a_refused_batch_is_not_an_apply_so_it_can_be_fixed_and_sent_again():
    answers = iter([ToolOutcome.no_effect_failure(model_result="the draft is wrong"), ToolOutcome.success(model_result="landed"),
                    ToolOutcome.success(model_result="again")])
    binding, calls = probe(body=lambda a: next(answers), once=lambda action: "draft")
    assert call(binding, act("run-r", 1)).kind is OutcomeKind.NO_EFFECT_FAILURE
    assert call(binding, act("run-r", 2)).model_result == "landed", "the refusal did not close the tool"
    assert json.loads(call(binding, act("run-r", 3)).model_result)["applied"] is False
    assert len(calls) == 2


def test_g3_a_call_that_is_not_a_replace_one_thing_write_is_never_closed():
    binding, calls = probe(once=lambda action: None if action.prepared.args.get("action") == "add" else "entry")
    for n in range(3):
        assert call(binding, act("run-n", n, action="add")).kind is OutcomeKind.SUCCESS
    assert len(calls) == 3


def test_g3_the_replay_of_the_applying_call_still_reaches_the_body():
    binding, calls = probe(once=lambda action: "briefing")
    call(binding, act("run-q", 1, op="the-op"))
    again = call(binding, act("run-q", 1, op="the-op"))
    assert again.model_result == "ok the-op" and calls == ["the-op", "the-op"]


# -- G4: the refusal counter --------------------------------------------------------------------------------------------------

def test_g4_the_same_refusal_twice_in_a_turn_is_named_with_what_changes_it_and_a_different_one_is_not():
    """Live builds: the repeat was given as `stop: ...`. A tool cannot stop a run, so the model read it as an order and ended its
    turn with nothing for the person. It is a fact now, worded as the cross-turn guard's: refused twice for the same reason, and
    what would change the answer. No `stop` and no step to take."""
    reasons = iter(["no such entry", "no such entry", "no such entry", "too long"])
    binding, _ = probe(body=lambda a: ToolOutcome.no_effect_failure(model_result=next(reasons)))
    first, second, third, other = (call(binding, act("run-s", n)) for n in range(1, 5))
    assert first.model_result == "no such entry"
    assert second.model_result.startswith("no such entry\n\nrepeated: the same refusal was repeated: probe: no such entry; "
                                          "refused more than once this turn for the same reason"), second.model_result
    assert "stop" not in second.model_result
    assert "other arguments" in second.model_result and "a new build" in second.model_result, "what changes the answer"
    assert "tell the client" not in second.model_result, "a named reason with its facts, never what to do next"
    assert guards.REPEATED in third.model_result and other.model_result == "too long"


def test_g4_a_refused_batch_that_answers_ok_false_counts_too_and_the_repeat_is_a_key_with_no_stop():
    refused = json.dumps({"ok": False, "refusals": [{"rule": "operation"}], "failed_cycles": 1})
    binding, _ = probe(body=lambda a: ToolOutcome.success(model_result=refused))
    first, second = call(binding, act("run-t", 1)), call(binding, act("run-t", 2))
    shown = json.loads(second.model_result)
    assert "repeated" not in json.loads(first.model_result) and "stop" not in shown
    assert shown["repeated"].startswith("the same refusal was repeated: probe: ") and "other arguments" in shown["repeated"]
    assert second.kind is OutcomeKind.SUCCESS, "the body's outcome kind is passed on unchanged"
    third = call(binding, act("run-t", 3))
    assert json.loads(third.model_result)["repeated"] == shown["repeated"], "the note is not part of the reason, and stays the same"


def test_g4_a_new_turn_forgets_the_refusals():
    binding, _ = probe(body=lambda a: ToolOutcome.no_effect_failure(model_result="nope"))
    call(binding, act("run-u", 1))
    assert guards.REPEATED not in call(binding, act("run-v", 1)).model_result


# -- the wrapper keeps the declaration whole ----------------------------------------------------------------------------------

def test_the_wrapper_keeps_the_description_flags_and_lost_response_fixtures_of_every_brain_tool():
    from agentogami.contracts import ToolBinding
    from brain import kernel
    seen = 0
    for value in vars(kernel).values():
        # The designer's checklist is a progress note: it never spends the turn's call budget and is never refused by it
        if not isinstance(value, ToolBinding) or value.spec.name in ("brain.build_agent", "update_checklist"):
            continue
        seen += 1
        assert hasattr(value.fn, "__wrapped__"), f"{value.spec.name} is guarded"
        assert all(getattr(f, "callback", None) is value.fn for f in value.fixtures), value.spec.name
        assert value.fn.__doc__ and value.fn.__doc__ == value.fn.__wrapped__.__doc__
        for flag in ("_agentogami_platform_history_consumer", "_agentogami_ordered_writer"):
            assert getattr(value.fn, flag, None) == getattr(value.fn.__wrapped__, flag, None)
    assert seen >= 22
    # an approved build is never refused by a call budget the client had no part in
    assert not hasattr(kernel.build_agent.fn, "__wrapped__")
    assert not hasattr(getattr(kernel, "update_checklist", kernel.build_agent).fn, "__wrapped__")


# -- G1: notes are optional ---------------------------------------------------------------------------------------------------

def _store(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    return store, wid, BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))


def _action(destination, name, args, key="k"):
    return SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(tool=name, tool_version="1",
        resource_key=destination.resource(name), args=args, preconditions=destination.preconditions(name)))


def test_g1_write_adr_is_never_refused_for_its_left_out_lines(tmp_path):
    store, wid, destination = _store(tmp_path)
    store.write_file(wid, "needs/user-needs.md", "- [S1] Keep private\n", "brain")
    for key, line in enumerate(("rag_quality: S999 - missing", "teleport: none - not a card", "just some words", "planning_tools - no")):
        result = destination.execute(_action(destination, "write_adr", {"action": "replace" if key else "add", "id": "A1" if key else "",
            "title": f"T{key}", "decision": "d", "left_out": line}, key=f"k{key}"))
        assert result.kind is OutcomeKind.SUCCESS, (line, result.model_result)
    log = store.read_file(wid, "decision-log.md")
    assert "- left out: planning_tools - no\n" in log, "a line in another form stays as the text it was"
    result = destination.execute(_action(destination, "write_adr", {"title": "Z", "decision": "d",
        "left_out": "rag_quality: S999 - missing\nteleport: none - gone"}, key="kz"))
    assert result.kind is OutcomeKind.SUCCESS
    log = store.read_file(wid, "decision-log.md")
    assert "- left out: rag_quality: S999 — missing\n" in log and "- left out: teleport: none - gone\n" in log


def test_g1_the_design_check_no_longer_asks_for_the_research_of_a_capability_left_out():
    from brain import records
    state = records.BrainState(named_cards=frozenset({"planning_tools", "rag_quality"}),
        adr_left_out=(("planning_tools", ("S1",), "a checklist is enough"),), tied_once=(("planning_tools", ("S1",)),))

    class Pack:
        topics = {"planning_tools": {}, "rag_quality": {}}

    class Research:
        def reader(self): return Pack()
        def active_id(self): return "0123456789abcdef"

    from agentogami.buildspec_schema import resolve
    resolved = resolve({"v": 1, "toggles": {}, "system_prompt": "Answer."})
    assert records.design_refusal(state, resolved, Research()) == ""


def test_g1_set_purpose_names_the_missing_purpose_and_does_not_say_what_to_do_next():
    import inspect
    from brain import designer_destination
    source = inspect.getsource(designer_destination.BrainDesignerDestination.execute) + inspect.getsource(
        designer_destination.BrainDesignerDestination._evidence_findings)
    assert "with record_needs first" not in source and "record_needs first" not in source


# -- G5: a write that changes nothing -----------------------------------------------------------------------------------------

def _events(store, wid):
    return [e for e in store._events(wid) if e["type"] == "brain_note_written"]


def test_g5_a_briefing_equal_to_the_current_one_writes_nothing_and_says_so(tmp_path):
    store, wid, destination = _store(tmp_path)
    destination.execute(_action(destination, "update_briefing", {"text": "Café menu bot."}, key="w1"))
    events = _events(store, wid)
    same = destination.unchanged(_action(destination, "update_briefing", {"text": "Café menu bot."}, key="w2"))
    assert same == "Already up to date: this write changes nothing, so nothing was recorded."
    assert destination.unchanged(_action(destination, "update_briefing", {"text": "Different."}, key="w3")) is None
    assert _events(store, wid) == events, "a skip raises no record"


def test_g5_needs_all_recorded_a_replace_with_the_same_words_and_a_repeated_decision_change_nothing(tmp_path):
    store, wid, destination = _store(tmp_path)
    destination.execute(_action(destination, "record_needs", {"statements": "Answer in Persian\nKeep records private"}, key="n1"))
    assert destination.unchanged(_action(destination, "record_needs", {"statements": "answer in persian"}, key="n2")) is not None
    assert destination.unchanged(_action(destination, "record_needs", {"action": "replace", "id": "S1", "statements": "Answer in Persian"}, key="n3")) is not None
    assert destination.unchanged(_action(destination, "record_needs", {"statements": "Ask before refunds"}, key="n4")) is None
    decision = {"line": "Use retrieval", "why": "Client asked", "kind": "designer-added"}
    destination.execute(_action(destination, "design_decision", decision, key="d1"))
    again = destination.unchanged(_action(destination, "design_decision", decision, key="d2"))
    assert again.startswith("Already recorded as D1")
    assert destination.unchanged(_action(destination, "design_decision", {**decision, "line": "Use search"}, key="d3")) is None
    adr = {"title": "One agent", "decision": "Single assistant"}
    destination.execute(_action(destination, "write_adr", adr, key="a1"))
    assert destination.unchanged(_action(destination, "write_adr", adr, key="a2")).startswith("Already recorded as A1")


def test_g5_a_write_that_already_has_its_receipt_is_a_replay_and_is_never_skipped(tmp_path):
    store, wid, destination = _store(tmp_path)
    first = _action(destination, "update_briefing", {"text": "Same."}, key="the-op")
    destination.execute(first)
    # the response was lost; the same operation arrives again after the write landed: the store answers from its receipt
    assert destination.unchanged(first) is None
    assert destination.execute(first).model_result == "briefing replaced"


def test_g5_a_crash_between_the_file_and_its_receipt_is_a_replay_and_is_never_skipped(tmp_path, monkeypatch):
    """The note file is replaced, then the receipt event is recorded. A crash between them leaves the content already equal to
    the write: the equality must not read as a no-op, or the operation would settle without the receipt the store owes it."""
    store, wid, destination = _store(tmp_path)
    first = _action(destination, "update_briefing", {"text": "Same."}, key="crashed-op")
    real = store.record_event

    def crash(ws_id, kind, payload):
        if kind == "brain_note_written":
            raise OSError("process died here")
        return real(ws_id, kind, payload)
    monkeypatch.setattr(store, "record_event", crash)
    with pytest.raises(OSError):
        destination.execute(first)
    monkeypatch.setattr(store, "record_event", real)
    assert store.read_file(wid, "progress-briefing.md") == "Same.\n" and not _events(store, wid)
    assert destination.unchanged(first) is None
    assert destination.execute(first).model_result == "briefing replaced" and len(_events(store, wid)) == 1
    assert destination.unchanged(_action(destination, "update_briefing", {"text": "Same."}, key="another-op")) is not None


def test_g5_a_refused_or_unreadable_write_is_left_to_the_destination_to_answer(tmp_path):
    store, wid, destination = _store(tmp_path)
    assert destination.unchanged(_action(destination, "record_needs", {"action": "remove", "id": "S9"}, key="r1")) is None
    assert destination.unchanged(_action(destination, "update_lessons", {"text": "not a lesson"}, key="r2")) is None


def test_g5_the_guard_skips_a_write_equal_to_the_current_value_without_running_the_body(tmp_path):
    store, wid, destination = _store(tmp_path)
    destination.execute(_action(destination, "update_briefing", {"text": "Same."}, key="w1"))
    events = _events(store, wid)
    binding, calls = probe(unchanged=lambda action, ctx: destination.unchanged(_action(destination, "update_briefing", {"text": "Same."}, key="w2")))
    outcome = call(binding, act("run-w", 1))
    assert outcome.kind is OutcomeKind.SUCCESS and outcome.receipt is None and "changes nothing" in outcome.model_result
    assert calls == [] and _events(store, wid) == events


# -- G7: a compact check_spec -------------------------------------------------------------------------------------------------

def test_g7_pass_is_two_words_and_a_failure_lists_only_the_failing_items():
    from agentogami.api import Refusal, SpecReport
    from brain.record_context import compact_report
    from agentogami.validation_reports import ValidationReport
    from agentogami.contracts import Profile
    passed = SpecReport(refusals=(), validation=ValidationReport(environment="dev", profile=Profile.ASSIST, refusals=(),
        warnings=(Refusal(rule="w", where="x", message="a warning"),)), composition=None)
    assert json.loads(compact_report(passed)) == {"ok": True}
    failed = SpecReport(refusals=(Refusal(rule="design", where="draft", message="m", hint="h"),),
        validation=ValidationReport(environment="dev", profile=Profile.ASSIST,
            refusals=(Refusal(rule="spend", where="budget", message="no cap"),)), composition=None)
    shown = json.loads(compact_report(failed))
    assert shown["ok"] is False and [item["rule"] for item in shown["failing"]] == ["design", "spend"]
    assert set(shown) == {"ok", "failing"}


# -- G8: the ingest digest, grown by 05.59 (b) into the outline (tests/capabilities/test_knowledge_outline.py has its own) -------

def test_g8_the_outline_names_title_size_and_headings_of_each_source_without_a_model():
    from agentogami.capabilities.knowledge.outline import ingest_outline
    document = "# Returns\nOpening line here.\n\n## Refund window\n30 days.\n### Exceptions\nNone.\n"
    outline = ingest_outline([("https://cafe.example/menu/hot", "Menu", "Espresso 3\nLatte 4", ["Hot drinks", "Cold drinks"]),
                              ("a" * 32, "policy.md", document, ())])
    text = "\n".join(outline["lines"])
    assert outline["sources"] == 2 and "Menu | 18 characters | Hot drinks; Cold drinks" in text
    assert f"policy.md | {len(document)} characters | Returns; Refund window; Exceptions" in text


def test_g8_a_page_is_read_with_its_h1_to_h3_headings():
    from agentogami.capabilities.knowledge.ingest import _SelectedPageText
    parsed = _SelectedPageText()
    parsed.feed("<html><head><title>Cafe</title></head><body><h1>Menu</h1><p>x</p><h2>Hot <b>drinks</b></h2>"
                "<h4>skip</h4><script>var h1=1</script><h3>Cold</h3></body></html>")
    assert parsed.headings == ["Menu", "Hot drinks", "Cold"] and parsed.has_body_text


# -- G9: the build card says what the agent does not have ---------------------------------------------------------------------

def test_g9_the_card_says_none_when_the_saved_design_has_no_data_source_and_no_connection():
    from agentogami.hosts.buildspec_destination import design_summary
    bare = design_summary({"spec": {"capabilities": {}, "mcp": {}}, "kept_queries": []})
    assert bare == {"data_sources": [], "knowledge_sources": [], "connections": [],
                    "statement": "Data sources: none. Connections: none."}
    # The agent's own sources, by the names the host read when the designer listed them
    full = design_summary({"spec": {"capabilities": {"retrieval": {"index": "client-knowledge", "sources": ["a" * 64]}},
                                    "mcp": {"shop": {}, "crm": {}}}, "kept_queries": [{"name": "open_orders"}],
                           "knowledge_sources": [{"source_id": "a" * 64, "name": "bakery-faq.md"}]})
    assert full["data_sources"] == ["bakery-faq.md", "open_orders"] and full["connections"] == ["crm", "shop"]
    assert full["statement"] == "Data sources: bakery-faq.md, open_orders. Connections: crm, shop."
    # a customer-facing agent with no list reads nothing, so the card claims no source for it
    unlisted = design_summary({"spec": {"capabilities": {"retrieval": {"index": "client-knowledge"}}, "mcp": {}},
                               "kept_queries": []})
    assert unlisted["data_sources"] == [] and unlisted["statement"] == "Data sources: none. Connections: none."


# -- G5 for the draft: a batch that says what the draft already says -----------------------------------------------------------

from tests.hosts.test_quality_named_risk import owned, principal  # noqa: E402,F401


def test_g5_a_batch_equal_to_the_saved_draft_saves_nothing_and_records_nothing(owned):
    from tests.hosts.test_brain_designer_ops import Rig, WORDS, purpose, said
    rig = Rig(owned)
    rig.record(f"- [S1] {WORDS}\n")
    _, first = rig.run("k1", purpose())
    assert first["ok"] is True and "unchanged" not in first
    text, events = rig.destination._read_text(), len(rig.store._events(rig.wid))
    outcome, again = rig.run("k2", purpose())
    assert again["ok"] is True and again["unchanged"] is True and again["spec_hash"] == first["spec_hash"]
    assert outcome.receipt is None and rig.destination._read_text() == text and len(rig.store._events(rig.wid)) == events
    # a batch that changes the words, or only what the draft cites for them, is a change
    _, changed = rig.run("k3", purpose("Answer menu questions for café staff, briefly."))
    assert "unchanged" not in changed and changed["spec_hash"] != first["spec_hash"]
    _, evidence = rig.run("k4", {"op": "record_setting", "setting": "tone", "value": "warm", "evidence": said("Help café staff")})
    _, same_value = rig.run("k5", {"op": "record_setting", "setting": "tone", "value": "warm", "evidence": said("answer questions")})
    assert "unchanged" not in same_value, "the evidence moved, so the draft's log changed"


# -- review fixes ----------------------------------------------------------------------------------------------------------------

def test_every_guard_text_is_a_bare_named_reason_never_a_next_step():
    for text in (guards.WARNING, guards.BUDGET_REASON, guards.STOP_REASON, guards.ALREADY, guards.REPEATED):
        for step in ("tell the", "say continue", "finish", "summarise", "stop calling", "until the client"):
            assert step not in text.lower(), (text, step)


def test_a_second_write_that_was_not_applied_says_so_and_what_it_was():
    binding, calls = probe("write_adr", once=lambda action: "write_adr:add")
    call(binding, act("run-x", 1, tool_name="write_adr"))
    body = json.loads(call(binding, act("run-x", 2, tool_name="write_adr")).model_result)
    assert body == {"applied": False, "already_done": True, "reason": "already applied this turn: write_adr; this call was not applied"}


def test_the_warning_is_not_spent_on_a_result_that_cannot_carry_it():
    holders = iter([ToolOutcome.success(model_result=None), ToolOutcome.success(model_result=["x"]), ToolOutcome.success(model_result="done")])
    binding, _ = probe(body=lambda a: next(holders) if a.prepared.call_key[1] in ("call-12", "call-13", "call-14")
                       else ToolOutcome.success(model_result="ok"))
    outcomes = [call(binding, act("run-e", n)) for n in range(1, 15)]
    assert outcomes[11].model_result is None and outcomes[12].model_result == ["x"]
    assert outcomes[13].model_result.endswith("turn_note: 12 tool calls used this turn"), "it waited for a result that could carry it"


def test_over_budget_a_write_without_a_record_is_refused_and_one_with_a_record_still_reaches_its_body():
    known = {"landed-op"}
    binding, calls = probe("record_x", body=lambda a: ToolOutcome.success(model_result="receipt"),
                           replay=lambda action, ctx: action.idempotency_key in known)
    # a write tool: effect WRITE, so the budget rule asks the destination
    write = binding.model_copy(update={"spec": binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT})})
    inner = binding.fn.__wrapped__
    write = guards.guarded(binding.model_copy(update={"fn": inner, "spec": write.spec}), replay=lambda action, ctx: action.idempotency_key in known)
    for n in range(1, 49):
        call(write, act("run-w2", n))
    new = call(write, act("run-w2", 50, op="fresh-op"))
    assert new.kind is OutcomeKind.NO_EFFECT_FAILURE and new.model_result.startswith("tool-call limit")
    landed = call(write, act("run-w2", 51, op="landed-op"))
    assert landed.kind is OutcomeKind.SUCCESS and landed.model_result == "receipt", "a write that landed is answered by its own record"
    # a write tool with no probe is never refused for the budget
    bare = guards.guarded(binding.model_copy(update={"fn": inner, "spec": write.spec}))
    for n in range(1, 50):
        last = call(bare, act("run-w3", n))
    assert last.kind is OutcomeKind.SUCCESS


def test_the_destination_knows_which_operations_it_already_holds(tmp_path):
    store, wid, destination = _store(tmp_path)
    first = _action(destination, "update_briefing", {"text": "Same."}, key="landed")
    assert destination.has_record(first) is False
    destination.execute(first)
    assert destination.has_record(first) is True
    assert destination.has_record(_action(destination, "update_briefing", {"text": "Other."}, key="never-ran")) is False


def test_turn_state_is_keyed_by_run_so_tools_with_and_without_a_principal_share_one_count():
    sessions, _ = probe("search_sessions")
    other, _ = probe("check_spec")
    with_principal = SimpleNamespace(deps=SimpleNamespace(build=SimpleNamespace(principal=SimpleNamespace(tenant_id="t1"))))
    no_principal = SimpleNamespace(deps=SimpleNamespace(search=None))      # search_sessions' deps carry no principal
    for n in range(1, 13):
        asyncio.run((sessions if n % 2 else other).fn(act("run-same", n), no_principal if n % 2 else with_principal))
    assert set(guards._TURNS) == {"run-same"} and guards._TURNS["run-same"].calls == 12
    assert guards._TURNS["run-same"].warned, "the 12th call, whichever tool made it, carried the warning"
    assert not hasattr(guards, "guard_module")


def test_g7_a_failed_report_with_no_item_still_says_why():
    from agentogami.api import SpecReport
    from brain.record_context import compact_report
    shown = json.loads(compact_report(SpecReport(refusals=(), validation=None, composition=None)))
    assert shown["ok"] is False and shown["failing"][0]["rule"] == "validation"


def test_g9_the_card_counts_the_shop_the_web_tool_modules_and_a_knowledge_capability():
    from agentogami.hosts.buildspec_destination import design_summary
    shop = design_summary({"spec": {"capabilities": {"woocommerce": {"base_url": "https://shop"}, "tasks": {}}, "mcp": {}}, "kept_queries": []})
    assert shop["connections"] == ["woocommerce"] and shop["statement"] == "Data sources: none. Connections: woocommerce."
    mixed = design_summary({"spec": {"audience": "internal",   # knowledge (ingest) is internal only
                                     "capabilities": {"web": {}, "knowledge": {}, "retrieval": {"index": "docs"}},
                                     "tools": {"modules": ["client.tools"]}, "mcp": {"crm": {}}}, "kept_queries": []})
    assert mixed["data_sources"] == ["docs (the whole workspace)", "knowledge"]   # Internal, no list
    assert mixed["connections"] == ["client.tools", "crm", "web"]
    assert "none" not in mixed["statement"]

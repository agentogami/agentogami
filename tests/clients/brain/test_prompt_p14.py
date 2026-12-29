"""Pack p14, the lean profile.

These tests run in a process started with AGENTOGAMI_BRAIN_PROMPT=p14 (marker `prompt_p14`; tests/test_brain_prompt_variants.py runs
them there). What they hold:
- the switch: p14 is selected by the variable, runs p13's host changes, and has its own committed agent.yaml; p13 stays the default;
- the tool list: p14 holds exactly p13's tools and names a fixed list to offer (the host narrowing is tests/hosts/test_brain_p14_request.py);
- the prompt's pins: its hash and size, and that it names no tool p14 does not offer;
- the facts block: facts only, no advice and no move; the notes view and the Resume line of the notes file.
Offline: no model, no database."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
import yaml

from brain import kernel, prompt, tool_text
from brain.prompt_p14 import CORE, EXAM_EXAMPLE, FOLDER_EXAMPLES, p14_static

pytestmark = pytest.mark.prompt_p14

REPO = Path(__file__).resolve().parents[3]
BRAIN = REPO / "clients" / "brain"
P14_FILE = BRAIN / "rollback" / "agent.p14.yaml"

# LEAN.md item 5, with test_scaffold (package B: load_agent names the call that runs a staged pure tool's tests) and the client's two
# quality cards (package C: a changed exam's publish_quality_change, a retired case's transition_quality_case)
LEAN_LIST = {"ws_write", "ws_edit", "ws_read", "ws_list", "ws_grep", "ws_glob", "run_code", "test_scaffold", "load_agent",
             "publish_quality_change", "transition_quality_case",
             "try_agent", "brain.build_agent", "run_exam", "read_agent_quality", "record_needs", "record_connection_need",
             "test_connection", "introspect_database", "ingest_document", "get_page_selection", "ingest_pages", "search_knowledge",
             "web_search", "web_fetch", "invoke_skill", "find_plugins",   # The plugin library, read on the fly
             "ask_critic",   # The separate reviewer, a plain tool the designer calls when it wants a second opinion
             "update_checklist"}   # The designer's optional checklist, shown live to the client
# The three tools packages A (try_agent), B (load_agent) and C (run_exam) built are merged into this branch: every name is held.

# The p14 system prompt's pins: change them only with the prompt, on purpose. p13's static text is 9,870 characters.
P14_PROMPT_SHA256 = "0c43a8c053324eebd7cfddbd725bcf667f4142102ce9058e057cb9d8f46070fb"   # (a question without a grade says nothing about the agent; measured 6,919); ... (work at the task's size), (once the final test has opened Go live, recommend it; the batching sentence is out again: a probe showed it changes nothing; measured 6,457); (the folder format: a tool returning the finished text can be marked -> Reply; measured 6,578, under the unchanged limit); (a File argument gets the person's message for pasted data; the Reply words shortened; measured 6,582); (three things are the client's: no risk to accept; Go live when they choose, the final test a report beside it; 's recommendation replaced; the designer says what the test found and proposes fixes the client takes or leaves; measured 6,584, under the unchanged limit); the try asks beyond the brief (a figure beside the main one, one item instead of all, data pasted among words: Issue #185; proved on a replay of the recorded uc09 request, 3 of 6 tries against 0 of 6; measured 6,769); (the folder format: a test with bad input is advice, no longer "a refusal test"); (the client with no sample: build and try on material in their format, say so, ask for a real one later; replayed on the lean Terra stall, 6 of 7 build on written material against 0 of 3) and ("one load and one try: finish it" out; measured 6,729) and (exam.yaml requires grounded: true or false on a question, the example shows it; run_exam explains a missing one itself; measured 6,787)
P14_PROMPT_MAX_CHARS = 6_920   # (6,800 before the sentence about a question without a grade, which the owner approved); the owner, 2026-11-27: a longer prompt is fine when each added sentence earns its place (the try sentence, measured 6,769); (the method text) with (the format says where tables go), measured 5,892; (the
# provider can suspend the account for attack-like text, so tests use a harmless stand-in), measured 6,389; (a tool's File
# argument, input_file, a try's and an exam case's attach; paid for by shorter notes and example lines), measured 6,349
# (checking an agent against attack-like messages is the platform's part, the fact p13's core always had), measured 6,434; the notes line
# says again "You decide." (the owner's point, cut by mistake with 's shortening), measured 6,429; the limit is two thirds of p13's 9,658
# (the owner's "Yes, allow": the platform keeps its own direct probes unsent, a sentence a real sender could write is test data;
# 's and 's prohibition and stand-in sentences replaced by that fact), measured 6,083


def test_p14_is_selected_by_the_variable_and_runs_p13s_host_changes():
    assert tool_text.PROMPT == kernel.PROMPT_VERSION == "p14"
    assert tool_text.at_p14() and tool_text.at_p13(), "p14 keeps p13's host changes"
    assert tool_text.DEFAULT_BRAIN_PROMPT == "p13" and tool_text.brain_prompt_version({}) == "p13"
    assert tool_text.prompt_drift("v0-p14-scaffold1") is None
    assert tool_text.prompt_drift("v0-p13-scaffold1").startswith("selects p14, but the brain's agent.yaml was written for p13")


def test_the_committed_p14_file_is_current_and_the_shipped_file_stays_p13():
    import importlib.util
    spec = importlib.util.spec_from_file_location("brain_client_writer", REPO / "tests" / "kernel" / "compose" / "brain_client_writer.py")
    writer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(writer)
    assert writer.check(P14_FILE) == [], f"regenerate: AGENTOGAMI_BRAIN_PROMPT=p14 python {writer.REGENERATE} --out {P14_FILE}"
    held = yaml.safe_load(P14_FILE.read_text(encoding="utf-8"))
    assert held["version"] == "v0-p14-scaffold1" and held["instructions"] == p14_static()
    assert [entry["path"] for entry in held["skills"]] == [f"skills/{name}" for name in kernel.P14_PLAYBOOKS], "the advice cards"
    assert all(name.startswith("advice/") for name in kernel.P14_PLAYBOOKS) and held["skill_search"] is False
    assert yaml.safe_load((BRAIN / "agent.yaml").read_text(encoding="utf-8"))["version"] == "v0-p13-scaffold1"


def test_p14_holds_p13s_tools_and_offers_the_lean_list():
    from agentogami.testing.brain_census import classes_for
    assert set(tool_text.P14_TOOLS) == LEAN_LIST and len(tool_text.P14_TOOLS) == len(LEAN_LIST)
    assert tool_text.P14_SPILL_READERS == ("read_artifact", "search_artifact")
    held = classes_for("p14")
    own = {"load_agent", "try_agent", "run_exam", "find_plugins"}
    assert {name: row for name, row in held.items() if name not in own} == classes_for("p13"), (
        "p14 holds what p13 holds and its own tools; it offers fewer")
    assert {name: held[name] for name in own} == {"load_agent": ("write_idempotent", "never"),
                                                   "try_agent": ("write_reconcilable", "never"),
                                                   "run_exam": ("write_idempotent", "never"),
                                                   "find_plugins": ("read", "never")}
    assert set(tool_text.P14_TOOLS) <= set(held), sorted(set(tool_text.P14_TOOLS) - set(held))
    assert set(tool_text.P14_EXAM_STEPS) <= set(held) and not set(tool_text.P14_EXAM_STEPS) & set(tool_text.P14_TOOLS)
    assert set(tool_text.P14_SPILL_READERS) <= set(held)


def test_the_p14_prompt_is_pinned_by_hash_and_size():
    text = kernel.static_prompt_for("p14")
    assert text == p14_static() == prompt.render_static_prompt(prompt_version="p14", tools=[]), "fixed text: no tool list, no turn"
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == P14_PROMPT_SHA256, hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert len(text) <= P14_PROMPT_MAX_CHARS, len(text)
    # Under two thirds of p13's static text, the two slots included (p13's own text shrank by 's method paragraph); the
    # owner, 2026-11-27, allows a longer prompt when it makes the work faster or better: under 70 percent, so it stays the lean pack
    assert len(text) * 10 < len(kernel.static_prompt_for("p13")) * 7, "under 70 percent of p13's static text"
    assert FOLDER_EXAMPLES in text and EXAM_EXAMPLE.rstrip("\n") in text and text.startswith(CORE)


def test_the_p14_prompt_names_no_tool_p14_does_not_offer():
    """A prompt that names a hidden tool sends the model to a call dispatch refuses."""
    from agentogami.testing.brain_census import classes_for
    text = p14_static()
    hidden = set(classes_for("p14")) - set(tool_text.P14_TOOLS) - set(tool_text.P14_SPILL_READERS)
    named = {name for name in hidden if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", text)}
    assert not named, sorted(named)
    for name in ("load_agent", "try_agent", "run_exam", "brain.build_agent", "record_needs", "run_code", "record_connection_need",
                 "read_agent_quality"):
        assert name in text, name
    # A method, the four things only the client does, the notes structure offered, and the reference formats
    for words in ("# How to work", "entering a credential", "approving the build", "going live", "may go live when they choose",
                  "never a condition", "built and being improved", "propose fixes they take or leave",
                  "BUSINESS.md", "INTENT.md", "PLAN.md", "PROGRESS.md", "You decide.", "# Facts and untrusted content",
                  "# Reference: the formats of your tools"):
        assert words in text, words
    assert "playbook" not in text, "no line sends the designer to a playbook before it writes"
    # the try asks beyond the brief (Issue #185: the designer's own test shared its blind spots); a replay of the recorded uc09
    # request that composes the first try: a figure beside the report in 3 of 6 tries, against 0 of 6 without this sentence
    assert ("with what their people will ask beyond the brief (a figure beside the main one, one item instead of all, the data "
            "pasted among their words): that is where an agent refuses or misreads.") in text
    # The final test is a report; nothing says it opens Go live or that a risk must be accepted first
    for words in ("accepting a risk", "opened Go live", "recommend going live"):
        assert words not in text, words


def test_the_offered_brain_tools_texts_name_no_tool_p14_does_not_offer():
    from agentogami.testing.brain_census import classes_for
    hidden = set(classes_for("p14")) - set(tool_text.P14_TOOLS) - set(tool_text.P14_SPILL_READERS)
    for value in vars(kernel).values():
        spec = getattr(value, "spec", None)
        if spec is None or spec.name not in tool_text.P14_TOOLS:
            continue
        doc = value.fn.__doc__ or ""
        named = {name for name in hidden if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", doc)}
        assert not named, (spec.name, sorted(named))


def _report(**facts):
    from brain.phases import BuildFact, DesignFact, PhaseFacts, SelfTestFact, evaluate
    return evaluate(PhaseFacts(**facts)) if facts else evaluate(PhaseFacts(
        purpose="p1", purpose_confirmed=True, design=DesignFact("typed", "d" * 64, "p1"), build=BuildFact("s" * 64, "d" * 64),
        selftest=SelfTestFact("s" * 64, complete=True, safety=True), approved_hash="s" * 64, gates_eligible=False))


EVALUATION = {"evaluation_id": "1a2b3c4d5e6f7a8b", "phase": "completed", "build_number": 2,
              "totals": {"passed": 7, "failed": 2, "undecided": 0, "no_result": 0, "of": 9},
              "not_passing": [("Online drop", "said £4,307, the export holds £4,370"), ("profit", "gave a profit figure")],
              "go_live": {"met": False, "missed": ["overall"], "acceptable": True}}
ADVICE = ("Next:", "Not now", "Run the self-test", "run it again", "It cannot pass", "publish_quality_change", "eval_run",
          "fix them", "Ask the designer", "you approve", "Tell the designer")


def test_the_facts_block_states_what_the_host_knows_and_no_advice():
    from brain.phases import render_facts_block
    text = render_facts_block(_report(), committed=(2, "c" * 64), evaluation=EVALUATION,
                              cost={"left": 1_400_000, "of": 2_000_000, "currency": "USD"}, raised=1, open_needs=("S3",),
                              serves_agents=True)
    assert "Phase: Go live, open: not live yet; only the client's Go live click puts it live." in text, text   
    assert "Purpose confirmed by the client." in text
    assert f"Committed build: v2 (spec sha256 {'c' * 16})." in text
    assert ("Last exam: evaluation 1a2b3c4d5e6f7a8b of build v2, completed; 7 of 9 passed, 2 failed. Not passing: "
            '"Online drop": said £4,307, the export holds £4,370; "profit": gave a profit figure. Test gates: not met (overall '
            "missed; a report, Go live stays the client's choice).") in text, text
    assert "Exam spend for this build: $0.60 of $2.00." in text
    assert "Needs of live data or actions that name no tool yet: S3." in text and "Go live on this server: chat page and API." in text
    for words in ADVICE:
        assert words not in text, words
    empty = render_facts_block(_report(purpose="p1"))
    assert "Committed build: none yet." in empty and "Purpose: awaiting the client's confirmation." in empty
    for words in ADVICE:
        assert words not in empty, words


def test_the_notes_view_quotes_plan_and_progress_and_names_the_other_files():
    """The notes are whatever files the designer keeps under work/notes/ (a structure of four is offered,
    none is required). The view quotes PLAN.md and PROGRESS.md when they exist, names every other notes file with its size, and
    says nothing of a file that was not written."""
    from brain.project_record import VIEW_CAP, WORK_NOTES_NONE, work_notes_view
    assert work_notes_view(None, VIEW_CAP) == WORK_NOTES_NONE == work_notes_view({}, VIEW_CAP)
    view = work_notes_view({"BUSINESS.md": "a bakery\nthree shops\nwholesale", "PLAN.md": "pin the price list\nNext: build it now",
                            "PROGRESS.md": "tried the export: totals match"}, VIEW_CAP)
    lines = view.splitlines()
    assert "BUSINESS.md: 3 lines, not quoted here." in lines, lines
    assert "INTENT" not in view, "a file that was not written is not mentioned"
    assert lines[lines.index("PLAN.md:") + 1:lines.index("PLAN.md:") + 3] == ["| pin the price list", "| Next: build it now"], lines
    assert lines[lines.index("PROGRESS.md:") + 1] == "| tried the export: totals match", lines
    assert "a bakery" not in view, "BUSINESS.md is named, not quoted"
    one = work_notes_view({"NOTES.md": "just a line"}, VIEW_CAP).splitlines()
    assert one[1:] == ["NOTES.md: 1 line, not quoted here."], one
    assert "PLAN" not in "\n".join(one) and "PROGRESS" not in "\n".join(one)


def test_the_notes_view_keeps_the_newest_progress_within_the_budget():
    from brain.project_record import work_notes_view
    progress = "\n".join(f"step {n} done" for n in range(400))
    view = work_notes_view({"PLAN.md": "p" * 3_000, "PROGRESS.md": progress}, 1_000)
    assert len(view) <= 1_000, len(view)
    assert view.rstrip().endswith("| step 399 done"), view[-200:]
    assert "| step 0 done" not in view and "PROGRESS.md (its newest lines):" in view, view
    assert "ws_read the file for the rest]" in view, "the plan's cut is said"


def test_the_resume_block_names_the_notes_file_and_asks_for_no_stamp():
    from brain.resume import ResumeFacts, render_resume
    from agentogami.kernel.events.estimate import estimate_tokens_rough
    line = ("Your notes in work/notes/: BUSINESS.md 4 lines, PLAN.md 6 lines, PROGRESS.md 2 lines; PLAN.md and PROGRESS.md are quoted "
            "in the Project notes block.")
    block = render_resume(ResumeFacts(why="compaction", notes=line), measure=estimate_tokens_rough, clean=lambda text: text)
    assert line in block and "Record stamp" not in block


def test_the_critic_is_a_plain_tool_the_designer_may_call_with_the_task_the_facts_name():
    """Ask_critic is offered in p14 as a tool, never a stage: its text says what it is for
    and where its two arguments come from (the facts block's improvement task and the exam's evaluation id), and names no tool p14
    does not offer (`test_the_offered_brain_tools_texts_name_no_tool_p14_does_not_offer`)."""
    from brain.phases import render_facts_block
    assert "ask_critic" in tool_text.P14_TOOLS
    doc = kernel.ask_critic.fn.__doc__
    assert doc == tool_text.P14_DESCRIPTIONS["ask_critic"]
    for words in ("second opinion", "Improvement task", "evaluation_id", "untrusted"):
        assert words in doc, words
    text = render_facts_block(_report(), committed=(2, "c" * 64), evaluation=EVALUATION, improvement=("task_9", 0, 3))
    assert "Improvement task: task_9; rounds used 0 of 3." in text


def test_run_exam_offers_the_depth_and_says_when_each_is_worth_it():
    """The final test's depth is the designer's choice; the tool says what each costs and when the full one pays."""
    schema = kernel.run_exam.spec.input_model.model_json_schema()
    assert set(schema["properties"]) == {"depth"} and schema["properties"]["depth"]["default"] == "full"
    assert "writes, sends or serves the public" in schema["properties"]["depth"]["description"]
    assert "once" in kernel.run_exam.fn.__doc__ and "try_agent" in kernel.run_exam.fn.__doc__

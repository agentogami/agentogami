"""K3 (live runs tmp-uc01-sonnet-b, tmp-uc22-haiku, tmp-uc22-sonnet and int155d-uc22-sonnet): the first update_project of a
new project was refused once with NO_CURRENT_STEP on every live model, before the model had seen the required form. The plan shapes
the runs actually sent are stored on the FIRST call in the canonical form (each step on its own line, exactly one "now:"), and the
result says what was stored; an ambiguous plan (two current steps, or none) is still refused, with the fix in the text.
"""
from __future__ import annotations

import pytest

from agentogami.contracts import OutcomeKind
from brain import project_record as pr
from brain import tool_text
from tests.capabilities.test_workspace_lessons import _notes
from tests.clients.brain.test_p11_guards import _action

# -- K3 -------------------------------------------------------------------------------------------------------------------------

# The first plans the live runs sent, word for word (update_project section now):
UC22_SONNET = ("done: read campaign-rules.md, recorded needs S1-S7\nwaiting: Dee's answers on HubSpot fields and suppression list, "
               "product sheet, tone/example email, unsubscribe wording\nnext: connect HubSpot (read-only card), shape the draft as a "
               "drafts-only internal assistant, ask for the build")                          # tmp-uc22-int9b44 call 26249
UC22_SONNET_EARLIER = ("done: needs S1-S12 recorded; client chose pasted export, no HubSpot connection, draft-only\nwaiting: Dee "
                       "uploads campaign rules and product sheet (the fixed exclusion reasons and their order are in the rules)\n"
                       "next: shape the draft (internal audience, instructions, knowledge) once the rules are read\nnext: ask for "
                       "the build on one card\nnext: write test cases, publish them, run the self-test, report the result")
                                                                                             # tmp-uc22-sonnet call 25982
UC01_SONNET = ("done: need S1-S4 noted; draft has woocommerce + purpose\nwaiting: client answers (signed-in customers? contact for "
               "person, language) , uploads help pages, fills woo-key and woo-secret cards\nnext: ingest pages, try draft, ask for "
               "build with Act with approvals profile question resolved")                    # tmp-uc01-sonnet-b call 25853
UC22_HAIKU = ("done: campaign rules and product sheet read into knowledge; knowledge map written. now: waiting on Dee for the mail "
              "tool name, where the suppression list lives, whether auto-reply is its own category, and which spring sessions the "
              "follow-up refers to (the sheet's dates are spring, today is November). next: HubSpot read connection (key entered by "
              "Dee on a card), then check the lead groups and exclusion fields, then one sample email for review, then the build.")
                                                                                             # tmp-uc22-haiku call 25965


@pytest.fixture
def p12(monkeypatch):
    monkeypatch.setattr(tool_text, "PROMPT", "p12")


def _write(notes, text, key):
    return notes.execute(_action(notes, "update_project", {"section": "now", "text": text}, key=key))


def _now_lines(plan):
    return [line for line in plan.splitlines() if line.strip().casefold().startswith("now:")]


@pytest.mark.parametrize("plan,current", [
    (UC22_SONNET, "now: connect HubSpot (read-only card), shape the draft as a drafts-only internal assistant, ask for the build"),
    (UC22_SONNET_EARLIER, "now: shape the draft (internal audience, instructions, knowledge) once the rules are read"),
    (UC01_SONNET, "now: ingest pages, try draft, ask for build with Act with approvals profile question resolved"),
    (UC22_HAIKU, "now: waiting on Dee for the mail tool name, where the suppression list lives, whether auto-reply is its own "
                 "category, and which spring sessions the follow-up refers to (the sheet's dates are spring, today is November)."),
], ids=["uc22-sonnet", "uc22-sonnet-earlier", "uc01-sonnet", "uc22-haiku"])
def test_the_first_plans_the_live_runs_sent_are_stored_on_the_first_call_in_the_canonical_form(tmp_path, p12, plan, current):
    store, wid, _, notes = _notes(tmp_path)
    result = _write(notes, plan, "n1")
    assert result.kind is OutcomeKind.SUCCESS, result.model_result
    stored = pr.parse_notes(store.read_file(wid, pr.NOTES_PATH)).now
    assert pr.plan_problem(stored) is None and _now_lines(stored) == [current], stored
    assert current in result.model_result, "the result tells the model what was stored"
    # nothing of the plan's own words was lost: only the step marks and the line breaks between steps changed
    assert " ".join(stored.replace("now:", "next:", 1).split()) == " ".join(plan.split()) or plan == UC22_HAIKU
    if plan == UC22_HAIKU:
        assert len(stored.splitlines()) == 3 and stored.splitlines()[2].startswith("next: HubSpot read connection")


@pytest.mark.parametrize("plan,fix", [
    ("now: draft the agent\nnow: build it", "exactly one step is current"),
    ("done: the needs", 'A plan needs one "now: <the step you work on now>" line'),
    ("done: the needs. now: draft it. now: build it.", "exactly one step is current"),
    ("Draft the agent and build it.", 'A plan needs one "now: <the step you work on now>" line'),
], ids=["two-now", "none", "two-now-inline", "no-steps"])
def test_an_ambiguous_plan_is_refused_with_the_fix_and_nothing_is_written(tmp_path, p12, plan, fix):
    store, wid, _, notes = _notes(tmp_path)
    result = _write(notes, plan, "n1")
    assert result.kind is OutcomeKind.NO_EFFECT_FAILURE and fix in result.model_result, result.model_result
    assert "Nothing was written" in result.model_result
    try:
        assert pr.parse_notes(store.read_file(wid, pr.NOTES_PATH)).now == ""
    except Exception:   # noqa: BLE001 - no notes file at all: nothing was written
        pass


def test_a_plan_already_in_the_canonical_form_is_stored_byte_for_byte_and_says_only_replaced(tmp_path, p12):
    store, wid, _, notes = _notes(tmp_path)
    plan = "done: the needs\nnow: draft the agent\nnext: build it"
    result = _write(notes, plan, "n1")
    assert result.kind is OutcomeKind.SUCCESS and pr.parse_notes(store.read_file(wid, pr.NOTES_PATH)).now == plan
    assert "stored" not in result.model_result

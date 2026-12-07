"""The designer's optional checklist, `update_checklist`.

"Give the brain an optional checklist tool, like Claude Code's to-do list. The brain decides when to use it (never for simple asks), and
Studio shows it live in the agent's conversation. No required steps, no new rules." The tool's whole state is its call: each call carries
the full list and replaces the one shown before, so the conversation's own stored history is where it lives (no table, no file, no
writer). It is the designer's working note, never machine truth (AGENTS.md invariant 2): it writes nothing and grants nothing.
"""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentogami.testing.db import run_async
from brain import checklist_tool, kernel as brain_kernel, tool_text
from brain.checklist_tool import MAX_ITEMS, MAX_TEXT, UpdateChecklistArgs


def _call(args):
    """Dispatch's prepared call as the body reads it (`model_dump(mode='json')`, as find_plugins does)."""
    return SimpleNamespace(prepared=SimpleNamespace(model_dump=lambda mode: {"args": args}))


def test_a_call_carries_the_whole_list_in_order_with_three_states():
    items = [{"text": "Reading your 17 pages", "status": "done"}, {"text": "Writing the report tool", "status": "in_progress"},
             {"text": "Trying it on your sample", "status": "pending"}]
    args = UpdateChecklistArgs.model_validate({"items": items})
    assert [item.model_dump() for item in args.items] == items
    assert UpdateChecklistArgs.model_validate({"items": []}).items == [], "an empty list clears the checklist"


@pytest.mark.parametrize("bad", [
    {"items": [{"text": "Read", "status": "completed"}]},        # the three states only
    {"items": [{"text": "Read", "status": "done", "id": "1"}]},  # nothing else on an item
    {"items": [{"text": "   ", "status": "pending"}]},           # an item says something
    {"items": [{"text": "x" * (MAX_TEXT + 1), "status": "pending"}]},
    {"items": [{"text": "step", "status": "pending"}] * (MAX_ITEMS + 1)},
    {"items": [], "merge": True},                                # no merge mode: a call always replaces the list
    {},
])
def test_a_malformed_list_is_refused_by_input_validation(bad):
    with pytest.raises(ValidationError):
        UpdateChecklistArgs.model_validate(bad)


def test_the_tool_answers_with_the_count_and_records_nothing_but_its_call():
    items = [{"text": "Reading your 17 pages", "status": "done"}, {"text": "Writing the report tool", "status": "in_progress"}]
    outcome = run_async(checklist_tool.update_checklist.fn(_call({"items": items}), SimpleNamespace(deps=object())))
    assert outcome.kind.value == "success"
    assert outcome.model_result == checklist_tool.shown_text(items) == "Checklist shown to the client: 1 of 2 done."
    assert checklist_tool.shown_text([]) == "Checklist cleared."


def test_the_tool_is_a_read_that_is_never_asked_and_explains_itself_in_three_sentences():
    """Invariant 2: no write effect, so nothing it says can set a gate, a build, a test or an approval; no card asks for it."""
    spec = checklist_tool.update_checklist.spec
    assert (spec.name, spec.effect.value) == ("update_checklist", "read")
    assert spec.approval == checklist_tool.NEVER and set(spec.scopes) == {"tools.read"}
    assert spec.input_model is UpdateChecklistArgs
    text = checklist_tool.update_checklist.fn.__doc__
    assert text == checklist_tool.DESCRIPTION
    assert "optional" in text.lower() and "simple ask needs none" in text.lower()
    assert text.count(". ") + 1 <= 3,"a short description: what it is for, that it is optional, that a simple ask needs none"


def test_both_brains_offer_it():
    """p13 (the default) registers every tool of the module; p14 offers its fixed list, which names it; p13l offers p13's core."""
    assert "update_checklist" in brain_kernel.brain_tool_names()
    assert "update_checklist" in tool_text.P14_TOOLS
    assert "update_checklist" in brain_kernel.P13L_CORE


def test_no_prompt_text_orders_its_use():
    """The tool's description is the only new text: neither brain prompt names the tool (no rule, no required step)."""
    for version in ("p13", "p14"):
        assert "update_checklist" not in brain_kernel.static_prompt_for(version), version
        assert "checklist" not in brain_kernel.static_prompt_for(version).lower(), version


def test_the_shown_list_is_read_back_only_from_a_call_whose_answer_is_the_tools_own():
    items = [{"text": "Reading your pages", "status": "done"}]
    assert checklist_tool.shown_items({"items": items}, None) == items, "a call still running shows its list"
    assert checklist_tool.shown_items(json.dumps({"items": items}), checklist_tool.shown_text(items)) == items
    assert checklist_tool.shown_items({"items": items}, "tool-call limit for this turn reached") is None, "a refused call shows nothing"
    assert checklist_tool.shown_items({"items": [{"text": "x", "status": "approved"}]}, None) is None
    assert checklist_tool.shown_items("not json", None) is None

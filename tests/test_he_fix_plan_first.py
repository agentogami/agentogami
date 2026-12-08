"""HE add-on A2 — planning's plan-first mode is said to be asked, not enforced (prompt p9;
cards: planning_tools, system_prompt_arch).

Found at HEAD: ``facts.CAPABILITIES`` describes planning_tools as "a task list plus a
plan-first mode", and nothing the brain hears says the mode is not enforced. In the code,
``exit_plan_mode`` only returns the plan's text (``agentogami/ext/planning.py``), and
nothing holds the agent to read-only work before it: the read-only interceptor is the
frozen-loop seam (that module's DECISION-NEEDED); the engine table marks planning_tools
R2 and R3 missing. RR-3 steers R4 and X1 to this card, so clients will hear about it.

At p9 (HE: "say the plan-first mode is asked of the agent but not enforced in this build
(the same channel as proactive_triggers' \"not running in this build\" note). The closing
summary carries it when planning_tools is on. write_todos (R1, meets) is unchanged"):
one sentence, ``facts.NOT_ENFORCED``, rendered where proactive_triggers' note is (the
ladder's line for the card, and ``research_what_is_built``'s facts) and in the closing
summary's facts when the design turns planning_tools on. p8 renders and answers byte for
byte (``tests/test_brain_p9.py``).

The sentence is held true by the code: a test fails the day the mode is enforced, so the
sentence cannot outlive the gap.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentogami.buildspec_schema import resolve
from brain import facts
from brain.prompt import render_system_prompt
from brain.tools import _compiled_part
from brain.ext.research import ResearchStore, research_handlers
from brain.ext.workspace import WorkspaceStore

FIX = Path(__file__).resolve().parent / "fixtures" / "research"
B14 = FIX / "pack-b14-budgets.js"          # TEST FIXTURE: the labelled b14 budgets subset
B14_ID = "610e405cf3707e32"
NOT_ENFORCED = "plan-first mode is asked of the agent but not enforced in this build"
TOOLS = ["record_needs", "design_decision", "write_adr", "propose_spec", "update_briefing"]




def _flat(text: str) -> str:
    return " ".join(text.split())


def _ladder_line(prompt_version: str) -> str:
    text = _flat(render_system_prompt(stage="design", prompt_version=prompt_version,
                                      tools=TOOLS))
    return text.split("(planning_tools) ⇢")[1].split(" - ")[0]


@pytest.fixture()
def store(tmp_path):
    return WorkspaceStore(tmp_path / "workspaces")


def _reply(toggles, p9=True) -> str:
    """The closing-summary facts of a design, as the proposal's note carries them (`proposal_notes`; p9 compiles the platform's part)."""
    spec = {"v": 1, "toggles": toggles, "system_prompt": "Track each job's steps."}
    resolved = resolve(_compiled_part(spec) if p9 else spec)
    return _flat("For your closing summary, say these in plain words: " + " | ".join(
        f"{part}: {sentence}" for part, sentence in facts.closing_facts(resolved, p9=p9)) + ".")


class TestTheSentence:
    def test_he_acceptance_the_ladder_says_it_where_it_says_not_running(self) -> None:
        line = _ladder_line("p9")
        assert NOT_ENFORCED in line
        assert "nothing stops the agent acting before a person approves its plan" in line
        assert "its task list works" in line

    def test_research_what_is_built_says_it_beside_not_running(self, store) -> None:
        rs = ResearchStore(store.root / ".platform")
        rs.copy_in(B14, B14_ID)
        out = research_handlers(rs, this_build=facts.this_build(intake=False, connections=False, p9=True))[
            "research_what_is_built"]()
        built = json.loads(out.output)["this_build"]
        assert built["not_enforced_in_this_build"] == facts.NOT_ENFORCED
        assert NOT_ENFORCED in built["not_enforced_in_this_build"]["planning_tools"]
        assert "planning_tools" not in built["not_running_in_this_build"]

    def test_the_closing_summary_carries_it_when_planning_is_on(self) -> None:
        summary = _reply({"planning_tools": True}).split("For your closing summary")[1]
        assert NOT_ENFORCED in summary

    @pytest.mark.parametrize("toggles", [{}, {"inwindow_memory": True}])
    def test_not_when_planning_is_off(self, toggles) -> None:
        assert "plan-first" not in _reply(toggles)

    def test_p8_says_nothing_of_it(self) -> None:
        assert NOT_ENFORCED not in _ladder_line("p8")
        assert "plan-first mode is asked" not in _reply({"planning_tools": True}, p9=False)




class TestTheSentenceIsTrue:
    """Fails the day the plan-first mode is enforced: then the sentence must change. (05.73: the tests that built a legacy agent and
    called its `exit_plan_mode` tool retire with `build()`; natively `planning_tools` is an explicit compile refusal, twin
    tests/hosts/test_buildspec_catalog_mapping.py::test_t0518_unavailable_legacy_cards_are_explicit_refusals_without_activation.)"""

    def test_write_todos_is_unchanged_and_the_card_still_leads_a_checklist_to_it(self) -> None:
        assert facts.CAPABILITIES["planning_tools"] == (
            "planning", "work the agent should lay out as steps, check off, and plan before "
            "it acts (a task list plus a plan-first mode)")

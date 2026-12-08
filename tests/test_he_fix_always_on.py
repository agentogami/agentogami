"""HE add-on A1 — the closing summary's "Always on" says what the approval step gates
(prompt p9; cards: hitl, system_prompt_arch).

Found at HEAD: ``facts.closing_facts`` tells every client "before any tool that can change
or delete something runs, a person must say yes". The default ``ApprovalPolicy``
(``agentogami/hitl.py``, the one ``build()`` wires; ``gate_all_side_effects`` False) gates
only the names in ``config.ALWAYS_GATED_TOOLS`` (retired in 05.74; ``facts.GATED_WORDS`` now holds the gated names) and tools marked destructive, so
``remember``, ``write_todos``, ``exit_plan_mode`` and ``save_skill_draft`` run with no yes.
Today that is the agent's own state; the day a side-effecting tool reaches ``build()``
ungated, the sentence would promise a yes that never comes.

At p9 (HE: "Deleting, running commands, payments and deployments need a person's yes, and
with no one to ask they do not run. The agent's own notes (memory, task list) are saved
without asking. Derive the gated part from ALWAYS_GATED_TOOLS plus the destructive
annotations"): the gated words are ``facts.GATED_WORDS``, held to exactly the always-gated
names and the destructive tools ``build()`` makes; the notes are ``facts.OWN_NOTES``, named
when the spec's cards bring them. ``apply_patch`` is always gated too, so it is said
("patching files"). The guard: ``build()`` with every buildable card on, and each tool is
read-only, gated by the default policy and said in the gated clause, or named in the notes
clause; ``exit_plan_mode`` (it writes nothing) is named by A2's plan-first sentence, and a
helper (``spawn``, ``fanout``) runs its listed tools under the same approval step, so it is
covered when they are. A new ungated tool that changes something fails the guard until it
is gated or named. p8 answers byte for byte (``tests/test_brain_p9.py``).
"""

from __future__ import annotations

import re

import pytest

from agentogami.buildspec_schema import built_status, resolve
from brain import facts

GATED = ("deleting, running commands, patching files, payments and deployments need a "
         "person's yes, and with no one to ask they do not run")
NOTES = re.compile(r"the agent's own notes \(([^)]*)\) are saved without asking")






def _always_on(resolved, p9=True) -> str:
    return dict(facts.closing_facts(resolved, p9=p9))["Always on"]






def _full(root) -> dict:
    """Every card this engine builds on, with the paths, sandbox, store and helper that make
    each give its tools (a design cannot set these; a local design confirmed through the
    files API can). The helper is given every tool that changes something."""
    skills = root / "skills"
    (skills / "user").mkdir(parents=True)
    status = built_status()
    helper = [{"name": "checker", "description": "checks totals", "system_prompt": "Check.",
               "tools": ["recall", "remember", "forget", "write_todos", "exec"]}]
    return {"v": 1, "toggles": {c: True for c in status["built"] + status["host_managed"]},
            "sandbox": {"tier": "container"}, "memory_path": str(root / "memory.jsonl"),
            "store_path": str(root / "transcript.jsonl"),
            "skills_roots": [str(skills)], "skills_self_authoring": True,
            "skills_user_root": str(skills / "user"), "subagents": helper}


# --------------------------------------------------------------------------- #
# 1. The sentence
# --------------------------------------------------------------------------- #

class TestTheSentence:
    def test_he_acceptance_it_says_what_is_gated_and_what_is_saved_without_asking(
            self) -> None:
        line = _always_on(resolve({"v": 1, "toggles": {"external_memory": True,
                                                      "planning_tools": True}}))
        assert line == (f"{GATED}; the agent's own notes (memory and task list) are saved "
                        "without asking; every run stops at its spending cap ($5.00 a run)")

    @pytest.mark.parametrize("toggles, notes", [
        ({"external_memory": True}, "memory"),
        ({"inwindow_memory": True}, "task list"),
        ({"planning_tools": True}, "task list"),
    ])
    def test_the_notes_are_those_the_cards_bring(self, toggles, notes) -> None:
        assert NOTES.search(_always_on(resolve({"v": 1, "toggles": toggles}))).group(1) == notes

    def test_skill_drafts_are_named_when_the_spec_lets_the_agent_write_them(
            self, tmp_path) -> None:
        line = _always_on(resolve(_full(tmp_path)))
        assert NOTES.search(line).group(1) == "memory, task list and skill drafts"

    def test_with_no_notes_it_names_none(self) -> None:
        line = _always_on(resolve({"v": 1, "toggles": {}}))
        assert line == f"{GATED}; every run stops at its spending cap ($5.00 a run)"


    def test_p8_keeps_its_sentence(self) -> None:
        line = _always_on(resolve({"v": 1, "toggles": {"external_memory": True}}), p9=False)
        assert line == ("before any tool that can change or delete something runs, a person "
                        "must say yes, and with no one to ask it does not run; every run "
                        "stops at its spending cap ($5.00 a run)")


# --------------------------------------------------------------------------- #
# 2. The guard: no tool that changes something goes unsaid
# (the `build()`-based guard retired in 05.73 with the dry build; the kernel's approval policy and the effect classes now decide
# what is gated, tests/kernel/policy/ and tests/kernel/dispatch/)
# --------------------------------------------------------------------------- #


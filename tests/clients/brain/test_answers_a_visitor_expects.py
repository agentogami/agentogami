"""The Brain's method for an agent that answers from a client's system: a saved question is written for the answer a visitor expects, and
the built agent answers a question's one usual meaning at once. Both live in the playbooks the Brain opens for that work, in every prompt
it can run with. They are a method: no product, shop or stock case. Offline: the playbooks' own text, as the loader reads it."""
from __future__ import annotations

import re

import pytest

from agentogami.capabilities.skills.loader import discover_skills
from brain import kernel


def _playbook(name: str) -> str:
    raw = (kernel.BRAIN_CLIENT / "skills" / name / "SKILL.md").read_bytes()
    (skill,) = discover_skills(((raw, True),))
    return " ".join(skill.body.split())


@pytest.mark.parametrize(("name", "said"), [
    ("named-queries", (
        "Before you write a query for visitors, think of the answer a normal visitor expects",
        "what else the tables say about the same thing (its state, other names)",
        "something the client no longer offers comes back with a column that says so, never as unknown or current",
        "where people ask how many, the amount, not a yes/no")),
    ("advice/agent-over-a-database", (
        "the answer a normal visitor expects", "something no longer offered comes back saying so")),
])
def test_a_saved_question_is_written_for_the_answer_a_visitor_expects(name, said):
    text = _playbook(name)
    for part in said:
        assert part in text, part


@pytest.mark.parametrize(("name", "said"), [
    ("designing-agent-instructions", (
        "A question with one usual meaning: answer that meaning at once and add one line about the other reading",
        "Ask back only when the answer depends on something only the person knows (which branch, which order)")),
    ("advice/designing-agent-instructions", (
        "one usual meaning", "one line about the other reading", "only the person knows")),
])
def test_the_built_agent_answers_the_usual_meaning_at_once(name, said):
    text = _playbook(name)
    for part in said:
        assert part in text, part


def test_every_prompt_the_brain_can_run_with_opens_one_of_them():
    for prompt in ("p11", "p12", "p13", "p14"):
        held = set(kernel.playbooks_for(prompt))
        assert held & {"named-queries", "advice/agent-over-a-database"}, prompt
        assert held & {"designing-agent-instructions", "advice/designing-agent-instructions"}, prompt


def test_the_method_names_no_single_case():
    for name in ("named-queries", "advice/agent-over-a-database", "designing-agent-instructions", "advice/designing-agent-instructions"):
        assert not re.search(r"\b(in stock|out of stock|discontinued|online or in)\b", _playbook(name), re.IGNORECASE), name

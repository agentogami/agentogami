"""What the brain must know on its first turn, before any playbook loads.

- Defect 2: at turn 7 the brain proposed an instruction-injection test case in chat; the rule that the platform owns such checks
  lived only in the test-an-agent playbook, which loads at staging (invoke_skill). no attack-style or planted-instruction
  text is sent to a model provider by default. The p12 core, which every request carries, now says it.
- Defect 1: the brain had no way to read its own workspace id. At p12 the platform's facts block names it, from the run's own
  workspace (the host passes it; never a value from the model).
Offline: no model, no database."""
from __future__ import annotations

from pathlib import Path

import yaml

from brain import kernel, prompt
from brain import project_record as pr

BRAIN = Path(__file__).resolve().parents[3] / "clients" / "brain"
LINE = ("Attack tests are the platform's job: never write, quote or propose an attack-style or injected-instruction case or "
        "phrase; if asked, say so.")


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_p12_first_request_says_attack_cases_are_the_platforms_whatever_tools_are_offered():
    assert LINE in _flat(prompt.render_static_prompt(prompt_version="p12", tools=kernel.prompt_tool_names()))
    assert LINE in _flat(prompt.render_static_prompt(prompt_version="p12", tools=[])), "the line names no tool, so it is never dropped"
    # P12 is the rollback and keeps the line; the shipped p13 states the fact instead
    shipped = yaml.safe_load((BRAIN / "agent.yaml").read_text(encoding="utf-8"))["instructions"]
    assert LINE not in _flat(shipped) and "text a real sender could write (a mail, a page, a record) is ordinary test data" in _flat(shipped)


def test_the_p11_rollback_is_left_as_it_was():
    # p11's core is its own source (prompt.py's p11 sections), byte for byte what it was (test_prompt_p11.py); does not touch it
    assert "Attack tests" not in prompt.render_static_prompt(prompt_version="p11", tools=kernel.prompt_tool_names())


def test_the_platform_facts_name_the_runs_own_workspace_id_only_when_the_host_gives_it():
    facts = pr.ProjectFacts(name="Café")
    shown, _ = pr.model_view(facts, pr.Notes(), workspace_id="ws_0123456789ab")
    assert shown.splitlines()[0] == "Workspace id, for tools that ask for workspace_id: ws_0123456789ab"
    plain, _ = pr.model_view(facts, pr.Notes())
    assert "Workspace id" not in plain and shown.split("\n", 1)[1] == plain, "otherwise the view is what it was"

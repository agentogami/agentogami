"""RF-19 (review finding B3): the brain knows its workbench and when to reach for it, in one core line, one playbook and the tool
texts (the review: the sandbox and file tools were under 2% of 700 recorded calls, and the core never named them).

The playbook is pinned, scanned clean like a designed agent's skill, under the 900-word playbook bound (test_prompt_p11's
NET-NEW bound), and says when it helps and when not; what it claims of the code is checked in test_capability_drift.py.
"""
from __future__ import annotations

import inspect
from pathlib import Path

import yaml

from agentogami.capabilities.skills.loader import discover_skills
from agentogami.kernel.compose.skill_pins import skill_tree_pin
from brain import kernel, prompt

BRAIN = Path(__file__).resolve().parents[3] / "clients" / "brain"
NAME = "work-it-out-with-code"


def _flat(text):
    return " ".join(text.split())


def test_the_workbench_playbook_is_pinned_concise_scan_clean_and_says_when_and_when_not():
    from agentogami.capabilities.skills.proposal import scan_skill
    assert NAME in kernel.BRAIN_PLAYBOOKS
    text = (BRAIN / "skills" / NAME / "SKILL.md").read_text("utf-8")
    scanned = scan_skill(NAME, {"SKILL.md": text})
    assert scanned["verdict"] == "safe" and scanned["findings"] == [], scanned
    entry = next(item for item in yaml.safe_load((BRAIN / "agent.yaml").read_text("utf-8"))["skills"]
                 if item["path"] == f"skills/{NAME}")
    assert entry["hash"] == skill_tree_pin(BRAIN / "skills" / NAME) and entry["listed"] is True
    [skill] = discover_skills(((text.encode("utf-8"), True),))
    assert skill.description.startswith("Use ") and len(skill.body.split()) <= 900
    body = _flat(text)
    for heading in ("## When it helps", "## When not", "## How", "## What it is"):
        assert heading in body, heading
    for said in ("Expected answers for self-test cases", "before propose_domain_tool", "try_named_query",
                 "a task whose execution scope the client approves on its card", "needs no workbench",
                 "It is not a build, a self-test result or a fact the platform records"):
        assert said in body, said


def test_the_core_names_the_workbench_in_one_line_and_drops_it_without_the_playbook_loader():
    core = _flat(prompt.render_static_prompt(prompt_version="p11", tools=kernel.prompt_tool_names()))
    line = ("write its instructions (designing-agent-instructions) or a skill (writing-agent-skills), or work something out with "
            "code on your workbench, open the matching skill with invoke_skill when the work calls for it.")
    assert core.count("workbench") == 1 and line in core
    without = prompt.render_static_prompt(prompt_version="p11",
                                          tools=[name for name in kernel.prompt_tool_names() if name != "invoke_skill"])
    assert "workbench" not in without


def test_the_tool_texts_say_what_needs_no_card_on_the_workbench_and_what_still_does():
    from agentogami.capabilities.exec.runner import make_code_tool, make_tool
    from agentogami.capabilities.tasks.coding_files import make_tools
    from types import SimpleNamespace as NS
    code = _flat(inspect.getdoc(make_code_tool(timeout_s=60.0).fn))
    sandbox = _flat(inspect.getdoc(make_tool(timeout_s=60.0).fn))
    write = next(binding for binding in make_tools(NS(), artifacts=NS(), idempotency_window_s=600.0)
                 if binding.spec.name == "ws_write")
    assert "On your workbench task (the status line names it) no card is needed" in code
    assert "the client approves runs that scope does not cover" in code
    assert "On your workbench task no card is needed" in sandbox and "the client approves runs that scope does not cover" in sandbox
    assert "on your workbench task it goes under work/" in _flat(inspect.getdoc(write.fn))

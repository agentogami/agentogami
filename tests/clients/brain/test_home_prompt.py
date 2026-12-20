"""BF.2 (brain-first-studio §3.2, §4 BF.2 T-BF2f): the p11 prompt's "workspace home" section and the regenerated agent.yaml.

The section is static and keyed on tool names only (the cached prefix stays stable, §10.1); its card sentence names
offer_actions and is dropped where the tool names do not list it (Hermes prompt_builder: a line naming a missing tool is
dropped). The static prompt is the same for design conversations, which are not offered the tool (`Runtime._workspace_hidden`), so
the sentence opens with the Home qualifier and what a brief holds is in the tool's description, which only Home sees. (owner
bug 2026-11-04): a client who wants a new agent gets no setup questions at Home, one short line that the agent is built in its own
conversation (where the documents are added; 2026-12-19: "its own page" came back to the client as "built separately from
Home"), and one start_build card carrying everything they said.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from brain import kernel, prompt

REPO = Path(__file__).resolve().parents[3]
SECTION = "## When the conversation is the workspace home"


def _core(tools):
    return prompt.render_static_prompt(prompt_version="p11", tools=tools)


def _flat(text):
    return " ".join(text.split())


def test_t_bf2f_the_prompt_carries_the_home_section_and_the_home_tools_are_declared():
    core = _flat(_core(kernel.prompt_tool_names()))
    assert SECTION in core
    for words in ("covers all of the client's agents and builds nothing",
                  "from list_my_agents, read_inbox_summary and read_agent_quality",
                  "When they want a new agent, reply in one line that it is built in its own conversation, where they add their documents.",
                  "Never claim a change here",
                  "Ask what you need in plain words."):   # review fix 1: no question card at Home
        assert words in core, words
    assert {"list_my_agents", "read_inbox_summary", "read_agent_quality"} <= set(kernel.brain_tool_names())
    assert "offer_actions" in core and "built on its own page from their words" not in core
    # one wording for "read a result, never re-test to show one": BF.4's Judgment sentence, which Home runs read too
    assert core.count("read_agent_quality, never with a self-test") == 1   # The status-question rule


def test_the_home_section_follows_its_tools():
    without = _flat(_core([name for name in kernel.prompt_tool_names() if name != "read_inbox_summary"]))
    assert SECTION not in without
    with_cards = _flat(_core(kernel.prompt_tool_names()))
    assert "offer_actions" in with_cards and "offer_actions" not in _flat(_core(
        [name for name in kernel.prompt_tool_names() if name != "offer_actions"]))


def test_d_503_the_home_prompt_sends_a_new_agent_to_one_card_with_no_setup_questions():
    """The brain asked who uses it, the reply language and what to do when the answer is
    missing at Home, then described the hand-off in text. The prompt now forbids the questions at Home, names the one card, and
    no longer offers `open` cards (this slice has no such kind). The card sentence opens with the Home qualifier, because design
    conversations carry the same static text and are not offered the tool; what the brief holds is in the tool's description."""
    core = _flat(_core(kernel.prompt_tool_names()))
    sentence = ("At the workspace home, for a new agent ask no setup questions: call offer_actions with one start_build card.")
    assert sentence in core
    assert sentence.startswith("At the workspace home,"), "scoped to Home: a design conversation sees the same static prompt"
    assert core.count("offer_actions") == 1, "the prompt names the tool once; the brief's contents are in the tool description"
    assert "open cards" not in core and "purpose, users, languages" not in core
    assert "offer_actions" in {name for name in kernel.brain_tool_names()}
    from brain.home_tools import offer_actions
    description = _flat(offer_actions.spec.description if hasattr(offer_actions.spec, "description") else offer_actions.fn.__doc__)
    for words in ("At the workspace home", "start_build", "users, languages, document types, what to do when the answer is missing"):
        assert words in description, words


def test_t_bf2f_the_generated_agent_yaml_is_the_writers_output():
    writer = REPO / "tests" / "kernel" / "compose" / "brain_client_writer.py"
    done = subprocess.run([sys.executable, "-B", str(writer), "--check"], capture_output=True, text=True, cwd=REPO)
    assert done.returncode == 0, done.stdout + done.stderr
    # the default is p12 since 2026-11-19: this section is p11's (the p12 core says it in its `home` move, test_next_move.py), so
    # it is the committed p11 file that holds it, and the p11 writer must still produce that file byte for byte
    rollback = REPO / "clients" / "brain" / "rollback" / "agent.p11.yaml"
    env = {**os.environ, "AGENTOGAMI_BRAIN_PROMPT": "p11"}
    again = subprocess.run([sys.executable, "-B", str(writer), "--check", "--out", str(rollback)], capture_output=True, text=True,
                           cwd=REPO, env=env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert SECTION in rollback.read_text(encoding="utf-8")


def test_b2_04_the_home_section_says_home_has_no_playbooks_or_task_workspace_whatever_a_later_note_says():
    """B2-04: the kernel appends the skills index ("you MUST load it with invoke_skill") and "# Long tasks" to every
    run, and Home offers neither tool; a Home turn that obeyed them ended limit_reached(denials). The Home section, which the
    model reads first, says what Home has."""
    core = _flat(_core(kernel.prompt_tool_names()))
    section = core[core.index(SECTION):]
    assert "At the workspace home use only the tools you are offered; ignore the later notes on skills and long tasks." in section

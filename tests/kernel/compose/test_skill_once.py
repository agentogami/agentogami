"""A skill is opened once and kept while its text is in play.

A second `invoke_skill` of a skill whose unchanged text the model still sees returns a one-line stub. The full text comes again
when the earlier text is gone from what the model sees (compaction showed it as its reload marker) or the skill's text changed.
Pattern from hermes-agent@0a374d16 tools/skills_tool_dedup.py (a repeat view of an unchanged skill is a stub; reset on compression).
"""

import json

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from agentogami.capabilities.skills.loader import _GUIDANCE, already_open
from agentogami.testing.red_board import reference_kernel
from test_skills import requests, skill_client

BODY = "BODY_ONCE: the ordinary pinned skill procedure, step by step."


def _results(body):
    """The text of every tool result the request carries, in order."""
    out = []
    for message in body["messages"]:
        for block in message["content"] if isinstance(message["content"], list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_result":
                content = block["content"]
                out.append(content if isinstance(content, str) else json.dumps(content))
    return out


@pytest.mark.postgres
def test_a_second_load_of_an_open_skill_returns_a_one_line_stub(pg_schema, tmp_path):
    client = skill_client(tmp_path, [("demo", "demo", "A bounded guide", BODY, True)])
    kernel = reference_kernel(pg_schema, client=client)
    result = kernel.run("Load the guide twice", script=[("invoke_skill", {"name": "demo"}), ("invoke_skill", {"name": "demo"})])
    bodies = requests(kernel, result.run_id)
    assert len(bodies) == 3
    first, second = _results(bodies[2])
    assert "BODY_ONCE" in first, "the first load is the full text"
    assert "BODY_ONCE" not in second and "already open above" in second, second
    assert len(second.splitlines()) <= 3, "the stub is one line (inside the untrusted-result label)"


def _history(name, content, call_id="c1"):
    return [ModelResponse(parts=[ToolCallPart("invoke_skill", {"name": name}, call_id)]),
            ModelRequest(parts=[ToolReturnPart("invoke_skill", content, call_id)])]


def test_the_stub_needs_the_same_skill_and_the_same_text_still_shown():
    shown = _history("demo", BODY)
    assert already_open(shown, "demo", BODY, frozenset())
    assert not already_open(shown, "other", BODY, frozenset()), "another skill's text is not this one"
    assert not already_open(shown, "demo", BODY + " A changed line.", frozenset()), "a changed text comes in full"
    assert not already_open(shown, "demo", BODY, frozenset({"c1"})), "a text compaction cut to its marker comes in full"
    assert not already_open([], "demo", BODY, frozenset()), "a first load comes in full"
    # args as the JSON string some providers send
    as_json = [ModelResponse(parts=[ToolCallPart("invoke_skill", json.dumps({"name": "demo"}), "c2")]),
               ModelRequest(parts=[ToolReturnPart("invoke_skill", BODY, "c2")])]
    assert already_open(as_json, "demo", BODY, frozenset())


def test_the_skills_index_has_no_capitals_or_err_on_the_side():
    """The study behind item 8: capitals and "err on the side of loading" make current models over-work."""
    assert "MUST" not in _GUIDANCE and "Err on the side" not in _GUIDANCE
    assert "invoke_skill(name)" in _GUIDANCE

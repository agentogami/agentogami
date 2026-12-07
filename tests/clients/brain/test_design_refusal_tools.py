"""05.73: a helper's tools are a declared subset of the agent's, and the agent's tools come from the composer, not from a dry legacy build.

`_design_refusal` takes the tool names from its caller (draft_check lists them with the composer's own check report). No dry
`buildspec.build()` is run to learn them, so the legacy loop, harness and card modules are not imported to answer this."""
import sys

from agentogami.buildspec_schema import resolve
from brain.tools import _design_refusal

SPEC = {"v": 1, "toggles": {"subagents": True}, "system_prompt": "You help.", "dials": {"max_cost_usd": 0.5},
        "subagents": [{"name": "checker", "description": "checks", "system_prompt": "Check.", "tools": ["ws_read", "nope"]}]}


def refusal(names):
    spec = dict(SPEC)
    return _design_refusal(spec, {**resolve(spec)}, names)


def test_a_helper_listing_a_tool_the_agent_lacks_is_named_with_the_agents_real_tools():
    problem = refusal(lambda: frozenset({"ws_read", "ws_list"}))
    assert problem is not None and "helper 'checker' lists tool(s) ['nope']" in problem
    assert "['ws_list', 'ws_read']" in problem


def test_a_helper_whose_tools_all_exist_is_accepted_and_no_composition_means_no_claim():
    assert refusal(lambda: frozenset({"ws_read", "nope"})) is None
    assert refusal(lambda: None) is None
    assert refusal(None) is None


def test_asking_for_the_tool_names_builds_no_agent():
    asked = []
    refusal(lambda: asked.append(1) or frozenset({"ws_read", "nope"}))
    assert asked == [1]

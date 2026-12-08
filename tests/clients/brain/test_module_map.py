"""The module map in the brain's p13 core (brain/module_map.py). It is generated from the capability catalog the brain's
research_what_is_built reads, so every buildable capability has a line and no line names one that does not exist; each build route
it names is an operation or a tool the brain really has; it is the designer's alone (never p12's core, never a built agent's text);
and it stays within its size."""
import typing

import pytest

from agentogami.api import capability_catalog
from agentogami.kernel.context.layers import PLATFORM_INSTRUCTIONS
from agentogami.kernel.events.estimate import estimate_tokens_rough as rough
from brain import designer_ops, kernel, kernel_facts, module_map, prompt

MAP_TOKENS = 260   # measured 255 (docs/REFERENCE-PARAMETERS.md, "Brain prompt p13")


def _ops() -> set[str]:
    union = typing.get_args(designer_ops.OpsRequest.model_fields["ops"].annotation)[0]
    members = typing.get_args(typing.get_args(union)[0]) if typing.get_origin(union) is typing.Annotated else typing.get_args(union)
    return {typing.get_args(member.model_fields["op"].annotation)[0] for member in members}


def test_every_capability_of_the_catalog_research_what_is_built_reads_has_one_line_and_no_line_names_another():
    catalog = list(capability_catalog())
    assert sorted(catalog) == sorted(kernel_facts.CATALOG), "the same registry research_what_is_built reads"
    named = [name for names in module_map.CAPABILITY_LINES for name in names]
    assert sorted(named) == sorted(set(catalog) - module_map.NOT_MODULES) and len(named) == len(set(named)), \
        "each module of the catalog on exactly one line"
    assert module_map.NOT_MODULES <= set(catalog) and "quality" not in module_map.module_map(catalog)
    for names, line in module_map.CAPABILITY_LINES.items():
        assert line.split(":")[0].split(" (")[0] == ", ".join(names), line
    with pytest.raises(RuntimeError, match=r"no line for \['brand_new'\]"):
        module_map.module_map([*catalog, "brand_new"])
    with pytest.raises(RuntimeError, match=r"a line for no capability \['web'\]"):
        module_map.module_map([name for name in catalog if name != "web"])


def test_every_build_route_the_map_names_is_an_operation_or_a_tool_the_brain_has():
    real = _ops() | set(kernel.brain_tool_names())
    assert {"add_skill", "set_subagent", "add_knowledge"} <= _ops()
    for line, builder in module_map.ROUTE_LINES:
        assert builder in real, (builder, line)
    assert {"add_skill"} <= _ops() and "propose_agent_ops" in real
    for line in module_map.CAPABILITY_LINES.values():
        for op in ("set_subagent", "add_knowledge"):
            if op in line:
                assert op in real


def test_the_map_is_in_the_p13_core_only_and_never_in_a_built_agents_text():
    tools = kernel.prompt_tool_names()
    p13 = prompt.render_static_prompt(prompt_version="p13", tools=tools)
    block = module_map.module_map(capability_catalog())
    assert block in p13 and p13.index(block) < p13.index("## Your folder is your memory")
    for version in ("p12", "p11"):
        assert module_map.HEADING not in prompt.render_static_prompt(prompt_version=version, tools=tools), version
    assert module_map.HEADING not in PLATFORM_INSTRUCTIONS


def test_the_map_stays_within_its_size():
    block = module_map.module_map(capability_catalog())
    print(f"\nMODULE-MAP {rough(block)} tokens, {len(block)} characters")
    assert rough(block) <= MAP_TOKENS


def test_second_review_a_route_line_is_shown_only_when_its_tool_is_offered_and_its_caveats_hold():
    catalog = capability_catalog()
    every = module_map.module_map(catalog, kernel.prompt_tool_names())
    assert "propose_domain_tool:" in every and "propose_connector:" in every
    without = module_map.module_map(catalog, [name for name in kernel.prompt_tool_names() if name != "propose_domain_tool"])
    assert "propose_domain_tool" not in without and "propose_connector:" in without
    # designed tools are designed and tested now and run only where the sandbox path is set up: true whether or not it is
    assert "in an agent it runs only in the platform's sandbox" in every and "where that is not set up, each call is refused" in every
    # modules a deployment must bind say so; approvals say what the code does; Go live names the gate and the client's click
    for name in ("email", "woocommerce"):
        assert next(line for line in every.splitlines() if line.startswith(f"- {name}:")).endswith("when set up here")
    assert "a write waits for the reviewer set for that tool" in every and "staff card" not in every
    assert "Go live: the client's click, any time once built" in every   # No test gate before it


def test_second_review_the_designer_refuses_what_the_map_leaves_out():
    from agentogami.hosts.brain_designer_ops import QUALITY_REFUSAL
    assert module_map.NOT_MODULES == {"quality"} and "quality is the platform's own self-test" in QUALITY_REFUSAL

"""The module map of the brain's p13 core.

One line per module an agent can be built from, "name: what it is for, when to choose it", with the caveat that keeps the line
true. Generated, so it cannot go stale: the capability lines are rendered in the order of the capability catalog the brain's
`research_what_is_built` reads (`agentogami.api.capability_catalog`, the same registry as `brain.kernel_facts.CATALOG`), and a
catalog id with no line, or a line for an id the catalog lacks, is an error when the prompt renders (so the brain's agent.yaml
writer, `tests/kernel/compose/brain_client_writer.py --write` and `--check`, fails). The build routes that are not capabilities
(knowledge, saved queries, connectors, designed tools, skills, sub-agents, approvals, Go live) are named by the operation or tool
that builds them, and tests/clients/brain/test_module_map.py checks each one exists. A map, not rules: the how is in each tool's
description and playbook.
"""
from __future__ import annotations

HEADING = "## Modules"

# The catalog's capabilities (the registry `add_capability` takes), each id on exactly one line; knowledge and retrieval share one,
# since add_knowledge adds both. "when set up here": a module the deployment must bind (research_what_is_built says if it is).
CAPABILITY_LINES: dict[tuple[str, ...], str] = {
    ("code_sandbox",): "code_sandbox: a staff agent's offline data sandbox",
    ("deep_search",): "deep_search: long web research",
    ("delegation",): "delegation (set_subagent): helper agents",
    ("email",): "email: sends mail, when set up here",
    ("exec",): "exec: sandbox commands, internal only",
    ("handoff",): "handoff: hands a chat to staff",
    ("knowledge", "retrieval"): "knowledge, retrieval (add_knowledge): the client's documents",
    ("memory",): "memory: signed-in people's own notes",
    ("tasks",): "tasks: long work; never live",
    ("trg",): "trg: approved schedules, internal only",
    ("ver",): "ver: fixed checks of task work",
    ("web",): "web: public search and page reading",
    ("woocommerce",): "woocommerce: the client's shop, when set up here",
}
# Second review of p13 (finding 3): catalog ids that are no module of a built agent, so they have no line; the designer refuses each
# (hosts/brain_designer_ops.QUALITY_REFUSAL)
NOT_MODULES: frozenset[str] = frozenset({"quality"})

# The build routes that are not capabilities: (the line, the tool that builds it). A line is shown only when that tool is offered in
# the request the prompt is rendered for (second review, finding 3).
ROUTE_LINES: tuple[tuple[str, str], ...] = (
    ("propose_named_query: fixed database reads; `tables`: a team agent's SELECTs over tables the client approves",
     "propose_named_query"),
    ("propose_connector: the client's HTTP API, or any MCP server", "propose_connector"),
    ("propose_domain_tool: your own tested tool; in an agent it runs only in the platform's sandbox, on its arguments; "
     "where that is not set up, each call is refused",
     "propose_domain_tool"),
    ("add_skill: a procedure for some requests", "propose_agent_ops"),
    ("approvals: a write waits for the reviewer set for that tool", "brain.build_agent"),
    ("Go live: the client's click, any time once built", "brain.build_agent"),   # No test gate before it
)


def module_map(catalog_ids, offered=None) -> str:
    """The map for the capability catalog `catalog_ids`: the heading, one line per capability, then the build routes whose tool is in
    `offered` (the tool names of the request; None: all). Refuses a catalog id with no line (and not in NOT_MODULES) and a line for an
    id the catalog lacks, naming them."""
    ids = [name for name in catalog_ids if name not in NOT_MODULES]
    named = [name for names in CAPABILITY_LINES for name in names]
    missing, unknown = sorted(set(ids) - set(named)), sorted(set(named) - set(ids))
    if missing or unknown:
        raise RuntimeError(f"the module map is out of date with the capability catalog: no line for {missing}, a line for no "
                           f"capability {unknown} (clients/brain/src/brain/module_map.py)")
    shown = [line for line, tool in ROUTE_LINES if offered is None or tool in set(offered)]
    lines = [f"- {line}" for names, line in sorted(CAPABILITY_LINES.items())] + [f"- {line}" for line in shown]
    return HEADING + "\n" + "\n".join(lines)

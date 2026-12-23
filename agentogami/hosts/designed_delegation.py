"""W11c (amending 's dev-only limit): an agent the brain designs hands separable sub-tasks to its helpers.

Design section 10.4 (delegation: `delegate` -> `runtime.start_child`, `parent.narrow`, a root sublimit, a deadline no later
than the parent's, the same gateway and dispatcher) and section 9.4 (each child reserves from the root; the parent keeps a
10 % reserve), brain-growth 4.3 (one level of children; a child never schedules, auto-resumes or writes memory).

A designed agent's `agent.yaml` states only its helpers (`capabilities.delegation.helpers`: name, description, instructions)
and `limits.max_depth: 1`. Each helper's child spec is DERIVED here from the parent being served, deterministically, and
pinned by its exact hash with the serving client's id (`designed_inputs`): every delivery door (Go live's served deployment,
the appliance, the exported code) and the brain's own host derive the same children from the same parent, so the children
travel with the parent in its one file, and a child is never looser than its parent:

- the parent's models (so the appliance's model screen moves them too), policy, budget currency and allowance, profile,
  audience and tool modules; only the capabilities whose tools are reads or the parent's own shop (`CHILD_CAPABILITIES`);
  and at each hand-over the child's run may use only the READ tools among them (review 1: the parent makes every change,
  on the card the client or customer sees);
- no helpers of its own (`limits.max_depth: 0`), no skills, MCP, memory, tasks or execution (Hermes's DELEGATE_BLOCKED_TOOLS);
- its main reply cut at `HELPER_RETURN_TOKENS`, and instructions that ask for a short report (Hermes's completion rule).

The limits are fixed, never the designer's: one level (`HELPER_DEPTH`), at most `HELPER_MAX_CONCURRENT` children at once
(the ledger, `kernel/budget/children.allocate_child`), and each child at most `HELPER_SLICE_PERCENT` of the parent's per-run
limits (`child_scope` takes the smaller of the child's own and this slice); the ledger keeps the parent's 10 % reserve.

Ported from hermes-agent@0a374d167 tools/delegate_tool_progress.py:_build_child_system_prompt and _COMPLETION_INSTRUCTIONS
(the child's prompt), tools/delegate_tool.py:_DESCRIPTION_HEAD (when to delegate, children know nothing of the conversation,
a child's summary is a self-report) and tools/delegate_tool_toolsets.py:DELEGATE_BLOCKED_TOOLS, with changes: named helpers
the designer writes (pi@a13d35a packages/coding-agent/examples/extensions/subagent: agents with a name, a description and a
prompt; opencode@aec0b9a packages/opencode/src/tool/task.txt: say exactly what the helper must return), and the hand-over is
one `input` text (task, context, what to return), since the kernel's `delegate` takes one input (design 10.4).
"""
from __future__ import annotations


from agentogami.capabilities.delegation.config import PARENT_RESERVE_PERCENT, DelegationConfig
from agentogami.contracts import AgentSpec, Limits, SpecRef
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.compose.profiles import load_profile

HELPER_DEPTH = 1
"""One level of helpers, never helpers of helpers. OBSERVED (hermes): hermes-agent@0a374d167 tools/delegate_tool_config.py
`MAX_DEPTH = 1` ("flat by default: parent (0) -> child (1)"); REFERENCE-PARAMETERS section 6 "subagent concurrency" (depth 1)."""

HELPER_MAX_CONCURRENT = 3
"""Children of one parent at once. OBSERVED (hermes): REFERENCE-PARAMETERS section 6 "subagent concurrency", hermes 3
delegations (`delegate_tool.py:132`); the pinned 0a374d167 later raised its default to 10, which the row does not take."""

HELPER_RETURN_TOKENS = 2_000
"""A helper's reply (its report to the parent) is at most this many tokens: REFERENCE-PARAMETERS section 6 "subagent
concurrency", "distilled ~1-2 k-token return (enforce the cap)", its upper end; PROPOSED, as the row labels the value."""

HELPER_SLICE_PERCENT = 30
"""Each child may use at most this share of the parent's per-run limits (model requests, tool calls, time, denials, spend).
NET-NEW: (100 - the parent's 10 % reserve, design 9.4) / HELPER_MAX_CONCURRENT, so three children at their full slice still
leave the parent its reserve."""

CHILD_CAPABILITIES = frozenset({"retrieval", "web", "woocommerce"})
"""The parent's capabilities a sub-agent keeps: knowledge search, web reading, and the parent's shop, whose READ tools only it
may use (the child run's scope, `delegation._DelegationPolicy.prepare`). Never delegation, memory, tasks, schedules (trg),
execution, knowledge ingest or quality (brain-growth 4.3; Hermes's DELEGATE_BLOCKED_TOOLS: no recursion, no memory writes,
no scheduling)."""

DESIGNED_PROFILES = frozenset({"assist", "act"})
"""The profiles the brain's designer gives an agent (`brain_designer_ops`): only these get helpers. The dev research stack keeps
its own explicit pinned path (`delegation._ResearchPlan`)."""

_CHILD_PREAMBLE = (
    "You are the sub-agent \"{name}\" of an agent. The agent hands you one task in a fresh conversation: you see only the "
    "task, never the customer's conversation, and you cannot ask anyone a question.\n\n{instructions}\n\n"
    "Complete the task with the tools you have; you only read, the agent makes any change. When finished, reply with a "
    "short report for the agent: lead with the result, prefer short bullet points, say what you could not find or do, and never invent a fact, a price or a "
    "date a tool did not give you. Your reply goes to the agent, not to the customer, and long replies crowd out its "
    "memory: keep it well under {words} words."
)


def helpers_of(spec: AgentSpec) -> tuple:
    """The helper rows of a designed agent (`capabilities.delegation.helpers`), else ()."""
    config = spec.capabilities.get("delegation")
    if config is None:
        return ()
    return DelegationConfig.model_validate(config).helpers


def is_designed_parent(spec: AgentSpec) -> bool:
    """A designed agent with helpers: a designed profile, helpers listed, and no explicit pins (the dev research path's)."""
    config = spec.capabilities.get("delegation")
    if config is None or spec.profile.value not in DESIGNED_PROFILES:
        return False
    parsed = DelegationConfig.model_validate(config)
    return bool(parsed.helpers) and not parsed.allowed_specs


def _child_name(parent: str, helper: str) -> str:
    # The spec's name pattern (`^[A-Za-z0-9._-]+$`, contracts._SpecName) without dots, so a helper never names a path.
    if not helper or any(not (char.isascii() and (char.isalnum() or char in "-_")) for char in helper):
        raise ValueError("helper name")
    return f"{parent}.helper.{helper}"


def parent_name(name: str) -> str:
    """The name of the agent a spec name belongs to: a helper's child spec carries its parent's name first (`_child_name`)."""
    return name.split(".helper.", 1)[0]


def helper_spec(parent: AgentSpec, helper) -> AgentSpec:
    """The child spec of one helper row, derived from `parent` (see the module docstring). Pure and deterministic."""
    raw = parent.model_dump(mode="json")
    main = dict(raw["models"]["main"])
    main["max_output_tokens"] = min(main["max_output_tokens"], HELPER_RETURN_TOKENS)
    raw["models"]["main"] = main
    raw.update(
        name=_child_name(parent.name, helper.name),
        instructions=_CHILD_PREAMBLE.format(name=helper.name, instructions=helper.system_prompt.strip(),
                                            words=HELPER_RETURN_TOKENS * 3 // 4),
        capabilities={key: value for key, value in raw.get("capabilities", {}).items() if key in CHILD_CAPABILITIES},
        skills=[], mcp={},
    )
    raw.setdefault("limits", {})["max_depth"] = 0
    return AgentSpec.model_validate(raw)


def designed_children(client_id: str, parent: AgentSpec) -> dict[SpecRef, AgentSpec]:
    """Each helper's child spec, by its exact pin for `client_id` (insertion order is the helpers' order)."""
    children = {}
    for helper in helpers_of(parent):
        child = helper_spec(parent, helper)
        children[SpecRef(client_id=client_id, name=child.name, version=child.version, spec_hash=spec_hash(child))] = child
    return children


def _share(value: int) -> int:
    return max(1, value * HELPER_SLICE_PERCENT // 100) if value else 0


def helper_sublimit(parent: AgentSpec) -> Limits:
    """`HELPER_SLICE_PERCENT` of the parent's per-run limits: the most one child may use (design 9.4's child sublimit)."""
    numbers = load_profile(parent.profile).run_limits(parent)
    return slice_of(Limits(model_requests=numbers.model_requests, tool_calls=numbers.tool_calls,
                           active_time_s=float(numbers.active_time_s), policy_denials=numbers.max_policy_denials,
                           spend=parent.budget.per_run_micro or 0))


def slice_of(limits: Limits, ceiling: Limits | None = None, *, used: dict | None = None) -> Limits:
    """`HELPER_SLICE_PERCENT` of `limits`, and never above `ceiling` (the child spec's own limits) when given. Applied to the
    parent RUN's scope at each hand-over (`delegation._DelegationPolicy.prepare`), so a run whose scope is narrower than its
    spec (a self-test case, a task) gives its child a slice of what it really has: a narrowing, never a widening.

    A sub-agent's least useful slice is one tool call and the answer after it: the structural need quality_evaluation.py
    sizes a case by ("a tool call and a second model request"), plus one, since the kernel sends a run's last allowed
    request as its step-limit summary and ends it limit_reached. The requests and tool calls (floors included) are
    capped at what the run tree has LEFT (`used`: its model requests and tool calls before this hand-over), keeping one model
    request for the parent's own answer (review 1), so one sub-agent never takes the parent's last requests."""
    used = used or {}
    requests_left = max(0, limits.model_requests - used.get("model_requests", 0) - 1)
    calls_left = max(0, limits.tool_calls - used.get("tool_calls", 0))
    share = Limits(model_requests=min(max(_share(limits.model_requests), 3), requests_left),
                   tool_calls=min(max(_share(limits.tool_calls), 1), calls_left),
                   active_time_s=float(limits.active_time_s) * HELPER_SLICE_PERCENT / 100,
                   policy_denials=_share(limits.policy_denials), spend=_share(limits.spend))
    if ceiling is not None:
        share = Limits(**{key: min(getattr(share, key), getattr(ceiling, key)) for key in Limits.model_fields})
    return Limits(**{key: min(getattr(share, key), getattr(limits, key)) for key in Limits.model_fields})


def pinned_config(parent: AgentSpec, refs) -> DelegationConfig:
    """The parent's delegation configuration with its helpers' exact pins and the platform's fixed limits."""
    config = DelegationConfig.model_validate(parent.capabilities["delegation"])
    return DelegationConfig.model_validate({
        "helpers": [helper.model_dump(mode="json") for helper in config.helpers],
        "allowed_specs": [ref.model_dump(mode="json") for ref in refs],
        "max_concurrent": HELPER_MAX_CONCURRENT,
        "sublimit": helper_sublimit(parent).model_dump(mode="json"),
    })


def helper_pins(parent: AgentSpec, children) -> dict[str, SpecRef]:
    """{sub-agent name: its exact pin} for the parent's delegate tool (review 1: the model names it; the host pins it)."""
    by_name = {child.name: ref for ref, child in children.items()}
    return {helper.name: by_name[_child_name(parent.name, helper.name)] for helper in helpers_of(parent)}


def delegate_description(parent: AgentSpec, children) -> str:
    """The `delegate` tool's description for a designed parent: when to hand work over, how to write the hand-over, and the
    sub-agents by name (OpenCode's task.txt and Hermes's _DESCRIPTION_HEAD, adapted). `children` is unused: the model names a
    sub-agent and the host maps the name to its pin (`helper_pins`)."""
    rows = [f"- {helper.name}: {helper.description.strip()}" for helper in helpers_of(parent)]
    return (
        "Hand one separate lookup to one of your sub-agents and get its report back. Use one only when the answer needs "
        "several separate lookups; answer a simple question, or do one lookup, yourself. Sub-agents only read: you make "
        "every change yourself. A sub-agent starts fresh: it knows nothing of this conversation and cannot ask questions. "
        "Write input as three parts: Task: exactly what to look up. Context: every fact it needs (names, numbers, the "
        "customer's own words, the language to use). Return: exactly what to send back. Its report is its own account, "
        "not a checked fact: check it before you tell the customer. Name the sub-agent in helper:\n"
        + "\n".join(rows)
    )


__all__ = ["CHILD_CAPABILITIES", "DESIGNED_PROFILES", "HELPER_DEPTH", "HELPER_MAX_CONCURRENT", "HELPER_RETURN_TOKENS",
           "HELPER_SLICE_PERCENT", "PARENT_RESERVE_PERCENT", "delegate_description", "designed_children", "slice_of",
           "helper_pins", "helper_spec", "helper_sublimit", "helpers_of", "is_designed_parent", "parent_name", "pinned_config"]

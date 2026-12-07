"""04.61 / design10.4, /071/072/077: pure child scope preparation.

The later trusted assembly/admission owner supplies pinned configuration, both
specs' resolved limits.max_depth, the COMPLETE final ToolSpec collection and
authoritative blocked alias/provenance keys. None comes from delegate arguments.
This returns a ceiling, never a budget reservation or permission to spawn.
The ledger must atomically enforce concurrency, root sublimits and the fixed
parent reserve; runtime keeps its live authority and human-session grant guards.
Production remains unbound until04.63.
"""
from collections.abc import Iterable
from datetime import datetime, timedelta

from agentogami.contracts import GuardViolation, Limits, RunScope, SpecRef, ToolSpec

from .config import DelegationConfig


# Ported from hermes-agent@0a374d167 tools/delegate_tool_toolsets.py:
# DELEGATE_BLOCKED_TOOLS (14-23), _blocked_toolsets_for_role (67-74) and
# _resolve_child_toolsets (77-132), with changes: our accepted exact tool keys;
# fail closed on the final mixed collection, no role exception, MCP re-addition,
# fallback toolsets or silent dropping of tools outside the parent's scope.
CHILD_BLOCKED_TOOLS = frozenset({"create_schedule", "set_auto_resume", "memory_write", "memory_edit"})


def _keys(values: Iterable[str]) -> frozenset[str]:
    if isinstance(values, (str, bytes)):
        raise TypeError("child denied keys are a collection of tool names")
    result = frozenset(values)
    if any(type(key) is not str or not key for key in result):
        raise TypeError("child denied keys are tool names")
    return result


def child_scope(config: DelegationConfig | None, parent: RunScope, requested: RunScope,
                spec_ref: SpecRef, *, client_id: str, max_depth: int, child_max_depth: int,
                final_tools: Iterable[ToolSpec], blocked_keys: Iterable[str],
                inherited_denies: Iterable[str], now: datetime, grant_id: str | None = None) -> RunScope:
    """Validate exact pins/spec ceilings, then return one detached narrower scope.

    ``blocked_keys`` includes authority-bearing aliases such as custom grants or
    memory writes, determined by trusted final assembly. ``inherited_denies``
    contains the parent's authoritative deny keys. Both sets are required, even
    when empty; no name prefix is treated as a semantic declaration.
    """
    if config is None or grant_id is not None:
        raise GuardViolation("child configuration or grant authority refused")
    config = DelegationConfig.model_validate(config)
    parent = RunScope.model_validate(parent)
    requested = RunScope.model_validate(requested)
    spec_ref = SpecRef.model_validate(spec_ref)
    if (not config.allowed_specs or spec_ref not in config.allowed_specs
            or spec_ref.client_id != client_id):
        raise GuardViolation("child snapshot is not exactly allowlisted for this client")
    if (type(max_depth) is not int or type(child_max_depth) is not int
            or max_depth < 0 or child_max_depth < 0):
        raise ValueError("child depth limits are nonnegative integers")
    if (parent.depth >= max_depth or child_max_depth > max_depth
            or requested.depth != parent.depth + 1):
        raise GuardViolation("child depth or child spec would widen its parent")
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("child scope time must be aware")
    deadline = min(parent.deadline, requested.deadline)
    if deadline <= now:
        raise GuardViolation("child deadline has expired")
    # Compare before adding: a finite huge timeout cannot overflow datetime.
    if config.timeout_s is not None and config.timeout_s < (deadline-now).total_seconds():
        deadline = now + timedelta(seconds=config.timeout_s)
    narrowed = parent.narrow(tools=requested.allowed_tools, limits=requested.limits,
                             depth=requested.depth, deadline=deadline)
    denied = CHILD_BLOCKED_TOOLS | _keys(blocked_keys) | _keys(inherited_denies)
    names = set()
    for tool in final_tools:
        if not isinstance(tool, ToolSpec):
            raise TypeError("child assembly supplies final ToolSpec declarations")
        tool = ToolSpec.model_validate(tool)
        if tool.name in names or tool.name in denied:
            raise GuardViolation("child final collection contains duplicate or forbidden authority")
        names.add(tool.name)
    if not requested.allowed_tools <= names or not names <= parent.allowed_tools:
        raise GuardViolation("child final collection differs from its parent scope")
    # Config limits can narrow a request but cannot conceal a requested widening
    # above its parent (checked by parent.narrow first). This is not remaining
    # allowance: the later ledger must allocate against authoritative held/spent.
    limits = Limits(**{key: min(getattr(narrowed.limits, key), getattr(config.sublimit, key))
                       for key in Limits.model_fields})
    return narrowed.narrow(limits=limits)

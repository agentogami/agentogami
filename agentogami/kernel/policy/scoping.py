"""`policy.root_scope` and `exposed`: a run's tools, and the filter over them (work item 02.82; design §5
L411-423 (`RunScope`; I4), §7.1 step 3, §9.1 L918, §14 #17; spec 02 dispatch-policy §4 `policy.root_scope` row,
§5 row 02.82).

A run's tools are the agent's tools whose scopes the principal holds (I4). Nothing else adds one: not a spec's
roles (they are a ceiling over what the host granted, and `scopes_for` has already applied it: ), not a
skill, and not retrieved content, which this module never receives. A tool needing a scope the principal lacks
is left out of the scope, so the model is never offered it (`exposed`), and `evaluate` denies a call to it at
execution all the same: authority is checked twice (spec 02 dispatch-policy §4 L49).

Pure, like `evaluate` and `scopes_for`: no clock, store or global, and no SQLAlchemy (the package imports this
module, and the client surface `agentogami.api` reaches policy through dispatch: see `__init__.py`). Policy sits
below compose and dispatch in the kernel layers (design §4.5), so it can see neither the registry nor the
profile's defaults: the caller hands it the `ToolSpec`s, the `Limits` and the deadline. The port runtime calls
at `start`, which reads the policy revision, is `root.py`.

A run has a mode, `work` or `chat` (work item 02.84; as amended by ). Chat is a narrowing of
the work scope: it drops every EXECUTE tool and every tool contributed by the `tasks`, `execution` or
`verification` capability (`CHAT_DROPS`), and nothing else. Which capability contributed a tool is not in its
`ToolSpec`: compose records it, and `root_scope` takes it as `capability_of`, a tool name to a capability
name, where a tool from `tools.modules` has no entry. A write keeps its own approval rule in both modes, since a
mode never relaxes one. `route_mode` is how a router changes a run's mode: it narrows through
`RunScope.narrow` and cannot widen. A run's mode is fixed at its start; `start(mode)` is 03.23.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import NamedTuple

from agentogami.contracts import EffectClass, Limits, Principal, RunScope, ToolSpec

__all__ = [
    "CHAT_DROPS",
    "MODES",
    "ChatDrops",
    "checked_capability_of",
    "checked_tools",
    "exposed",
    "root_scope",
    "route_mode",
]

MODES = ("work", "chat")


class ChatDrops(NamedTuple):
    """What Chat takes out of the work scope: the tools with one of these effect classes, and the tools
    contributed by one of these capabilities."""

    effects: frozenset[EffectClass]
    capabilities: frozenset[str]


# Chat mode's whole rule, in one place: no code execution, and no task workspace or task. The
# `tasks`, `exec` and `ver` capabilities' tools go whatever their effect class (`ws_read` is READ; `propose_skill` is a
# write of the exec capability). The names are the catalog's own ids, which is what compose records (B2-05: the old
# "execution" never matched `exec`, so `propose_skill` stayed usable in Chat); "execution" and "verification" stay for
# a client that records its capability by those names.
CHAT_DROPS = ChatDrops(
    effects=frozenset({EffectClass.EXECUTE}),
    capabilities=frozenset({"tasks", "exec", "ver", "execution", "verification"}),
)


def checked_tools(tools: Iterable[ToolSpec]) -> tuple[ToolSpec, ...]:
    """`tools` read once, as a tuple. Raises `TypeError` for a bare string or bytes (one tool per character)
    or an item that is not a `ToolSpec` (a name declares nothing), and `ValueError` for two tools of one name
    (a second declaration would stand for the first, or be dropped without a word)."""
    if isinstance(tools, (str, bytes)):
        raise TypeError("tools is a collection of ToolSpec, not one string")
    read = tuple(tools)
    seen: set[str] = set()
    for tool in read:
        if not isinstance(tool, ToolSpec):
            raise TypeError(f"every tool must be a ToolSpec, not {type(tool).__name__}")
        if tool.name in seen:
            raise ValueError(f"two tools are named {tool.name!r}")
        seen.add(tool.name)
    return read


def checked_capability_of(tools: Sequence[ToolSpec], capability_of: Mapping[str, str] | None) -> Mapping[str, str]:
    """`capability_of`, copied into a read-only mapping (`None` is empty). Raises `TypeError` for something that
    is not a mapping of names to names, and `ValueError` for a key that names no tool of `tools`: a stale map,
    as when a tool is renamed and the map is not, would leave the renamed tool out of its capability's drop
    without a word."""
    if capability_of is None:
        return MappingProxyType({})
    if not isinstance(capability_of, Mapping):
        raise TypeError("capability_of maps a tool name to the name of the capability that contributed it")
    if not all(isinstance(name, str) and isinstance(capability, str) for name, capability in capability_of.items()):
        raise TypeError("capability_of maps a tool name to a capability name: both are strings")
    stale = sorted(set(capability_of).difference(tool.name for tool in tools))
    if stale:
        raise ValueError(f"capability_of names tools the agent does not have: {stale}")
    return MappingProxyType(dict(capability_of))


# Pattern from hermes-agent@0a374d167 model_tools.py:get_tool_definitions (L214) and tools/registry.py:
# get_definitions (L843-857: the tools a run gets are the selected names, in `sorted` order, that pass the
# entry's `check_fn`; one that fails is left out), with changes: the check is the principal's scopes, held in
# full (a tool needing two needs both), instead of a `check_fn` that probes the environment; the scope is the
# named tools only, and the model-visible list is `exposed`, which takes the same sorted order. The scopes
# the principal holds come from the principal's own record, which the host derived, never from config
#; a tool with no scopes needs none.
def root_scope(
    principal: Principal,
    tools: Iterable[ToolSpec],
    limits: Limits,
    deadline: datetime,
    *,
    mode: str = "work",
    capability_of: Mapping[str, str] | None = None,
) -> RunScope:
    """The root `RunScope` of a run by `principal` (design §5 L420-423): the names of the `tools` whose
    scopes the principal holds, depth 0, and these `limits` and absolute `deadline`.

    `limits` and `deadline` are the caller's: policy cannot see the profile's defaults, and the deadline
    spans approval waits (§9.1 L918), so it is a point in time with a zone (a naive one raises
    `ValueError`). `mode` is `work` or `chat` (`MODES`); anything else raises `ValueError`. In `chat` the
    scope is the work scope minus what `CHAT_DROPS` names: every EXECUTE tool, and every tool that
    `capability_of` maps to the `tasks`, `execution` or `verification` capability.
    `capability_of` is checked in both modes: a key naming a tool the agent lacks raises `ValueError`, so a
    stale map cannot pass silently. Two tools of one name raise `ValueError`; a bare string or an item that
    is not a `ToolSpec` raises `TypeError`. `tools` is read once.

    Nothing else goes in: no text, no content, no spec roles. is already applied in
    `principal.scopes` by `scopes_for`.
    """
    if mode not in MODES:
        raise ValueError(f"mode {mode!r}: it is one of {', '.join(MODES)}")
    if not isinstance(deadline, datetime) or deadline.utcoffset() is None:
        raise ValueError("the deadline is a time with a zone")
    read = checked_tools(tools)
    capabilities = checked_capability_of(read, capability_of)
    held = principal.scopes
    names = {tool.name for tool in read if tool.scopes <= held}
    if mode == "chat":
        # Pattern from hermes-agent@0a374d167 model_tools.py:_select_tool_names (L335-340): a disabled toolset
        # is subtracted LAST, so nothing re-enables its tools; every tool is keyed by its toolset
        # (tools/registry.py:ToolEntry L182-186). With changes: the key is the capability compose recorded
        # (`capability_of`), and a tool's effect class drops it as well.
        names -= {
            tool.name
            for tool in read
            if tool.effect in CHAT_DROPS.effects or capabilities.get(tool.name) in CHAT_DROPS.capabilities
        }
    return RunScope(allowed_tools=frozenset(names), limits=limits, depth=0, deadline=deadline)


# Pattern from openclaw@c074824a2 src/agents/session-permission-exec-mode.ts:resolveSessionPermissionExecPolicy
# (L47-62: "overrides may tighten a session mode, never loosen it"; TypeScript, a pattern only), with changes:
# OpenClaw clamps the request to the session's mode (min security, max ask) and goes on; here a request that
# would widen the run raises, refused whole, because widening needs an explicit user action, and
# `RunScope.narrow` is the one check (I4): the tools the requested mode gives this principal must be a subset.
def route_mode(
    scope: RunScope,
    mode: str,
    *,
    principal: Principal,
    tools: Iterable[ToolSpec],
    capability_of: Mapping[str, str] | None = None,
) -> RunScope:
    """The `scope` narrowed to what `mode` gives `principal` over `tools`: a router's request.

    A `RunScope` holds tool names only and cannot tell what a mode drops, so the router passes what
    `root_scope` takes: the principal the run belongs to, the agent's `tools` and `capability_of`. The tools
    the requested mode gives that principal go to `scope.narrow`, which keeps the scope's limits, depth and
    deadline. A request for the scope's own mode returns an equal scope, and Chat on a Work scope narrows it.
    Work on a Chat scope raises `AuthorityWidening` and changes nothing, as does any request with a tool that
    is not in `scope` (a scope already narrowed below the mode): refused whole, never filtered. An unknown
    `mode` raises `ValueError`."""
    asked = root_scope(principal, tools, scope.limits, scope.deadline, mode=mode, capability_of=capability_of)
    return scope.narrow(tools=asked.allowed_tools)


def exposed(scope: RunScope, names: Iterable[str]) -> tuple[str, ...]:
    """The `names` that are in `scope.allowed_tools`, sorted, each once. Context's layer 5 (02.96) and the
    toolset filter use it, so the model is offered only what the scope names, in the same order on every
    request. `evaluate` still denies a call to any other tool at execution (spec 02 dispatch-policy §4 L49):
    the list is the first check, not the only one."""
    if isinstance(names, (str, bytes)):
        raise TypeError("names is a collection of tool names, not one string")
    return tuple(sorted(scope.allowed_tools.intersection(names)))

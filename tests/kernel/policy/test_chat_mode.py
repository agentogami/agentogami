"""T02.84: Chat mode narrows the root scope (work item 02.84; spec 02 dispatch-policy §3 L25, §4 `policy.root_scope`
row, §5 row 02.84, §6 T02.84, §9 "Chat/Work: opencode plan and build"; design §5 L420-423 (I4); as amended by
).

Chat drops every EXECUTE tool and every tool contributed by the `tasks`, `execution` or `verification`
capability. The capability, not the effect class, marks a task tool: `ws_read` below is READ and still
goes. Reads and writes stay, and a write's approval rule is the tool's own and untouched: a mode never relaxes
one. A router may narrow a run's scope to Chat and never widen it back: `RunScope.narrow` is the check,
and it refuses a widening whole (I4).

Spec 03 builds `start(mode)`, `runs.mode` and the fingerprint (03.23); compose records which capability added a
tool (spec 04). This file proves the policy part, on fake tools of each kind.

The expected values are literals, never recomputed the way the code computes them.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from datetime import timezone
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine
from test_revisions import policy_db  # noqa: F401 - the schema fixture `test_revisions.py` has

from agentogami import contracts as c
from agentogami.kernel.policy import APPROVAL_NOT_ADMITTED, evaluate, exposed, root_scope, route_mode
from agentogami.kernel.policy.revisions import record_revision
from agentogami.kernel.policy.root import RootScopeBinding
from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWorkFactory

# sha256 of the empty string: a well-formed digest (64 lowercase hex characters).
DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
DEADLINE = dt.datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)
NOW = dt.datetime(2026, 10, 12, 9, 0, tzinfo=timezone.utc)
LIMITS = c.Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=2_000_000)


class Args(BaseModel):
    query: str


def _asks_when_big(prepared: c.PreparedAction) -> bool:
    return prepared.args["query"] == "big"


# A write's own approval rule: it asks about a "big" call only, so a small one is Allow in Work and in Chat alike.
WRITE_RULE = c.ApprovalWhen(predicate=_asks_when_big)


def _tool(
    name: str, scope: str, effect: c.EffectClass = c.EffectClass.READ, approval: c.ApprovalRule | None = None
) -> c.ToolSpec:
    return c.ToolSpec(
        name=name, version="1", input_model=Args, effect=effect, scopes=frozenset({scope}),
        approval=c.ApprovalNever() if approval is None else approval,
    )


# One fake tool of each kind. The first two stay in Chat; the other four go: one by its effect class (it has no
# capability: it comes from `tools.modules`), three by their capability, the first of them a READ tool.
READ = _tool("notes_search", "notes.read")
WRITE = _tool("notes_update", "notes.write", c.EffectClass.WRITE_IDEMPOTENT, WRITE_RULE)
SHELL = _tool("shell_run", "shell.run", c.EffectClass.EXECUTE)
TASK_READ = _tool("ws_read", "tasks.read")  # contributed by `tasks`, and READ: the capability drops it
TASK_WRITE = _tool("workspace_write", "execution.write", c.EffectClass.WRITE_IDEMPOTENT)  # `execution`
VERIFY = _tool("check_run", "verification.run", c.EffectClass.WRITE_UNSAFE)  # `verification`
TOOLS = (READ, WRITE, SHELL, TASK_READ, TASK_WRITE, VERIFY)
CAPABILITY_OF = {"ws_read": "tasks", "workspace_write": "execution", "check_run": "verification"}

KEPT = ("notes_search", "notes_update")
DROPPED = ("check_run", "shell_run", "workspace_write", "ws_read")
EVERY_SCOPE = ("execution.write", "notes.read", "notes.write", "shell.run", "tasks.read", "verification.run")


def _principal(*scopes: str, client_id: str = "acme", tenant_id: str | None = None) -> c.Principal:
    return c.Principal(
        client_id=client_id, tenant_id=client_id if tenant_id is None else tenant_id, subject_id="user-1",
        kind=c.PrincipalKind.USER, scopes=frozenset(scopes),
    )


def _decide(who: c.Principal, scope: c.RunScope, tool: c.ToolSpec, query: str = "small") -> c.Decision:
    """`evaluate` on a call to `tool` by `who` within `scope`, prepared as dispatch's step 2 would."""
    identity = c.RunIdentity(
        principal=who, acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1",
        root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=0,
    )
    prepared = c.PreparedAction(
        op_id="op-1", call_key=("run-1", "call-1"), tool=tool.name, tool_version=tool.version, effect=tool.effect,
        args={"query": query}, resource_key=None, preconditions={}, description="A call", digest=DIGEST,
    )
    return evaluate(identity, prepared, scope=scope, tool=tool)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


# --------------------------------------------------------------------------------------------
# Chat drops EXECUTE tools and the three capabilities' tools; writes keep their approvals
# --------------------------------------------------------------------------------------------


def test_chat_drops_every_capability_it_names_by_the_catalogs_own_id():
    """B2-05: the drop list is keyed by the capability ids compose records, which are the catalog's keys (`exec`,
    `ver`, `tasks`), not by the invented names (`execution`, `verification`) these tests once used. A non-EXECUTE tool of
    each (`propose_skill` is the exec capability's) is hidden in Chat and offered in Work."""
    from agentogami.capabilities.catalog import CATALOG
    owners = {"propose_skill": "exec", "check_run": "ver", "ws_read": "tasks"}
    assert set(owners.values()) <= set(CATALOG), "the owners are real catalog ids"
    tools = (_tool("propose_skill", "tasks.write", c.EffectClass.WRITE_IDEMPOTENT), _tool("check_run", "verification.run",
             c.EffectClass.WRITE_UNSAFE), _tool("ws_read", "tasks.read"), READ)
    who = _principal("tasks.write", "verification.run", "tasks.read", "notes.read")
    work = root_scope(who, tools, LIMITS, DEADLINE, mode="work", capability_of=owners)
    chat = root_scope(who, tools, LIMITS, DEADLINE, mode="chat", capability_of=owners)
    assert work.allowed_tools == frozenset({"propose_skill", "check_run", "ws_read", "notes_search"})
    assert chat.allowed_tools == frozenset({"notes_search"})


def test_chat_drops_the_registered_ver_capability_identifier():
    scope = root_scope(_principal(*EVERY_SCOPE), TOOLS, LIMITS, DEADLINE, mode='chat',
                       capability_of={**CAPABILITY_OF, 'check_run':'ver'})
    assert 'check_run' not in scope.allowed_tools, 'the shipped ver identifier must be hidden in Chat'


def test_chat_hides_and_denies_execute_workspace_and_task_tools() -> None:
    """In Chat the model is offered only the READ and the WRITE tool, sorted; a call to any of the
    four others is denied at execution (the scope does not name it: `evaluate` checks twice, I4); and the write's
    approval rule is the one it has in Work, so a "big" call asks in both modes and a small one is allowed in
    both. In Work the principal holds every scope and all six are in the scope and allowed. Hermes subtracts the
    disabled toolsets last, so nothing re-enables a tool (`model_tools.py:_select_tool_names` L335-340), and
    keys every tool by its toolset (`tools/registry.py:ToolEntry` L182-186); here the key is the capability
    compose recorded."""
    who = _principal(*EVERY_SCOPE)
    names = [tool.name for tool in TOOLS]
    rule_before = WRITE.approval

    work = root_scope(who, TOOLS, LIMITS, DEADLINE, mode="work", capability_of=CAPABILITY_OF)
    assert work.allowed_tools == frozenset(KEPT + DROPPED)
    assert exposed(work, names) == (
        "check_run", "notes_search", "notes_update", "shell_run", "workspace_write", "ws_read",
    )
    work_decisions = {tool.name: _decide(who, work, tool) for tool in TOOLS}
    assert work_decisions == {name: c.Allow() for name in KEPT + DROPPED}, "in Work all six are allowed"
    assert _decide(who, work, WRITE, "big") == APPROVAL_NOT_ADMITTED

    chat = root_scope(who, TOOLS, LIMITS, DEADLINE, mode="chat", capability_of=CAPABILITY_OF)
    assert chat.allowed_tools == frozenset(KEPT)
    assert exposed(chat, names) == KEPT, "the model is offered only the READ and the WRITE tool, sorted"
    for tool in TOOLS:
        if tool.name in DROPPED:  # each dropped tool: denied, with the one fixed sentence that names nothing
            assert _decide(who, chat, tool) == c.Deny(reason="This tool is not available in this run.")
        else:
            assert _decide(who, chat, tool) == work_decisions[tool.name]
    assert _decide(who, chat, WRITE, "big") == APPROVAL_NOT_ADMITTED, "a mode never relaxes an approval"
    assert WRITE.approval is rule_before, "Chat swapped the write's approval rule"
    assert (chat.depth, chat.limits, chat.deadline) == (0, LIMITS, DEADLINE)

    # The subtraction is last: a principal that holds only the dropped tools' scopes gets nothing back in Chat.
    only_dropped = _principal("execution.write", "shell.run", "tasks.read", "verification.run")
    assert root_scope(only_dropped, TOOLS, LIMITS, DEADLINE, capability_of=CAPABILITY_OF).allowed_tools == frozenset(
        DROPPED
    )
    assert root_scope(
        only_dropped, TOOLS, LIMITS, DEADLINE, mode="chat", capability_of=CAPABILITY_OF
    ).allowed_tools == frozenset()
    # Chat is never wider than Work, for a principal that holds less: `notes.write` only.
    writer = _principal("notes.write")
    assert root_scope(writer, TOOLS, LIMITS, DEADLINE, mode="chat", capability_of=CAPABILITY_OF).allowed_tools == (
        frozenset({"notes_update"})
    )


def test_chat_without_a_capability_map_drops_only_execute_tools() -> None:
    """A tool from `tools.modules` has no capability, and a deployment with no capability that contributes
    tools has an empty map: the effect class still drops the EXECUTE tool, and nothing else goes."""
    who = _principal(*EVERY_SCOPE)
    for marks in (None, {}):
        chat = root_scope(who, TOOLS, LIMITS, DEADLINE, mode="chat", capability_of=marks)
        assert chat.allowed_tools == frozenset(
            {"notes_search", "notes_update", "workspace_write", "ws_read", "check_run"}
        )


# --------------------------------------------------------------------------------------------
# A router narrows, never widens
# --------------------------------------------------------------------------------------------


def test_router_cannot_widen() -> None:
    """A router that asks for Work on a Chat run is refused whole with `AuthorityWidening`, and the
    run's scope is the same afterwards; one that asks for Chat on a Work run narrows it; the same mode gives an
    equal scope. `RunScope.narrow` is the only check: a request wider than the scope raises even when part of it
    fits (never filtered). OpenClaw clamps an override to the session's mode and goes on
    (`src/agents/session-permission-exec-mode.ts:resolveSessionPermissionExecPolicy` L47-62); here the refusal
    is loud, because widening needs an explicit user action."""
    who = _principal(*EVERY_SCOPE)
    ask: dict[str, Any] = dict(principal=who, tools=TOOLS, capability_of=CAPABILITY_OF)
    work = root_scope(who, TOOLS, LIMITS, DEADLINE, capability_of=CAPABILITY_OF)
    chat = root_scope(who, TOOLS, LIMITS, DEADLINE, mode="chat", capability_of=CAPABILITY_OF)

    narrowed = route_mode(work, "chat", **ask)
    assert narrowed == chat
    assert narrowed.allowed_tools == frozenset(KEPT)
    assert route_mode(work, "work", **ask) == work
    assert route_mode(chat, "chat", **ask) == chat

    with pytest.raises(c.AuthorityWidening):
        route_mode(chat, "work", **ask)
    assert chat == root_scope(who, TOOLS, LIMITS, DEADLINE, mode="chat", capability_of=CAPABILITY_OF)
    assert work.allowed_tools == frozenset(KEPT + DROPPED), "narrowing a Work scope changed it"

    # Refused whole: a scope already narrower than Chat is not widened to Chat's tools, and not filtered either.
    smaller = chat.narrow(tools={"notes_search"})
    with pytest.raises(c.AuthorityWidening):
        route_mode(smaller, "chat", **ask)

    # Another mode name is no mode at all.
    with pytest.raises(ValueError, match="mode"):
        route_mode(work, "plan", **ask)


# --------------------------------------------------------------------------------------------
# What the policy refuses to build a scope from
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "error", "message"),
    [
        pytest.param({"mode": "plan"}, ValueError, "mode", id="an unknown mode"),
        pytest.param({"mode": ""}, ValueError, "mode", id="an empty mode"),
        pytest.param({"mode": None}, ValueError, "mode", id="no mode"),
        pytest.param({"mode": "Chat"}, ValueError, "mode", id="a mode matches exactly"),
        pytest.param({"capability_of": {"ghost": "tasks"}}, ValueError, "ghost", id="a stale key, in Work"),
        pytest.param(
            {"mode": "chat", "capability_of": {"ws_read": "tasks", "ghost": "tasks"}}, ValueError, "ghost",
            id="a stale key beside a good one, in Chat",
        ),
        pytest.param({"capability_of": "tasks"}, TypeError, "capability_of", id="a bare string for the map"),
        pytest.param({"capability_of": [("ws_read", "tasks")]}, TypeError, "capability_of", id="pairs, not a mapping"),
        pytest.param({"capability_of": {"ws_read": ["tasks"]}}, TypeError, "capability_of", id="a capability list"),
        pytest.param({"capability_of": {1: "tasks"}}, TypeError, "capability_of", id="a key that is no name"),
    ],
)
def test_root_scope_refuses_an_unknown_mode_and_a_bad_capability_map(
    changes: dict[str, Any], error: type[Exception], message: str
) -> None:
    """An unknown mode must not read as Work or as Chat; a stale `capability_of` (a key naming a tool the agent
    does not have, as when a tool is renamed and the map is not) must not pass silently, in either mode, or the
    renamed task tool would be offered in Chat. Both are refused before a scope exists."""
    arguments: dict[str, Any] = dict(
        principal=_principal(*EVERY_SCOPE), tools=TOOLS, limits=LIMITS, deadline=DEADLINE, capability_of=CAPABILITY_OF
    )
    with pytest.raises(error, match=message):
        root_scope(**{**arguments, **changes})


# --------------------------------------------------------------------------------------------
# RootScopeBinding: bootstrap hands it the capability map
# --------------------------------------------------------------------------------------------

POLICY = c.PolicySpec(roles={"staff": ("notes.read",)}, max_policy_denials=3)


def test_root_scope_binding_freezes_and_checks_capability_of() -> None:
    """Like `tools`, the map is read, checked and copied once, at bootstrap: a dict the host keeps and changes
    later changes nothing (a task tool added to it after the checks must not slip into a run's scope), the
    binding's copy cannot be written, and a map with a stale key stops bootstrap, not the first start. The map
    defaults to empty."""
    marks = dict(CAPABILITY_OF)
    binding = RootScopeBinding(POLICY, TOOLS, LIMITS, 3600.0, marks)
    marks["shell_run"] = "execution"
    marks.pop("ws_read")
    assert dict(binding.capability_of) == CAPABILITY_OF
    with pytest.raises(TypeError):
        binding.capability_of["shell_run"] = "execution"  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        binding.capability_of = {}  # type: ignore[misc]
    assert dict(RootScopeBinding(POLICY, TOOLS, LIMITS, 3600.0).capability_of) == {}

    with pytest.raises(ValueError, match="ghost"):
        RootScopeBinding(POLICY, TOOLS, LIMITS, 3600.0, {"ghost": "tasks"})
    with pytest.raises(TypeError, match="capability_of"):
        RootScopeBinding(POLICY, TOOLS, LIMITS, 3600.0, "tasks")  # type: ignore[arg-type]


@pytest.mark.postgres
def test_root_scope_binding_scope_narrows_to_chat(policy_db: Any) -> None:
    """Every stage-2 run starts in Work: the binding's call stays `(uow, principal, now)` and returns the Work
    scope, the six tools. The binding holds the tools and the capability map a router needs, so narrowing that
    scope to Chat with them gives the two tools Chat keeps (03.23 adds `start(mode)`)."""
    client = _new_id("client")
    tenant = "tenant-1"
    who = _principal(*EVERY_SCOPE, client_id=client, tenant_id=tenant)
    binding = RootScopeBinding(POLICY, TOOLS, LIMITS, 3600.0, CAPABILITY_OF)

    async def go(engine: AsyncEngine) -> c.RunScope:
        units = SqlUnitOfWorkFactory(engine)
        async with units(c.Scope(client_id=client, tenant_id=CLIENT_WIDE_TENANT)) as uow:
            await record_revision(uow, client, POLICY, author="chat@1", effective_at=NOW)
        async with units(c.Scope(client_id=client, tenant_id=tenant)) as uow:
            scope, _ = await binding(uow, who, NOW)
        return scope

    work = policy_db.run(go)

    assert work.allowed_tools == frozenset(KEPT + DROPPED)
    chat = route_mode(work, "chat", principal=who, tools=binding.tools, capability_of=binding.capability_of)
    assert chat.allowed_tools == frozenset(KEPT)
    assert chat.deadline == dt.datetime(2026, 10, 12, 10, 0, tzinfo=timezone.utc)  # NOW (09:00) + 3600 s

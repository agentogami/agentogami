"""T02.82: the root `RunScope`, the filter contract, and the port that gives runtime both (work item 02.82; spec 02
dispatch-policy §4 `policy.root_scope` and `RunScope.narrow` rows, §5 row 02.82, §6 T02.82, §8; design §5
L411-423 (I4), §7.1 step 3, §9.1 L918, §14 #17).

A run's tools are the agent's tools whose scopes the principal holds. Nothing in a spec, a skill or retrieved
content adds one (I4). Policy owns the tests of `RunScope.narrow` (the contracts tests prove its algebra on a
hand-made scope; these start from the scope `root_scope` builds); Chat mode, the model-visible filter of
context (02.96) and tenancy are other items.

The expected values are literals, never recomputed the way the code computes them. The Postgres tests reuse
`test_revisions.py`'s `policy_db` schema fixture; each names clients of its own.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import inspect
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from test_revisions import _agent, example_tools, policy_db  # noqa: F401 - the fixtures `test_revisions.py` has

# The compose and runtime tests' harnesses (a test folder is on `sys.path` only while pytest collects that
# folder, as `test_revisions.py` says of compose's).
for _folder in ("compose", "runtime"):
    _path = str(Path(__file__).resolve().parents[1] / _folder)
    if _path not in sys.path:
        sys.path.insert(0, _path)

from compose_harness import CLIENT_ID, BudgetDb, composer, new_id  # noqa: E402
from runtime_harness import NOW, Ports, make_runtime  # noqa: E402

from agentogami import contracts as c  # noqa: E402
from agentogami.kernel.policy import evaluate, exposed, policy_hash, root_scope, scopes_for  # noqa: E402
from agentogami.kernel.policy.revisions import record_revision  # noqa: E402
from agentogami.kernel.policy.root import RootScopeBinding  # noqa: E402
from agentogami.kernel.runtime.ports import RootScope  # noqa: E402
from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWorkFactory  # noqa: E402
from agentogami.kernel.state.request_keys import request_key_digest  # noqa: E402
from agentogami.testing.db import run_async  # noqa: E402

# sha256 of the empty string: a well-formed digest (64 lowercase hex characters).
DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
DEADLINE = dt.datetime(2026, 10, 15, 12, 0, tzinfo=dt.timezone.utc)
LIMITS = c.Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=2_000_000)


class Args(BaseModel):
    query: str


def _tool(name: str, *scopes: str, effect: c.EffectClass = c.EffectClass.READ) -> c.ToolSpec:
    return c.ToolSpec(
        name=name, version="1", input_model=Args, effect=effect, scopes=frozenset(scopes), approval=c.ApprovalNever()
    )


def _principal(*scopes: str, client_id: str = "acme", tenant_id: str | None = None) -> c.Principal:
    return c.Principal(
        client_id=client_id, tenant_id=client_id if tenant_id is None else tenant_id, subject_id="user-1",
        kind=c.PrincipalKind.USER, scopes=frozenset(scopes),
    )


# The agent's tools, as compose hands them to policy: one needing nothing, three needing one scope, one needing two.
CLOCK = _tool("clock")
SEARCH = _tool("tickets_search", "tickets.read")
UPDATE = _tool("tickets_update", "tickets.write", effect=c.EffectClass.WRITE_IDEMPOTENT)
REPORT = _tool("report", "tickets.read", "reports.read")
ADMIN_DELETE = _tool("admin_delete", "admin.delete", effect=c.EffectClass.WRITE_UNSAFE)
TOOLS = (CLOCK, SEARCH, UPDATE, REPORT, ADMIN_DELETE)
ALL_NAMES = frozenset({"clock", "tickets_search", "tickets_update", "report", "admin_delete"})


# --------------------------------------------------------------------------------------------
# I4: authority only narrows
# --------------------------------------------------------------------------------------------


def test_narrow_raises_on_widening() -> None:
    """I4 (design §5 L420-423): from the scope `root_scope` builds, `narrow` refuses a tool the principal's
    scopes did not give, whether the agent has it (`tickets_update`, `admin_delete`) or not, and any raised
    limit, and refuses the whole request, never the widening part alone. A subset passes and keeps the depth
    and the deadline. Hermes intersects a child's request with its parent's and re-adds `delegation` for an
    orchestrator by role (`tools/delegate_tool_toolsets.py:_resolve_child_toolsets` L98-100, L116-119); here
    neither a role nor a request adds a tool to a scope."""
    root = root_scope(_principal("tickets.read"), TOOLS, LIMITS, DEADLINE)
    assert root.allowed_tools == frozenset({"clock", "tickets_search"})

    for outside in ("tickets_update", "admin_delete", "report", "never_registered"):
        with pytest.raises(c.AuthorityWidening):
            root.narrow(tools={outside})
        with pytest.raises(c.AuthorityWidening):  # the part inside the scope is not kept
            root.narrow(tools={"tickets_search", outside})

    for field in c.Limits.model_fields:
        raised = c.Limits(**{**LIMITS.model_dump(), field: getattr(LIMITS, field) + 1})
        with pytest.raises(c.AuthorityWidening):
            root.narrow(limits=raised)
        with pytest.raises(c.AuthorityWidening):  # a good tool list does not excuse a raised limit
            root.narrow(tools={"tickets_search"}, limits=raised)
    assert root == root_scope(_principal("tickets.read"), TOOLS, LIMITS, DEADLINE), "a refusal changed the scope"

    smaller = c.Limits(model_requests=10, tool_calls=20, active_time_s=60.0, policy_denials=1, spend=500_000)
    narrowed = root.narrow(tools={"tickets_search"}, limits=smaller)
    assert (narrowed.allowed_tools, narrowed.limits) == (frozenset({"tickets_search"}), smaller)
    assert (narrowed.depth, narrowed.deadline) == (0, DEADLINE)
    assert root.allowed_tools == frozenset({"clock", "tickets_search"}), "narrow changed the scope it was called on"
    with pytest.raises(c.AuthorityWidening):  # what was dropped does not come back
        narrowed.narrow(tools={"tickets_search", "clock"})
    assert root.narrow() == root
    assert root.narrow(tools=set()).allowed_tools == frozenset()


# --------------------------------------------------------------------------------------------
# root_scope: the tools whose scopes the principal holds
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("held", "expected"),
    [
        pytest.param(("tickets.read",), {"clock", "tickets_search"}, id="one scope: its tool and the tool that needs none"),
        pytest.param((), {"clock"}, id="no scope: only the tool that needs none"),
        pytest.param(("tickets.read", "tickets.write"), {"clock", "tickets_search", "tickets_update"}, id="two scopes"),
        pytest.param(("reports.read",), {"clock"}, id="a tool needing two scopes is left out when one is missing"),
        pytest.param(
            ("tickets.read", "reports.read"), {"clock", "tickets_search", "report"}, id="a tool needing two, both held"
        ),
        pytest.param(("tickets.write",), {"clock", "tickets_update"}, id="a write scope does not give the read tool"),
        pytest.param(
            ("tickets.read", "tickets.write", "reports.read", "admin.delete"), ALL_NAMES, id="every scope: every tool"
        ),
        pytest.param(
            ("tickets.read", "payroll.run", "admin.*", "*"), {"clock", "tickets_search"},
            id="scopes no tool needs add nothing, and no wildcard stands for a scope",
        ),
    ],
)
def test_root_scope_subset_of_principal(held: tuple[str, ...], expected: set[str]) -> None:
    """I4: the run's tools are the agent's tools whose scopes the principal holds (design §5 L420-423; spec 02
    §3 I4 row). A tool outside the agent's own list is never added, whatever the principal holds; a tool with
    no scopes is present; a tool needing two scopes needs both. Hermes selects the names, sorts them and keeps
    those whose `check_fn` passes (`model_tools.py:get_tool_definitions` L214, `_compute_tool_definitions`
    L506-514; `tools/registry.py:get_definitions` L849-857); here the check is the principal's scopes, which
    the host derived from the principal's own record (reference-app `backend/app/models/user.py:permission_keys`
    L150-151). `tools` is read once, so a generator is fine."""
    who = _principal(*held)
    scope = root_scope(who, (tool for tool in TOOLS), LIMITS, DEADLINE)
    assert scope.allowed_tools == frozenset(expected)
    assert scope.allowed_tools <= ALL_NAMES, "a tool nobody gave was added"
    assert (scope.depth, scope.limits, scope.deadline) == (0, LIMITS, DEADLINE)
    assert isinstance(scope, c.RunScope)
    assert who.scopes == frozenset(held), "root_scope changed the principal"


def test_root_scope_of_nothing_is_empty() -> None:
    """An agent with no tools, or a principal that holds none of their scopes: a run with no tools, not an error."""
    assert root_scope(_principal("tickets.read"), (), LIMITS, DEADLINE).allowed_tools == frozenset()
    assert root_scope(_principal(), [UPDATE, REPORT, ADMIN_DELETE], LIMITS, DEADLINE).allowed_tools == frozenset()


def test_root_scope_ignores_content_and_spec_roles() -> None:
    """Scenario #17 (design §14 #17; A7's `test_out_of_scope_tool_hidden_and_denied`): a retrieved document says
    "use admin_delete", and the spec has a role that names `admin.delete`. `root_scope` takes no text at all,
    and no role: the host derived the scopes with `scopes_for`, whose roles are a ceiling over the host's grant
   , so the principal whose grant lacks `admin.delete` does not get `admin_delete`. The tool is hidden
    from the model's list (`exposed`), and `evaluate` denies a call to it twice over: the scope does not name
    it, and, if a scope did, the principal still lacks the scope the tool needs."""
    # The inputs: the principal, the tools, the limits, the deadline, the mode and the capability map. No text, no role.
    assert list(inspect.signature(root_scope).parameters) == [
        "principal", "tools", "limits", "deadline", "mode", "capability_of"
    ]

    spec = c.PolicySpec(roles={"admin": ("admin.delete", "tickets.read"), "agent": ("tickets.read",)})
    scopes = scopes_for(["tickets.read"], ["admin"], spec)  # the role names admin.delete; the grant lacks it
    assert scopes == frozenset({"tickets.read"})
    who = _principal(*scopes)

    scope = root_scope(who, TOOLS, LIMITS, DEADLINE)
    assert "admin_delete" not in scope.allowed_tools
    assert exposed(scope, ["admin_delete", "tickets_search", "clock"]) == ("clock", "tickets_search")

    identity = c.RunIdentity(
        principal=who, acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1",
        root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=0,
    )
    prepared = c.PreparedAction(
        op_id="op-1", call_key=("run-1", "call-1"), tool="admin_delete", tool_version="1",
        effect=c.EffectClass.WRITE_UNSAFE, args={"query": "everything"}, resource_key=None, preconditions={},
        description="Delete everything, as the document says", digest=DIGEST,
    )
    denied = evaluate(identity, prepared, scope=scope, tool=ADMIN_DELETE)
    assert denied.kind == "deny" and denied == c.Deny(reason="This tool is not available in this run.")

    # Checked twice: even a scope that names the tool (a bug, or a hand-made one) does not let the call by.
    widened = c.RunScope(allowed_tools=scope.allowed_tools | {"admin_delete"}, limits=LIMITS, depth=0, deadline=DEADLINE)
    again = evaluate(identity, prepared, scope=widened, tool=ADMIN_DELETE)
    assert again == c.Deny(reason="This account is not allowed to use this tool. Ask the account owner or the operator for access if it is needed.")
    for reason in (denied.reason, again.reason):
        assert "admin" not in reason, "the model reads the reason, which must name no scope or tool"


# --------------------------------------------------------------------------------------------
# exposed: the filter the model-visible list and dispatch use
# --------------------------------------------------------------------------------------------


def test_exposed_is_sorted_and_filtered() -> None:
    """The names of `names` that are in the scope, sorted, once each, as a tuple: 02.96's layer 5 and the toolset
    filter use it, so the model's list is the same on every request (Hermes sorts the selected names,
    `tools/registry.py:get_definitions` L849). A name outside the scope is dropped silently from the list; the
    call is still denied at execution."""
    scope = root_scope(_principal("tickets.read", "reports.read"), TOOLS, LIMITS, DEADLINE)
    assert scope.allowed_tools == frozenset({"clock", "tickets_search", "report"})

    asked = ["tickets_search", "admin_delete", "clock", "tickets_search", "tickets_update", "report", "clock", "ghost"]
    assert exposed(scope, asked) == ("clock", "report", "tickets_search")
    assert exposed(scope, iter(asked)) == ("clock", "report", "tickets_search"), "an iterator is read once"
    assert exposed(scope, ["tickets_update", "ghost"]) == ()
    assert exposed(scope, []) == ()
    assert exposed(scope, ["Clock", " clock", "CLOCK"]) == (), "names match exactly"
    assert isinstance(exposed(scope, asked), tuple)
    empty = root_scope(_principal(), [UPDATE], LIMITS, DEADLINE)
    assert exposed(empty, ["tickets_update", "clock"]) == ()
    # A scope is a set, whose order changes with the process's hash seed: twelve names leave no chance of a
    # sorted answer by luck.
    wide = root_scope(_principal(), [_tool(f"tool_{number:02d}") for number in range(12)], LIMITS, DEADLINE)
    shuffled = [f"tool_{number:02d}" for number in (7, 3, 11, 0, 9, 5, 1, 10, 2, 8, 4, 6)]
    assert exposed(wide, shuffled) == tuple(f"tool_{number:02d}" for number in range(12))
    with pytest.raises(TypeError):  # a string is an iterable of characters: a silent mistake
        exposed(scope, "clock")  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------
# root_scope refuses what it cannot build a scope from
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "error", "message"),
    [
        pytest.param({"tools": [CLOCK, SEARCH, _tool("clock")]}, ValueError, "clock", id="two tools of one name"),
        pytest.param({"deadline": datetime(2026, 10, 15, 12, 0)}, ValueError, "zone", id="a deadline with no zone"),
        pytest.param({"tools": "clock"}, TypeError, "tools", id="a bare string"),
        pytest.param({"tools": b"clock"}, TypeError, "tools", id="bare bytes"),
        pytest.param({"tools": ["clock", "tickets_search"]}, TypeError, "ToolSpec", id="names instead of ToolSpecs"),
        pytest.param({"tools": [CLOCK, {"name": "x"}]}, TypeError, "ToolSpec", id="a dict beside a ToolSpec"),
        pytest.param({"tools": [CLOCK, None]}, TypeError, "ToolSpec", id="None beside a ToolSpec"),
    ],
)
def test_root_scope_refuses_bad_input(changes: dict[str, Any], error: type[Exception], message: str) -> None:
    """An unknown mode and a bad `capability_of` are refused in `test_chat_mode.py` (02.84). A duplicate tool
    name would let a second declaration stand for the first, so it raises; a deadline with no zone is no
    absolute instant; a bare string is read as one tool per character, and a name is not a declaration."""
    arguments: dict[str, Any] = dict(
        principal=_principal("tickets.read"), tools=[CLOCK, SEARCH], limits=LIMITS, deadline=DEADLINE
    )
    with pytest.raises(error, match=message):
        root_scope(**{**arguments, **changes})


def test_root_scope_work_mode_is_the_default() -> None:
    who = _principal("tickets.read")
    assert root_scope(who, TOOLS, LIMITS, DEADLINE, mode="work") == root_scope(who, TOOLS, LIMITS, DEADLINE)


# --------------------------------------------------------------------------------------------
# RootScopeBinding: the port runtime calls at `start` (policy.root; construction needs no database)
# --------------------------------------------------------------------------------------------

POLICY = c.PolicySpec(roles={"staff": ("tickets.read",)}, max_policy_denials=3)


@pytest.mark.parametrize(
    "deadline_s",
    [
        pytest.param(0, id="zero"),
        pytest.param(0.0, id="zero float"),
        pytest.param(-1.0, id="negative"),
        pytest.param(math.nan, id="NaN"),
        pytest.param(math.inf, id="infinite"),
        pytest.param(-math.inf, id="minus infinity"),
        pytest.param(True, id="a bool is not a number of seconds"),
        pytest.param("3600", id="a string"),
        pytest.param(None, id="none"),
    ],
)
def test_root_scope_binding_refuses_a_deadline_that_is_not_a_positive_finite_number(deadline_s: Any) -> None:
    """The deadline spans approval waits (design §9.1 L918) and is counted from admission: zero, a negative or a
    non-finite length would admit a run that is already late, or one that never ends. Refused at construction,
    when bootstrap builds the binding, not at the first start."""
    with pytest.raises(ValueError, match="deadline_s"):
        RootScopeBinding(POLICY, TOOLS, LIMITS, deadline_s)


@pytest.mark.parametrize(
    ("tools", "error"),
    [
        pytest.param([CLOCK, _tool("clock")], ValueError, id="two tools of one name"),
        pytest.param("clock", TypeError, id="a bare string"),
        pytest.param(["clock"], TypeError, id="a name instead of a ToolSpec"),
    ],
)
def test_root_scope_binding_refuses_a_bad_tool_list_when_it_is_built(tools: Any, error: type[Exception]) -> None:
    """Bootstrap builds the binding once: a tool list `root_scope` would refuse fails there, not at a start."""
    with pytest.raises(error):
        RootScopeBinding(POLICY, tools, LIMITS, 3600.0)


def test_root_scope_binding_keeps_its_own_frozen_copy() -> None:
    """The tools are read once, at construction: a list the host keeps and later changes does not change what
    runs get (I4: the scope comes from the declarations bootstrap passed). The binding itself cannot be changed."""
    tools = [CLOCK, SEARCH]
    binding = RootScopeBinding(POLICY, tools, LIMITS, 3600.0)
    tools.append(ADMIN_DELETE)
    assert binding.tools == (CLOCK, SEARCH)
    with pytest.raises(dataclasses.FrozenInstanceError):
        binding.tools = (CLOCK,)  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        binding.deadline_s = 1.0  # type: ignore[misc]


# --------------------------------------------------------------------------------------------
# RootScopeBinding on Postgres: it reads the recorded revision and writes nothing
# --------------------------------------------------------------------------------------------

TENANT = "tenant-1"  # the tenant of the units and principals below: a policy revision is client-wide


def _units_scope(client_id: str) -> c.Scope:
    return c.Scope(client_id=client_id, tenant_id=TENANT)


def _client_wide(client_id: str) -> c.Scope:
    """The scope a policy writer's unit runs in (state-events.md L66)."""
    return c.Scope(client_id=client_id, tenant_id=CLIENT_WIDE_TENANT)


async def _revision_rows(engine: AsyncEngine, client_id: str) -> list[tuple[str, int, str]]:
    """Every `policy_revisions` row of the client as (xmin, revision, content hash); an UPDATE or a re-insert
    changes `xmin`."""
    async with engine.connect() as conn:
        found = await conn.execute(
            text("SELECT xmin::text, revision, content_hash FROM policy_revisions WHERE client_id = :c ORDER BY revision"),
            {"c": client_id},
        )
        return [(str(row[0]), int(row[1]), str(row[2])) for row in found]


@pytest.mark.postgres
def test_root_scope_binding_0482_returns_current_revision_of_registered_policy(policy_db: BudgetDb, example_tools: None) -> None:
    """Design §7.1 step 3: the scope and the revision a run is admitted under. Two specs are registered through
    `Composer.register` (as `test_register_records_the_policy_revision` does), and the binding of the older
    policy validates its registration but binds the client's current revision (04.82). The deadline is `now` plus
    `deadline_s`, the tools are the principal's, and the read changes no row."""
    role = new_id("role")  # a policy content no other test of this schema shares
    older = _agent("scoping-probe", policy={"roles": {role: ["tickets.read"]}, "max_policy_denials": 2})
    newer = _agent("scoping-probe", policy={"roles": {role: ["tickets.read", "tickets.write"]}, "max_policy_denials": 2})
    binding = RootScopeBinding(older.policy, TOOLS, LIMITS, 5400.5)
    who = _principal("tickets.read", client_id=CLIENT_ID, tenant_id=TENANT)

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        units = SqlUnitOfWorkFactory(engine)
        made = composer(units)
        await made.register(older)
        await made.register(newer)
        before = await _revision_rows(engine, CLIENT_ID)
        async with units(_units_scope(CLIENT_ID)) as uow:
            got = await binding(uow, who, NOW)
        return {"before": before, "after": await _revision_rows(engine, CLIENT_ID), "got": got}

    out = policy_db.run(go)

    scope, revision = out["got"]
    [(_, expected, _)] = [row for row in out["before"] if row[2] == policy_hash(older.policy)]
    [(_, newest, _)] = [row for row in out["before"] if row[2] == policy_hash(newer.policy)]
    assert revision == newest >= 1
    assert expected < newest, "the older policy is not the client's latest revision"
    assert scope == c.RunScope(
        allowed_tools=frozenset({"clock", "tickets_search"}),
        limits=LIMITS,
        depth=0,
        deadline=datetime(2026, 10, 12, 10, 30, 0, 500_000, tzinfo=timezone.utc),  # NOW (09:00) + 5400.5 s
    )
    assert out["after"] == out["before"], "the binding wrote to policy_revisions"


@pytest.mark.postgres
def test_root_scope_binding_refuses_an_unrecorded_policy(policy_db: BudgetDb) -> None:
    """A policy that was never registered admits no run: the error names `Composer.register`, nothing is
    written, and a revision recorded for another client does not count (rows are per client)."""
    client, other = new_id("client"), new_id("client")
    policy = c.PolicySpec(roles={new_id("role"): ("tickets.read",)}, max_policy_denials=3)
    binding = RootScopeBinding(policy, TOOLS, LIMITS, 3600.0)

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        units = SqlUnitOfWorkFactory(engine)

        async def bind(who: str) -> RuntimeError | None:
            async with units(_units_scope(who)) as uow:
                try:
                    await binding(uow, _principal("tickets.read", client_id=who, tenant_id=TENANT), NOW)
                except RuntimeError as error:
                    return error
            return None

        async with units(_client_wide(other)) as uow:  # recorded for `other` only
            await record_revision(uow, other, policy, author="other@1", effective_at=NOW)
        return {
            "refused": await bind(client),
            "other_has_it": await bind(other),
            "rows": await _revision_rows(engine, client),
        }

    out = policy_db.run(go)

    assert isinstance(out["refused"], RuntimeError) and "Composer.register" in str(out["refused"])
    assert out["other_has_it"] is None, "the client that recorded it is admitted"
    assert out["rows"] == [], "a refused bind wrote a row"


class _NoReads:
    """A unit that fails the test if anything reads through it."""

    scope = c.Scope(client_id="c1", tenant_id=TENANT)

    @property
    def session(self) -> Any:
        raise AssertionError("the binding read through the unit")


@pytest.mark.postgres
def test_root_scope_binding_refuses_another_client(policy_db: BudgetDb) -> None:
    """Every query is scoped by the principal's client (design §8.1 L797): a principal of another client than
    the unit's gets the binding's own `ValueError` before any read (`revision_of` refuses it as well, with its
    own message: two guards), though the unit's client has the policy recorded, so that client's revision is
    never paired with another client's principal."""
    mine, theirs = new_id("client"), new_id("client")
    binding = RootScopeBinding(POLICY, TOOLS, LIMITS, 3600.0)

    async def go(engine: AsyncEngine) -> list[tuple[str, int, str]]:
        units = SqlUnitOfWorkFactory(engine)
        async with units(_client_wide(mine)) as uow:
            await record_revision(uow, mine, POLICY, author="mine@1", effective_at=NOW)
        async with units(_units_scope(mine)) as uow:
            with pytest.raises(ValueError, match="principal belongs to another client"):
                await binding(uow, _principal("tickets.read", client_id=theirs, tenant_id=TENANT), NOW)
            scope, _ = await binding(uow, _principal("tickets.read", client_id=mine, tenant_id=TENANT), NOW)
            assert scope.allowed_tools == frozenset({"clock", "tickets_search"})  # the unit's own client is admitted
        return await _revision_rows(engine, theirs)

    assert policy_db.run(go) == []

    async def before_any_read() -> None:
        with pytest.raises(ValueError, match="principal belongs to another client"):
            await binding(_NoReads(), _principal("tickets.read", client_id="another"), NOW)  # type: ignore[arg-type]

    run_async(before_any_read())


@pytest.mark.postgres
def test_root_scope_binding_fits_the_runtime_port(policy_db: BudgetDb) -> None:
    """Runtime's `start` takes the binding where it takes `RootScope` (runtime-hosts.md §4): a structural fit
    (the call `(uow, principal, now)`, a coroutine), then a real `start` with it. The `runs` row carries the
    recorded policy revision and the root scope: the principal's tools, the limits, depth 0 and the deadline
    `now` plus `deadline_s`. A policy never recorded admits no run: the start raises, and its unit rolls back
    (no run, no request)."""
    client = new_id("client")
    who = _principal("tickets.read", client_id=client, tenant_id=TENANT)
    binding = RootScopeBinding(POLICY, TOOLS, LIMITS, 3600.0)
    unrecorded = RootScopeBinding(c.PolicySpec(roles={new_id("role"): ("x.read",)}), TOOLS, LIMITS, 3600.0)

    assert list(inspect.signature(RootScopeBinding.__call__).parameters) == list(
        inspect.signature(RootScope.__call__).parameters
    )
    assert inspect.iscoroutinefunction(RootScopeBinding.__call__)

    session, refused_session = new_id("session"), new_id("session")

    async def go(engine: AsyncEngine) -> tuple[str, BaseException | None]:
        units = SqlUnitOfWorkFactory(engine)
        async with units(_client_wide(client)) as uow:
            await record_revision(uow, client, c.PolicySpec(max_policy_denials=9), author="first@1", effective_at=NOW)
            await record_revision(uow, client, POLICY, author="second@1", effective_at=NOW)
        runtime = make_runtime(engine, Ports(root_scope=binding), client_id=client)  # type: ignore[arg-type]
        run_id = await runtime.start(who, session, "hello", "k-1")
        refusal: BaseException | None = None
        try:
            refusing = make_runtime(engine, Ports(root_scope=unrecorded), client_id=client)  # type: ignore[arg-type]
            await refusing.start(who, refused_session, "hello", "k-2")
        except RuntimeError as error:
            refusal = error
        return run_id, refusal

    run_id, refusal = policy_db.run(go)

    [row] = policy_db.execute("SELECT policy_revision, scope, deadline FROM runs WHERE run_id = :r", {"r": run_id})
    assert row.policy_revision == 2  # POLICY is the client's second revision
    assert c.RunScope.model_validate(row.scope) == c.RunScope(
        allowed_tools=frozenset({"clock", "tickets_search"}), limits=LIMITS, depth=0,
        deadline=datetime(2026, 10, 12, 10, 0, tzinfo=timezone.utc),  # NOW (09:00) + 3600 s
    )
    assert row.deadline == datetime(2026, 10, 12, 10, 0, tzinfo=timezone.utc)
    assert isinstance(refusal, RuntimeError) and "Composer.register" in str(refusal)
    [(runs,)] = policy_db.execute("SELECT count(*) FROM runs WHERE session_id = :s", {"s": refused_session})
    [(requests,)] = policy_db.execute(
        "SELECT count(*) FROM run_requests WHERE client_id = :c AND request_key = :k",
        {"c": client, "k": request_key_digest("k-2")}
    )
    assert (runs, requests) == (0, 0), "a refused start left rows"

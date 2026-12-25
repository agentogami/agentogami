"""T02.83: tenancy, accounts as tenants and users as subjects (work item 02.83; P-DP1 and spec 02
dispatch-policy §3 L24 and L26, §5 row 02.83, §6 T02.83, §10 P-DP1; runtime-hosts.md §5 row 02.42; design §5 L408,
§8.1 L796-797, §14 #12, §16 A3 L1482; state-events.md §4 "Client-wide rows").

The hosted platform is one deployment: `client_id` is the platform, each account is a `tenant_id` and each of its
users a `subject_id`. `principal_for` is that mapping in one place (02.42's authenticator calls it), `scope_of` is
the tenancy every repository query takes from a principal, and scenario #12 is what they buy: another account's
id in arguments returns nothing, and reads exactly like an id that does not exist.

What 02.10 already proves (a repository refuses to be built without a `Scope`; a tenant scope, another client's
and the system scope each read what they should) is in `tests/kernel/state/test_state_repositories.py` and not
repeated. This file proves the part 02.83 adds: the scope that comes from a principal, built for two accounts of
one deployment that share a user id, and a sweep that makes a repository read added later show up here until it is
probed. The Postgres tests reuse `test_revisions.py`'s `policy_db` schema fixture and its seeds' style; each names
accounts of its own.

The expected values are literals, never recomputed the way the code computes them.
"""

from __future__ import annotations

import dataclasses
import inspect
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert
from test_revisions import policy_db  # noqa: F401 - the schema fixture `test_revisions.py` has

# The runtime tests' harness (a test folder is on `sys.path` only while pytest collects that folder, as
# `test_revisions.py` and `test_narrow.py` say of theirs).
_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

from compose_harness import BudgetDb, new_id  # noqa: E402
from runtime_harness import NOW, Ports, make_runtime, run_values  # noqa: E402

from agentogami.contracts import Conflict, NotFound, PolicySpec, Principal, PrincipalKind, Scope  # noqa: E402
from agentogami.kernel import state  # noqa: E402
from agentogami.kernel.budget.scopes import open_root_scope, principal_key  # noqa: E402
from agentogami.kernel.policy import principal_for, scope_of  # noqa: E402
from agentogami.kernel.policy.tenancy import CLIENT_WIDE_TENANT  # noqa: E402
from agentogami.kernel.state import repositories, tables  # noqa: E402
from agentogami.kernel.state.repositories import (  # noqa: E402
    ApprovalRepository,
    ArtifactRepository,
    OperationRepository,
    ReservationRepository,
    RunRepository,
    SegmentRepository,
    SessionGrantRepository,
    ToolCallIndexRepository,
)

PLATFORM = "platform"  # the one deployment's client id (P-DP1)
USER = "u-7"  # one user id, in two accounts: the case a subject id alone cannot tell apart

# The ceiling: what the deployment's spec lets each role do. `admin.delete` is granted by the host's record
# below, but no role of the spec gives it.
SPEC = PolicySpec(roles={"member": ("tickets.read", "tickets.write"), "viewer": ("tickets.read",)})
GRANTED = ("tickets.read", "tickets.write", "admin.delete")


# --------------------------------------------------------------------------------------------
# The mapping: account -> tenant_id, user -> subject_id (no database)
# --------------------------------------------------------------------------------------------


def test_account_maps_to_tenant() -> None:
    """P-DP1: two accounts of one deployment give principals that share the client and differ in tenant. A user is
    a subject, and the same user id in two accounts is two principals with two budget keys. `scope_of` gives each
    its own tenant scope, never the system scope. The scopes are the host's grant under the spec's roles as a
    ceiling. An empty id and the reserved client-wide tenant `*` are refused."""
    acme = principal_for(PLATFORM, "acct-acme", USER, granted=GRANTED, roles=["member"], spec=SPEC)
    globex = principal_for(PLATFORM, "acct-globex", USER, granted=GRANTED, roles=["viewer"], spec=SPEC)

    assert (acme.client_id, acme.tenant_id, acme.subject_id, acme.kind) == (
        "platform", "acct-acme", "u-7", PrincipalKind.USER
    )
    assert (globex.client_id, globex.tenant_id, globex.subject_id, globex.kind) == (
        "platform", "acct-globex", "u-7", PrincipalKind.USER
    )
    assert acme != globex
    assert principal_for(
        PLATFORM, "acct-acme", "u-8", granted=(), roles=(), spec=SPEC, kind=PrincipalKind.SERVICE
    ).kind is PrincipalKind.SERVICE

    # One user id in two accounts: two principals, so two principal budget rows (budget's `principal_key`).
    assert principal_key(acme.tenant_id, acme.subject_id) == '["acct-acme","u-7"]'
    assert principal_key(globex.tenant_id, globex.subject_id) == '["acct-globex","u-7"]'

    # The scope every repository query takes: the principal's client and its own tenant, never `tenant_id=None`.
    assert scope_of(acme) == Scope(client_id="platform", tenant_id="acct-acme")
    assert scope_of(globex) == Scope(client_id="platform", tenant_id="acct-globex")
    for who in (acme, globex):
        assert scope_of(who).tenant_id is not None
        assert scope_of(who) != Scope.system(PLATFORM)

    # The spec's roles are a ceiling over the host's grant, never a grant of their own.
    assert acme.scopes == frozenset({"tickets.read", "tickets.write"})  # `admin.delete` was granted, no role gives it
    assert globex.scopes == frozenset({"tickets.read"})
    no_roles = principal_for(PLATFORM, "acct-acme", "u-9", granted=GRANTED, roles=(), spec=PolicySpec())
    assert no_roles.scopes == frozenset(GRANTED)  # a spec with no roles narrows nothing
    named_none = principal_for(PLATFORM, "acct-acme", "u-9", granted=GRANTED, roles=(), spec=SPEC)
    assert named_none.scopes == frozenset()  # a spec with roles gives only those the record names

    # The reserved tenant is the state component's `*`: policy cannot import state (it loads SQLAlchemy), so it
    # keeps its own copy, and this keeps the two the same.
    assert CLIENT_WIDE_TENANT == state.CLIENT_WIDE_TENANT == "*"
    with pytest.raises(ValueError, match="reserved"):
        principal_for(PLATFORM, "*", USER, granted=(), roles=(), spec=SPEC)  # it would read the client-wide rows
    for client_id, account_id, user_id in (
        ("", "acct-acme", USER), (PLATFORM, "", USER), (PLATFORM, "acct-acme", ""),
        (" ", "acct-acme", USER), (PLATFORM, "\t", USER), (PLATFORM, "acct-acme", "\n"),
    ):
        with pytest.raises(ValueError, match="empty"):
            principal_for(client_id, account_id, user_id, granted=(), roles=(), spec=SPEC)
    for not_a_name in (None, 7, b"acct-acme"):
        with pytest.raises(TypeError, match="string"):
            principal_for(PLATFORM, not_a_name, USER, granted=(), roles=(), spec=SPEC)  # type: ignore[arg-type]


def test_scope_of_refuses_the_client_wide_tenant() -> None:
    """A principal built without `principal_for` (a host that skipped the mapping) with tenant `*` gets no scope:
    the scope of the client-wide rows (`spec_snapshots`, `policy_revisions`, the deployment budget row) is the
    jobs' to name, and no principal's (state-events.md L66). Any other tenant is that tenant's own scope."""
    def built_by_hand(tenant_id: str) -> Principal:
        return Principal(
            client_id=PLATFORM, tenant_id=tenant_id, subject_id=USER, kind=PrincipalKind.USER, scopes=frozenset()
        )

    for tenant_id in ("acct-acme", "u1", "a*"):
        assert scope_of(built_by_hand(tenant_id)) == Scope(client_id="platform", tenant_id=tenant_id)
    with pytest.raises(ValueError, match="reserved"):
        scope_of(built_by_hand("*"))


# --------------------------------------------------------------------------------------------
# Every repository read is scoped by the principal (Postgres)
# --------------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Account:
    """One account of the deployment: its principal and the rows written for it, 02.10's way (a row per table,
    inserted directly with the account's client and tenant)."""

    principal: Principal
    run_id: str
    session_id: str
    artifact_name: str
    artifact_id: str
    tool_call_id: str
    op_id: str
    approval_id: str
    grant_id: str
    unresolved_op_ids: tuple[str, ...]
    unknown_resource_key: str  # held by the operation whose outcome is unknown

    @property
    def tenant_id(self) -> str:
        return self.principal.tenant_id


def _account(db: BudgetDb, label: str) -> Account:
    """An account of the platform with `USER` in it, and one run, one segment, one artifact, one tool call (the
    run's index row), one reservation (an attempt record of the run, 02.56), and one operation of the run with its
    pending approval and a live session grant given on it (migration 0002, 03.01) of its own."""
    who = principal_for(PLATFORM, new_id(label), USER, granted=(), roles=(), spec=PolicySpec())
    session_id, name, artifact_id, call_id = new_id("session"), new_id("blob"), new_id("artifact"), new_id("call")
    run = run_values(session_id, "interrupted", subject_id=USER, client_id=PLATFORM, tenant_id=who.tenant_id)
    db.execute(insert(tables.runs).values(run))
    db.execute(insert(tables.run_segments).values(
        client_id=PLATFORM, tenant_id=who.tenant_id, segment_id=new_id("segment"), run_id=run["run_id"], generation=1,
        sdk_run_id=None, worker="worker-1", started_at=NOW, ended_at=None, end_reason=None,
    ))
    db.execute(insert(tables.artifacts).values(
        client_id=PLATFORM, tenant_id=who.tenant_id, artifact_id=artifact_id, name=name, sha256="a" * 64,
        size=3, media_type="text/plain", data_class="tool_result", owner=USER, run_id=run["run_id"],
        tool_call_id=new_id("call"),
    ))
    db.execute(insert(tables.message_tool_calls).values(
        client_id=PLATFORM, tenant_id=who.tenant_id, run_id=run["run_id"], tool_call_id=call_id, message_idx=0,
        tool_name="f",
    ))
    db.execute(insert(tables.reservations).values(
        client_id=PLATFORM, tenant_id=who.tenant_id, attempt_id=new_id("attempt"), run_id=run["run_id"],
        root_run_id=run["run_id"], segment_id=new_id("segment"), generation=1, purpose="main", role="main",
        model="m", currency="USD", bound=2_500, held=2_500, actual=None, status="held",
        scopes=[{"kind": "root_run", "key": run["run_id"], "period": "run"}],
    ))
    op_id, approval_id, grant_id = new_id("op"), new_id("approval"), new_id("grant")
    tenancy = {"client_id": PLATFORM, "tenant_id": who.tenant_id}
    db.execute(insert(tables.operations).values(
        **tenancy, op_id=op_id, run_id=run["run_id"], tool_call_id=call_id, tool="f", tool_version="1",
        effect="write_reconcilable", args={}, resource_key=new_id("key"), preconditions={}, description="d",
        digest="0" * 64, status="awaiting_approval", approval_id=approval_id,
    ))
    db.execute(insert(tables.approvals).values(
        **tenancy, approval_id=approval_id, op_id=op_id, run_id=run["run_id"], tool="f", tool_version="1",
        digest="0" * 64, requested_by=USER, reviewers={"roles": ["member"], "count": 1, "not_requester": False},
        policy_revision=0, expires_at=NOW, revision=0, status="pending",
    ))
    db.execute(insert(tables.session_grants).values(
        **tenancy, grant_id=grant_id, session_id=session_id, tool="f", tool_version="1", policy_revision=0,
        granted_by=USER, approval_id=approval_id,
    ))
    # 03.12/03.13: both durable uncertainty states must be visible to their
    # owner. Preserve the distinct pending approval above for its existing probes.
    unresolved = []
    for status in ("admitted", "unknown"):
        uncertain_id, held_key = new_id("unresolved-" + status), new_id("key")
        db.execute(insert(tables.operations).values(
            **tenancy, op_id=uncertain_id, run_id=run["run_id"], tool_call_id=new_id("call"),
            tool="f", tool_version="1", effect="write_unsafe", args={}, resource_key=held_key,
            preconditions={}, description="Unresolved write", digest="0" * 64, status=status,
            idempotency_key=uncertain_id, generation=1, admitted_at=NOW,
        ))
        unresolved.append(uncertain_id)
    # a declined card, for the guard that keeps a declined call from opening another card in its run
    db.execute(insert(tables.approvals).values(
        **tenancy, approval_id=new_id("declined"), op_id=unresolved[0], run_id=run["run_id"], tool="f", tool_version="1",
        digest="d" * 64, requested_by=USER, reviewers={"roles": ["member"], "count": 1, "not_requester": False},
        policy_revision=0, expires_at=NOW, revision=1, status="denied", decided_by="reviewer",
    ))
    return Account(who, str(run["run_id"]), session_id, name, artifact_id, call_id, op_id, approval_id, grant_id,
                   tuple(unresolved), held_key)


@pytest.fixture(scope="module")
def two_accounts(policy_db: BudgetDb) -> tuple[Account, Account]:
    """Accounts A and B of one deployment, each with a run, its segment and an artifact. Read-only tests share them."""
    return _account(policy_db, "acct-a"), _account(policy_db, "acct-b")


@pytest.mark.postgres
def test_queries_scoped_by_principal(policy_db: BudgetDb, two_accounts: tuple[Account, Account]) -> None:
    """Scenario #12 (design §14), through `scope_of(principal_for(...))`: account B names account A's `run_id`,
    session and artifact name, and gets what an id that does not exist gets. `get` raises `NotFound` whose message
    has the shape of a missing id's and names nothing of A's (not its tenant, not that the run exists), the
    session has no holder, no segment is listed and no artifact name is held. A reads its own rows through the same
    calls, so the empty answers are the scope's, not an empty database."""
    a, b = two_accounts
    missing = new_id("run")

    async def read(uow: Any, run_id: str, whose: Account) -> dict[str, Any]:
        try:
            run, error = await uow.runs.get(run_id), None
        except NotFound as caught:
            run, error = None, caught
        return {
            "run": run,
            "error": error,
            "holder": await uow.runs.session_holder(whose.session_id),
            "segments": await uow.segments.list_for_run(whose.run_id),
            "named": await ArtifactRepository(uow.session, uow.scope).named([whose.artifact_name, "no-such-blob"]),
        }

    mine = policy_db.in_uow(lambda uow: read(uow, a.run_id, a), scope_of(a.principal))
    assert mine["error"] is None and mine["run"].run_id == a.run_id and mine["run"].principal.tenant_id == a.tenant_id
    assert mine["holder"] is not None and mine["holder"].run_id == a.run_id
    assert [segment.run_id for segment in mine["segments"]] == [a.run_id]
    assert mine["named"] == frozenset({a.artifact_name})

    theirs = policy_db.in_uow(lambda uow: read(uow, a.run_id, a), scope_of(b.principal))
    gone = policy_db.in_uow(lambda uow: read(uow, missing, a), scope_of(b.principal))
    assert theirs["run"] is None and isinstance(theirs["error"], NotFound)
    assert theirs["holder"] is None
    assert theirs["segments"] == ()
    assert theirs["named"] == frozenset()
    # The same answer as an id that does not exist: the type and the message, with the id the only difference.
    assert type(theirs["error"]) is type(gone["error"])
    other = str(theirs["error"]).replace(a.run_id, "<id>")
    assert other == str(gone["error"]).replace(missing, "<id>") == "no run '<id>'"
    assert a.tenant_id not in str(theirs["error"])

    # And B reads its own rows through the same calls.
    own = policy_db.in_uow(lambda uow: read(uow, b.run_id, b), scope_of(b.principal))
    assert own["run"].run_id == b.run_id and own["holder"].run_id == b.run_id
    assert own["named"] == frozenset({b.artifact_name})


# What each public read of a scoped repository is asked, with an account's ids: the answer is truthy when the call
# shows that account's row, falsy when it shows nothing (a `Run`, a non-empty tuple or set, against `None` and empty).
Ask = Callable[[Any, Account], Awaitable[Any]]


async def _get_run(repository: Any, whose: Account) -> Any:
    try:
        return await repository.get(whose.run_id)
    except NotFound:
        return None


async def _session_holder(repository: Any, whose: Account) -> Any:
    return await repository.session_holder(whose.session_id)


async def _list_for_run(repository: Any, whose: Account) -> Any:
    return await repository.list_for_run(whose.run_id)


async def _named(repository: Any, whose: Account) -> Any:
    return await repository.named([whose.artifact_name])


async def _get_artifact(repository: Any, whose: Account) -> Any:
    try:
        return await repository.get(whose.artifact_id)
    except NotFound:
        return None


async def _taken(repository: Any, whose: Account) -> Any:
    return await repository.taken(whose.run_id, [whose.tool_call_id])


async def _get_by(repository: Any, row_id: str) -> Any:
    try:
        return await repository.get(row_id)
    except NotFound:
        return None


async def _get_operation(repository: Any, whose: Account) -> Any:
    return await _get_by(repository, whose.op_id)


async def _operation_by_call(repository: Any, whose: Account) -> Any:
    return await repository.by_call(whose.run_id, whose.tool_call_id)


async def _has_unresolved_writes(repository: Any, whose: Account) -> Any:
    return await repository.has_unresolved_writes(whose.run_id)


async def _unresolved_writes(repository: Any, whose: Account) -> Any:
    found = await repository.unresolved_writes(whose.run_id)
    if found:
        assert found == whose.unresolved_op_ids
    return found


async def _resource_holder(repository: Any, whose: Account) -> Any:
    found = await repository.resource_holder(whose.unknown_resource_key, whose.op_id)
    assert found in (None, "unknown")
    assert await repository.resource_holder(whose.unknown_resource_key, whose.unresolved_op_ids[-1]) is None, \
        "an operation never holds its resource against itself"
    return found


async def _get_approval(repository: Any, whose: Account) -> Any:
    return await _get_by(repository, whose.approval_id)


async def _declined_in_run(repository: Any, whose: Account) -> Any:
    return await repository.declined_in_run(whose.run_id, "d" * 64, spoken_by="nobody") or None


async def _get_grant(repository: Any, whose: Account) -> Any:
    return await _get_by(repository, whose.grant_id)


async def _list_pending(repository: Any, whose: Account) -> Any:
    # Both forms: the scope's whole list (another tenant's own approvals are in it, so only this one counts) and
    # the run's. Either one showing the approval to the other tenant is a leak.
    every = await repository.list_pending()
    of_run = await repository.list_pending(run_id=whose.run_id)
    return tuple(approval for approval in (*every, *of_run) if approval.approval_id == whose.approval_id)
async def _tool_of(repository: Any, whose: Account) -> Any:
    """`read_artifact`'s producing tool (04.37): the indexed call's tool name, or None."""
    return await repository.tool_of(whose.run_id, whose.tool_call_id)


# Every public read of every scoped repository in `agentogami.kernel.state.repositories`. A new read, or a new
# repository, is not scoped for certain until it has an entry here: `test_every_scoped_repository_read_has_a_probe`
# fails until it does.
PROBES: dict[tuple[type, str], Ask] = {
    (RunRepository, "get"): _get_run,
    (RunRepository, "session_holder"): _session_holder,
    (SegmentRepository, "list_for_run"): _list_for_run,
    (ArtifactRepository, "named"): _named,
    (ArtifactRepository, "get"): _get_artifact,
    (ToolCallIndexRepository, "taken"): _taken,
    (ToolCallIndexRepository, "tool_of"): _tool_of,
    (ReservationRepository, "list_for_run"): _list_for_run,
    (OperationRepository, "get"): _get_operation,  # 03.01
    (OperationRepository, "by_call"): _operation_by_call,  # 03.02
    (OperationRepository, "has_unresolved_writes"): _has_unresolved_writes,  # 03.12
    (OperationRepository, "unresolved_writes"): _unresolved_writes,  # 03.13
    (OperationRepository, "resource_holder"): _resource_holder,
    (ApprovalRepository, "get"): _get_approval,  # 03.01
    (ApprovalRepository, "list_pending"): _list_pending,  # 03.01
    (ApprovalRepository, "declined_in_run"): _declined_in_run,
    (SessionGrantRepository, "get"): _get_grant,  # 03.01
}


def _scoped_repositories() -> set[type]:
    """The repository classes: every subclass of `_ScopedRepository` that module `repositories` holds, and every
    one in `agentogami` that has been imported (a subclass in another module shows once that module is loaded)."""
    base = repositories._ScopedRepository
    found = {each for each in vars(repositories).values() if isinstance(each, type) and issubclass(each, base)}
    todo = [base]
    while todo:
        for each in todo.pop().__subclasses__():
            todo.append(each)
            if each.__module__.startswith("agentogami."):
                found.add(each)
    return found - {base}


def _public_reads(repository: type) -> set[str]:
    return {name for name, _ in inspect.getmembers(repository, inspect.isfunction) if not name.startswith("_")}


def test_every_scoped_repository_read_has_a_probe() -> None:
    """The sweep's own guard (design §8.1 L797: every query is scoped): the probes below list each repository class
    and each of its public reads, so a repository added later, or a read added to one, fails here until a probe
    shows that another tenant sees nothing through it."""
    found = _scoped_repositories()
    probed = {repository for repository, _ in PROBES}
    assert found == probed, (
        f"scoped repositories without a probe: {sorted(each.__name__ for each in found - probed)}; "
        f"probes of a repository that is gone: {sorted(each.__name__ for each in probed - found)}"
    )
    reads = {(repository, name) for repository in found for name in _public_reads(repository)}
    assert reads == set(PROBES), (
        f"reads without a probe: {sorted(f'{r.__name__}.{n}' for r, n in reads - set(PROBES))}; "
        f"probes of a read that is gone: {sorted(f'{r.__name__}.{n}' for r, n in set(PROBES) - reads)}"
    )


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("repository", "method"),
    [pytest.param(repository, name, id=f"{repository.__name__}.{name}") for repository, name in sorted(
        PROBES, key=lambda key: (key[0].__name__, key[1])
    )],
)
def test_each_repository_read_shows_a_tenants_rows_to_that_tenant_only(
    policy_db: BudgetDb, two_accounts: tuple[Account, Account], repository: type, method: str
) -> None:
    """Each read of each scoped repository, asked for an account's own ids: the account's principal sees its row,
    and the other account's principal, in the same deployment, sees nothing (scenario #12)."""
    a, b = two_accounts
    ask = PROBES[(repository, method)]

    def shown(by: Account, whose: Account) -> bool:
        async def go(uow: Any) -> bool:
            return bool(await ask(repository(uow.session, uow.scope), whose))

        return policy_db.in_uow(go, scope_of(by.principal))

    assert (shown(a, a), shown(b, b)) == (True, True), "a read must show the row to its own tenant"
    assert (shown(b, a), shown(a, b)) == (False, False), "a read showed another tenant's row"


@pytest.mark.postgres
def test_runtime_unresolved_writes_require_the_authenticated_tenant_and_owner(
    policy_db: BudgetDb, two_accounts: tuple[Account, Account],
) -> None:
    """Real Runtime.result never reveals uncertainty IDs across client/tenant/owner."""
    a, b = two_accounts
    missing = new_id("run")

    async def go(engine):
        runtime = make_runtime(engine, Ports(), client_id=PLATFORM)
        for own, other in ((a, b), (b, a)):
            # The older repository-only seed has no budget bookkeeping. Open
            # the real root scope as admission does before using Runtime.result.
            async with runtime._units(scope_of(own.principal)) as uow:
                run = await uow.runs.get(own.run_id)
                await open_root_scope(uow, own.run_id, run.scope.limits, "USD")
            result = await runtime.result(own.run_id, own.principal)
            assert result.unresolved_operations == own.unresolved_op_ids
            assert other.op_id not in result.unresolved_operations
            foreign_client = own.principal.model_copy(update={"client_id": "another-platform"})
            foreign_owner = own.principal.model_copy(update={"subject_id": "another-user"})
            for actor in (other.principal, foreign_client, foreign_owner):
                for run_id in (own.run_id, missing):
                    with pytest.raises(NotFound) as caught:
                        await runtime.result(run_id, actor)
                    assert str(caught.value) == f"no run {run_id!r}"
                    assert not any(op_id in str(caught.value) for op_id in own.unresolved_op_ids)
            # Direct repository scope also distinguishes the client independently
            # of Runtime's prior run/owner guard. Another client's same tenant and
            # run ID are indistinguishable from an absent run to both new reads.
            async with runtime._units(scope_of(foreign_client)) as uow:
                repository = OperationRepository(uow.session, uow.scope)
                assert await repository.has_unresolved_writes(own.run_id) is False
                assert await repository.has_unresolved_writes(missing) is False
                assert await repository.unresolved_writes(own.run_id) == ()
                assert await repository.unresolved_writes(missing) == ()
    policy_db.run(go)


@pytest.mark.postgres
def test_another_accounts_session_is_not_joined(policy_db: BudgetDb) -> None:
    """I10 per principal (design §7.1 L541-553, §14 #12): account B starts on the session id of account A's live
    run, with the same user id and the same request key, and `supersede` too. B gets a run of its own: it does not
    join A's session, is not told the session is busy, waits for nothing, and cancels nothing of A's (A's run is
    byte for byte as it was, no event is written for it, and no approval is rejected). Each account's busy
    session is its own, and each replay of the key returns that account's run."""
    a = principal_for(PLATFORM, new_id("acct-a"), USER, granted=(), roles=(), spec=PolicySpec())
    b = principal_for(PLATFORM, new_id("acct-b"), USER, granted=(), roles=(), spec=PolicySpec())
    session_id = new_id("session")

    def start(who: Principal, key: str, *, supersede: bool = False, ports: Ports | None = None) -> str:
        ports = Ports() if ports is None else ports
        return policy_db.run(lambda engine: make_runtime(engine, ports, client_id=PLATFORM).start(
            who, session_id, "hello", key, supersede=supersede
        ))

    def row_of(run_id: str) -> list[dict[str, Any]]:
        return [dict(row._mapping) for row in policy_db.execute("SELECT * FROM runs WHERE run_id = :r", {"r": run_id})]

    def events_of(run_id: str) -> list[str]:
        found = policy_db.execute("SELECT type FROM outbox_events WHERE run_id = :r ORDER BY seq", {"r": run_id})
        return [row.type for row in found]

    run_a = start(a, "k-1")
    before = (row_of(run_a), events_of(run_a))
    assert before[1] == ["run.admitted"] and before[0][0]["status"] == "admitted"  # live: A would be `session_busy`

    ports_b = Ports()
    run_b = start(b, "k-1", supersede=True, ports=ports_b)

    assert run_b != run_a
    assert (row_of(run_a), events_of(run_a)) == before
    assert (ports_b.rejector.calls, ports_b.emit.types()) == ([], ["run.admitted"])
    sessions = policy_db.execute("SELECT tenant_id, run_id, status FROM runs WHERE session_id = :s", {"s": session_id})
    assert {row.tenant_id: (row.run_id, row.status) for row in sessions} == {
        a.tenant_id: (run_a, "admitted"), b.tenant_id: (run_b, "admitted"),
    }
    assert (start(a, "k-1"), start(b, "k-1", supersede=True)) == (run_a, run_b)  # one key, two accounts, two runs

    with pytest.raises(Conflict) as busy:
        start(b, "k-2")
    assert busy.value.active_run_id == run_b and run_a not in str(busy.value)  # B's session is busy with B's run

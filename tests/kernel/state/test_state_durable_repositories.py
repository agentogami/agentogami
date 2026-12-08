"""T03.01: the typed repositories of migration 0002 and the row writes their writers call (work item
03.01; spec 03 section 4.1: "repositories require a scope derived from the `Principal`"; design
section 8.1 L796-797).

The read side is state's (`OperationRepository`, `ApprovalRepository`, `SessionGrantRepository` in
`agentogami.kernel.state.repositories`); the row writes are their writers' (dispatch's
`operation_rows`, policy's `approval_rows` and `grant_rows`), because state writes no table (02.13).
Each takes the unit of work's `Scope`: a repository cannot be built without one, a tenant scope reads
only its own rows (another tenant's are `NotFound`, like an ID that does not exist), and a write lands
in the scope's tenant, so a system scope inserts no rows. Client-scoped maintenance updates remain
permitted. The approval's status update is guarded by the revision its caller read: a stale revision
changes nothing and returns ``None``.

RETURNING whose loser gets ``None``), with changes: the guard is the approval's `revision` (design
section 5: "the optimistic concurrency token a decision names"), and every query is scoped.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from agentogami.contracts import (
    Approval,
    ApprovalStatus,
    EffectClass,
    GrantEndReason,
    NotFound,
    Operation,
    OperationStatus,
    PreparedAction,
    Principal,
    ReviewerRule,
    Scope,
    SessionGrant,
)
from agentogami.kernel.dispatch.operation_rows import insert_operation
from agentogami.kernel.policy.approval_rows import insert_approval, set_approval_status
from agentogami.kernel.policy.grant_rows import end_grant, insert_grant
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine, tables
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, SessionGrantRepository

TENANT_A = Scope(client_id="c1", tenant_id="tA")
EXPIRES = datetime(2030, 1, 1, tzinfo=timezone.utc)
DECIDED = datetime(2026, 10, 12, 9, 5, tzinfo=timezone.utc)
REVIEWERS = ReviewerRule(roles=frozenset({"supervisor"}), count=1)


def _in_unit(state_db: Any, scope: Scope, body: Any) -> Any:
    """`await body(uow)` in one unit of work of `scope`, committed."""

    async def go(engine: AsyncEngine) -> Any:
        async with SqlUnitOfWorkFactory(engine)(scope) as uow:
            return await body(uow)

    return state_db.run(go)


def _prepared(state_db: Any, **overrides: Any) -> PreparedAction:
    op_id = state_db.new_id("op")
    fields: dict[str, Any] = {
        "op_id": op_id, "call_key": (state_db.new_id("run"), state_db.new_id("call")), "tool": "workorders.create",
        "tool_version": "1", "effect": EffectClass.WRITE_RECONCILABLE, "args": {"asset_id": "A-1001", "priority": "high"},
        "resource_key": state_db.new_id("acme:asset"), "preconditions": {"expected_asset_version": 7},
        "description": "Create a high work order for asset A-1001.", "digest": "0" * 64,
    }
    fields.update(overrides)
    return PreparedAction(**fields)


def _awaiting(state_db: Any, scope: Scope = TENANT_A) -> tuple[Operation, Approval]:
    """The ask path's two rows, in one unit (spec 03 03.03): an operation awaiting its approval, and the
    pending approval of it, whose ID the operation names."""
    prepared = _prepared(state_db)
    approval_id = state_db.new_id("approval")

    async def body(uow: Any) -> tuple[Operation, Approval]:
        op = await insert_operation(uow, prepared, status=OperationStatus.AWAITING_APPROVAL, approval_id=approval_id)
        approval = await insert_approval(
            uow, approval_id=approval_id, op_id=op.op_id, run_id=op.run_id, tool=op.tool, tool_version=op.tool_version,
            digest=op.digest, requested_by="u1", reviewers=REVIEWERS, policy_revision=2, expires_at=EXPIRES,
        )
        return op, approval

    return _in_unit(state_db, scope, body)


def _grant(state_db: Any, scope: Scope = TENANT_A, **overrides: Any) -> SessionGrant:
    fields: dict[str, Any] = {
        "session_id": state_db.new_id("session"), "tool": "workorders.create", "tool_version": "1",
        "policy_revision": 2, "granted_by": "u1", "approval_id": state_db.new_id("approval"),
    }
    fields.update(overrides)
    return _in_unit(state_db, scope, lambda uow: insert_grant(uow, **fields))


def _get(state_db: Any, scope: Scope, repository: Any, row_id: str) -> Any:
    """`repository(...).get(row_id)` under `scope`, or ``None`` when it is `NotFound`."""

    async def body(uow: Any) -> Any:
        try:
            return await repository(uow.session, uow.scope).get(row_id)
        except NotFound:
            return None

    return _in_unit(state_db, scope, body)


def test_durable_repositories_require_a_scope(state_db: Any) -> None:
    """Design section 8.1 L797: no scope, no repository; and each row is seen only by its own tenant and
    by its client's system scope. Another tenant's or client's `get` is `NotFound`, and its pending list
    is empty."""
    session = AsyncSession(make_engine("postgresql+psycopg://agentogami@127.0.0.1:1/agentogami_test", pooled=False))
    principal = Principal(client_id="c1", tenant_id="tA", subject_id="u1", kind="user", scopes=frozenset())
    for repository in (OperationRepository, ApprovalRepository, SessionGrantRepository):
        for not_a_scope in (None, "c1", principal, {"client_id": "c1", "tenant_id": "tA"}):
            with pytest.raises(TypeError, match="Scope"):
                repository(session, not_a_scope)

    op, approval = _awaiting(state_db)
    grant = _grant(state_db)

    async def pending(uow: Any) -> tuple[str, ...]:
        found = await ApprovalRepository(uow.session, uow.scope).list_pending(run_id=op.run_id)
        return tuple(each.approval_id for each in found)

    for scope, visible in (
        (TENANT_A, True),
        (Scope(client_id="c1", tenant_id="tB"), False),
        (Scope(client_id="c2", tenant_id="tA"), False),
        (Scope.system("c1"), True),
        (Scope.system("c2"), False),
    ):
        found = (
            _get(state_db, scope, OperationRepository, op.op_id),
            _get(state_db, scope, ApprovalRepository, approval.approval_id),
            _get(state_db, scope, SessionGrantRepository, grant.grant_id),
        )
        assert found == ((op, approval, grant) if visible else (None, None, None)), scope
        assert _in_unit(state_db, scope, pending) == ((approval.approval_id,) if visible else ()), scope


def test_the_row_writes_need_a_tenant_scope(state_db: Any) -> None:
    """A row belongs to one tenant (spec 03 section 4.1): a system scope inserts no operation, approval
    or grant, and nothing is written."""
    system = Scope.system("c1")
    prepared = _prepared(state_db)
    with pytest.raises(ValueError, match="tenant"):
        _in_unit(state_db, system, lambda uow: insert_operation(uow, prepared, status=OperationStatus.AWAITING_APPROVAL))
    with pytest.raises(ValueError, match="tenant"):
        _in_unit(state_db, system, lambda uow: insert_approval(
            uow, op_id=prepared.op_id, run_id="r", tool="t", tool_version="1", digest="0" * 64, requested_by="u1",
            reviewers=REVIEWERS, policy_revision=0, expires_at=EXPIRES,
        ))
    with pytest.raises(ValueError, match="tenant"):
        _grant(state_db, system)
    assert _get(state_db, system, OperationRepository, prepared.op_id) is None


def test_an_operation_round_trips_through_its_writer_and_repository(state_db: Any) -> None:
    """dispatch's `insert_operation` writes a `PreparedAction` as an `operations` row in the unit's tenant,
    and the repository reads back the same `Operation`; an admitted write carries its idempotency key,
    generation and admission time. The second write of one call key is refused by the table."""
    op, _ = _awaiting(state_db)
    assert (op.client_id, op.tenant_id, op.status, op.generation) == ("c1", "tA", OperationStatus.AWAITING_APPROVAL, None)
    assert _get(state_db, TENANT_A, OperationRepository, op.op_id) == op

    prepared = _prepared(state_db, effect=EffectClass.WRITE_IDEMPOTENT)
    admitted = _in_unit(state_db, TENANT_A, lambda uow: insert_operation(
        uow, prepared, status=OperationStatus.ADMITTED, idempotency_key=prepared.op_id, generation=3,
        admitted_at=DECIDED,
    ))
    assert (admitted.op_id, admitted.run_id, admitted.tool_call_id) == (prepared.op_id, *prepared.call_key)
    assert dict(admitted.args) == dict(prepared.args) and admitted.resource_key == prepared.resource_key
    assert (admitted.idempotency_key, admitted.generation, admitted.admitted_at) == (prepared.op_id, 3, DECIDED)
    assert _get(state_db, TENANT_A, OperationRepository, admitted.op_id) == admitted
    with pytest.raises(IntegrityError):
        _in_unit(state_db, TENANT_A, lambda uow: insert_operation(
            uow, _prepared(state_db, call_key=prepared.call_key), status=OperationStatus.AWAITING_APPROVAL,
        ))


def test_the_approval_update_refuses_a_stale_revision(state_db: Any) -> None:
    """The guarded status update: the caller names the revision
    it read; the update lands once and bumps it, and a second update naming the old revision (a double
    click, a racing reviewer) changes nothing and returns ``None``. Another tenant's update, with the right
    revision, changes nothing either."""
    _, approval = _awaiting(state_db)
    assert (approval.status, approval.revision) == (ApprovalStatus.PENDING, 0)

    def decide(scope: Scope, revision: int, status: ApprovalStatus) -> Approval | None:
        return _in_unit(state_db, scope, lambda uow: set_approval_status(
            uow, approval.approval_id, expected_revision=revision, status=status, decided_by="sup-bob",
            decided_at=DECIDED, note="Checked the asset.",
        ))

    assert decide(Scope(client_id="c1", tenant_id="tB"), 0, ApprovalStatus.DENIED) is None
    approved = decide(TENANT_A, 0, ApprovalStatus.APPROVED)
    assert approved is not None
    assert (approved.status, approved.revision, approved.decided_by) == (ApprovalStatus.APPROVED, 1, "sup-bob")
    assert decide(TENANT_A, 0, ApprovalStatus.DENIED) is None  # stale: the row is unchanged
    assert _get(state_db, TENANT_A, ApprovalRepository, approval.approval_id) == approved
    [(note, decided_at)] = state_db.execute(
        "SELECT note, decided_at FROM approvals WHERE approval_id = :id", {"id": approval.approval_id}
    )
    assert (note, decided_at) == ("Checked the asset.", DECIDED)
    consumed = _in_unit(state_db, Scope.system("c1"), lambda uow: set_approval_status(
        uow, approval.approval_id, expected_revision=1, status=ApprovalStatus.CONSUMED, consumed_at=DECIDED,
    ))
    assert consumed is not None and (consumed.status, consumed.revision) == (ApprovalStatus.CONSUMED, 2)


def test_pending_approvals_are_listed_by_expiry(state_db: Any) -> None:
    """`list_pending`: the scope's pending approvals, soonest expiry first, optionally one run's; a decided
    approval is not pending."""
    tenant = Scope(client_id="c1", tenant_id=state_db.new_id("t"))
    later, sooner, decided = (_awaiting(state_db, tenant)[1] for _ in range(3))
    approvals = tables.approvals
    state_db.execute(
        update(approvals).where(approvals.c.approval_id == sooner.approval_id).values(expires_at=EXPIRES - timedelta(days=1))
    )
    assert _in_unit(state_db, tenant, lambda uow: set_approval_status(
        uow, decided.approval_id, expected_revision=0, status=ApprovalStatus.DENIED)) is not None

    async def listed(uow: Any, run_id: str | None = None) -> list[str]:
        return [a.approval_id for a in await ApprovalRepository(uow.session, uow.scope).list_pending(run_id=run_id)]

    assert _in_unit(state_db, tenant, listed) == [sooner.approval_id, later.approval_id]
    [(later_run,)] = state_db.execute("SELECT run_id FROM approvals WHERE approval_id = :id", {"id": later.approval_id})
    assert _in_unit(state_db, tenant, lambda uow: listed(uow, later_run)) == [later.approval_id]


def test_a_live_grant_ends_once(state_db: Any) -> None:
    """A grant is live until it ends, with its time and reason; ending an ended grant changes
    nothing and returns ``None``. While it is live a second grant of its session and tool is refused, and
    once it has ended a new one goes in."""
    grant = _grant(state_db)
    assert (grant.ended_at, grant.end_reason) == (None, None)
    assert _get(state_db, TENANT_A, SessionGrantRepository, grant.grant_id) == grant
    with pytest.raises(IntegrityError):
        _grant(state_db, session_id=grant.session_id)

    def end(scope: Scope, reason: GrantEndReason) -> SessionGrant | None:
        return _in_unit(state_db, scope, lambda uow: end_grant(uow, grant.grant_id, reason=reason, ended_at=DECIDED))

    assert end(Scope(client_id="c1", tenant_id="tB"), GrantEndReason.SESSION_ENDED) is None
    ended = end(TENANT_A, GrantEndReason.POLICY_REVISION)
    assert ended is not None and (ended.ended_at, ended.end_reason) == (DECIDED, GrantEndReason.POLICY_REVISION)
    assert end(TENANT_A, GrantEndReason.SESSION_ENDED) is None  # already ended: the first reason stays
    assert _get(state_db, TENANT_A, SessionGrantRepository, grant.grant_id) == ended
    again = _grant(state_db, session_id=grant.session_id)
    assert again.grant_id != grant.grant_id and again.ended_at is None

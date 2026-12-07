"""The `approvals` row writes (work item 03.01; spec 03 section 4.1: policy writes `approvals`; state-events.md
section 4, the single-writer map; design section 5 L446-451 and section 7.4).

- `insert_approval(uow, *, op_id, ...)`: a `pending` approval of one operation, at revision 0, in the
  caller's unit of work and tenancy;
- `set_approval_status(uow, approval_id, *, expected_revision, status, ...)`: the guarded update. It lands
  only on the row at the revision its caller read, bumps the revision, and returns the row; a stale revision
  (a double click, a racing reviewer, a sweep that came second) changes nothing and returns ``None``.

`ApprovalRepository` (`agentogami.kernel.state.repositories`) reads them back. Neither holds a business rule:
which transitions are allowed, who may decide, and when an approval expires are `request`, `decide`,
`consume` and `supersede_pending`'s (03.03-03.08). The table holds the rest: one approval per operation, and
the operation must exist.

Only policy imports this module (`.importlinter`, `approval-rows-only-in-policy`): another component reaches
`approvals` through policy's own functions. It imports SQLAlchemy, so the package `agentogami.kernel.policy`
does not import it (the client surface `agentogami.api` loads no database driver).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import insert, update

from agentogami.contracts import Approval, ApprovalStatus, ReviewerRule
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.repositories import APPROVAL_COLUMNS, in_scope



# (L18-43: a new row in status `pending`, in the caller's session), with changes: the row names its operation and
# the reviewers' rule, starts at revision 0, and is written in the unit's tenancy.
async def insert_approval(
    uow: SqlUnitOfWork,
    *,
    op_id: str,
    run_id: str,
    tool: str,
    tool_version: str,
    digest: str,
    requested_by: str,
    reviewers: ReviewerRule,
    policy_revision: int,
    expires_at: datetime,
    approval_id: str | None = None,
) -> Approval:
    """Insert a `pending` approval of the operation `op_id` at revision 0, in `uow`'s transaction and
    tenancy, and return it as the contract's `Approval`. It commits with `uow`.

    `approval_id` is a new random ID unless the caller names one: the ask path (03.03) may name it first,
    because the operation row, written before its approval (the foreign key), records it. Raises
    `ValueError` for a system scope (a row belongs to one tenant) and `TypeError` for reviewers that are not
    a `ReviewerRule`. An operation that does not exist, or that already has an approval, raises
    `IntegrityError`; either fails the unit of work, which rolls the row back.
    """
    scope = uow.scope
    if scope.tenant_id is None:
        raise ValueError("an approvals row belongs to one tenant: a system scope writes none")
    if not isinstance(reviewers, ReviewerRule):
        raise TypeError(f"an approval's reviewers are a ReviewerRule, not {type(reviewers).__name__}")
    approvals = tables.approvals
    inserted = await uow.session.execute(
        insert(approvals)
        .values(
            client_id=scope.client_id,
            tenant_id=scope.tenant_id,
            approval_id=approval_id or uuid.uuid4().hex,
            op_id=op_id,
            run_id=run_id,
            tool=tool,
            tool_version=tool_version,
            digest=digest,
            requested_by=requested_by,
            reviewers=reviewers.model_dump(mode="json"),
            policy_revision=policy_revision,
            expires_at=expires_at,
            revision=0,
            status=ApprovalStatus.PENDING.value,
        )
        .returning(*APPROVAL_COLUMNS)
    )
    return Approval.model_validate(dict(inserted.mappings().one()))



# (L122-149: one conditional `UPDATE ... WHERE status = 'pending' ... RETURNING`, so exactly one claimant gets the
# row and the loser gets None), with changes: the condition is the revision the caller read (design section 5:
# "the optimistic concurrency token a decision names"), each update bumps it, and the update is scoped.
async def set_approval_status(
    uow: SqlUnitOfWork,
    approval_id: str,
    *,
    expected_revision: int,
    status: ApprovalStatus,
    decided_by: str | None = None,
    note: str | None = None,
    status_reason: str | None = None,
    decided_at: datetime | None = None,
    consumed_at: datetime | None = None,
) -> Approval | None:
    """Set the approval's `status` and the details given (the others keep their values), and bump its
    revision, only if its revision is still `expected_revision`; in `uow`'s transaction and scope. Returns
    the row as the contract's `Approval`, or ``None`` if nothing changed: the revision is stale, or there is
    no such approval in this scope. The caller tells them apart with `ApprovalRepository.get`.

    A system scope may update its client's approvals (the expiry sweep, 03.08); a tenant scope only its own.
    """
    approvals = tables.approvals
    changes: dict[str, Any] = {"status": ApprovalStatus(status).value, "revision": approvals.c.revision + 1}
    for name, value in (
        ("decided_by", decided_by), ("note", note), ("status_reason", status_reason), ("decided_at", decided_at),
        ("consumed_at", consumed_at),
    ):
        if value is not None:
            changes[name] = value
    updated = await uow.session.execute(
        update(approvals)
        .where(
            approvals.c.approval_id == approval_id,
            approvals.c.revision == expected_revision,
            *in_scope(approvals, uow.scope),
        )
        .values(**changes)
        .returning(*APPROVAL_COLUMNS)
    )
    row = updated.mappings().first()
    return None if row is None else Approval.model_validate(dict(row))


async def redigest_pending_approval(uow: SqlUnitOfWork, approval_id: str, *, expected_revision: int,
                                    expected_digest: str, digest: str) -> Approval | None:
    """A pending approval at exactly the revision and digest its caller read takes its
    re-prepared operation's digest and a new revision, so the card shown before (its revision) can no longer be decided.
    ``None`` when it moved on (decided, refreshed, expired) or is not this scope's."""
    approvals = tables.approvals
    updated = await uow.session.execute(
        update(approvals)
        .where(
            approvals.c.approval_id == approval_id,
            approvals.c.status == ApprovalStatus.PENDING.value,
            approvals.c.revision == expected_revision,
            approvals.c.digest == expected_digest,
            *in_scope(approvals, uow.scope),
        )
        .values(digest=digest, revision=approvals.c.revision + 1)
        .returning(*APPROVAL_COLUMNS)
    )
    row = updated.mappings().first()
    return None if row is None else Approval.model_validate(dict(row))

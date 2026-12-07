"""03.08 approval endings. Caller holds the run row lock; policy owns the rows."""

from collections.abc import Callable
from datetime import datetime

from sqlalchemy import select

from agentogami.contracts import ApprovalStatus
from agentogami.kernel.policy.approval_rows import set_approval_status
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.repositories import in_scope


# Ported from hermes-agent@0a374d167 tools/approval.py:withdraw_gateway_approval
# (176-190), with changes: durable CAS under the run lock, never a human denial.
async def supersede_pending(uow: SqlUnitOfWork, run_id: str, reason: str) -> None:
    await _change_pending(uow, run_id, status=ApprovalStatus.SUPERSEDED, reason=reason)



# MCPApprovalRepository.cleanup_expired (167-192), with changes: expires_at and
# scoped revision CAS. Its claimed-timeout branch is NOT an outcome for our writes.
async def expire_pending(uow: SqlUnitOfWork, run_id: str, now: datetime) -> None:
    await _change_pending(uow, run_id, status=ApprovalStatus.EXPIRED,
                          reason="Approval expired.", due=now)


async def supersede_versions(uow: SqlUnitOfWork, run_id: str, tool_version: Callable[[str], str | None]) -> None:
    await _change_pending(uow, run_id, status=ApprovalStatus.SUPERSEDED,
                          reason="tool_version_changed", tool_version=tool_version)


async def _change_pending(uow: SqlUnitOfWork, run_id: str, *, status: ApprovalStatus, reason: str,
                          due: datetime | None = None, tool_version: Callable[[str], str | None] | None = None) -> None:
    approvals = tables.approvals
    query = select(approvals).where(
        approvals.c.run_id == run_id, approvals.c.status == "pending", *in_scope(approvals, uow.scope),
    ).order_by(approvals.c.approval_id)
    if due is not None:
        query = query.where(approvals.c.expires_at <= due)
    for row in (await uow.session.execute(query)).mappings():
        if tool_version is not None and tool_version(row["tool"]) == row["tool_version"]:
            continue
        changed = await set_approval_status(uow, row["approval_id"], expected_revision=row["revision"],
                                            status=status, status_reason=reason)
        if changed is None:
            raise RuntimeError("approval changed while holding its run lock")

"""Policy's pending approval write (03.03; design sections 7.3 step 4 and 7.4).

The caller owns the fenced transaction and operation; policy owns the approval.
Decision, consumption and expiration transitions remain 03.04-03.08.
"""

from __future__ import annotations

from datetime import datetime

from agentogami.contracts import Approval, Ask, PreparedAction, RunIdentity
from agentogami.kernel.policy.approval_rows import insert_approval
from agentogami.kernel.state import SqlUnitOfWork



# MCPApprovalRepository.create_pending, with changes: exact prepared binding and
# authenticated requester, in the caller's fenced unit, with deadline-bounded expiry.
async def request(
    uow: SqlUnitOfWork, prepared: PreparedAction, ask: Ask, *, identity: RunIdentity,
    approval_id: str, expires_at: datetime,
) -> Approval:
    return await insert_approval(
        uow, op_id=prepared.op_id, run_id=identity.run_id, tool=prepared.tool,
        tool_version=prepared.tool_version, digest=prepared.digest,
        requested_by=identity.principal.subject_id, reviewers=ask.reviewers,
        policy_revision=identity.policy_revision, expires_at=expires_at, approval_id=approval_id,
    )

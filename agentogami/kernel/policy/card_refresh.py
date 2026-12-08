"""Policy's own function for a pending card whose call was re-prepared (the build card's refresh,
hosts/build_card_refresh.py). Hosts reach `approvals` only through policy's functions, never its row writes
(`.importlinter`, approval-rows-only-in-policy); this one moves only a pending approval at the revision and digest read."""
from __future__ import annotations

from agentogami.kernel.policy.approval_rows import redigest_pending_approval

__all__ = ["redigest_pending"]


async def redigest_pending(uow, approval_id, *, expected_revision, expected_digest, digest):
    """The pending approval with the re-prepared digest and a new revision, or None (it moved on)."""
    return await redigest_pending_approval(uow, approval_id, expected_revision=expected_revision,
                                           expected_digest=expected_digest, digest=digest)

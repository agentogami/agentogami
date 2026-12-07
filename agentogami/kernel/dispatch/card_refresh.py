"""Dispatch's own function for re-preparing a call that waits on its approval card (the build card's refresh,
hosts/build_card_refresh.py). Hosts reach `operations` only through dispatch's functions, never its row writes
(`.importlinter`, operation-rows-only-in-dispatch); this one moves only an awaiting operation at the digest read."""
from __future__ import annotations

from agentogami.kernel.dispatch.operation_rows import reprepare_operation

__all__ = ["reprepare_pending"]


async def reprepare_pending(uow, op_id, *, expected_digest, preconditions, description, digest):
    """The awaiting operation `op_id` with its re-prepared preconditions, description and digest, or None (it moved)."""
    return await reprepare_operation(uow, op_id, expected_digest=expected_digest, preconditions=preconditions,
                                     description=description, digest=digest)

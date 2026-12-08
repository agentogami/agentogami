"""S5: the host's early erased lookup, before any workspace filesystem lookup or `runs` decode.


An erased request key is a permanent reservation: the same body is the typed `RunErased` (no admission, no
`run_requests`/`runs` row, no decoder), another body is the existing `request_key_reused` conflict. The
body is compared exactly as runtime's `_reserve` does, with the receipt's retained mode when the caller
leaves the mode to the stored selection (`mode=None`). A key with no receipt falls through to the
ordinary path unchanged.
"""

from __future__ import annotations

import hmac

from agentogami.contracts import Conflict, ConflictKind
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.conversation import attachment_refs_checked
from agentogami.kernel.runtime.fresh import fresh_fingerprint
from agentogami.kernel.runtime.lifecycle import request_fingerprint
from agentogami.kernel.state.erased import RunErased, erased_request


async def _refuse(units, principal, request_key, expected):
    async with units(scope_of(principal)) as uow:
        hit = await erased_request(uow, principal, request_key)
    if hit is None:
        return
    stored, receipt = hit
    if not hmac.compare_digest(stored, expected(receipt)):
        raise Conflict(ConflictKind.REQUEST_KEY_REUSED, "this request key was already used with another body")
    raise RunErased(receipt)


async def refuse_erased_start(units, principal, session_id, input, request_key, supersede=False, *,
                              mode=None, attachment_refs=()):
    """Raise `RunErased` (or `request_key_reused`) when `request_key` belongs to an erased run of `principal`."""
    refs = attachment_refs_checked(attachment_refs)
    await _refuse(units, principal, request_key, lambda receipt: request_fingerprint(
        session_id, input, supersede, receipt.mode if mode is None else mode, attachment_refs=refs))


async def refuse_erased_fresh(units, actor, source_id, input, request_key):
    """A continue-fresh whose source run, or whose own request key, is erased."""
    from agentogami.kernel.state.erased import require_not_erased
    async with units(scope_of(actor)) as uow:
        await require_not_erased(uow, source_id)
    await _refuse(units, actor, request_key, lambda receipt: fresh_fingerprint(source_id, input))

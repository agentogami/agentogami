"""SDK-light approval request port (03.03; design section 7.3 step 4)."""

from __future__ import annotations

from typing import Protocol

from agentogami.contracts import Approval, Ask, PreparedAction, RunDeps


class ApprovalWriter(Protocol):
    """Return only after the operation, approval and event have committed. Raises `policy.authority.Blocked`, with nothing
    written, when an earlier write on the same resource has no known outcome: the call could not run, so nobody is asked."""

    async def request(
        self, deps: RunDeps, prepared: PreparedAction, ask: Ask, *, expires_after: str | None = None,
    ) -> Approval: ...

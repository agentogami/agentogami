"""`NoPendingApprovals`: dispatch's `PendingRejector` until spec 03 (work item 02.42 part 1, the integration
review's C2; runtime-hosts.md section 4 "Ports injected by bootstrap": `reject_pending`, "a no-op until spec
03"; spec 03 section 4.2 L72).

Runtime calls `reject_pending(uow, run_id)` in the transaction of every cancel and every terminal transition,
so the run's pending approvals are superseded and their operations rejected in the same commit (design section
7.1 L578, L742). Stage 2 has no approval and no operation table writer (dispatch writes `operations` and policy
`approvals` from spec 03 on), so there is nothing pending to reject: the call does nothing and writes nothing.
Spec 03 replaces it with the real rejector; the host wires this one (`hosts/wiring.py:open_kernel`).

It imports no SQLAlchemy: `agentogami.api` reaches the dispatch package and must load no database driver
(`.importlinter`, `api-loads-no-driver-or-sdk`), so the port's `uow` is typed by the contracts' `UnitOfWork`.

Pattern from hermes-agent@0a374d167 tools/approval.py:clear_session (L286-297: at a session's end, the pending
approvals of that session are dropped and their waiters released), with changes: nothing is held in memory to
drop, since stage 2 creates no approval.
"""

from __future__ import annotations

from agentogami.contracts import UnitOfWork

__all__ = ["NoPendingApprovals"]


class NoPendingApprovals:
    """The `PendingRejector` of a deployment with no approvals (stage 2): `reject_pending` does nothing."""

    async def reject_pending(self, uow: UnitOfWork, run_id: str) -> None:
        """Stage 2 has no pending approval to supersede and no operation to reject (see the module docstring)."""
        return None

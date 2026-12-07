"""Sandbox admission: a global cap, a per-tenant cap and a bounded FIFO queue on live executions.

SandboxCapacity.max_active_runs / max_queued_runs as the three caps. Hermes
hermes-agent@0a374d167 hermes_state_readpool.py:_PathReadBudget (L140-152) is the warning behind where
the controller lives: a cap held per instance scales with the instance count ("bounded the wrong
noun"), so one controller is owned by the host and shared by every backend it builds.

Deliberately NOT carried over from the legacy controller (open work, listed in the retirement ledger):
round-robin fairness between tenants, and CPU / memory / storage fit per resource profile.

Limits of this release, stated so nobody reads more into it:
- In memory and per process. Two server processes allow twice the caps, and a restart forgets every
  lease (the containers of a crashed process are reclaimed by the 04.51 recovery, not by this object).
- One event loop. State changes run without an await, so no lock is needed; the controller keeps no
  loop-bound object, so a test may drive it from several loops one after another.
- Order is arrival order among the waiters that may start. A waiter whose tenant is at its cap is
  skipped, not a wall: it must not hold back another tenant.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque

from agentogami.contracts import ExecutionBusy


class SandboxAdmissionRefused(ExecutionBusy):
    """No place was given: a queue is full or the wait ended. Nothing was staged, journaled or started,
    so dispatch reports a failure with no effect; the caller may try again later. `code` is one of
    queue_full, tenant_queue_full or queue_timeout."""

    def __init__(self, code: str, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def _cap(name: str, value) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


class SandboxLease:
    """One live execution's place. `release` is synchronous and idempotent, so a `finally` may call it."""

    def __init__(self, admission: "SandboxAdmission", tenant) -> None:
        self._admission, self.tenant, self._released = admission, tenant, False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._admission._release(self.tenant)


class _Waiter:
    def __init__(self, tenant) -> None:
        self.tenant = tenant
        self.granted = asyncio.get_running_loop().create_future()


class SandboxAdmission:
    def __init__(self, *, max_active_runs: int = 8, max_tenant_active_runs: int = 2,
                 max_queued_runs: int = 16) -> None:
        # Defaults for the 48-core home server: eight containers cost a few cores and a few GiB
        # (a run is bounded by its ExecLimits, about one CPU and a modest memory ceiling), two per
        # tenant lets one tenant's agent run a pair of tasks side by side without taking a quarter
        # of the host, and sixteen waiters is two full rounds of the global cap: deep enough to ride
        # out a burst, shallow enough that a flood is refused instead of held for minutes.
        self.max_active_runs = _cap("max_active_runs", max_active_runs)
        self.max_tenant_active_runs = _cap("max_tenant_active_runs", max_tenant_active_runs)
        self.max_queued_runs = _cap("max_queued_runs", max_queued_runs)
        # One tenant may hold at most twice its active share of the queue, so a flood from one tenant
        # cannot take every place and leave the others only a refusal. Derived, not another setting.
        self.max_tenant_queued_runs = 2 * self.max_tenant_active_runs
        self._active = 0
        self._tenant_active: dict = {}
        self._queue: deque[_Waiter] = deque()

    async def acquire(self, tenant, *, deadline: float) -> SandboxLease:
        """A lease, at once when the caps allow, else after a wait that ends at `deadline` (monotonic).

        Raises SandboxAdmissionRefused: `tenant_queue_full` or `queue_full` when the tenant's or the
        global queue has no place, `queue_timeout` when the deadline passes while queued (also when a
        place is granted only at that moment: the lease is given back, never used). A cancelled wait
        leaves the queue; a lease granted to a cancelled wait is given back.
        """
        if self._may_start(tenant):
            return self._grant(tenant)
        if sum(1 for waiting in self._queue if waiting.tenant == tenant) >= self.max_tenant_queued_runs:
            raise SandboxAdmissionRefused("tenant_queue_full", "sandbox admission queue is full for this tenant")
        if len(self._queue) >= self.max_queued_runs:
            raise SandboxAdmissionRefused("queue_full", "sandbox admission queue is full")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SandboxAdmissionRefused("queue_timeout", "execution deadline expired while queued")
        waiter = _Waiter(tenant)
        self._queue.append(waiter)
        try:
            await asyncio.wait((waiter.granted,), timeout=remaining)
        except BaseException:
            self._abandon(waiter)
            raise
        if not waiter.granted.done() or time.monotonic() >= deadline:
            # A place handed over as the budget ended would stage files and commit a journal intent for a
            # run with no time left: give it back and refuse, as for a wait that timed out.
            self._abandon(waiter)
            raise SandboxAdmissionRefused("queue_timeout", "execution deadline expired while queued")
        return waiter.granted.result()

    def snapshot(self) -> dict:
        return {"active": self._active, "queued": len(self._queue), "tenants": dict(self._tenant_active)}

    def _may_start(self, tenant) -> bool:
        return (self._active < self.max_active_runs
                and self._tenant_active.get(tenant, 0) < self.max_tenant_active_runs)

    def _grant(self, tenant) -> SandboxLease:
        self._active += 1
        self._tenant_active[tenant] = self._tenant_active.get(tenant, 0) + 1
        return SandboxLease(self, tenant)

    def _release(self, tenant) -> None:
        self._active -= 1
        if self._tenant_active[tenant] == 1:
            del self._tenant_active[tenant]
        else:
            self._tenant_active[tenant] -= 1
        self._dispatch()

    def _dispatch(self) -> None:
        # Arrival order among the waiters that may start; a waiter blocked by its own tenant's cap is passed over.
        for waiter in tuple(self._queue):
            if self._active >= self.max_active_runs:
                return
            if self._may_start(waiter.tenant):
                self._queue.remove(waiter)
                waiter.granted.set_result(self._grant(waiter.tenant))

    def _abandon(self, waiter: _Waiter) -> None:
        if waiter.granted.done():
            waiter.granted.result().release()  # granted in the same turn it gave up: pass the place on
        else:
            self._queue.remove(waiter)
            waiter.granted.cancel()

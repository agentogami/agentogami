"""A worker's hold on a run (work item 02.31; runtime-hosts.md section 4 "Worker side" and "Defaults"; design
section 7.1 "Claim" L555 and "Lease" L561, section 8.6 L887-888; I9).

`RunLease` is what `Runtime.claim` hands a worker for each run it claimed: the run, its client and tenant, the
generation the claim moved it to (the fencing token, `RunFence`), the segment it opened, the worker, when the
lease runs out and whether a cancel was requested. It is runtime's own record, not a contract: only runtime
and the worker host (02.41) pass it.

`LeaseKeeper` keeps one claimed run's lease alive while its worker runs it: a task on the host's one loop
 that renews the lease every `renew_every` seconds (`HostSettings.renew_every_s`, 10 s by default,
below the 30 s lease). A failed renewal is a lost lease, except one where the store was unavailable
(`StateUnavailable`) while the lease still has more than a period and `RENEW_EXPIRY_MARGIN_S` left: that is a
missed tick, logged, and the next tick tries again (H1-05). A lost lease: the keeper logs one WARNING, calls the
worker's `on_lost(reason)` once (the worker cancels the run's task) and renews no more; a lease that had
already run out when a renewal came due is lost as `StaleGeneration` without a renewal, and an `on_lost` that
raises is logged, not raised. The worker stops the keeper when the segment ends; a failure seen after that is not
a loss.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from agentogami.contracts import RunFence, Scope, StaleGeneration, StateUnavailable

if TYPE_CHECKING:
    from agentogami.kernel.runtime.lifecycle import Runtime

logger = logging.getLogger(__name__)

# runtime-hosts.md section 4 "Defaults": renewal every 10 s (the host's `HostSettings.renew_every_s`, 02.40,
# which the worker passes in; runtime cannot import the hosts).
RENEW_EVERY_S = 10.0
# OBSERVED (hermes-agent@89a6e05d agent/turn_facade_lease.py `_REFRESH_EXPIRY_MARGIN_S`, 2.0): the headroom a missed
# renewal keeps before the lease runs out. A failed renewal is a missed tick only while the next attempt, one period
# away, would still land this many seconds before the lease ends (H1-05).
RENEW_EXPIRY_MARGIN_S = 2.0
# NET-NEW (H1-12; docs/REFERENCE-PARAMETERS.md): how long after a lease ran out, on the scanner's own clock, the scanner
# waits before it takes the run: one renewal period. A worker one tick late (its renewal failed once, H1-05) is not
# taken, and a scanner whose wall clock is up to this far ahead of the worker's (on top of the 20 s that lease less
# renewal period already tolerate: 30 s in all, and 20 s after one missed renewal, when the retry is a period later)
# does not recover a live run. A worker that really died is recovered this much later.
RECOVER_GRACE_S = RENEW_EVERY_S


@dataclass(frozen=True)
class RunLease:
    """A claimed run, as its worker holds it. `lease_expires_at` and `cancel_requested` are as of the claim or
    the last renewal (`Runtime.renew`); everything else is fixed for the segment."""

    run_id: str
    client_id: str
    tenant_id: str
    generation: int
    segment_id: str
    worker_id: str
    lease_expires_at: datetime
    cancel_requested: bool

    @property
    def fence(self) -> RunFence:
        """The predicate every fenced write of this segment takes (runtime-hosts.md L45)."""
        return RunFence(run_id=self.run_id, generation=self.generation)

    @property
    def scope(self) -> Scope:
        """The unit-of-work scope of the run's own client and tenant."""
        return Scope(client_id=self.client_id, tenant_id=self.tenant_id)


class SegmentEnded(StaleGeneration):
    """A renewal that matched nothing because the run is no longer `running` while its generation is still the lease's:
    the segment's own task committed the run's end (or its pause) while the renewal waited for the run's row. Nobody took
    the run, so there is nothing to renew and nothing to stop."""


# Pattern from hermes-agent@0a374d167 agent/turn_facade_lease.py:DurableTurnLease (L27): `refresh_tick`
# (L182-211: one periodic renewal; "a miss or error interrupts the turn"; a miss observed after `stop` is not
# a loss, L186-188 and L203-204) and `stop_refresher` (L86-93), with `_interrupt_turn`'s guard (L117-122: no
# interrupt once stopped) and its catch of the interrupt's own failure (L126-129). Changes: an asyncio task on
# the host's loop instead of the shared scheduler's thread; the renewal (`Runtime.renew`) checks the
# generation, so a late renewal is fenced as Hermes' holder-qualified UPDATE fences it; each renewal is
# bounded by the time the lease has left; and a lost lease calls the worker's `on_lost`, which cancels the
# run's task, instead of interrupting the agent (an `on_lost` that raises is logged, where Hermes falls back
# to setting the agent's interrupt flags). Changes since (H1-05), from hermes-agent@89a6e05d agent/turn_facade_lease.py:
# refresh_tick (L199-256): a renewal that fails because the store was unavailable is a missed tick while the next
# attempt still lands before the lease runs out; a real miss (`StaleGeneration`) or any other error still loses it.
# No backoff: the retry is the next tick.
class LeaseKeeper:
    """Renews `lease` through `runtime` every `renew_every` seconds until `stop`, or until a renewal fails.

    Each renewal runs under `asyncio.wait_for` with the time the lease has left on runtime's clock, so a call
    that would outlive the lease fails as a timeout. A lease that has no time left when a renewal comes due is
    lost as `StaleGeneration`, the answer `renew` would give, and no renewal is made. On a failure
    (`StaleGeneration`, the timeout, any other error, or `StateUnavailable` when the lease has no more than
    `renew_every` + `RENEW_EXPIRY_MARGIN_S` left; not `SegmentEnded`, the run's own end, after which the keeper only
    renews no more) the keeper logs one WARNING naming the run, its generation and
    the error's class, calls `on_lost` with that class's name once, and renews no more. A `StateUnavailable` with
    more lease left than that is a missed tick: one WARNING, and the next tick renews again.
    An `on_lost` that raises is logged with `logger.exception`, naming the run and generation, and does not end
    the keeper's task with an exception. `latest` is the lease as of the last renewal, its `cancel_requested`
    included."""

    def __init__(
        self,
        runtime: Runtime,
        lease: RunLease,
        on_lost: Callable[[str], None],
        *,
        renew_every: float = RENEW_EVERY_S,
    ) -> None:
        self._runtime = runtime
        self._latest = lease
        self._on_lost = on_lost
        self._renew_every = renew_every
        self._stopped = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def latest(self) -> RunLease:
        """The lease as of the claim or the last renewal."""
        return self._latest

    def start(self) -> None:
        """Start renewing, on the running loop."""
        self._task = asyncio.get_running_loop().create_task(self._keep())

    async def stop(self) -> None:
        """Stop renewing (the segment ended) and wait for the keeper to finish. A renewal in flight is waited
        for: it ends within the lease's time left plus psycopg's cancel path (up to about 10 s more: psycopg
        3.3.6 `connection_async.py` L537-545, 5 s to cancel the query and 5 s for the server to end it); if it
        fails, that is not a loss and `on_lost` is not called."""
        self._stopped.set()
        if self._task is not None:
            await self._task

    async def _keep(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=self._renew_every)
                return
            except asyncio.TimeoutError:
                pass
            lease = self._latest
            left = (lease.lease_expires_at - self._runtime.clock()).total_seconds()
            if left <= 0:
                # The lease ran out before this renewal came due. `renew` would refuse it (its UPDATE matches
                # only while `lease_expires_at > now`): that is the loss, with no call that `wait_for` would
                # cancel at once and report as a timeout.
                self._lose(lease, StaleGeneration.__name__)
                return
            try:
                self._latest = await asyncio.wait_for(self._runtime.renew(lease), timeout=left)
            except StateUnavailable as error:
                # H1-05, Hermes 89a6e05d `refresh_tick`: the store was unavailable, not a verdict on the lease. It is a
                # missed tick while the next attempt, one period away, still lands before the lease runs out; the
                # fence (`renew` matches only a live lease of this generation) makes that retry safe.
                remaining = (lease.lease_expires_at - self._runtime.clock()).total_seconds()
                if remaining > self._renew_every + RENEW_EXPIRY_MARGIN_S:
                    logger.warning(
                        "the renewal of run %s at generation %s missed (%s): %.1f s of its lease are left, trying again",
                        lease.run_id, lease.generation, type(error).__name__, remaining,
                    )
                    continue
                self._lose(lease, type(error).__name__)
                return
            except SegmentEnded:
                # The run's own task ended it while this renewal waited for the row. Cancelling that task now would throw
                # away what it does with the ended run (a self-test reads its answer there).
                return
            except Exception as error:
                self._lose(lease, type(error).__name__)
                return

    def _lose(self, lease: RunLease, reason: str) -> None:
        """The lease is lost: one WARNING, then the worker's `on_lost(reason)`, unless the keeper was stopped."""
        if self._stopped.is_set():  # Hermes L203-204: a miss observed after stop is not a loss
            return
        logger.warning(
            "the lease of run %s at generation %s is lost (%s): stopping the run",
            lease.run_id, lease.generation, reason,
        )
        # Hermes `_interrupt_turn` (L126-129) catches the failure of its interrupt: `on_lost` is the worker's
        # code, and its error must not end the keeper's task with an exception nobody retrieves.
        try:
            self._on_lost(reason)
        except Exception:
            logger.exception(
                "on_lost failed after the lease of run %s at generation %s was lost (%s)",
                lease.run_id, lease.generation, reason,
            )

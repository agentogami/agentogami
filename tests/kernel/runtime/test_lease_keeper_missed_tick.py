"""H1-05 (review 2026-10-26; design §7.1 "Lease"; I9): one failed lease renewal does not stop a run that still holds
most of its lease.

A database blip, a busy lock or a slow pool checkout fails ONE renewal with `StateUnavailable`. The lease is 30 s and
is renewed every 10 s, so about 20 s of it are left, and the fence makes the next tick's renewal safe: it matches only
while the run is `running` at the same generation with a lease that has not run out. Before the fix the keeper treated
any failed renewal as a lost lease and the worker cancelled the run's task; the scanner later made the run
`interrupted` and the person had to resume or resend.

Ported from hermes-agent@89a6e05d agent/turn_facade_lease.py:DurableTurnLease.refresh_tick (L199-256): a real miss
(rowcount 0: here `StaleGeneration`) or an error that is not a lock error stops the turn; a lock error (here
`StateUnavailable`) is a missed tick only while the next attempt still lands before the authority runs out
(`now + refresh_interval + _REFRESH_EXPIRY_MARGIN_S < deadline`). The pinned 0a374d16 stops on any error, which is what
`lease.py` first ported. No database: the runtime here is a fake with a clock the test moves.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from agentogami.contracts import StaleGeneration, StateUnavailable
from agentogami.kernel.runtime.lease import RENEW_EXPIRY_MARGIN_S, LeaseKeeper, RunLease

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
LEASE_S = 30.0
RENEW_EVERY_S = 0.02  # the tests' renewal period; the host's is 10 s


class _Runtime:
    """`clock` and `renew` as `LeaseKeeper` uses them. `outcomes` is what each call does, in order (an exception to
    raise, or None to renew); calls after the list is used up renew. `jump` moves the clock at each call (the time a
    slow renewal took)."""

    def __init__(self, outcomes: list[Exception | None], *, jump: float = 0.0) -> None:
        self.now = NOW
        self.outcomes = list(outcomes)
        self.jump = jump
        self.calls = 0

    def clock(self) -> datetime:
        return self.now

    async def renew(self, lease: RunLease) -> RunLease:
        self.calls += 1
        self.now += timedelta(seconds=self.jump)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome
        return replace(lease, lease_expires_at=self.now + timedelta(seconds=LEASE_S))


def _lease() -> RunLease:
    return RunLease(run_id="run_1", client_id="c", tenant_id="t", generation=1, segment_id="seg_1", worker_id="w",
                    lease_expires_at=NOW + timedelta(seconds=LEASE_S), cancel_requested=False)


async def _keep(runtime: _Runtime, *, until_calls: int, wait: float = 5.0) -> list[str]:
    """Run a keeper until the runtime has seen `until_calls` renewals (and a little longer, to see nothing more
    happen), and return the reasons `on_lost` was called with."""
    lost: list[str] = []

    def on_lost(reason: str) -> None:
        lost.append(reason)

    keeper = LeaseKeeper(runtime, _lease(), on_lost, renew_every=RENEW_EVERY_S)  # type: ignore[arg-type]
    keeper.start()
    try:
        async def reached() -> None:
            while runtime.calls < until_calls and not lost:
                await asyncio.sleep(RENEW_EVERY_S / 2)
        await asyncio.wait_for(reached(), timeout=wait)
        await asyncio.sleep(RENEW_EVERY_S * 5)
    finally:
        await keeper.stop()
    return lost


def test_one_transient_renewal_failure_with_lease_left_does_not_stop_the_run() -> None:
    """The review's probe (P5): the first renewal fails with `StateUnavailable`, ~30 s of lease are left, and the next
    tick's renewal succeeds: `on_lost` is never called and the keeper goes on renewing."""
    runtime = _Runtime([StateUnavailable(commit_unknown=False)])
    lost = asyncio.run(_keep(runtime, until_calls=3))
    assert lost == []
    assert runtime.calls >= 3


def test_an_unknown_commit_is_a_missed_tick_too() -> None:
    """A renewal whose commit outcome is unknown either extended the lease or did not; the next one is the same
    conditional write, safe either way."""
    runtime = _Runtime([StateUnavailable(commit_unknown=True), StateUnavailable(commit_unknown=True)])
    assert asyncio.run(_keep(runtime, until_calls=4)) == []


def test_a_failure_with_too_little_lease_left_for_another_try_is_a_loss() -> None:
    """The renewal that fails leaves the lease with no more than one period and the margin
    (`RENEW_EXPIRY_MARGIN_S`) to run: the next attempt could not land before the lease runs out, so the run stops
    now, before a successor can claim it."""
    runtime = _Runtime([StateUnavailable(commit_unknown=False)])
    runtime.now = NOW + timedelta(seconds=LEASE_S - (RENEW_EXPIRY_MARGIN_S + RENEW_EVERY_S) / 2)
    lost = asyncio.run(_keep(runtime, until_calls=1))
    assert lost == ["StateUnavailable"]
    assert runtime.calls == 1  # no renewal after the loss


def test_a_run_of_failures_is_a_loss_once_the_lease_has_too_little_left() -> None:
    """Each failed renewal took 12 s (a pool checkout that gave up): the first leaves 18 s of the lease and is a missed
    tick, the second leaves 6 s and is one too, the third leaves none and the run is lost, with the error's own name.
    A database that stays away does not keep a run past its lease."""
    runtime = _Runtime([StateUnavailable(commit_unknown=False)] * 5, jump=12.0)
    lost = asyncio.run(_keep(runtime, until_calls=5))
    assert lost == ["StateUnavailable"]
    assert runtime.calls == 3


@pytest.mark.parametrize("error,reason", [
    (StaleGeneration("run_1 is at generation 2"), "StaleGeneration"),
    (RuntimeError("not a database error"), "RuntimeError"),
])
def test_a_real_miss_or_an_unexpected_error_is_a_loss_at_once(error: Exception, reason: str) -> None:
    """Only a database that is unavailable is a missed tick: the run was taken by another generation
    (`StaleGeneration`), or something else is wrong (Hermes: a miss or a non-lock error stops the turn), whatever
    is left of the lease."""
    runtime = _Runtime([error])
    lost = asyncio.run(_keep(runtime, until_calls=1))
    assert lost == [reason]
    assert runtime.calls == 1

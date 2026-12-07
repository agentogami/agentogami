"""H1-12 (review 2026-10-26; design §7.1 "Lease", I9): the scanner of one host does not take a live run of another
host whose clock differs from its own.

`Runtime.claim` and `renew` write `lease_expires_at = <this host's clock> + 30 s` and `expired_leases` selects
`lease_expires_at <= <the scanner's clock>`: two instants from two wall clocks. The review's probe (P2) put two `Runtime`
objects on one schema, the worker's clock controlled and the scanner's a fixed skew ahead, a worker that renews every
10 s and is alive 9 s after its last renewal, and ran the real `Scanner.scan_once`: with the scanner's clock 21 s or more
ahead (lease 30 s less the renewal period 10 s, plus one) the live run was recovered and the worker's next renewal got
`StaleGeneration` (the fence kept the data safe; the run was lost anyway).

NET-NEW fix: a scanner takes a run only `scan_grace_s` (`RECOVER_GRACE_S`, one renewal period) after its lease ran out
on its own clock, so a skew of up to 20 s + 10 s is tolerated (20 s after one missed renewal, H1-05, when the next try is
a period later). `release` (the worker's graceful stop) writes the lease
that much in the past, so the final scan pass still recovers the runs the worker gave back at once.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from runtime_harness import Clock, Ports, RuntimeDb, make_runtime, new_id, principal

from agentogami.contracts import RunStatus, StaleGeneration
from agentogami.hosts.scanner import Scanner
from agentogami.kernel.runtime.lease import RECOVER_GRACE_S, RENEW_EVERY_S

pytestmark = pytest.mark.postgres

LEASE_S = 30.0
THRESHOLD_S = LEASE_S - RENEW_EVERY_S + RECOVER_GRACE_S  # the skew the scanner tolerates: 30 s


def test_the_grace_is_one_renewal_period() -> None:
    """NET-NEW (docs/REFERENCE-PARAMETERS.md): a worker one tick late is not taken; 10 s."""
    assert RECOVER_GRACE_S == RENEW_EVERY_S == 10.0


@pytest.mark.parametrize("skew_s,recovers", [
    (0, False), (15, False), (19, False),  # the probe's controls
    (21, False), (25, False), (29, False),  # the probe's defect: these recovered a live run
    (31, True), (40, True),  # beyond the margin the scanner's clock is simply wrong
])
def test_a_scanner_clock_ahead_of_the_worker_does_not_recover_a_live_run(
    runtime_db: RuntimeDb, skew_s: int, recovers: bool
) -> None:
    client = new_id("client")
    host_a_clock = Clock()  # the worker host's wall clock
    host_b_clock = lambda: host_a_clock() + timedelta(seconds=skew_s)  # noqa: E731 - the scanner host's, skew_s ahead
    seen: dict[str, Any] = {}

    async def go(engine: Any) -> str:
        rt_a = make_runtime(engine, Ports(), client_id=client, clock=host_a_clock)
        rt_b = make_runtime(engine, Ports(), client_id=client, clock=host_b_clock, scan_grace_s=RECOVER_GRACE_S)
        run_id = await rt_a.start(principal(client_id=client), new_id("session"), "hello", new_id("key"))
        [lease] = await rt_a.claim("worker-a", 1)
        host_a_clock.advance(10)  # the keeper's first renewal
        lease = await rt_a.renew(lease)
        host_a_clock.advance(9)  # A+19 s: alive; its next renewal is due at A+20 s
        seen["recovered"] = (await Scanner(rt_b, every_s=3600.0).scan_once()).recovered
        host_a_clock.advance(1)
        try:
            await rt_a.renew(lease)
            seen["next_renewal"] = "renewed"
        except StaleGeneration:
            seen["next_renewal"] = "StaleGeneration"
        return run_id

    run_id = runtime_db.run(go)
    row = runtime_db.run_row(run_id)
    if recovers:
        assert seen["recovered"] == ((run_id, RunStatus.INTERRUPTED),)
        assert seen["next_renewal"] == "StaleGeneration" and row["status"] == "interrupted"
    else:
        assert seen["recovered"] == ()
        assert seen["next_renewal"] == "renewed" and row["status"] == "running" and row["generation"] == 1


@pytest.mark.parametrize("skew_s,recovers", [(0, False), (20, False), (21, True)])
def test_after_one_missed_renewal_the_tolerated_skew_is_twenty_seconds(
    runtime_db: RuntimeDb, skew_s: int, recovers: bool
) -> None:
    """H1-05 makes a worker's missed renewal a missed tick: its retry comes a period later. The scanner can then look just
    before the retry, 19 s after the renewal that did happen, with 11 s of that lease left: the margin tolerates 10 s + 10 s
    of skew there, not the 30 s of the case above (REFERENCE-PARAMETERS "scanner grace")."""
    client = new_id("client")
    host_a_clock = Clock()
    host_b_clock = lambda: host_a_clock() + timedelta(seconds=skew_s)  # noqa: E731
    seen: dict[str, Any] = {}

    async def go(engine: Any) -> str:
        rt_a = make_runtime(engine, Ports(), client_id=client, clock=host_a_clock)
        rt_b = make_runtime(engine, Ports(), client_id=client, clock=host_b_clock, scan_grace_s=RECOVER_GRACE_S)
        run_id = await rt_a.start(principal(client_id=client), new_id("session"), "hello", new_id("key"))
        [lease] = await rt_a.claim("worker-a", 1)
        host_a_clock.advance(10)
        await rt_a.renew(lease)  # the renewal that happened; the one due at A+20 is missed, its retry is due at A+30
        host_a_clock.advance(19)  # A+29, a second before the retry
        seen["recovered"] = (await Scanner(rt_b, every_s=3600.0).scan_once()).recovered
        return run_id

    run_id = runtime_db.run(go)
    assert seen["recovered"] == (((run_id, RunStatus.INTERRUPTED),) if recovers else ())


@pytest.mark.parametrize("after_s,recovers", [(LEASE_S + 1, False), (LEASE_S + RECOVER_GRACE_S - 1, False), (LEASE_S + RECOVER_GRACE_S + 1, True)])
def test_a_dead_workers_run_is_recovered_once_the_lease_and_the_grace_have_passed(
    runtime_db: RuntimeDb, after_s: float, recovers: bool
) -> None:
    client = new_id("client")
    clock = Clock()

    async def go(engine: Any) -> tuple[str, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock, scan_grace_s=RECOVER_GRACE_S)
        run_id = await runtime.start(principal(client_id=client), new_id("session"), "hello", new_id("key"))
        await runtime.claim("worker-a", 1)  # then it dies: nothing renews
        clock.advance(after_s)
        return run_id, (await Scanner(runtime, every_s=3600.0).scan_once()).recovered

    run_id, recovered = runtime_db.run(go)
    assert recovered == (((run_id, RunStatus.INTERRUPTED),) if recovers else ())


def test_a_released_run_is_recovered_at_once_whatever_the_grace(runtime_db: RuntimeDb) -> None:
    """A graceful stop gives its leases back (`release`) and the host's final scan pass must leave the runs
    `interrupted` before the process exits (02.41): the released lease is already past the grace."""
    client = new_id("client")
    clock = Clock()

    async def go(engine: Any) -> tuple[str, bool, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock, scan_grace_s=RECOVER_GRACE_S)
        run_id = await runtime.start(principal(client_id=client), new_id("session"), "hello", new_id("key"))
        [lease] = await runtime.claim("worker-a", 1)
        clock.advance(3)
        released = await runtime.release(lease)
        return run_id, released, (await Scanner(runtime, every_s=3600.0).scan_once()).recovered

    run_id, released, recovered = runtime_db.run(go)
    assert released is True
    assert recovered == ((run_id, RunStatus.INTERRUPTED),)
    assert runtime_db.run_row(run_id)["status"] == "interrupted"

"""T02.31, the fence and the renewal (runtime-hosts.md section 4 "Worker side" and `RunFence`, section 6 T02.31
and A5; design section 7.1 "Lease" L561, section 8.2 L829; I9).

`Runtime.fence(uow, fence)` is budget's `RunFenceCheck` for real and the first lock of every fenced unit: the
run's row `FOR UPDATE` in the unit's scope, `NotFound` when the scope cannot see it, `StaleGeneration` when the
row is at another generation, is not `running` or its lease has run out on runtime's clock. `Runtime.renew`
extends the lease only while the worker still holds the run at its generation, and reports a cancel request.

A stale worker (A5's fence case, on the kernel): once the run has moved past its generation, the worker can no
longer fence, renew or admit, and it still settles the attempt it had admitted.
"""

from __future__ import annotations

import inspect
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from runtime_harness import CURRENCY, NOW, Clock, Ports, RuntimeDb, make_runtime, principal, recover_by_hand
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    BudgetScopeKey,
    BudgetScopeKind,
    Cost,
    NotFound,
    ReservationPurpose,
    ReservationStatus,
    Run,
    RunFence,
    RunStatus,
    Scope,
    StaleGeneration,
)
from agentogami.kernel.budget import Admitted, Budget, RunFenceCheck
from agentogami.kernel.runtime import RunLease, Runtime
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables

pytestmark = pytest.mark.postgres

LEASE_S = 30.0  # runtime-hosts.md section 4 "Defaults"


def started_and_claimed(db: RuntimeDb, clock: Clock, *, input: str = "the secret plan") -> tuple[str, RunLease]:
    """A run of a client of its own, started and claimed by `worker-a` at the clock's time: its client and lease."""
    client = db.new_id("client")
    db.start(principal(client_id=client), db.new_id("session"), input, "k-1")

    async def go(engine: AsyncEngine) -> list[RunLease]:
        return await make_runtime(engine, Ports(), client_id=client, clock=clock).claim("worker-a", 1)

    [lease] = db.run(go)
    return client, lease


def fence_in(db: RuntimeDb, client: str, clock: Clock, scope: Scope, fence: RunFence) -> Run:
    """`Runtime.fence` in a unit of its own in `scope`."""

    async def go(engine: AsyncEngine) -> Run:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        async with SqlUnitOfWorkFactory(engine)(scope) as uow:
            return await runtime.fence(uow, fence)

    return db.run(go)


def renew(db: RuntimeDb, client: str, clock: Clock, lease: RunLease) -> RunLease:
    return db.run(lambda engine: make_runtime(engine, Ports(), client_id=client, clock=clock).renew(lease))


def set_run(db: RuntimeDb, run_id: str, **values: Any) -> None:
    runs = tables.runs
    db.execute(update(runs).where(runs.c.run_id == run_id).values(**values))


def test_fence_returns_the_run_and_holds_its_row(runtime_db: RuntimeDb) -> None:
    """The fence of the worker that holds the run returns the run as `Run`, in the run's own tenant scope and in
    its client's system scope (the scanner's); its row stays locked until the unit ends, so another
    transaction's `FOR UPDATE NOWAIT` fails while the unit is open (the first lock, `lock_order.py`)."""
    clock = Clock()
    client, lease = started_and_claimed(runtime_db, clock)
    run = fence_in(runtime_db, client, clock, lease.scope, lease.fence)
    assert isinstance(run, Run)
    assert (run.run_id, run.generation, run.status, run.lease_owner) == (lease.run_id, 1, RunStatus.RUNNING, "worker-a")
    assert fence_in(runtime_db, client, clock, Scope.system(client), lease.fence) == run

    async def go(engine: AsyncEngine) -> str:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        runs = tables.runs
        async with SqlUnitOfWorkFactory(engine)(lease.scope) as uow:
            await runtime.fence(uow, lease.fence)
            async with engine.connect() as other:
                with pytest.raises(OperationalError) as caught:
                    await other.execute(select(runs.c.run_id).where(runs.c.run_id == lease.run_id).with_for_update(nowait=True))
                return str(getattr(caught.value.orig, "sqlstate", ""))

    assert runtime_db.run(go) == "55P03"  # lock_not_available


@pytest.mark.parametrize("case", ["another generation", "lease ran out", "no lease", "not running"])
def test_fence_refuses_a_stale_worker(runtime_db: RuntimeDb, case: str) -> None:
    """`StaleGeneration` when the row is at another generation than the fence's, when its lease runs out on
    runtime's clock (at the expiry instant itself: a lease is good strictly before it), when it has no lease,
    or when the run is no longer `running` (a worker that ended the run cannot write again). The message names
    the run and its generation, never the input or the principal."""
    clock = Clock()
    client, lease = started_and_claimed(runtime_db, clock)
    fence = lease.fence
    if case == "another generation":
        fence = RunFence(run_id=lease.run_id, generation=0)
    elif case == "lease ran out":
        clock.advance(LEASE_S)
    elif case == "no lease":
        set_run(runtime_db, lease.run_id, lease_expires_at=None)
    else:
        set_run(runtime_db, lease.run_id, status=RunStatus.COMPLETED.value)

    with pytest.raises(StaleGeneration) as caught:
        fence_in(runtime_db, client, clock, lease.scope, fence)
    message = str(caught.value)
    assert lease.run_id in message and "generation 1" in message
    assert "the secret plan" not in message and "u1" not in message


def test_fence_hides_another_tenants_run(runtime_db: RuntimeDb) -> None:
    """A fence in another tenant's scope, or another client's, finds no run: `NotFound`, which confirms
    nothing about it (state-events.md L39)."""
    clock = Clock()
    client, lease = started_and_claimed(runtime_db, clock)
    for scope in (Scope(client_id=client, tenant_id="t2"), Scope(client_id="c-other", tenant_id="t1"), Scope.system("c-other")):
        with pytest.raises(NotFound):
            fence_in(runtime_db, client, clock, scope, lease.fence)


def test_renew_extends_the_lease_and_reports_cancel_requested(runtime_db: RuntimeDb) -> None:
    """A renewal by the holder moves the lease to now + the lease on runtime's clock, and hands back the run's
    `cancel_requested` (02.34's worker sees a cancel at its next renewal). It writes no event and changes
    nothing else of the run."""
    clock = Clock()
    client, lease = started_and_claimed(runtime_db, clock)
    before = runtime_db.run_row(lease.run_id)
    events = len(runtime_db.events(lease.run_id))

    clock.advance(10)
    renewed = renew(runtime_db, client, clock, lease)
    assert renewed == replace(lease, lease_expires_at=NOW + timedelta(seconds=10 + LEASE_S))
    after = runtime_db.run_row(lease.run_id)
    assert after == {**before, "lease_expires_at": NOW + timedelta(seconds=10 + LEASE_S)}

    set_run(runtime_db, lease.run_id, cancel_requested=True)
    clock.advance(10)
    flagged = renew(runtime_db, client, clock, renewed)
    assert (flagged.cancel_requested, flagged.lease_expires_at) == (True, NOW + timedelta(seconds=20 + LEASE_S))
    assert len(runtime_db.events(lease.run_id)) == events


def test_renew_refuses_a_lease_that_ran_out(runtime_db: RuntimeDb) -> None:
    """A renewal at or after the expiry is too late: the scanner may already be recovering the run, so the
    worker has lost it (`StaleGeneration`), and the row keeps its lease."""
    clock = Clock()
    client, lease = started_and_claimed(runtime_db, clock)
    clock.advance(LEASE_S)
    with pytest.raises(StaleGeneration):
        renew(runtime_db, client, clock, lease)
    assert runtime_db.run_row(lease.run_id)["lease_expires_at"] == lease.lease_expires_at


@pytest.mark.parametrize("case", ["another owner", "a finished run"])
def test_renew_refuses_another_owner_or_a_finished_run(runtime_db: RuntimeDb, case: str) -> None:
    """A renewal extends the lease only for the worker that holds it, and only while the run is `running`
    (Hermes `heartbeat_claim`: `status = 'running'` and the caller's `claim_lock`). Here the generation is the
    lease's and the lease has not run out, so only the owner or the status can refuse it: a lease for
    `worker-b` on `worker-a`'s run, or the run `completed` by its worker at the same generation, is
    `StaleGeneration`, and the row is left exactly as it was."""
    clock = Clock()
    client, lease = started_and_claimed(runtime_db, clock)
    if case == "another owner":
        asked = replace(lease, worker_id="worker-b")
    else:
        set_run(runtime_db, lease.run_id, status=RunStatus.COMPLETED.value)
        asked = lease
    before = runtime_db.run_row(lease.run_id)
    clock.advance(10)  # the lease still has 20 s: neither the clock nor the generation refuses it

    with pytest.raises(StaleGeneration):
        renew(runtime_db, client, clock, asked)

    assert runtime_db.run_row(lease.run_id) == before


def test_stale_worker_is_fenced_but_settles_its_own_attempt(runtime_db: RuntimeDb) -> None:
    """A5's fence case, on the kernel (I9; design section 9.3): worker A claims the run (generation 1) and has
    a model attempt admitted through `Budget(fence=runtime.fence)`. A's lease lapses; the run is recovered as
    02.35's `recover` will (`interrupted`, generation 2, a resume requested, by a direct write here), and
    worker B claims it (generation 3). A's fence, renewal and a new admission are each `StaleGeneration`,
    while B's fence holds; A's settlement of its own attempt still settles it, once."""
    clock = Clock()
    client, a = started_and_claimed(runtime_db, clock)
    root = BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=a.run_id, period="run")
    bound = Cost(amount=250_000, currency=CURRENCY)
    first, second = runtime_db.new_id("attempt"), runtime_db.new_id("attempt")

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        ports = Ports()
        runtime = make_runtime(engine, ports, client_id=client, clock=clock)
        budget = Budget(emit=ports.emit, fence=runtime.fence, clock=clock)
        units = SqlUnitOfWorkFactory(engine)
        seen: dict[str, Any] = {}

        async with units(a.scope) as uow:
            seen["admitted"] = await budget.admit(
                uow, first, [root], bound, ReservationPurpose.MAIN, fence=a.fence, segment_id=a.segment_id,
            )
        clock.advance(LEASE_S + 1)  # A's lease lapses; the scanner recovers the run
        await recover_by_hand(engine, a.run_id, 1)
        [b] = await runtime.claim("worker-b", 1)
        seen["b"] = b

        for name, step in (
            ("fence", lambda: _fenced(units, runtime, a)),
            ("renew", lambda: runtime.renew(a)),
            ("admit", lambda: _admitted(units, budget, a, second, [root], bound)),
        ):
            try:
                await step()
            except StaleGeneration as error:
                seen[name] = error
        seen["b fence"] = await _fenced(units, runtime, b)
        async with units(a.scope) as uow:
            seen["settled"] = await budget.settle(uow, first, Cost(amount=100_000, currency=CURRENCY))
        async with units(a.scope) as uow:
            seen["settled again"] = await budget.settle(uow, first, Cost(amount=100_000, currency=CURRENCY))
        return seen

    seen = runtime_db.run(go)
    assert isinstance(seen["admitted"], Admitted)
    assert seen["b"].generation == 3 and seen["b"].worker_id == "worker-b"
    for name in ("fence", "renew", "admit"):
        assert isinstance(seen.get(name), StaleGeneration), name
    assert seen["b fence"].generation == 3 and seen["b fence"].lease_owner == "worker-b"
    assert seen["settled"].status is ReservationStatus.SETTLED
    assert seen["settled"].actual == Cost(amount=100_000, currency=CURRENCY)
    assert seen["settled again"] == seen["settled"]
    [row] = runtime_db.budget_rows(a.run_id)
    assert (row["held"], row["settled"], row["model_requests"]) == (0, 100_000, 1)
    assert runtime_db.rows("reservations", "run_id = :r", {"r": a.run_id})[0]["attempt_id"] == first
    assert len(runtime_db.rows("reservations", "run_id = :r", {"r": a.run_id})) == 1
    assert [event["type"] for event in runtime_db.events(a.run_id)].count("attempt.settled") == 1
    assert runtime_db.run_row(a.run_id)["lease_owner"] == "worker-b"


async def _fenced(units: SqlUnitOfWorkFactory, runtime: Runtime, lease: RunLease) -> Run:
    async with units(lease.scope) as uow:
        return await runtime.fence(uow, lease.fence)


async def _admitted(
    units: SqlUnitOfWorkFactory, budget: Budget, lease: RunLease, attempt_id: str, keys: list[BudgetScopeKey], bound: Cost,
) -> Any:
    async with units(lease.scope) as uow:
        return await budget.admit(
            uow, attempt_id, keys, bound, ReservationPurpose.MAIN, fence=lease.fence, segment_id=lease.segment_id,
        )


def test_runtime_fence_has_the_parameters_of_budget_s_port() -> None:
    """`Runtime.fence`, bound to a runtime, is budget's `RunFenceCheck` port: its parameters are the port's
    (`uow`, `fence`), so bootstrap hands it to `Budget` as it is."""
    assert list(inspect.signature(Runtime.fence).parameters) == ["self", "uow", "fence"]
    assert list(inspect.signature(RunFenceCheck.__call__).parameters) == ["self", "uow", "fence"]

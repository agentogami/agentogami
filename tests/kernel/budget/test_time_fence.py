"""T02.63: the budget's time fence and `remaining()` (work item 02.63; gateway-budget.md sections 2 L21, 4
and 6; design section 7.1 L574-577, section 9.1 L918).

- `admit` refuses new work past the run's absolute deadline (`Refused(deadline)`) and once its active time
  is spent (`Refused(active_time)`). Active time used = the ended segments' total (`runs.active_time_s`)
  plus the running segment (`now - active_since`, when a segment is running). The deadline is checked first.
  A refusal writes nothing. A `lookup` only reconciles an operation already admitted, so it is exempt from
  both, as it is from the cancel flag (section 8.4 L861).
- `remaining(uow, run_id)` is a plain read, never a fence: `time_left_s` is the lesser of the deadline and the
  active-time allowance left, floored at 0; the cost and the counts are read from the root-run row. It takes
  no row lock, so a timeout (02.52, 02.74) or the status block (02.99) never waits for a transaction that
  holds the run or the budget row, and it is never the admission decision.

The tests seed the harness's run (`budget_harness.py`), then set its active time and allowance with one
UPDATE. The clock is the fake `Budget(clock=...)`, so no test sleeps.
"""

from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta

import pytest
from budget_harness import DEADLINE, LEASE, NOW, SCOPE, BudgetDb, RecordingEmit, SeededRun, fence_check
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from agentogami.contracts import (
    Cost,
    LimitReached,
    LimitReason,
    NotFound,
    ReservationPurpose,
    Scope,
    StateUnavailable,
)
from agentogami.kernel.budget import Admitted, Budget, Refused, Remaining
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine, run_async

pytestmark = pytest.mark.postgres

MAIN, TOOL, LOOKUP = ReservationPurpose.MAIN, ReservationPurpose.TOOL, ReservationPurpose.LOOKUP
UNREACHABLE = "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test?connect_timeout=1"
EMPTY_ROW = {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def seed_timed(
    db: BudgetDb,
    *,
    allowance_s: float = 600.0,
    used_s: float = 0.0,
    since: datetime | None = NOW,
    deadline: datetime = DEADLINE,
    lease_expires_at: datetime = LEASE,
    **seed: int,
) -> SeededRun:
    """A seeded run with `allowance_s` of active time, `used_s` already used in ended segments, and a
    segment running since `since` (`None`: none is running)."""
    run = db.seed_run(deadline=deadline, lease_expires_at=lease_expires_at, **seed)
    db.execute(
        "UPDATE runs SET active_time_s = :used, active_since = :since, "
        "scope = jsonb_set(scope, '{limits,active_time_s}', to_jsonb(CAST(:allowance AS double precision))) "
        "WHERE run_id = :run_id",
        {"used": used_s, "since": since, "allowance": allowance_s, "run_id": run.run_id},
    )
    return run


def clocked(recorder: RecordingEmit, now: datetime) -> Budget:
    """The brake with the test fence and a clock stopped at `now`."""
    return Budget(emit=recorder, fence=fence_check, clock=lambda: now)


def admit(
    db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, *, purpose: ReservationPurpose = MAIN
) -> Admitted | Refused:
    """One admission in its own unit of work, against the run's root-run scope."""
    return db.in_uow(lambda uow: budget.admit(
        uow, attempt_id, [run.root_key], usd(250_000), purpose, fence=run.fence, segment_id=run.segment_id,
        role="main", model="anthropic:claude-opus-4-6",
    ))


def assert_nothing_written(db: BudgetDb, recorder: RecordingEmit, run: SeededRun) -> None:
    """A refusal writes nothing: no hold, no count, no reservation, no event (queued or in the outbox)."""
    assert db.root_row(run) == EMPTY_ROW
    assert db.reservations(run) == []
    assert db.events(run) == []
    assert recorder.drafts == []


def remaining(db: BudgetDb, budget: Budget, run: SeededRun) -> Remaining:
    return db.in_uow(lambda uow: budget.remaining(uow, run.run_id))


# --- the fence in admit ---


@pytest.mark.parametrize(
    ("case", "offset", "admitted"),
    [
        ("a_microsecond_before", timedelta(seconds=10, microseconds=-1), True),
        ("at_the_deadline", timedelta(seconds=10), False),
        ("past_the_deadline", timedelta(seconds=25), False),
    ],
)
def test_admit_refused_after_deadline(
    budget_db: BudgetDb, recorder: RecordingEmit, case: str, offset: timedelta, admitted: bool
) -> None:
    """Design section 7.1 L574-577, section 9.1 L918: the deadline is absolute, so a run whose clock reads
    its deadline or later admits nothing new. Its own instant is past it (`now >= deadline`), as the 02.60
    tests already pin for one case. A refusal is `limit_reached(deadline)`, the gateway's kernel stop, and
    writes nothing; a microsecond earlier the attempt is admitted. The lease (30 s) outlives the deadline
    here, so the fence that speaks is the deadline's, not the lease's."""
    run = seed_timed(budget_db, deadline=NOW + timedelta(seconds=10))
    budget = clocked(recorder, NOW + offset)

    result = admit(budget_db, budget, run, f"attempt-deadline-{case}")
    if admitted:
        assert isinstance(result, Admitted)
        assert budget_db.root_row(run) == {"settled": 0, "held": 250_000, "model_requests": 1, "tool_calls": 0}
        return
    assert result == Refused(LimitReason.DEADLINE)
    stop = result.stop()
    assert isinstance(stop, LimitReached) and stop.reason is LimitReason.DEADLINE
    assert_nothing_written(budget_db, recorder, run)


@pytest.mark.parametrize(
    ("case", "used_s", "since", "admitted"),
    [
        ("a_millisecond_under", 100.0, NOW - timedelta(seconds=499, milliseconds=999), True),
        ("running_segment_reaches_the_allowance", 100.0, NOW - timedelta(seconds=500), False),
        ("running_segment_passes_the_allowance", 100.0, NOW - timedelta(seconds=900), False),
        ("ended_segments_alone_reach_it", 600.0, NOW, False),
    ],
)
def test_admit_refused_after_active_time(
    budget_db: BudgetDb, recorder: RecordingEmit, case: str, used_s: float, since: datetime, admitted: bool
) -> None:
    """Design section 9.1 L918: active time is execution time summed over segments. The run has 600 s; the
    ended segments used `used_s` and the running segment has run since `since`, which counts up to the
    clock (`now - active_since`). Used at or over the allowance is `Refused(active_time)`: the kernel stop
    `limit_reached(active_time)`, with no reservation, hold, count or `attempt.admitted`. A millisecond
    under the allowance the attempt is admitted."""
    run = seed_timed(budget_db, allowance_s=600.0, used_s=used_s, since=since)
    budget = clocked(recorder, NOW)

    result = admit(budget_db, budget, run, f"attempt-active-{case}")
    if admitted:
        assert isinstance(result, Admitted)
        assert budget_db.root_row(run) == {"settled": 0, "held": 250_000, "model_requests": 1, "tool_calls": 0}
        assert [event["type"] for event in budget_db.events(run)] == ["attempt.admitted"]
        return
    assert result == Refused(LimitReason.ACTIVE_TIME)
    stop = result.stop()
    assert isinstance(stop, LimitReached) and stop.reason is LimitReason.ACTIVE_TIME
    assert_nothing_written(budget_db, recorder, run)


def test_active_time_with_no_running_segment_counts_only_the_stored_total(
    budget_db: BudgetDb, recorder: RecordingEmit
) -> None:
    """`active_since` is `None` while no segment runs (a run waiting for approval or a resume): the clock
    moving on adds nothing, so a day later a run that had 599 s of 600 s is still admitted, and a run whose
    ended segments already total the allowance is refused."""
    day_later = NOW + timedelta(days=1)
    far_lease = day_later + timedelta(seconds=30)
    budget = clocked(recorder, day_later)

    waiting = seed_timed(budget_db, used_s=599.0, since=None, lease_expires_at=far_lease)
    assert isinstance(admit(budget_db, budget, waiting, "attempt-idle-1"), Admitted)

    spent = seed_timed(budget_db, used_s=600.0, since=None, lease_expires_at=far_lease)
    assert admit(budget_db, budget, spent, "attempt-idle-2") == Refused(LimitReason.ACTIVE_TIME)
    assert budget_db.reservations(spent) == []


def test_a_segment_that_began_after_the_clock_counts_zero(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """A worker whose clock runs slightly behind the one that wrote `active_since` sees a segment that began
    in its future. That is clock skew, not negative time: it counts zero, so it can never give back time
    the ended segments already used (650 s of the 600 s allowance stays refused)."""
    run = seed_timed(budget_db, used_s=650.0, since=NOW + timedelta(seconds=100))
    assert admit(budget_db, clocked(recorder, NOW), run, "attempt-skew-1") == Refused(LimitReason.ACTIVE_TIME)
    assert_nothing_written(budget_db, recorder, run)


@pytest.mark.parametrize("past", ["deadline", "active_time", "both"])
def test_a_lookup_is_admitted_past_the_deadline_and_the_active_time(
    budget_db: BudgetDb, recorder: RecordingEmit, past: str
) -> None:
    """Design section 8.4 L861, a lookup only reconciles an operation already admitted, so it is
    fenced by the generation and the lease alone and stays possible past the deadline, past the active
    time, and past both. Every other purpose is refused there, with the reason of the limit that is past."""
    deadline = NOW - timedelta(seconds=1) if past in ("deadline", "both") else DEADLINE
    used_s = 700.0 if past in ("active_time", "both") else 0.0
    run = seed_timed(budget_db, used_s=used_s, since=None, deadline=deadline)
    budget = clocked(recorder, NOW)
    reason = LimitReason.ACTIVE_TIME if past == "active_time" else LimitReason.DEADLINE

    assert admit(budget_db, budget, run, f"attempt-lookup-{past}-m", purpose=MAIN) == Refused(reason)
    assert admit(budget_db, budget, run, f"attempt-lookup-{past}-t", purpose=TOOL) == Refused(reason)
    assert budget_db.reservations(run) == []

    lookup = admit(budget_db, budget, run, f"attempt-lookup-{past}-l", purpose=LOOKUP)
    assert isinstance(lookup, Admitted) and lookup.reservation.purpose is LOOKUP
    assert [row["attempt_id"] for row in budget_db.reservations(run)] == [f"attempt-lookup-{past}-l"]
    assert [event["attempt_id"] for event in budget_db.events(run)] == [f"attempt-lookup-{past}-l"]


def test_the_deadline_is_refused_before_the_active_time(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """Section 7.2 step 2 checks the deadline first: a run past both limits stops as `limit_reached(deadline)`,
    and a run past only the active time still stops as `limit_reached(active_time)`."""
    both = seed_timed(budget_db, used_s=700.0, since=None, deadline=NOW - timedelta(seconds=1))
    only_active = seed_timed(budget_db, used_s=700.0, since=None)
    only_deadline = seed_timed(budget_db, used_s=0.0, since=None, deadline=NOW - timedelta(seconds=1))
    budget = clocked(recorder, NOW)

    assert admit(budget_db, budget, both, "attempt-order-1") == Refused(LimitReason.DEADLINE)
    assert admit(budget_db, budget, only_active, "attempt-order-2") == Refused(LimitReason.ACTIVE_TIME)
    assert admit(budget_db, budget, only_deadline, "attempt-order-3") == Refused(LimitReason.DEADLINE)


# --- remaining ---


def test_remaining_is_a_frozen_record(budget_db: BudgetDb, budget: Budget) -> None:
    """`Remaining` is a small frozen record in `agentogami.kernel.budget`, not in contracts: gateway and
    dispatch import it from budget (`.importlinter` block 5)."""
    got = remaining(budget_db, budget, budget_db.seed_run())
    assert isinstance(got, Remaining)
    with pytest.raises(FrozenInstanceError):
        got.time_left_s = 0.0  # type: ignore[misc]


@pytest.mark.parametrize(
    ("case", "deadline_in_s", "used_s", "running_s", "expected"),
    [
        ("the_deadline_is_nearer", 100.0, 100.0, 300.0, 100.0),  # active: 600 - 400 = 200
        ("the_active_time_is_nearer", 1000.0, 100.0, 300.0, 200.0),
        ("no_segment_is_running", 1000.0, 100.0, None, 500.0),
        ("the_deadline_has_passed", -5.0, 0.0, None, 0.0),
        ("the_active_time_is_spent", 1000.0, 700.0, None, 0.0),
        ("the_running_segment_spends_it", 1000.0, 100.0, 900.0, 0.0),
    ],
)
def test_remaining_time_left_is_the_lesser_of_the_deadline_and_the_active_time_floored_at_zero(
    budget_db: BudgetDb, budget: Budget, case: str, deadline_in_s: float, used_s: float, running_s: float | None,
    expected: float,
) -> None:
    """`time_left_s` = max(0, min(deadline - now, allowance - used)), with the running segment counted as in
    the fence. It is what a timeout is capped with (02.52, 02.74): never negative, so a spent run gets a
    zero timeout, not a negative one."""
    run = seed_timed(
        budget_db, allowance_s=600.0, used_s=used_s,
        since=None if running_s is None else NOW - timedelta(seconds=running_s),
        deadline=NOW + timedelta(seconds=deadline_in_s),
    )
    got = remaining(budget_db, budget, run)  # the `budget` fixture's clock reads NOW
    assert got.time_left_s == expected
    assert isinstance(got.time_left_s, float)


def test_remaining_cost_and_counts_after_admits_and_a_settle(budget_db: BudgetDb, budget: Budget) -> None:
    """`cost_left` = allowance - settled - held, from the root-run row; the request and tool-call counts left
    are the row's limits less its counters, `None` where the row has no limit. After one admit and one
    settle: 1_000_000 - 100_000 settled - 250_000 held for the second attempt. A `Cost` is never negative
    (contracts), so a bound the brake let overshoot (it admits below the allowance and holds the whole bound)
    leaves `cost_left` at 0: the budget is spent, and `admit` refuses `budget`."""
    run = budget_db.seed_run(spend=1_000_000, model_requests=3, tool_calls=2)
    first = remaining(budget_db, budget, run)
    assert (first.cost_left, first.model_requests_left, first.tool_calls_left) == (usd(1_000_000), 3, 2)

    assert isinstance(admit(budget_db, budget, run, "attempt-rem-1"), Admitted)
    assert isinstance(admit(budget_db, budget, run, "attempt-rem-2"), Admitted)
    budget_db.in_uow(lambda uow: budget.settle(uow, "attempt-rem-1", usd(100_000)))
    budget_db.in_uow(lambda uow: budget.count_tool_calls(uow, run.run_id, 1))
    got = remaining(budget_db, budget, run)
    assert got.cost_left == usd(1_000_000 - 100_000 - 250_000)
    assert (got.model_requests_left, got.tool_calls_left) == (1, 1)

    budget_db.execute(
        "UPDATE budget_scopes SET max_model_requests = NULL, max_tool_calls = NULL "
        "WHERE kind = 'root_run' AND key = :r",
        {"r": run.run_id},
    )
    unlimited = remaining(budget_db, budget, run)
    assert (unlimited.model_requests_left, unlimited.tool_calls_left) == (None, None)
    assert unlimited.cost_left == got.cost_left

    over = budget_db.seed_run(spend=1_000_000)
    assert isinstance(admit(budget_db, budget, over, "attempt-rem-3"), Admitted)
    budget_db.in_uow(lambda uow: budget.settle(uow, "attempt-rem-3", usd(900_000)))  # settled 900_000
    assert isinstance(admit(budget_db, budget, over, "attempt-rem-4"), Admitted)  # 900_000 < 1_000_000: admitted
    assert remaining(budget_db, budget, over).cost_left == usd(0)  # 900_000 settled + 250_000 held > 1_000_000
    assert admit(budget_db, budget, over, "attempt-rem-5") == Refused(LimitReason.BUDGET)


def test_remaining_takes_no_row_lock(budget_db: BudgetDb, budget: Budget) -> None:
    """`remaining` is a plain read: another transaction that holds `FOR UPDATE` on the run row and on the
    root-run budget row (a fence or an admission in flight) does not make it wait. The unit's
    `lock_timeout` is 1 s, so a read that asked for either lock fails with `LockNotAvailable` instead of
    hanging; the outer `wait_for` is a second net. A control first shows that the holder really holds both
    rows (`FOR UPDATE NOWAIT` from a third connection is refused with SQLSTATE 55P03)."""
    run = budget_db.seed_run(spend=1_000_000)
    run_row = "SELECT 1 FROM runs WHERE run_id = :r"
    budget_row = "SELECT 1 FROM budget_scopes WHERE kind = 'root_run' AND key = :r"

    async def go(engine):  # type: ignore[no-untyped-def]
        async with engine.connect() as holder:
            for sql in (run_row, budget_row):
                await holder.execute(text(sql + " FOR UPDATE"), {"r": run.run_id})
            async with engine.connect() as probe:
                for sql in (run_row, budget_row):
                    with pytest.raises(sa_exc.DBAPIError) as caught:
                        await probe.execute(text(sql + " FOR UPDATE NOWAIT"), {"r": run.run_id})
                    assert caught.value.orig.sqlstate == "55P03", sql  # type: ignore[union-attr]
                    await probe.rollback()
            async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
                await uow.session.execute(text("SET LOCAL lock_timeout = '1s'"))
                return await asyncio.wait_for(budget.remaining(uow, run.run_id), timeout=10)

    got = budget_db.run(go)
    assert got.cost_left == usd(1_000_000)
    assert got.time_left_s == 600.0  # the harness run: 600 s of active time, a segment running since NOW


def test_remaining_of_an_unknown_run_is_not_found(budget_db: BudgetDb, budget: Budget) -> None:
    """An id that does not exist, another tenant's run (the scope never confirms it exists) and a run whose
    root budget row is gone are all `NotFound`: there is nothing to report on."""
    run = budget_db.seed_run()
    with pytest.raises(NotFound):
        budget_db.in_uow(lambda uow: budget.remaining(uow, "run-nobody"))
    with pytest.raises(NotFound):
        budget_db.in_uow(lambda uow: budget.remaining(uow, run.run_id), scope=Scope(client_id="c1", tenant_id="t2"))
    budget_db.execute("DELETE FROM budget_scopes WHERE kind = 'root_run' AND key = :r", {"r": run.run_id})
    with pytest.raises(NotFound, match="budget row"):
        budget_db.in_uow(lambda uow: budget.remaining(uow, run.run_id))


def test_remaining_raises_state_unavailable_without_db(recorder: RecordingEmit) -> None:
    """An unreachable store is `StateUnavailable` (the unit of work maps the driver's error): `remaining`
    neither swallows it nor answers from anywhere else, so a timeout is never computed from a made-up
    figure."""
    engine = make_engine(UNREACHABLE, pooled=False)
    budget = clocked(recorder, NOW)
    returned: list[Remaining] = []

    async def go() -> None:
        try:
            async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
                returned.append(await budget.remaining(uow, "run-1"))
        finally:
            await engine.dispose()

    with pytest.raises(StateUnavailable):
        run_async(go())
    assert returned == [], "remaining returned instead of raising: it swallowed the store's error"

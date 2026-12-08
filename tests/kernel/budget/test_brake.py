"""T02.60: the budget brake on the root-run scope (work item 02.60; gateway-budget.md sections 4 and 6;
design section 7.2 step 2 L596, section 8.4 L861, sections 9.1-9.3 L907-954).

- `admit` fences the run (generation and lease for every purpose; the cancel flag and the deadline too,
  except for a `lookup`), counts model requests conditionally, applies the brake rule settled + held <
  allowance, inserts the reservation with the scope keys it was admitted against and emits
  `attempt.admitted`, all in the caller's unit of work. A refusal names its reason and writes nothing.
- `settle` is idempotent per attempt: `None` keeps the hold, an actual moves the hold to settled on exactly
  the scope rows recorded on the reservation and emits `attempt.settled`.
- `count_tool_calls` is a conditional counter update on the root-run row.
- Without the database nothing is admitted: `StateUnavailable`, never a fallback.

Runtime's fence (02.31) and events' `emit` (02.20) are not on this base: the tests use the stand-ins in
`budget_harness.py`, a test fence and a recording `emit` that flushes in `before_commit` as 02.20 does.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from budget_harness import LEASE, NOW, SCOPE, BudgetDb, RecordingEmit, SeededRun, fence_check
from sqlalchemy import delete, insert, update

from agentogami.contracts import (
    BudgetScopeKey,
    BudgetScopeKind,
    Cancelled,
    Cost,
    LimitReached,
    LimitReason,
    NotFound,
    Reservation,
    ReservationPurpose,
    ReservationStatus,
    RunFence,
    Scope,
    StaleGeneration,
    StateUnavailable,
)
from agentogami.kernel.budget import CANCELLED, RUN_PERIOD, Admitted, Budget, Counted, Refused, period_for
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, make_engine, run_async, tables

pytestmark = pytest.mark.postgres

MAIN, RETRY, FALLBACK = ReservationPurpose.MAIN, ReservationPurpose.RETRY, ReservationPurpose.FALLBACK
OUTPUT_RETRY, TOOL, LOOKUP = ReservationPurpose.OUTPUT_RETRY, ReservationPurpose.TOOL, ReservationPurpose.LOOKUP
UNREACHABLE = "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test?connect_timeout=1"


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def admit(
    db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, *, bound: int = 250_000,
    purpose: ReservationPurpose = MAIN, fence: RunFence | None = None,
) -> Admitted | Refused:
    """One admission in its own unit of work, against the run's root-run scope."""
    return db.in_uow(lambda uow: budget.admit(
        uow, attempt_id, [run.root_key], usd(bound), purpose, fence=fence or run.fence,
        segment_id=run.segment_id, role="main", model="anthropic:claude-opus-4-6",
    ))


def test_period_is_run_for_run_rows_and_the_utc_day_otherwise() -> None:
    """The period strings (gateway-budget.md section 4, the manager's decision at 02.11's merge): a run row
    is its own period, `run`; a deployment or principal row is the UTC calendar day `YYYY-MM-DD`, the window
    of the legacy daily cost (`agentogami/ext/admission.py` L355-357), whatever zone the clock reads in."""
    late_in_tehran = datetime(2026, 10, 13, 2, 30, tzinfo=timezone(timedelta(hours=3, minutes=30)))
    assert period_for(BudgetScopeKind.ROOT_RUN) == RUN_PERIOD == "run"
    assert period_for(BudgetScopeKind.CHILD_RUN, late_in_tehran) == "run"
    assert period_for(BudgetScopeKind.DEPLOYMENT, late_in_tehran) == "2026-10-12"  # 23:00 UTC the day before
    assert period_for(BudgetScopeKind.PRINCIPAL, datetime(2026, 10, 12, 23, 59, 59, tzinfo=timezone.utc)) == "2026-10-12"
    with pytest.raises(ValueError, match="timezone-aware"):
        period_for(BudgetScopeKind.DEPLOYMENT, datetime(2026, 10, 12, 9, 0))
    with pytest.raises(ValueError, match="timezone-aware"):
        period_for(BudgetScopeKind.PRINCIPAL)


def test_admit_refuses_at_allowance_with_reason(budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit) -> None:
    """The brake (design section 9.2): new work stops once settled + held reach the allowance, and an
    attempt already admitted may overshoot it. Model attempts (main, retry, fallback, output retry: each a
    request, section 7.2 step 6) count against the run's model requests; a priced tool call and a lookup
    (it reconciles an operation already admitted) do not. Each refusal names its `LimitReason`, maps to the
    kernel stop the gateway raises (section 7.2 L596, never a provider error) and writes nothing: no
    reservation, no hold, no count, no event."""
    money = budget_db.seed_run(spend=1_000_000)
    first = admit(budget_db, budget, money, "attempt-m1", bound=600_000)
    assert isinstance(first, Admitted)
    reservation = first.reservation
    assert (reservation.attempt_id, reservation.run_id, reservation.root_run_id) == ("attempt-m1", money.run_id, money.run_id)
    assert (reservation.segment_id, reservation.generation, reservation.purpose) == (money.segment_id, 1, MAIN)
    assert (reservation.bound, reservation.held, reservation.actual) == (usd(600_000), usd(600_000), None)
    assert reservation.status is ReservationStatus.HELD
    assert reservation.scopes == (money.root_key,)
    # 600_000 < 1_000_000, so the next attempt is admitted with its whole bound: the brake may overshoot.
    assert isinstance(admit(budget_db, budget, money, "attempt-m2", bound=500_000), Admitted)
    assert budget_db.root_row(money) == {"settled": 0, "held": 1_100_000, "model_requests": 2, "tool_calls": 0}

    refused = admit(budget_db, budget, money, "attempt-m3", bound=1)
    assert refused == Refused(LimitReason.BUDGET)
    stop = refused.stop()
    assert isinstance(stop, LimitReached) and stop.reason is LimitReason.BUDGET
    assert budget_db.root_row(money) == {"settled": 0, "held": 1_100_000, "model_requests": 2, "tool_calls": 0}
    assert [row["attempt_id"] for row in budget_db.reservations(money)] == ["attempt-m1", "attempt-m2"]

    nothing = budget_db.seed_run(spend=0)  # at the allowance before the first request
    assert admit(budget_db, budget, nothing, "attempt-z1", bound=0) == Refused(LimitReason.BUDGET)

    requests = budget_db.seed_run(model_requests=3)
    assert isinstance(admit(budget_db, budget, requests, "attempt-r1", purpose=MAIN), Admitted)
    assert isinstance(admit(budget_db, budget, requests, "attempt-r2", purpose=OUTPUT_RETRY), Admitted)
    assert budget_db.root_row(requests)["model_requests"] == 2  # an output retry is a request: it counts
    assert isinstance(admit(budget_db, budget, requests, "attempt-r3", purpose=RETRY), Admitted)
    refused = admit(budget_db, budget, requests, "attempt-r4", purpose=FALLBACK)
    assert refused == Refused(LimitReason.MODEL_REQUESTS)
    assert isinstance(refused.stop(), LimitReached) and refused.stop().reason is LimitReason.MODEL_REQUESTS
    assert isinstance(admit(budget_db, budget, requests, "attempt-t1", purpose=TOOL), Admitted)
    # A lookup is not a request: at the limit it is still admitted, and the count stays where it was.
    lookup = admit(budget_db, budget, requests, "attempt-l1", purpose=LOOKUP)
    assert isinstance(lookup, Admitted) and lookup.reservation.purpose is LOOKUP
    assert budget_db.root_row(requests) == {"settled": 0, "held": 1_250_000, "model_requests": 3, "tool_calls": 0}

    assert [draft.attempt_id for draft in recorder.drafts] == [
        "attempt-m1", "attempt-m2", "attempt-r1", "attempt-r2", "attempt-r3", "attempt-t1", "attempt-l1",
    ]
    assert set(recorder.types()) == {"attempt.admitted"}


def test_refused_stop_maps_the_reason_by_value() -> None:
    """`Refused.stop()` reads the reason as a value. `LimitReason` is a `str` enum, so `Refused("budget")`
    equals `Refused(LimitReason.BUDGET)` and stops the same way, `limit_reached(budget)` (section 7.6); only
    `cancelled` is `Cancelled` (section 7.7). A reason that is neither raises `ValueError`: a typo never
    ends the run as cancelled."""
    assert Refused("budget") == Refused(LimitReason.BUDGET)  # type: ignore[arg-type]
    for reason in LimitReason:
        for refused in (Refused(reason), Refused(reason.value)):  # type: ignore[arg-type]
            stop = refused.stop()
            assert isinstance(stop, LimitReached) and stop.reason is reason
    assert isinstance(Refused(CANCELLED).stop(), Cancelled)
    assert isinstance(Refused("cancelled").stop(), Cancelled)
    for junk in ("budgt", "", "Cancelled"):
        with pytest.raises(ValueError):
            Refused(junk).stop()  # type: ignore[arg-type]


def test_admit_refuses_a_bound_in_another_currency(
    budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit
) -> None:
    """A scope row holds money in one currency (state-events.md section 4, `budget_scopes.currency`): a
    bound in another is a caller's bug and raises `ValueError`, never added to the row's amounts as if it
    were the same money. The unit rolls back: no reservation, hold, count or event."""
    run = budget_db.seed_run()
    with pytest.raises(ValueError, match="EUR.*USD"):
        budget_db.in_uow(lambda uow: budget.admit(
            uow, "attempt-c1", [run.root_key], Cost(amount=1, currency="EUR"), MAIN, fence=run.fence,
            segment_id=run.segment_id,
        ))
    assert budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}
    assert budget_db.reservations(run) == []
    assert budget_db.events(run) == []
    assert recorder.drafts == []
    assert isinstance(admit(budget_db, budget, run, "attempt-c2", bound=1), Admitted)


def test_admit_fails_closed_without_db(recorder: RecordingEmit) -> None:
    """I12; design section 4.1 rule 3: with the store unreachable, admission raises `StateUnavailable`
    (nothing can have committed, so `commit_unknown` is false) and admits nothing: no fallback to memory,
    no event queued. The unit of work raises at exit whatever the body did, so the test also records
    whether `admit` returned inside the unit: it must have raised itself. The A4 case
    `test_db_down_blocks_model_admission` builds on it."""
    engine = make_engine(UNREACHABLE, pooled=False)
    budget = Budget(emit=recorder, fence=fence_check, clock=lambda: NOW)
    key = BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key="run-1", period=RUN_PERIOD)
    returned: list[Admitted | Refused] = []

    async def go() -> None:
        try:
            async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
                returned.append(await budget.admit(
                    uow, "attempt-1", [key], usd(1), MAIN, fence=RunFence(run_id="run-1", generation=1), segment_id="seg-1"
                ))  # reached only if `admit` returned: the unit of work would still raise at exit
        finally:
            await engine.dispose()

    with pytest.raises(StateUnavailable) as caught:
        run_async(go())
    assert caught.value.commit_unknown is False
    assert returned == [], "admit returned instead of raising: it swallowed the store's error"
    assert recorder.drafts == []


@pytest.mark.parametrize("purpose", [MAIN, LOOKUP], ids=lambda purpose: purpose.value)
@pytest.mark.parametrize("stale", ["generation", "lease"])
def test_a_stale_worker_is_refused_admission(
    budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit, stale: str, purpose: ReservationPurpose
) -> None:
    """I9, I12: the fence is the generation and the lease, for every purpose, a lookup included. A worker
    whose generation was superseded, or whose lease ran out (at the clock's instant), gets
    `StaleGeneration`, and the transaction writes nothing."""
    run = budget_db.seed_run(generation=2, lease_expires_at=NOW if stale == "lease" else LEASE)
    fence = RunFence(run_id=run.run_id, generation=1 if stale == "generation" else 2)
    with pytest.raises(StaleGeneration):
        admit(budget_db, budget, run, f"attempt-{stale}-{purpose.value}", purpose=purpose, fence=fence)
    assert budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}
    assert budget_db.reservations(run) == []
    assert budget_db.events(run) == []


@pytest.mark.parametrize("case", ["cancelled", "deadline"])
def test_a_cancelled_or_late_run_refuses_main_but_admits_lookup(
    budget_db: BudgetDb, recorder: RecordingEmit, case: str
) -> None:
    """Design section 8.4 L861 and a lookup only observes an operation already admitted, so it
    is fenced by the generation and the lease alone and stays possible after a cancel or past the
    deadline; every other purpose is refused there. A cancel is not a limit: its refusal maps to
    `Cancelled` (section 7.7), the deadline's to `limit_reached(deadline)` (section 7.6)."""
    if case == "cancelled":
        run = budget_db.seed_run(cancel_requested=True)
        clock = NOW
    else:
        run = budget_db.seed_run(deadline=NOW + timedelta(seconds=10))
        clock = NOW + timedelta(seconds=10)  # the deadline's own instant is past it
    budget = Budget(emit=recorder, fence=fence_check, clock=lambda: clock)

    refused = admit(budget_db, budget, run, f"attempt-{case}-1", purpose=MAIN)
    if case == "cancelled":
        assert refused == Refused(CANCELLED)
        assert isinstance(refused.stop(), Cancelled)
    else:
        assert refused == Refused(LimitReason.DEADLINE)
        assert isinstance(refused.stop(), LimitReached) and refused.stop().reason is LimitReason.DEADLINE
    assert admit(budget_db, budget, run, f"attempt-{case}-2", purpose=TOOL) == refused

    lookup = admit(budget_db, budget, run, f"attempt-{case}-3", purpose=LOOKUP)
    assert isinstance(lookup, Admitted) and lookup.reservation.purpose is LOOKUP
    assert [row["attempt_id"] for row in budget_db.reservations(run)] == [f"attempt-{case}-3"]
    assert [event["attempt_id"] for event in budget_db.events(run)] == [f"attempt-{case}-3"]


def test_attempt_admitted_and_reservation_commit_together(
    budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit
) -> None:
    """Gateway-budget.md section 4: `attempt.admitted` is emitted in the admission's own unit of work
    (design section 7.8 L758), so the reservation and its event commit together or not at all: when the
    body fails after admission, and when the event's flush fails, neither lands, nor does the hold or the
    count. The draft carries only what an emitter may say (`EventDraft`): no seq, time or client id."""
    run = budget_db.seed_run()

    class Boom(Exception):
        pass

    async def admit_then_fail(uow: SqlUnitOfWork) -> None:
        assert isinstance(await budget.admit(uow, "attempt-e1", [run.root_key], usd(1), MAIN, fence=run.fence,
                                             segment_id=run.segment_id), Admitted)
        raise Boom

    with pytest.raises(Boom):
        budget_db.in_uow(admit_then_fail)
    recorder.fail_flush = True
    with pytest.raises(RuntimeError, match="the outbox flush failed"):
        admit(budget_db, budget, run, "attempt-e2")
    recorder.fail_flush = False
    assert budget_db.reservations(run) == []
    assert budget_db.events(run) == []
    assert budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}

    assert isinstance(admit(budget_db, budget, run, "attempt-e3", bound=250_000), Admitted)
    [reservation] = budget_db.reservations(run)
    [event] = budget_db.events(run)
    assert reservation["attempt_id"] == event["attempt_id"] == "attempt-e3"
    assert (event["type"], event["seq"], event["segment_id"], event["op_id"]) == ("attempt.admitted", 1, run.segment_id, None)
    assert event["payload"] == {
        "purpose": "main", "role": "main", "model": "anthropic:claude-opus-4-6", "bound": 250_000, "currency": "USD",
    }
    assert set(recorder.drafts[-1].model_dump()) == {"type", "run_id", "segment_id", "op_id", "attempt_id", "payload"}
    assert budget_db.root_row(run) == {"settled": 0, "held": 250_000, "model_requests": 1, "tool_calls": 0}


@pytest.mark.parametrize("role", [None, "main", "summarizer"])
def test_only_the_embedding_role_may_skip_the_request_count(budget_db: BudgetDb, budget: Budget, role: str | None) -> None:
    """W5 F3 review: `counts_request=False` is the embedder's alone; any other caller asking to skip the request cap is
    refused with `ValueError` before anything is written (the reservation, the hold and the count all stay unwritten)."""
    run = budget_db.seed_run()
    with pytest.raises(ValueError, match="embedding"):
        budget_db.in_uow(lambda uow: budget.admit(
            uow, "attempt-skip", [run.root_key], usd(1), MAIN, fence=run.fence, segment_id=run.segment_id,
            role=role, model="m", counts_request=False))
    assert budget_db.reservations(run) == []
    assert budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}


def test_an_embedding_admitted_as_a_counted_request_is_refused(budget_db: BudgetDb, budget: Budget) -> None:
    """W5 F3 re-review: the guard was one-sided. The request count follows the role both ways: an embedding cannot be
    counted as a model request, and its omitted flag means uncounted (the role decides)."""
    run = budget_db.seed_run()
    with pytest.raises(ValueError, match="embedding"):
        budget_db.in_uow(lambda uow: budget.admit(
            uow, "attempt-counted", [run.root_key], usd(1), MAIN, fence=run.fence, segment_id=run.segment_id,
            role="embedding", model="embed-test", counts_request=True))
    assert budget_db.reservations(run) == []
    assert budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}
    assert isinstance(budget_db.in_uow(lambda uow: budget.admit(
        uow, "attempt-derived", [run.root_key], usd(2), MAIN, fence=run.fence, segment_id=run.segment_id,
        role="embedding", model="embed-test")), Admitted)
    assert budget_db.root_row(run) == {"settled": 0, "held": 2, "model_requests": 0, "tool_calls": 0}


def test_the_embedding_role_skips_the_request_count_but_holds_its_money(budget_db: BudgetDb, budget: Budget) -> None:
    run = budget_db.seed_run()
    assert isinstance(budget_db.in_uow(lambda uow: budget.admit(
        uow, "attempt-embed", [run.root_key], usd(7), MAIN, fence=run.fence, segment_id=run.segment_id,
        role="embedding", model="embed-test", counts_request=False)), Admitted)
    assert budget_db.root_row(run) == {"settled": 0, "held": 7, "model_requests": 0, "tool_calls": 0}
    assert [row["role"] for row in budget_db.reservations(run)] == ["embedding"]


def settle(db: BudgetDb, budget: Budget, attempt_id: str, actual: int | None, scope: Scope = SCOPE) -> Reservation:
    """One settlement in its own unit of work; `actual` in micro-dollars, or `None` for unknown usage."""
    return db.in_uow(lambda uow: budget.settle(uow, attempt_id, None if actual is None else usd(actual)), scope=scope)


def test_settle_idempotent(budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit) -> None:
    """gateway-budget.md section 4: settlement is idempotent per attempt. The first actual moves the
    attempt's hold to settled on its scope rows, records the actual and emits `attempt.settled` in the same
    unit of work; any later call, with the same actual, another or `None`, is a no-op that answers with the
    settled record. An actual above the bound is recorded as it is (design section 9.3; the alert is
    `budget.overrun`, asserted in `test_holds.py`).
    Another tenant's attempt is `NotFound`, and money in another currency is refused."""
    run = budget_db.seed_run()
    assert isinstance(admit(budget_db, budget, run, "attempt-i1", bound=250_000), Admitted)
    first = settle(budget_db, budget, "attempt-i1", 180_000)
    assert (first.status, first.bound, first.held, first.actual) == (
        ReservationStatus.SETTLED, usd(250_000), usd(0), usd(180_000)
    )
    settled_row = {"settled": 180_000, "held": 0, "model_requests": 1, "tool_calls": 0}
    assert budget_db.root_row(run) == settled_row
    for again in (180_000, 999, None):
        assert settle(budget_db, budget, "attempt-i1", again) == first
    assert budget_db.root_row(run) == settled_row
    assert recorder.types() == ["attempt.admitted", "attempt.settled"]
    events = budget_db.events(run)
    assert [(event["type"], event["seq"], event["attempt_id"], event["segment_id"]) for event in events] == [
        ("attempt.admitted", 1, "attempt-i1", run.segment_id), ("attempt.settled", 2, "attempt-i1", run.segment_id),
    ]
    assert events[1]["payload"] == {"bound": 250_000, "actual": 180_000, "currency": "USD"}

    assert isinstance(admit(budget_db, budget, run, "attempt-i2", bound=100_000), Admitted)
    with pytest.raises(NotFound):
        settle(budget_db, budget, "attempt-i2", 1, scope=Scope(client_id="c1", tenant_id="t2"))
    with pytest.raises(NotFound):
        settle(budget_db, budget, "attempt-nobody", 1)
    with pytest.raises(ValueError, match="currency"):
        budget_db.in_uow(lambda uow: budget.settle(uow, "attempt-i2", Cost(amount=1, currency="EUR")))
    overrun = settle(budget_db, budget, "attempt-i2", 300_000)
    assert (overrun.status, overrun.held, overrun.actual) == (ReservationStatus.SETTLED, usd(0), usd(300_000))
    assert budget_db.root_row(run) == {"settled": 480_000, "held": 0, "model_requests": 2, "tool_calls": 0}


def test_settle_none_keeps_the_hold(budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit) -> None:
    """design section 9.3: unknown usage (no response, a cut stream) keeps the whole bound held until
    evidence arrives. `settle(None)` writes nothing and emits nothing; a later actual still settles it."""
    run = budget_db.seed_run()
    assert isinstance(admit(budget_db, budget, run, "attempt-h1", bound=250_000), Admitted)
    for _ in range(2):
        kept = settle(budget_db, budget, "attempt-h1", None)
        assert (kept.status, kept.held, kept.actual) == (ReservationStatus.HELD, usd(250_000), None)
    assert budget_db.root_row(run) == {"settled": 0, "held": 250_000, "model_requests": 1, "tool_calls": 0}
    assert recorder.types() == ["attempt.admitted"]
    assert [row["status"] for row in budget_db.reservations(run)] == ["held"]

    done = settle(budget_db, budget, "attempt-h1", 0)
    assert (done.status, done.held, done.actual) == (ReservationStatus.SETTLED, usd(0), usd(0))
    assert budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 1, "tool_calls": 0}
    assert recorder.types() == ["attempt.admitted", "attempt.settled"]


@pytest.mark.parametrize(
    ("bound", "actual"), [(1_000_000, 1_000_000), (600_000, 1_200_000)], ids=["at_allowance", "overrun_past_allowance"]
)
def test_admit_refuses_once_settled_usage_reaches_the_allowance(
    budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit, bound: int, actual: int
) -> None:
    """The `settled` term of the brake (design section 9.2: admitted while settled + held < allowance). Once
    the attempt is settled its hold is released and its usage stands in `settled` alone; a run whose settled
    usage has reached the allowance, exactly or past it by an overrun recorded as it is, admits nothing more.
    The refusal is `budget` and writes nothing: no reservation, hold, count or event. The overrun case has
    the settlement's own `budget.overrun` (02.64) in the outbox, and nothing after it."""
    run = budget_db.seed_run(spend=1_000_000)
    settlement_events = ["attempt.admitted", "attempt.settled"] + (["budget.overrun"] if actual > bound else [])
    first = f"attempt-s1-{actual}"  # an attempt ID is unique across the schema the tests share
    assert isinstance(admit(budget_db, budget, run, first, bound=bound), Admitted)
    settle(budget_db, budget, first, actual)
    done = {"settled": actual, "held": 0, "model_requests": 1, "tool_calls": 0}
    assert budget_db.root_row(run) == done

    for purpose in (MAIN, TOOL):
        refused = admit(budget_db, budget, run, f"attempt-s2-{purpose.value}-{actual}", bound=1, purpose=purpose)
        assert refused == Refused(LimitReason.BUDGET)
        assert isinstance(refused.stop(), LimitReached) and refused.stop().reason is LimitReason.BUDGET
    assert budget_db.root_row(run) == done
    assert [row["attempt_id"] for row in budget_db.reservations(run)] == [first]
    assert [event["type"] for event in budget_db.events(run)] == settlement_events
    assert recorder.types() == settlement_events


def test_the_brake_adds_settled_and_held(budget_db: BudgetDb, budget: Budget) -> None:
    """Design section 9.2: settled + held < allowance, the two terms added. 400_000 settled and 600_000 held
    make the 1_000_000 allowance although neither reaches it alone, so the next attempt is refused; once the
    held attempt settles lower, the hold is released with it and the next attempt is admitted again."""
    run = budget_db.seed_run(spend=1_000_000)
    assert isinstance(admit(budget_db, budget, run, "attempt-a1", bound=400_000), Admitted)
    settle(budget_db, budget, "attempt-a1", 400_000)
    assert isinstance(admit(budget_db, budget, run, "attempt-a2", bound=600_000), Admitted)  # 400_000 < 1_000_000
    assert budget_db.root_row(run) == {"settled": 400_000, "held": 600_000, "model_requests": 2, "tool_calls": 0}

    assert admit(budget_db, budget, run, "attempt-a3", bound=1) == Refused(LimitReason.BUDGET)
    assert budget_db.root_row(run) == {"settled": 400_000, "held": 600_000, "model_requests": 2, "tool_calls": 0}

    settle(budget_db, budget, "attempt-a2", 200_000)
    assert isinstance(admit(budget_db, budget, run, "attempt-a3", bound=1), Admitted)  # 600_000 < 1_000_000
    assert budget_db.root_row(run) == {"settled": 600_000, "held": 1, "model_requests": 3, "tool_calls": 0}


def test_a_rolled_back_settle_leaves_the_hold_and_no_settled_event(
    budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit
) -> None:
    """Gateway-budget.md section 4, design section 7.8 L758: `attempt.settled` is queued in the settle's own
    unit of work, so it commits with the settlement or not at all. When the unit fails after `settle`
    returned (the body raises, or the outbox flush fails), the hold is still there, the reservation is still
    `held` with no actual, and no `attempt.settled` reached the outbox; the settlement then succeeds in a
    unit of its own and emits once."""
    run = budget_db.seed_run()
    assert isinstance(admit(budget_db, budget, run, "attempt-b1", bound=250_000), Admitted)

    def assert_still_held() -> None:
        assert budget_db.root_row(run) == {"settled": 0, "held": 250_000, "model_requests": 1, "tool_calls": 0}
        [reservation] = budget_db.reservations(run)
        assert (reservation["status"], reservation["held"], reservation["actual"]) == ("held", 250_000, None)
        assert [event["type"] for event in budget_db.events(run)] == ["attempt.admitted"]

    class Boom(Exception):
        pass

    async def settle_then_fail(uow: SqlUnitOfWork) -> None:
        assert (await budget.settle(uow, "attempt-b1", usd(180_000))).status is ReservationStatus.SETTLED
        raise Boom

    with pytest.raises(Boom):
        budget_db.in_uow(settle_then_fail)
    assert recorder.types()[-1] == "attempt.settled"  # the draft was queued, in the settle's own unit ...
    assert_still_held()  # ... and nothing of it landed

    recorder.fail_flush = True
    with pytest.raises(RuntimeError, match="the outbox flush failed"):
        settle(budget_db, budget, "attempt-b1", 180_000)
    recorder.fail_flush = False
    assert_still_held()

    assert settle(budget_db, budget, "attempt-b1", 180_000).status is ReservationStatus.SETTLED
    assert budget_db.root_row(run) == {"settled": 180_000, "held": 0, "model_requests": 1, "tool_calls": 0}
    assert [(event["type"], event["seq"]) for event in budget_db.events(run)] == [
        ("attempt.admitted", 1), ("attempt.settled", 2),
    ]


def test_settle_refuses_when_a_recorded_scope_row_is_gone(
    budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit
) -> None:
    """Settlement applies the actual to exactly the rows recorded on the reservation. If one of
    them is gone, `settle` raises `NotFound` instead of marking the attempt settled with its usage counted
    nowhere. The unit rolls back before it queues its event: the reservation stays `held`."""
    run = budget_db.seed_run()
    assert isinstance(admit(budget_db, budget, run, "attempt-g1", bound=250_000), Admitted)
    budget_db.execute(delete(tables.budget_scopes).where(
        tables.budget_scopes.c.kind == "root_run", tables.budget_scopes.c.key == run.run_id,
    ))
    with pytest.raises(NotFound, match="gone"):
        settle(budget_db, budget, "attempt-g1", 100_000)
    [reservation] = budget_db.reservations(run)
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("held", 250_000, None)
    assert recorder.types() == ["attempt.admitted"]
    assert [event["type"] for event in budget_db.events(run)] == ["attempt.admitted"]


def test_settlement_touches_exactly_the_recorded_scope_rows(budget_db: BudgetDb, budget: Budget) -> None:
    """(3), gateway-budget.md section 4: settlement updates exactly the scope rows and periods recorded
    on the reservation, never the period the clock names at settlement. Rows of the same key in another
    period, and another run's row, are left as they are; a reservation recorded against an older period
    settles there."""
    run, other = budget_db.seed_run(), budget_db.seed_run()
    yesterday = BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=run.run_id, period="2026-10-11")
    budget_db.execute(insert(tables.budget_scopes).values(
        client_id="c1", tenant_id="t1", kind="root_run", key=run.run_id, period=yesterday.period, currency="USD",
        allowance=10_000_000, settled=0, held=400_000, max_model_requests=40, max_tool_calls=80, model_requests=0,
        tool_calls=0,
    ))
    assert isinstance(admit(budget_db, budget, run, "attempt-x1", bound=250_000), Admitted)
    assert isinstance(admit(budget_db, budget, other, "attempt-x2", bound=300_000), Admitted)

    settle(budget_db, budget, "attempt-x1", 100_000)
    assert budget_db.root_row(run) == {"settled": 100_000, "held": 0, "model_requests": 1, "tool_calls": 0}
    assert budget_db.scope_row("root_run", run.run_id, yesterday.period)["held"] == 400_000
    assert budget_db.root_row(other) == {"settled": 0, "held": 300_000, "model_requests": 1, "tool_calls": 0}

    # A hold recorded against the older period (as a day-period row's would be after midnight) settles there.
    assert isinstance(admit(budget_db, budget, run, "attempt-x3", bound=400_000), Admitted)
    budget_db.execute(
        update(tables.reservations).where(tables.reservations.c.attempt_id == "attempt-x3")
        .values(scopes=[yesterday.model_dump(mode="json")])
    )
    settle(budget_db, budget, "attempt-x3", 50_000)
    assert budget_db.scope_row("root_run", run.run_id, yesterday.period) == {
        "settled": 50_000, "held": 0, "model_requests": 0, "tool_calls": 0,
    }
    assert budget_db.root_row(run) == {"settled": 100_000, "held": 400_000, "model_requests": 2, "tool_calls": 0}
    assert budget_db.root_row(other) == {"settled": 0, "held": 300_000, "model_requests": 1, "tool_calls": 0}


def test_count_tool_calls_over_limit_refused(budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit) -> None:
    """Design section 9.1, gateway-budget.md section 4: tool calls count on the root-run row by a
    conditional update against its `max_tool_calls`. A count that would pass the limit is refused whole
    with `tool_calls` and changes nothing; a smaller one that fits still counts. Counting emits nothing."""
    run = budget_db.seed_run(tool_calls=3)

    def count(n: int, run_id: str = run.run_id) -> Counted | Refused:
        return budget_db.in_uow(lambda uow: budget.count_tool_calls(uow, run_id, n))

    assert count(2) == Counted(2)
    refused = count(2)
    assert refused == Refused(LimitReason.TOOL_CALLS)
    assert isinstance(refused.stop(), LimitReached) and refused.stop().reason is LimitReason.TOOL_CALLS
    assert budget_db.root_row(run)["tool_calls"] == 2
    assert count(1) == Counted(3)
    assert count(1) == Refused(LimitReason.TOOL_CALLS)
    assert count(0) == Counted(3)
    assert budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 3}
    with pytest.raises(ValueError, match="non-negative"):
        count(-1)
    with pytest.raises(NotFound):
        count(1, run_id="run-nobody")
    assert recorder.drafts == []

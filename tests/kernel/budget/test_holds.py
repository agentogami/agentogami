"""T02.64: holds and overruns (work item 02.64; gateway-budget.md section 4 `budget.settle` and the
`outbox_events` row, section 5 row 02.64 and section 6; design section 9.3 L951-954, section 7.2 step 5
L598; (1) and (3)).

Design section 9.3's rules, on Postgres. Each one is also proved in part elsewhere (`test_brake.py`,
`test_scopes.py`, `tests/kernel/gateway`); the tests here add the angle the spec names:

- Unknown usage holds its bound, through `GovernedModel` on the census transport: a response the cost seam
  cannot price, and a transport error or timeout (no response at all), on each of the gateway's attempts.
- A lease that runs out, and a generation that claims the run, release nothing; the superseded worker
  still settles its own attempt, once, and only that attempt (I9).
- An actual above the bound is recorded whole on the reservation and on every recorded scope row; one
  `budget.overrun` is queued in the settlement's unit after `attempt.settled`, one WARNING is logged,
  and a replayed settlement does neither again.
- An errored response settles at 0 only when the provider's config records a source saying that its
  error responses are not billed, and only for an error status the provider answered with; every other
  failure keeps the hold, and a retry is a new attempt with a hold of its own.
- A settlement after a day rollover lands on the day it was admitted in, once.

The gateway tests' harness (`tests/kernel/gateway/gateway_harness.py`) builds the governed model; it is
put on `sys.path` here as it puts this folder on its own. Every test works on a UTC day of its own, because a
deployment's row of a day is shared by every run of the client in that day. The budget's clock is the
fake clock: no test sleeps.
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from budget_harness import BudgetDb, RecordingEmit, SeededRun, make_budget
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine

_GATEWAY_TESTS = str(Path(__file__).resolve().parents[1] / "gateway")
if _GATEWAY_TESTS not in sys.path:
    sys.path.insert(0, _GATEWAY_TESTS)

from gateway_harness import BOUND, WIRES, gateway, price, run_deps  # noqa: E402

from agentogami.contracts import (  # noqa: E402
    Cost,
    LimitReason,
    Reservation,
    ReservationPurpose,
    ReservationStatus,
    RunFence,
    StaleGeneration,
)
from agentogami.kernel.budget import Admitted, Budget, PeriodAllowances, Refused  # noqa: E402
from agentogami.kernel.budget.scopes import principal_key  # noqa: E402
from agentogami.kernel.gateway import Fatal, Transient, Wire  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables  # noqa: E402
from agentogami.testing.census.models import Error, SentRequest, Text  # noqa: E402

pytestmark = pytest.mark.postgres

MAIN = ReservationPurpose.MAIN
LOGGER = "agentogami.kernel.budget.brake"
UNBILLED = "provider docs (test fixture): a request that is answered with an error status is not billed"


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def noon(day: int) -> datetime:
    """12:00 UTC on 2026-12-`day`: each test takes a day of its own."""
    return datetime(2026, 12, day, 12, 0, tzinfo=timezone.utc)


def day_allowances() -> PeriodAllowances:
    return PeriodAllowances(deployment_day=usd(9_000_000), principal_day=usd(9_000_000))


def seed(db: BudgetDb, now: datetime, **seed: Any) -> SeededRun:
    """A run whose lease and running segment are current at `now`."""
    return db.seed_run(lease_expires_at=now + timedelta(seconds=30), active_since=now, **seed)


def admit(
    db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, *, bound: int = 250_000,
    fence: RunFence | None = None,
) -> Admitted | Refused:
    """One admission in its own unit of work, against the keys the gateway asks `scope_keys` for."""
    keys = budget.scope_keys(run.identity)
    return db.in_uow(lambda uow: budget.admit(
        uow, attempt_id, keys, usd(bound), MAIN, fence=fence or run.fence, segment_id=run.segment_id,
        role="main", model="anthropic:claude-opus-4-6",
    ), scope=run.scope)


def settle(db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, actual: int | None) -> Reservation:
    return db.in_uow(lambda uow: budget.settle(uow, attempt_id, None if actual is None else usd(actual)), scope=run.scope)


def maybe_row(db: BudgetDb, kind: str, key: str, period: str) -> dict[str, Any] | None:
    """The (held, settled, model_requests) of the `budget_scopes` row of client `c1`, or `None` if absent."""
    found = db.execute(
        "SELECT held, settled, model_requests FROM budget_scopes "
        "WHERE client_id = 'c1' AND kind = :kind AND key = :key AND period = :period",
        {"kind": kind, "key": key, "period": period},
    )
    assert len(found) <= 1
    return dict(found[0]._mapping) if found else None


def scope_rows(db: BudgetDb, run: SeededRun, day: str) -> dict[str, tuple[int, int]]:
    """(held, settled) of the run's deployment, principal and root-run rows; `day` names the day rows."""
    rows = {
        "deployment": maybe_row(db, "deployment", "c1", day),
        "principal": maybe_row(db, "principal", principal_key(run.tenant_id, run.subject_id), day),
        "root_run": maybe_row(db, "root_run", run.run_id, "run"),
    }
    return {name: (row["held"], row["settled"]) for name, row in rows.items() if row is not None}


def reservation_row(db: BudgetDb, run: SeededRun, attempt_id: str) -> tuple[str, int, int | None]:
    [row] = [row for row in db.reservations(run) if row["attempt_id"] == attempt_id]
    return row["status"], row["held"], row["actual"]


def run_row(db: BudgetDb, run: SeededRun) -> tuple[Any, ...]:
    [row] = db.execute(
        "SELECT generation, lease_owner, lease_expires_at, status, revision FROM runs WHERE run_id = :r", {"r": run.run_id}
    )
    return tuple(row)


def final_holds(db: BudgetDb, run: SeededRun) -> list[tuple[str, dict[str, Any]]]:
    """The `attempt.unsettled` records of the run, `(attempt_id, payload)` in order: the gateway's one settle of an
    attempt whose usage it did not learn, with the request over (a response that came, an error, a transport failure)."""
    return [(event["attempt_id"], event["payload"]) for event in db.events(run) if event["type"] == "attempt.unsettled"]


def as_final(reservations: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    return [(r["attempt_id"], {"bound": r["bound"], "currency": r["currency"]}) for r in reservations]


# --- unknown usage ---


@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("case", ["unpriced-response", "connection-reset", "read-timeout"])
def test_unknown_usage_holds_bound(budget_db: BudgetDb, wire: Wire, case: str) -> None:
    """Design section 9.3, unknown usage holds its whole bound until evidence arrives. Through
    `GovernedModel` on the census transport, a response the cost seam cannot price (02.55 returns `None`
    for a model it has no price for) and a transport failure (a reset, a timeout: no response at all)
    each leave the reservation `held` at the whole bound, the root-run row holding it, and no
    `attempt.settled` written. Not a zero: unknown is never priced as free (Hermes
    `agent/usage_pricing.py:_unknown_cost`, L662-663, `amount_usd=None`)."""
    run = budget_db.seed_run()

    async def reset(request: SentRequest) -> Text:
        raise httpx.ReadError("connection reset by peer")   # A reset after the request started (a ConnectError settles 0)

    async def stalls(request: SentRequest) -> Text:
        raise httpx.ReadTimeout("the provider took too long")

    unpriced = case == "unpriced-response"
    # A transport failure is retried (02.52), each retry a new attempt with a hold of its own: three attempts.
    attempts = 1 if unpriced else 3
    replies = {"unpriced-response": [Text("hello")], "connection-reset": [reset] * 3, "read-timeout": [stalls] * 3}[case]

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, replies, SqlUnitOfWorkFactory(engine), cost=(lambda response: None) if unpriced else price)
        if unpriced:
            return gw, await gw.agent.run("hi", deps=run_deps(run))
        with pytest.raises(Transient) as caught:
            await gw.agent.run("hi", deps=run_deps(run))
        return gw, caught.value

    gw, outcome = budget_db.run(go)
    if unpriced:
        assert outcome.output == "hello", "the run got its answer; only its cost is unknown"
    else:
        assert (outcome.kind, outcome.status) == ("timeout", None), "no response came: a failure of the transport"
    reservations = budget_db.reservations(run)
    assert [(r["status"], r["held"], r["actual"]) for r in reservations] == [("held", BOUND.amount, None)] * attempts
    assert budget_db.root_row(run) == {
        "settled": 0, "held": attempts * BOUND.amount, "model_requests": attempts, "tool_calls": 0
    }
    # Each attempt's one settle ran with no usage (the response came unpriced, or the transport failed): final
    assert [event["type"] for event in budget_db.events(run)] == ["attempt.admitted", "attempt.unsettled"] * attempts
    assert final_holds(budget_db, run) == as_final(reservations)
    assert gw.transport.check([r["attempt_id"] for r in reservations]) == []


# --- a lease that runs out, and a stale worker ---


def test_lease_expiry_never_releases_hold(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """Design section 9.3: holds are released only with evidence, and lease expiry never releases one. The
    allowance is exactly the first attempt's bound, so the hold is what the brake sees. Generation 1 admits
    an attempt; its lease runs out (its own admit is refused as stale, and nothing else moves); generation 2
    claims the run: the hold, the count and the outbox are as they were, and the new generation's admission
    is refused by that very hold (`budget`). Generation 1's later settlement still settles its own
    attempt, and only then does the new generation's admission pass."""
    start = noon(1)
    run = seed(budget_db, start, spend=250_000)
    first = make_budget(recorder, now=start)
    assert isinstance(admit(budget_db, first, run, "attempt-le-1", bound=250_000), Admitted)
    held = {"settled": 0, "held": 250_000, "model_requests": 1, "tool_calls": 0}
    assert budget_db.root_row(run) == held

    # The lease runs out: nobody has claimed the run yet, and the old worker is turned away.
    expired = start + timedelta(seconds=31)
    after_expiry = make_budget(recorder, now=expired)
    with pytest.raises(StaleGeneration):
        admit(budget_db, after_expiry, run, "attempt-le-x", bound=1)
    assert budget_db.root_row(run) == held
    assert reservation_row(budget_db, run, "attempt-le-1") == ("held", 250_000, None)

    # Generation 2 claims the run (runtime's claim; here the run row is updated as the claim does).
    budget_db.execute(update(tables.runs).where(tables.runs.c.run_id == run.run_id).values(
        generation=2, lease_owner="worker-2", lease_expires_at=expired + timedelta(seconds=30)
    ))
    assert budget_db.root_row(run) == held
    assert reservation_row(budget_db, run, "attempt-le-1") == ("held", 250_000, None)
    assert [event["type"] for event in budget_db.events(run)] == ["attempt.admitted"]

    second_fence = RunFence(run_id=run.run_id, generation=2)
    refused = admit(budget_db, after_expiry, run, "attempt-le-2", bound=100_000, fence=second_fence)
    assert refused == Refused(LimitReason.BUDGET), "the superseded worker's hold still counts against the allowance"
    assert budget_db.root_row(run) == held

    # Generation 1's late settlement lands on its own attempt, which stays generation 1's.
    settled = settle(budget_db, first, run, "attempt-le-1", 180_000)
    assert (settled.status, settled.generation, settled.held, settled.actual) == (
        ReservationStatus.SETTLED, 1, usd(0), usd(180_000)
    )
    assert budget_db.root_row(run) == {"settled": 180_000, "held": 0, "model_requests": 1, "tool_calls": 0}
    admitted = admit(budget_db, after_expiry, run, "attempt-le-2", bound=100_000, fence=second_fence)
    assert isinstance(admitted, Admitted) and admitted.reservation.generation == 2
    assert [event["type"] for event in budget_db.events(run)] == ["attempt.admitted", "attempt.settled", "attempt.admitted"]


def test_stale_worker_settles_own_attempt_once(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """I9, design section 9.3: settlement carries no fence. A worker whose generation was superseded settles
    its own attempt, on the three scope rows the reservation records, and only that attempt: the new
    generation's hold on the same rows stays, and the run row is not touched. A second settlement, with the
    same actual, another or `None`, is a no-op that returns the settled record: each row moved exactly once
    and exactly one `attempt.settled` was written."""
    now, day = noon(2), "2026-12-02"
    budget = make_budget(recorder, allowances=day_allowances(), now=now)
    run = seed(budget_db, now)
    assert isinstance(admit(budget_db, budget, run, "attempt-sw-1", bound=300_000), Admitted)
    budget_db.execute(update(tables.runs).where(tables.runs.c.run_id == run.run_id).values(
        generation=2, lease_owner="worker-2", lease_expires_at=now + timedelta(seconds=60)
    ))
    new = admit(budget_db, budget, run, "attempt-sw-2", bound=100_000, fence=RunFence(run_id=run.run_id, generation=2))
    assert isinstance(new, Admitted) and new.reservation.generation == 2
    assert scope_rows(budget_db, run, day) == {"deployment": (400_000, 0), "principal": (400_000, 0), "root_run": (400_000, 0)}
    claimed = run_row(budget_db, run)

    first = settle(budget_db, budget, run, "attempt-sw-1", 120_000)
    assert (first.status, first.generation, first.held, first.actual) == (ReservationStatus.SETTLED, 1, usd(0), usd(120_000))
    once = {"deployment": (100_000, 120_000), "principal": (100_000, 120_000), "root_run": (100_000, 120_000)}
    assert scope_rows(budget_db, run, day) == once
    assert reservation_row(budget_db, run, "attempt-sw-2") == ("held", 100_000, None)
    assert run_row(budget_db, run) == claimed, "settling touches no run row: no fence, no lock on it"

    for again in (120_000, 999_999, None):
        assert settle(budget_db, budget, run, "attempt-sw-1", again) == first
    assert scope_rows(budget_db, run, day) == once
    assert [(event["type"], event["attempt_id"]) for event in budget_db.events(run)] == [
        ("attempt.admitted", "attempt-sw-1"), ("attempt.admitted", "attempt-sw-2"), ("attempt.settled", "attempt-sw-1"),
    ]


# --- overruns ---


def test_overrun_recorded_and_alerted(budget_db: BudgetDb, recorder: RecordingEmit, caplog: pytest.LogCaptureFixture) -> None:
    """Design section 9.3: an actual above the bound is recorded truthfully, and an alert fires. The actual
    is stored whole on the reservation and on every recorded scope row (never clipped to the bound), and
    `budget.overrun` is queued in the settlement's unit after `attempt.settled`, with the bound, the actual
    and the overrun in integer micro-units; one WARNING names the run, the attempt and the amounts. A replay
    of the settlement does neither again; an actual at or under the bound is no overrun; and when the unit
    fails, neither event lands (reference `wallet_repo.py` L782-785 records an overcharge and warns the same
    way, and takes no refund)."""
    now, day = noon(3), "2026-12-03"
    budget = make_budget(recorder, allowances=day_allowances(), now=now)
    run = seed(budget_db, now)
    assert isinstance(admit(budget_db, budget, run, "attempt-ov-1", bound=100_000), Admitted)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        settled = settle(budget_db, budget, run, "attempt-ov-1", 250_000)
    assert (settled.status, settled.bound, settled.held, settled.actual) == (
        ReservationStatus.SETTLED, usd(100_000), usd(0), usd(250_000)
    )
    assert reservation_row(budget_db, run, "attempt-ov-1") == ("settled", 0, 250_000)
    whole = {"deployment": (0, 250_000), "principal": (0, 250_000), "root_run": (0, 250_000)}
    assert scope_rows(budget_db, run, day) == whole

    events = budget_db.events(run)
    assert [(event["type"], event["seq"]) for event in events] == [
        ("attempt.admitted", 1), ("attempt.settled", 2), ("budget.overrun", 3),
    ]
    overrun = events[2]
    assert (overrun["run_id"], overrun["segment_id"], overrun["attempt_id"], overrun["op_id"]) == (
        run.run_id, run.segment_id, "attempt-ov-1", None
    )
    assert overrun["payload"] == {"bound": 100_000, "actual": 250_000, "over": 150_000, "currency": "USD"}
    assert recorder.types() == ["attempt.admitted", "attempt.settled", "budget.overrun"]

    [alert] = [record for record in caplog.records if record.name == LOGGER]
    assert alert.levelno == logging.WARNING
    text = alert.getMessage()
    for expected in (run.run_id, "attempt-ov-1", "250000", "100000", "150000"):
        assert expected in text, (expected, text)

    # A replay of the settlement adds no second event and no second alert, whatever it carries.
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        for again in (250_000, 999_999, None):
            assert settle(budget_db, budget, run, "attempt-ov-1", again) == settled
    assert [record for record in caplog.records if record.name == LOGGER] == []
    assert scope_rows(budget_db, run, day) == whole
    assert [event["type"] for event in budget_db.events(run)] == ["attempt.admitted", "attempt.settled", "budget.overrun"]

    # At the bound, and under it, is no overrun.
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        for attempt_id, actual in (("attempt-ov-2", 100_000), ("attempt-ov-3", 40_000)):
            assert isinstance(admit(budget_db, budget, run, attempt_id, bound=100_000), Admitted)
            settle(budget_db, budget, run, attempt_id, actual)
    assert [record for record in caplog.records if record.name == LOGGER] == []
    assert [event["type"] for event in budget_db.events(run)].count("budget.overrun") == 1

    # Queued in the settlement's own unit: when the unit fails, the overrun does not land either.
    assert isinstance(admit(budget_db, budget, run, "attempt-ov-4", bound=10_000), Admitted)
    recorder.fail_flush = True
    with pytest.raises(RuntimeError, match="the outbox flush failed"):
        settle(budget_db, budget, run, "attempt-ov-4", 50_000)
    recorder.fail_flush = False
    assert reservation_row(budget_db, run, "attempt-ov-4") == ("held", 10_000, None)
    assert [event["attempt_id"] for event in budget_db.events(run) if event["type"] == "budget.overrun"] == ["attempt-ov-1"]
    settle(budget_db, budget, run, "attempt-ov-4", 50_000)
    assert [(event["attempt_id"], event["payload"]["over"]) for event in budget_db.events(run) if event["type"] == "budget.overrun"] == [
        ("attempt-ov-1", 150_000), ("attempt-ov-4", 40_000),
    ]


# --- an errored response ---


@pytest.mark.parametrize("wire", WIRES)
def test_errored_response_keeps_hold_unless_verified_unbilled(budget_db: BudgetDb, wire: Wire) -> None:
    """(1), gateway-budget.md section 4: through `GovernedModel`, an errored response settles at 0 only
    when the provider's config records a source saying its error responses are not billed.
    - An HTTP error on a provider with no recorded source keeps the hold. The gateway's retry (02.52) is a
      new attempt: it succeeds and settles normally, and the first attempt's hold stays.
    - The same kind of error on a provider with a source settles 0 and releases the hold, with
      `attempt.settled`.
    - A transport error (no response came) on a provider with a source still keeps the hold, on every
      attempt: nothing says what was billed when the provider never answered."""
    # 1. No recorded source.
    plain = budget_db.seed_run()

    async def retried(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(503, "overloaded"), Text("hello", input_tokens=120, output_tokens=30)],
                     SqlUnitOfWorkFactory(engine))
        return gw, await gw.agent.run("hi", deps=run_deps(plain))

    gw, result = budget_db.run(retried)
    assert result.output == "hello"
    first, second = budget_db.reservations(plain)
    assert (first["purpose"], first["status"], first["held"], first["actual"]) == ("main", "held", BOUND.amount, None)
    assert (second["purpose"], second["status"], second["held"], second["actual"]) == ("retry", "settled", 0, 120 * 2 + 30 * 5)
    assert first["attempt_id"] != second["attempt_id"]
    assert budget_db.root_row(plain) == {"settled": 390, "held": BOUND.amount, "model_requests": 2, "tool_calls": 0}
    assert gw.transport.check([first["attempt_id"], second["attempt_id"]]) == []
    # The provider answered the first attempt with its error, so its one settle is final; the retry settled
    assert [event["type"] for event in budget_db.events(plain)] == [
        "attempt.admitted", "attempt.unsettled", "attempt.admitted", "attempt.settled"]
    assert final_holds(budget_db, plain) == as_final([first])

    # 2. The same HTTP error, a recorded source: settled at 0, the hold released.
    verified = budget_db.seed_run()

    async def errored(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(400, "bad request")], SqlUnitOfWorkFactory(engine), unbilled_errors_source=UNBILLED)
        with pytest.raises(Fatal) as caught:
            await gw.agent.run("hi", deps=run_deps(verified))
        return gw, caught.value

    gw, error = budget_db.run(errored)
    assert (error.kind, error.status) == ("bad_request", 400), "the provider's error goes on typed, never retried"
    [reservation] = budget_db.reservations(verified)
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("settled", 0, 0)
    assert budget_db.root_row(verified) == {"settled": 0, "held": 0, "model_requests": 1, "tool_calls": 0}
    events = budget_db.events(verified)
    assert [event["type"] for event in events] == ["attempt.admitted", "attempt.settled"]
    assert events[1]["payload"] == {"bound": BOUND.amount, "actual": 0, "currency": "USD"}
    assert gw.transport.check([reservation["attempt_id"]]) == []

    # 3. A transport error, a recorded source: no response, so the hold stays.
    silent = budget_db.seed_run()

    async def reset(request: SentRequest) -> Text:
        raise httpx.ReadError("connection reset by peer")   # A reset after the request started (a ConnectError settles 0)

    async def cut(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [reset] * 3, SqlUnitOfWorkFactory(engine), unbilled_errors_source=UNBILLED)
        with pytest.raises(Transient) as caught:
            await gw.agent.run("hi", deps=run_deps(silent))
        return caught.value

    error = budget_db.run(cut)
    assert (error.kind, error.status) == ("timeout", None), "no response came: a transport failure, retried"
    reservations = budget_db.reservations(silent)
    assert [(r["status"], r["held"], r["actual"]) for r in reservations] == [("held", BOUND.amount, None)] * 3
    assert budget_db.root_row(silent) == {"settled": 0, "held": 3 * BOUND.amount, "model_requests": 3, "tool_calls": 0}
    assert [event["type"] for event in budget_db.events(silent)] == ["attempt.admitted", "attempt.unsettled"] * 3
    assert final_holds(budget_db, silent) == as_final(reservations)


# --- a day rollover ---


def test_settlement_after_rollover_hits_admission_period(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """(3), design section 9.3: a hold stays in its admission period. An attempt admitted at 23:59:59
    UTC is settled after midnight while another run already works on the new day: the admission day's three
    rows move once (hold released, actual settled), the new day's rows are exactly as the other run left
    them, and the new day has no row of this run's principal at all. A second settlement after the rollover
    is a no-op: no row moves and no second event is written."""
    before = datetime(2026, 12, 4, 23, 59, 59, tzinfo=timezone.utc)
    after = datetime(2026, 12, 5, 0, 0, 1, tzinfo=timezone.utc)
    allowances = day_allowances()
    run = seed(budget_db, before, subject_id="u-rollover-1")
    other = seed(budget_db, after, subject_id="u-rollover-2")
    assert isinstance(admit(budget_db, make_budget(recorder, allowances=allowances, now=before), run, "attempt-ro-1",
                            bound=300_000), Admitted)
    late = make_budget(recorder, allowances=allowances, now=after)
    assert isinstance(admit(budget_db, late, other, "attempt-ro-2", bound=50_000), Admitted)
    new_day = scope_rows(budget_db, other, "2026-12-05")
    assert new_day["deployment"] == (50_000, 0) and new_day["principal"] == (50_000, 0)
    assert maybe_row(budget_db, "principal", principal_key("t1", "u-rollover-1"), "2026-12-05") is None

    settled = settle(budget_db, late, run, "attempt-ro-1", 120_000)
    assert settled.status is ReservationStatus.SETTLED
    assert [key.period for key in settled.scopes] == ["2026-12-04", "2026-12-04", "run"]
    assert scope_rows(budget_db, run, "2026-12-04") == {"deployment": (0, 120_000), "principal": (0, 120_000), "root_run": (0, 120_000)}
    assert scope_rows(budget_db, other, "2026-12-05") == new_day, "the new day's rows are untouched"
    assert maybe_row(budget_db, "principal", principal_key("t1", "u-rollover-1"), "2026-12-05") is None

    for again in (120_000, 999_999, None):
        assert settle(budget_db, late, run, "attempt-ro-1", again) == settled
    assert scope_rows(budget_db, run, "2026-12-04") == {"deployment": (0, 120_000), "principal": (0, 120_000), "root_run": (0, 120_000)}
    assert scope_rows(budget_db, other, "2026-12-05") == new_day
    assert [(event["type"], event["attempt_id"]) for event in budget_db.events(run)] == [
        ("attempt.admitted", "attempt-ro-1"), ("attempt.settled", "attempt-ro-1"),
    ]


# --- a request that never connected (amends (1)) ---


async def _refused(request: SentRequest) -> Text:
    raise httpx.ConnectError("[Errno 111] Connection refused")


async def _no_route(request: SentRequest) -> Text:
    raise httpx.ConnectError("[Errno -2] Name or service not known")


async def _tls_failed(request: SentRequest) -> Text:
    raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")


async def _connect_timeout(request: SentRequest) -> Text:
    raise httpx.ConnectTimeout("timed out")


async def _read_timeout(request: SentRequest) -> Text:
    raise httpx.ReadTimeout("the provider took too long")


async def _write_timeout(request: SentRequest) -> Text:
    raise httpx.WriteTimeout("the request body was not written in time")


async def _protocol_error(request: SentRequest) -> Text:
    raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


SETTLES_AT_ZERO = [
    pytest.param(_refused, id="connection-refused"),
    pytest.param(_no_route, id="dns-failure"),
    pytest.param(_tls_failed, id="tls-handshake-failure"),
    pytest.param(_connect_timeout, id="connect-timeout"),
]
KEEPS_THE_HOLD = [
    pytest.param(_read_timeout, id="read-timeout"),
    pytest.param(_write_timeout, id="write-timeout"),
    pytest.param(_protocol_error, id="remote-protocol-error"),
]


@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("failure", SETTLES_AT_ZERO)
def test_a_request_that_never_connected_settles_at_zero(budget_db: BudgetDb, wire: Wire, failure: Any) -> None:
    """The connection to the next hop was never established (httpx `ConnectError`: refused, DNS, TLS
    handshake; `ConnectTimeout`), so no request byte left. Each attempt settles at 0 on a provider with NO recorded
    source for unbilled errors, its hold is released, and the attempt records `settled_zero: connect_failed`. The
    gateway still types the failure and retries it (three attempts), each a new attempt with a settled-at-0 hold."""
    run = budget_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [failure] * 3, SqlUnitOfWorkFactory(engine))
        with pytest.raises(Transient) as caught:
            await gw.agent.run("hi", deps=run_deps(run))
        return caught.value

    error = budget_db.run(go)
    assert (error.kind, error.status) == ("timeout", None), "still a typed, retried transport failure"
    reservations = budget_db.reservations(run)
    assert [(r["status"], r["held"], r["actual"]) for r in reservations] == [("settled", 0, 0)] * 3
    assert budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 3, "tool_calls": 0}
    events = budget_db.events(run)
    assert sorted(event["type"] for event in events) == ["attempt.admitted"] * 3 + ["attempt.settled"] * 3
    settled = [event["payload"] for event in events if event["type"] == "attempt.settled"]
    assert settled == [{"bound": BOUND.amount, "actual": 0, "currency": "USD", "settled_zero": "connect_failed"}] * 3


@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("failure", KEEPS_THE_HOLD)
def test_a_failure_after_the_request_started_keeps_its_hold(budget_db: BudgetDb, wire: Wire, failure: Any) -> None:
    """A read or write timeout, or a remote protocol error, may come after the request reached the next
    hop, so the hold stays, even on a provider that records a source for unbilled errors."""
    run = budget_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [failure] * 3, SqlUnitOfWorkFactory(engine), unbilled_errors_source=UNBILLED)
        with pytest.raises(Transient):
            await gw.agent.run("hi", deps=run_deps(run))

    budget_db.run(go)
    assert [(r["status"], r["held"], r["actual"]) for r in budget_db.reservations(run)] == [("held", BOUND.amount, None)] * 3
    assert budget_db.root_row(run) == {"settled": 0, "held": 3 * BOUND.amount, "model_requests": 3, "tool_calls": 0}
    # The request raised, so it is over; its one settle did not learn the usage: final
    assert [event["type"] for event in budget_db.events(run)] == ["attempt.admitted", "attempt.unsettled"] * 3
    assert final_holds(budget_db, run) == as_final(budget_db.reservations(run))


@pytest.mark.parametrize("wire", WIRES)
def test_a_server_error_status_keeps_its_hold(budget_db: BudgetDb, wire: Wire) -> None:
    """A 5xx means the provider answered (the connection was made), so with no recorded source the hold
    stays, exactly as (1) had it; the retry is a new attempt that settles normally."""
    run = budget_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(503, "overloaded"), Text("hello", input_tokens=120, output_tokens=30)],
                     SqlUnitOfWorkFactory(engine))
        return await gw.agent.run("hi", deps=run_deps(run))

    assert budget_db.run(go).output == "hello"
    first, second = budget_db.reservations(run)
    assert (first["status"], first["held"], first["actual"]) == ("held", BOUND.amount, None)
    assert (second["status"], second["held"]) == ("settled", 0)
    assert budget_db.root_row(run) == {"settled": 390, "held": BOUND.amount, "model_requests": 2, "tool_calls": 0}
    assert all("settled_zero" not in event["payload"] for event in budget_db.events(run))


@pytest.mark.parametrize("wire", WIRES)
def test_a_stream_that_never_connected_settles_at_zero_and_a_cut_one_holds(budget_db: BudgetDb, wire: Wire) -> None:
    """(3) on the streaming path: the stream's open that fails to connect settles 0 (then the retry streams on);
    a stream that opened and stalled after its deltas (`Cut(read_timeout=True)`) keeps its hold."""
    from agentogami.testing.census.models import Cut
    from pydantic_ai.messages import PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta

    async def streamed(gw: Any, run: SeededRun) -> str:
        texts: list[str] = []
        async with gw.agent.run_stream_events("hi", deps=run_deps(run)) as events:
            async for event in events:
                if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                    texts.append(event.part.content)
                elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                    texts.append(event.delta.content_delta)
        return "".join(texts)

    connected = budget_db.seed_run()

    async def never(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_refused, Text("hello there", input_tokens=120, output_tokens=30)],
                     SqlUnitOfWorkFactory(engine))
        return await streamed(gw, connected)

    assert budget_db.run(never) == "hello there"
    first, second = budget_db.reservations(connected)
    assert (first["status"], first["held"], first["actual"]) == ("settled", 0, 0)
    assert (second["status"], second["held"]) == ("settled", 0) and second["actual"] > 0
    zero = [e["payload"] for e in budget_db.events(connected) if e["type"] == "attempt.settled"][0]
    assert zero["settled_zero"] == "connect_failed" and zero["actual"] == 0

    cut = budget_db.seed_run()

    async def stalled(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Cut("Ready to go on", after_deltas=1, read_timeout=True)] * 3,
                     SqlUnitOfWorkFactory(engine), unbilled_errors_source=UNBILLED)
        with pytest.raises(Exception):
            await streamed(gw, cut)

    budget_db.run(stalled)
    held = budget_db.reservations(cut)
    assert held and all((r["status"], r["held"], r["actual"]) == ("held", BOUND.amount, None) for r in held)
    assert budget_db.root_row(cut)["settled"] == 0
    assert all("settled_zero" not in e["payload"] for e in budget_db.events(cut))

"""T02.61: the deployment and principal scopes (work item 02.61; gateway-budget.md sections 2 L19-20, 4 and 6;
design section 9.1 L909-921, section 9.2 L925-933; state-events.md section 4 "Rules").

- An attempt is admitted against its deployment's day row, its principal's day row and its root-run row
  (`Budget.scope_keys`), locked in that order (`scope_lock_key`) and all checked before any is written. The
  deployment row is the client's, shared by its tenants (`tenant_id` `*`, the Client-wide rows rule); a
  principal's row and the root-run row keep the run's tenant.
- A day row is made by the day's first admission, from the configured `PeriodAllowances`, and reused after.
  A refused admission leaves no new row behind.
- A reservation records the keys and days it was admitted against, so its settlement lands there even
  after midnight.
- `check_spend` refuses `mode: ceiling` everywhere, a budget without a finite per-run amount or its currency
  everywhere, and, outside `dev`, one without a finite per-deployment-day amount (design section 9.1
  MUST, section 9.2).

Every test seeds its own runs and works on its own UTC day, because the deployment row of a day is shared by
every run of the client in that day. The clock is the budget's fake clock: no test sleeps.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from budget_harness import BudgetDb, RecordingEmit, SeededRun, fence_check, lockable, make_budget
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    BudgetMode,
    BudgetScopeKey,
    BudgetScopeKind,
    BudgetSpec,
    Cost,
    LimitReached,
    LimitReason,
    Reservation,
    ReservationPurpose,
    ReservationStatus,
    Run,
    RunFence,
)
from agentogami.kernel.budget import Admitted, Budget, Counted, PeriodAllowances, Refused, check_spend
from agentogami.kernel.budget.scopes import principal_key
from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWork, SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres

MAIN = ReservationPurpose.MAIN
DEPLOYMENT, PRINCIPAL, ROOT_RUN = BudgetScopeKind.DEPLOYMENT, BudgetScopeKind.PRINCIPAL, BudgetScopeKind.ROOT_RUN


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def noon(day: int) -> datetime:
    """12:00 UTC on 2026-11-`day`: each test takes a day of its own."""
    return datetime(2026, 11, day, 12, 0, tzinfo=timezone.utc)


def seed(db: BudgetDb, now: datetime, tenant: str, subject: str, **seed: Any) -> SeededRun:
    """A run of `subject` in `tenant`, its lease and its running segment current at `now`."""
    return db.seed_run(
        tenant_id=tenant, subject_id=subject, lease_expires_at=now + timedelta(seconds=30), active_since=now, **seed
    )


def admit(
    db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, *, bound: int = 100_000,
    keys: list[BudgetScopeKey] | None = None,
) -> Admitted | Refused:
    """One admission in its own unit of work, in the run's tenant, against `keys` (by default the keys the
    gateway asks `Budget.scope_keys` for)."""
    keys = budget.scope_keys(run.identity) if keys is None else keys
    return db.in_uow(lambda uow: budget.admit(
        uow, attempt_id, keys, usd(bound), MAIN, fence=run.fence, segment_id=run.segment_id, role="main",
        model="anthropic:claude-opus-4-6",
    ), scope=run.scope)


def settle(db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, actual: int | None) -> Reservation:
    return db.in_uow(lambda uow: budget.settle(uow, attempt_id, None if actual is None else usd(actual)), scope=run.scope)


def day_row(db: BudgetDb, kind: BudgetScopeKind, key: str, period: str) -> dict[str, Any] | None:
    """The `budget_scopes` row of (client `c1`, kind, key, period), whatever its tenant, or `None`."""
    found = db.execute(
        "SELECT tenant_id, currency, allowance, settled, held, max_model_requests, max_tool_calls, model_requests, "
        "tool_calls FROM budget_scopes WHERE client_id = 'c1' AND kind = :kind AND key = :key AND period = :period",
        {"kind": kind.value, "key": key, "period": period},
    )
    assert len(found) <= 1
    return dict(found[0]._mapping) if found else None


def money(row: dict[str, Any] | None) -> tuple[int, int] | None:
    """A row's (held, settled)."""
    return None if row is None else (row["held"], row["settled"])


def deployment_key(day: str) -> BudgetScopeKey:
    return BudgetScopeKey(kind=DEPLOYMENT, key="c1", period=day)


def principal_scope(tenant: str, subject: str, day: str) -> BudgetScopeKey:
    """The principal key of `subject` in `tenant` for `day`: its row's key carries the tenant."""
    return BudgetScopeKey(kind=PRINCIPAL, key=principal_key(tenant, subject), period=day)


# --- the scopes ---


def test_deployment_and_principal_scopes(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """Design section 9.1 L909-921: an attempt holds its bound on the deployment's day row, its principal's
    day row and its root-run row. The deployment row is the client's (the hosted platform is one
    client), shared by every tenant's runs, and carries the reserved tenant `*` (state-events.md section 4,
    Client-wide rows); each principal row is its subject's, in its own tenant. A principal's day spent
    refuses only that subject; the deployment's day spent refuses every tenant. Each refusal is the brake's
    `budget` (section 9.2) and writes nothing."""
    now, day = noon(1), "2026-11-01"
    budget = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(400_000)),
                         now=now)
    alice = seed(budget_db, now, "t1", "u-alice")
    bob = seed(budget_db, now, "t1", "u-bob")
    carol = seed(budget_db, now, "t2", "u-carol")

    keys = budget.scope_keys(alice.identity)
    assert keys == [deployment_key(day), principal_scope("t1", "u-alice", day), alice.root_key]  # lock order
    first = admit(budget_db, budget, alice, "attempt-dp-a1", bound=300_000, keys=keys)
    assert isinstance(first, Admitted)
    assert first.reservation.scopes == tuple(keys)
    assert day_row(budget_db, DEPLOYMENT, "c1", day) == {
        "tenant_id": CLIENT_WIDE_TENANT, "currency": "USD", "allowance": 1_000_000, "settled": 0, "held": 300_000,
        "max_model_requests": None, "max_tool_calls": None, "model_requests": 1, "tool_calls": 0,
    }
    assert CLIENT_WIDE_TENANT == "*"
    assert day_row(budget_db, PRINCIPAL, principal_key("t1", "u-alice"), day) == {
        "tenant_id": "t1", "currency": "USD", "allowance": 400_000, "settled": 0, "held": 300_000,
        "max_model_requests": None, "max_tool_calls": None, "model_requests": 1, "tool_calls": 0,
    }
    assert budget_db.root_row(alice) == {"settled": 0, "held": 300_000, "model_requests": 1, "tool_calls": 0}

    # Another tenant's run shares the deployment row and holds on its own principal row.
    assert isinstance(admit(budget_db, budget, carol, "attempt-dp-c1", bound=200_000), Admitted)
    assert money(day_row(budget_db, DEPLOYMENT, "c1", day)) == (500_000, 0)
    assert day_row(budget_db, PRINCIPAL, principal_key("t2", "u-carol"), day)["tenant_id"] == "t2"  # type: ignore[index]
    assert money(day_row(budget_db, PRINCIPAL, principal_key("t2", "u-carol"), day)) == (200_000, 0)
    assert money(day_row(budget_db, PRINCIPAL, principal_key("t1", "u-alice"), day)) == (300_000, 0)

    # Alice's day: 300_000 < 400_000 admits, then 500_000 >= 400_000 refuses her, and only her.
    assert isinstance(admit(budget_db, budget, alice, "attempt-dp-a2", bound=200_000), Admitted)
    alice_row = principal_key("t1", "u-alice")
    before = [day_row(budget_db, DEPLOYMENT, "c1", day), day_row(budget_db, PRINCIPAL, alice_row, day),
              budget_db.root_row(alice)]
    refused = admit(budget_db, budget, alice, "attempt-dp-a3", bound=1)
    assert refused == Refused(LimitReason.BUDGET)
    assert [day_row(budget_db, DEPLOYMENT, "c1", day), day_row(budget_db, PRINCIPAL, alice_row, day),
            budget_db.root_row(alice)] == before
    assert isinstance(admit(budget_db, budget, bob, "attempt-dp-b1", bound=100_000), Admitted)  # same tenant

    # The deployment's day: 800_000 < 1_000_000 admits Carol's 250_000; then both tenants are refused.
    assert isinstance(admit(budget_db, budget, carol, "attempt-dp-c2", bound=250_000), Admitted)
    assert money(day_row(budget_db, DEPLOYMENT, "c1", day)) == (1_050_000, 0)
    for run, attempt in ((bob, "attempt-dp-b2"), (carol, "attempt-dp-c3")):
        refused = admit(budget_db, budget, run, attempt, bound=1)
        assert refused == Refused(LimitReason.BUDGET)
        stop = refused.stop()
        assert isinstance(stop, LimitReached) and stop.reason is LimitReason.BUDGET
    assert money(day_row(budget_db, DEPLOYMENT, "c1", day)) == (1_050_000, 0)
    assert money(day_row(budget_db, PRINCIPAL, principal_key("t1", "u-bob"), day)) == (100_000, 0)
    assert money(day_row(budget_db, PRINCIPAL, principal_key("t2", "u-carol"), day)) == (450_000, 0)
    assert [row["attempt_id"] for run in (alice, bob, carol) for row in budget_db.reservations(run)] == [
        "attempt-dp-a1", "attempt-dp-a2", "attempt-dp-b1", "attempt-dp-c1", "attempt-dp-c2",
    ]
    assert [draft.attempt_id for draft in recorder.drafts] == [
        "attempt-dp-a1", "attempt-dp-c1", "attempt-dp-a2", "attempt-dp-b1", "attempt-dp-c2",
    ]


def test_the_first_admission_of_a_day_creates_its_rows(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """A day row is made by the first admission of its day, from the configured allowance, with no request
    or tool-call limit (a deployment or principal row holds money only: `BudgetScope`), and every later
    admission of that day reuses it: one row per key and day, whatever the allowance configured later says.
    Without allowances `scope_keys` names the root-run row alone, as 02.60 admitted; a scope whose allowance
    is configured is named, and one that is not is left out."""
    now, day = noon(2), "2026-11-02"
    allowances = PeriodAllowances(deployment_day=usd(5_000_000), principal_day=usd(2_000_000))
    budget = make_budget(recorder, allowances=allowances, now=now)
    first, second = seed(budget_db, now, "t1", "u-dana"), seed(budget_db, now, "t1", "u-dana")
    dana = principal_key("t1", "u-dana")
    assert day_row(budget_db, DEPLOYMENT, "c1", day) is None
    assert day_row(budget_db, PRINCIPAL, dana, day) is None

    assert isinstance(admit(budget_db, budget, first, "attempt-fd-1", bound=100_000), Admitted)
    made = {"currency": "USD", "settled": 0, "held": 100_000, "max_model_requests": None, "max_tool_calls": None,
            "model_requests": 1, "tool_calls": 0}
    assert day_row(budget_db, DEPLOYMENT, "c1", day) == {**made, "tenant_id": "*", "allowance": 5_000_000}
    assert day_row(budget_db, PRINCIPAL, dana, day) == {**made, "tenant_id": "t1", "allowance": 2_000_000}

    # A later admission, of another run of the same subject and under another configured allowance, reuses them.
    later = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(7), principal_day=usd(7)), now=now)
    assert isinstance(admit(budget_db, later, second, "attempt-fd-2", bound=200_000), Admitted)
    reused = {**made, "held": 300_000, "model_requests": 2}
    assert day_row(budget_db, DEPLOYMENT, "c1", day) == {**reused, "tenant_id": "*", "allowance": 5_000_000}
    assert day_row(budget_db, PRINCIPAL, dana, day) == {**reused, "tenant_id": "t1", "allowance": 2_000_000}
    counts = budget_db.execute(
        "SELECT kind, count(*) FROM budget_scopes WHERE period = :day GROUP BY kind ORDER BY kind", {"day": day}
    )
    assert [tuple(row) for row in counts] == [("deployment", 1), ("principal", 1)]

    assert make_budget(recorder).scope_keys(first.identity) == [first.root_key]
    only_principal = make_budget(recorder, allowances=PeriodAllowances(principal_day=usd(1)), now=now)
    assert only_principal.scope_keys(first.identity) == [principal_scope("t1", "u-dana", day), first.root_key]


def test_settlement_after_midnight_hits_the_admission_day(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """(3), gateway-budget.md section 4: a reservation records the day rows it was admitted against, and
    its settlement updates exactly those. An attempt admitted at 23:59:59 UTC and settled after midnight moves
    its hold to settled on the first day's rows; the new day's rows are made by the new day's first
    admission, with nothing of the first day's hold on them."""
    before_midnight = datetime(2026, 11, 4, 23, 59, 59, tzinfo=timezone.utc)
    after_midnight = datetime(2026, 11, 5, 0, 0, 1, tzinfo=timezone.utc)
    allowances = PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(1_000_000))
    run = seed(budget_db, before_midnight, "t1", "u-erin")

    late = make_budget(recorder, allowances=allowances, now=before_midnight)
    admitted = admit(budget_db, late, run, "attempt-mn-1", bound=300_000)
    assert isinstance(admitted, Admitted)
    assert admitted.reservation.scopes == (
        deployment_key("2026-11-04"), principal_scope("t1", "u-erin", "2026-11-04"), run.root_key
    )

    erin = principal_key("t1", "u-erin")
    early = make_budget(recorder, allowances=allowances, now=after_midnight)
    settled = settle(budget_db, early, run, "attempt-mn-1", 120_000)
    assert settled.status is ReservationStatus.SETTLED
    assert money(day_row(budget_db, DEPLOYMENT, "c1", "2026-11-04")) == (0, 120_000)
    assert money(day_row(budget_db, PRINCIPAL, erin, "2026-11-04")) == (0, 120_000)
    assert day_row(budget_db, DEPLOYMENT, "c1", "2026-11-05") is None
    assert day_row(budget_db, PRINCIPAL, erin, "2026-11-05") is None

    assert isinstance(admit(budget_db, early, run, "attempt-mn-2", bound=50_000), Admitted)
    assert money(day_row(budget_db, DEPLOYMENT, "c1", "2026-11-05")) == (50_000, 0)
    assert money(day_row(budget_db, PRINCIPAL, erin, "2026-11-05")) == (50_000, 0)
    assert money(day_row(budget_db, DEPLOYMENT, "c1", "2026-11-04")) == (0, 120_000)
    assert budget_db.root_row(run) == {"settled": 120_000, "held": 50_000, "model_requests": 2, "tool_calls": 0}


def test_settle_of_a_three_key_reservation_settles_each_row_once(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """Settlement updates exactly the rows recorded on the reservation: with three keys, the
    deployment row (found by client and key alone, whatever the settling unit's tenant), the principal row
    and the root-run row each release the hold and add the actual once. Settling again, with any actual or
    `None`, changes nothing and emits nothing."""
    now, day = noon(6), "2026-11-06"
    budget = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(9_000_000), principal_day=usd(9_000_000)),
                         now=now)
    run = seed(budget_db, now, "t2", "u-finn")
    other = seed(budget_db, now, "t1", "u-gil")
    assert isinstance(admit(budget_db, budget, run, "attempt-ts-1", bound=300_000), Admitted)
    assert isinstance(admit(budget_db, budget, other, "attempt-ts-2", bound=50_000), Admitted)

    settled = settle(budget_db, budget, run, "attempt-ts-1", 120_000)
    assert (settled.status, settled.held, settled.actual) == (ReservationStatus.SETTLED, usd(0), usd(120_000))
    finn, gil = principal_key("t2", "u-finn"), principal_key("t1", "u-gil")
    rows = lambda: [money(day_row(budget_db, DEPLOYMENT, "c1", day)), money(day_row(budget_db, PRINCIPAL, finn, day)),  # noqa: E731
                    money(day_row(budget_db, PRINCIPAL, gil, day)), budget_db.root_row(run)]
    once = [(50_000, 120_000), (0, 120_000), (50_000, 0), {"settled": 120_000, "held": 0, "model_requests": 1, "tool_calls": 0}]
    assert rows() == once
    for again in (120_000, 999, None):
        assert settle(budget_db, budget, run, "attempt-ts-1", again) == settled
    assert rows() == once
    assert recorder.types() == ["attempt.admitted", "attempt.admitted", "attempt.settled"]


# --- the lock order ---


def test_lock_order_no_deadlock(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """Design section 9.1 L920, gateway-budget.md section 6 (T02.61): 20 admissions at once, each in its own
    unit of work and connection, from three tenants and four subjects of one client, while settlements run in
    their own units: four of attempts admitted before, and one after each even admission. Admission locks the
    deployment row, then the principal row, then the root-run row; settlement the same rows in the same order.
    No transaction deadlocks (SQLSTATE 40P01), every admission is `Admitted` or the brake's `Refused(budget)`,
    and the rows add up: each row holds the bounds of its reservations still held, has settled their actuals
    and has counted one request per reservation, and the deployment's day stops new work at its allowance."""
    now, day, bound = noon(3), "2026-11-03", 100_000
    budget = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(1_200_000), principal_day=usd(50_000_000)),
                         now=now)
    people = [("t1", "u-ld-1"), ("t1", "u-ld-2"), ("t2", "u-ld-3"), ("t3", "u-ld-4")]
    runs = [seed(budget_db, now, tenant, subject) for tenant, subject in people for _ in range(2)]
    early = {f"attempt-ld-early-{n}": runs[2 * n] for n in range(len(people))}
    for attempt_id, run in early.items():
        assert isinstance(admit(budget_db, budget, run, attempt_id, bound=bound), Admitted)

    async def admission(factory: SqlUnitOfWorkFactory, i: int) -> Admitted | Refused:
        run, attempt_id = runs[i % len(runs)], f"attempt-ld-{i}"
        async with factory(run.scope) as uow:
            outcome = await budget.admit(uow, attempt_id, budget.scope_keys(run.identity), usd(bound), MAIN,
                                         fence=run.fence, segment_id=run.segment_id)
        if isinstance(outcome, Admitted) and i % 2 == 0:
            async with factory(run.scope) as uow:
                await budget.settle(uow, attempt_id, usd(bound))
        return outcome

    async def settlement(factory: SqlUnitOfWorkFactory, attempt_id: str, run: SeededRun) -> Reservation:
        async with factory(run.scope) as uow:
            return await budget.settle(uow, attempt_id, usd(bound))

    async def go(engine: AsyncEngine) -> list[Any]:
        factory = SqlUnitOfWorkFactory(engine)
        settlements = [settlement(factory, attempt_id, run) for attempt_id, run in early.items()]
        admissions = [admission(factory, i) for i in range(20)]
        return await asyncio.wait_for(asyncio.gather(*settlements, *admissions, return_exceptions=True), timeout=60)

    outcomes = budget_db.run(go)
    assert [outcome for outcome in outcomes if isinstance(outcome, BaseException)] == []  # 40P01 would show here
    admissions = outcomes[len(early):]
    assert all(isinstance(outcome, Admitted) or outcome == Refused(LimitReason.BUDGET) for outcome in admissions)
    # The brake: 4 early bounds and 8 more reach the deployment's 1_200_000; settling at the bound moves money
    # from held to settled and never frees room.
    assert sum(isinstance(outcome, Admitted) for outcome in admissions) == 8

    reservations = budget_db.execute(
        "SELECT held, actual, scopes FROM reservations WHERE attempt_id LIKE 'attempt-ld-%'"
    )
    expected: dict[tuple[str, str, str], list[int]] = {}
    for held, actual, scopes in reservations:
        for key in scopes:
            row = expected.setdefault((key["kind"], key["key"], key["period"]), [0, 0, 0])
            row[0], row[1], row[2] = row[0] + held, row[1] + (actual or 0), row[2] + 1
    found = {(kind, key, period): [held, settled, requests] for kind, key, period, held, settled, requests in budget_db.execute(
        "SELECT kind, key, period, held, settled, model_requests FROM budget_scopes "
        "WHERE period = :day OR key = ANY(:runs)", {"day": day, "runs": [run.run_id for run in runs]},
    )}
    assert Counter(key[0] for key in found) == {"deployment": 1, "principal": 4, "root_run": 8}
    assert set(expected) <= set(found)
    assert found == {key: expected.get(key, [0, 0, 0]) for key in found}  # a run refused every time holds nothing
    assert sum(found[("deployment", "c1", day)][:2]) == 1_200_000


def test_the_first_admissions_of_a_day_race_to_one_row_each(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """The first admissions of a fresh day, all at once: 12 admissions (three tenants, four subjects) and four
    runs whose root-run row refuses after the day rows were inserted, each in its own unit and connection. A
    day row is made with `INSERT ... ON CONFLICT DO NOTHING` and then locked, so the racers converge on one
    row whoever inserts it, and a refused unit's insert (rolled back with its savepoint) does not strand the
    units that waited for it. A read-then-insert fails here with a unique
    violation. The test fence holds every unit at a barrier after it locks its run, so all 16 reach the day
    rows together; `test_lock_order_no_deadlock` creates its day rows ahead of its concurrent units and would
    catch that only by accident. No error; one deployment row; one principal row for each tenant and subject
    pair used, each holding exactly its own admissions; and the refused runs hold nothing."""
    now, day, bound = noon(12), "2026-11-12", 100_000
    allowances = PeriodAllowances(deployment_day=usd(50_000_000), principal_day=usd(50_000_000))
    people = [("t1", "u-fr-1"), ("t1", "u-fr-2"), ("t2", "u-fr-3"), ("t3", "u-fr-4")]
    admitted = [seed(budget_db, now, tenant, subject) for tenant, subject in people for _ in range(3)]
    refused = [seed(budget_db, now, tenant, subject, spend=0) for tenant, subject in people]  # root row refuses
    assert day_row(budget_db, DEPLOYMENT, "c1", day) is None

    async def go(engine: AsyncEngine) -> list[Any]:
        units, arrived, everyone = len(admitted) + len(refused), [], asyncio.Event()  # no asyncio.Barrier on 3.10

        async def fence_at_barrier(uow: SqlUnitOfWork, fence: RunFence) -> Run:
            run = await fence_check(uow, fence)  # the run's own row is locked, as in every admission
            arrived.append(run.run_id)
            if len(arrived) == units:
                everyone.set()
            await everyone.wait()
            return run

        budget = Budget(emit=recorder, fence=fence_at_barrier, clock=lambda: now, allowances=allowances)
        factory = SqlUnitOfWorkFactory(engine)

        async def one(run: SeededRun, attempt_id: str) -> Admitted | Refused:
            async with factory(run.scope) as uow:
                return await budget.admit(uow, attempt_id, budget.scope_keys(run.identity), usd(bound), MAIN,
                                          fence=run.fence, segment_id=run.segment_id)

        jobs = [one(run, f"attempt-fr-{i}") for i, run in enumerate(admitted)]
        jobs += [one(run, f"attempt-fr-refused-{i}") for i, run in enumerate(refused)]
        return await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), timeout=60)

    outcomes = budget_db.run(go)
    assert [outcome for outcome in outcomes if isinstance(outcome, BaseException)] == []
    assert all(isinstance(outcome, Admitted) for outcome in outcomes[:len(admitted)])
    assert outcomes[len(admitted):] == [Refused(LimitReason.BUDGET)] * len(refused)

    found = {
        (kind, key): (tenant, held, requests) for kind, key, tenant, held, requests in budget_db.execute(
            "SELECT kind, key, tenant_id, held, model_requests FROM budget_scopes WHERE period = :day", {"day": day}
        )
    }
    assert found == {
        ("deployment", "c1"): ("*", 12 * bound, 12),
        **{("principal", principal_key(tenant, subject)): (tenant, 3 * bound, 3) for tenant, subject in people},
    }
    assert budget_db.execute("SELECT count(*) FROM reservations WHERE attempt_id LIKE 'attempt-fr-%'") == [(12,)]
    assert all(budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0} for run in refused)
    assert sorted(draft.attempt_id for draft in recorder.drafts) == sorted(f"attempt-fr-{i}" for i in range(12))


# --- what an admission refuses ---


def test_a_refused_admission_leaves_no_new_day_row(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """gateway-budget.md section 4: a refusal by any row writes nothing on any row, so the day rows its
    admission made are gone too. The rows are made in a savepoint, rolled back on a refusal: the unit of work
    goes on, sees no new row, and commits with none. Refused by the root-run row (after both day rows were
    made) and by the principal row (after the deployment row was made); then the day's first admitted attempt
    makes them, holding its own bound alone."""
    now, day = noon(8), "2026-11-08"
    allowances = PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(1_000_000))
    budget = make_budget(recorder, allowances=allowances, now=now)
    spent = seed(budget_db, now, "t1", "u-jade", spend=0)  # its root-run row refuses every attempt
    run = seed(budget_db, now, "t1", "u-kai")
    principal_spent = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(0)),
                                  now=now)

    def refused_in_a_unit(budget: Budget, run: SeededRun, attempt_id: str) -> tuple[Admitted | Refused, int]:
        async def go(uow: SqlUnitOfWork) -> tuple[Admitted | Refused, int]:
            outcome = await budget.admit(uow, attempt_id, budget.scope_keys(run.identity), usd(100_000), MAIN,
                                         fence=run.fence, segment_id=run.segment_id)
            rows = (await uow.session.execute(
                text("SELECT count(*) FROM budget_scopes WHERE period = :day"), {"day": day}
            )).scalar_one()
            return outcome, rows

        return budget_db.in_uow(go, scope=run.scope)

    assert refused_in_a_unit(budget, spent, "attempt-rn-1") == (Refused(LimitReason.BUDGET), 0)
    assert refused_in_a_unit(principal_spent, run, "attempt-rn-2") == (Refused(LimitReason.BUDGET), 0)
    assert budget_db.execute("SELECT count(*) FROM budget_scopes WHERE period = :day", {"day": day}) == [(0,)]
    assert budget_db.reservations(spent) == [] and budget_db.reservations(run) == []
    assert recorder.drafts == []

    assert isinstance(admit(budget_db, budget, run, "attempt-rn-3", bound=100_000), Admitted)
    assert money(day_row(budget_db, DEPLOYMENT, "c1", day)) == (100_000, 0)
    assert money(day_row(budget_db, PRINCIPAL, principal_key("t1", "u-kai"), day)) == (100_000, 0)
    assert day_row(budget_db, PRINCIPAL, principal_key("t1", "u-jade"), day) is None
    assert budget_db.root_row(spent) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}


def test_a_refusal_keeps_the_callers_own_work_and_the_runs_lock(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """A refusal rolls back its savepoint, not the unit (reference `model_group_repo.py` L205-223: the attempt
    "runs inside a SAVEPOINT so [it can] roll back without poisoning the caller's transaction"). A caller that
    wrote something earlier in the same unit finds the write still there after `Refused`, and commits it; the
    `runs` row the fence locked stays locked to the end of the unit (lock_order.py step 1: it is taken first and
    held). What the refused admission itself took is released at once: the day rows it locked inside the
    savepoint can be locked by another connection while the refused unit is still open. (The earlier write is
    to another run's row, so the `runs` lock asserted is the fence's own.)"""
    now, day = noon(11), "2026-11-11"
    budget = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(1_000_000)),
                         now=now)
    first = seed(budget_db, now, "t1", "u-lena")
    spent = seed(budget_db, now, "t1", "u-lena", spend=0)  # same subject: the day rows exist; its root row refuses
    assert isinstance(admit(budget_db, budget, first, "attempt-sp-1", bound=100_000), Admitted)
    lena = principal_key("t1", "u-lena")
    assert day_row(budget_db, DEPLOYMENT, "c1", day) is not None and day_row(budget_db, PRINCIPAL, lena, day) is not None
    held_before = [day_row(budget_db, DEPLOYMENT, "c1", day), day_row(budget_db, PRINCIPAL, lena, day)]
    rows = {
        "runs": ("SELECT 1 FROM runs WHERE run_id = :run", {"run": spent.run_id}),
        "deployment": ("SELECT 1 FROM budget_scopes WHERE kind = 'deployment' AND period = :day", {"day": day}),
        "principal": ("SELECT 1 FROM budget_scopes WHERE kind = 'principal' AND key = :key AND period = :day",
                      {"key": lena, "day": day}),
    }

    async def body(uow: SqlUnitOfWork) -> tuple[Admitted | Refused, dict[str, bool], int]:
        await uow.session.execute(  # the caller's own earlier write in the unit (a count it persists)
            text("UPDATE runs SET policy_denials = 2 WHERE run_id = :run"), {"run": first.run_id}
        )
        outcome = await budget.admit(uow, "attempt-sp-2", budget.scope_keys(spent.identity), usd(100_000), MAIN,
                                     fence=spent.fence, segment_id=spent.segment_id)
        free = {name: await lockable(budget_db, sql, params) for name, (sql, params) in rows.items()}
        kept = (await uow.session.execute(
            text("SELECT policy_denials FROM runs WHERE run_id = :run"), {"run": first.run_id}
        )).scalar_one()
        return outcome, free, kept

    outcome, free, kept = budget_db.in_uow(body, scope=spent.scope)
    assert outcome == Refused(LimitReason.BUDGET)
    assert free == {"runs": False, "deployment": True, "principal": True}  # the unit is still open
    assert kept == 2
    assert budget_db.execute("SELECT policy_denials FROM runs WHERE run_id = :run", {"run": first.run_id}) == [(2,)]  # committed
    assert [day_row(budget_db, DEPLOYMENT, "c1", day), day_row(budget_db, PRINCIPAL, lena, day)] == held_before
    assert budget_db.reservations(spent) == []
    assert budget_db.root_row(spent) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}
    assert recorder.types() == ["attempt.admitted"]


def test_admit_refuses_scope_keys_that_are_not_the_runs(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """`admit` takes exactly the keys `scope_keys` names for the run, else `ValueError`, and writes nothing:
    the deployment key is the run's client and the principal key its subject, each with a UTC day period;
    at most one key of a kind; exactly one root-run key, the run's, with period `run`; no child-run key (spec
    04's); no key of a scope without an allowance, and none of a configured scope left out (a cap is never
    skipped)."""
    now, day = noon(7), "2026-11-07"
    budget = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(1_000_000)),
                         now=now)
    run, other = seed(budget_db, now, "t1", "u-hana"), seed(budget_db, now, "t1", "u-other")
    deployment, principal, root = budget.scope_keys(run.identity)
    child = BudgetScopeKey(kind=BudgetScopeKind.CHILD_RUN, key=run.run_id, period="run")
    cases: list[tuple[Budget, list[BudgetScopeKey], str]] = [
        (budget, [deployment_key(day).model_copy(update={"key": "c2"}), principal, root], "deployment"),
        (budget, [deployment, principal_scope("t1", "u-other", day), root], "principal"),
        (budget, [deployment.model_copy(update={"period": "run"}), principal, root], "UTC day"),
        (budget, [deployment, principal.model_copy(update={"period": "2026-11-7"}), root], "UTC day"),
        (budget, [deployment, principal, principal_scope("t1", "u-other", day), root], "one key"),
        (budget, [deployment, principal, root, child], "child"),
        (budget, [deployment, principal], "root-run key"),
        (budget, [deployment, principal, root, other.root_key], "root-run key"),
        (budget, [deployment, principal, other.root_key], "root-run key"),
        (budget, [principal, root], "deployment"),
        (make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(1_000_000)), now=now),
         [deployment, principal, root], "principal"),
    ]
    for case_budget, keys, match in cases:
        with pytest.raises(ValueError, match=match):
            admit(budget_db, case_budget, run, "attempt-wk-1", keys=keys)
    assert budget_db.execute("SELECT count(*) FROM budget_scopes WHERE period = :day", {"day": day}) == [(0,)]
    assert budget_db.reservations(run) == []
    assert budget_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}
    assert recorder.drafts == []


def test_a_day_key_must_be_todays_or_yesterdays(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """`admit` refuses a day key whose day is neither the UTC day of its clock nor the day before (`ValueError`,
    nothing written, no row made for that day): keys from `scope_keys` made at 23:59:59 may be admitted after
    midnight, so yesterday's day is admitted, on yesterday's rows; two days ago, tomorrow, and a stale day on
    either row alone are not."""
    now = noon(20)
    allowances = PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(1_000_000))
    budget = make_budget(recorder, allowances=allowances, now=now)
    run = seed(budget_db, now, "t1", "u-mona")
    mona = principal_key("t1", "u-mona")
    days = ["2026-11-18", "2026-11-19", "2026-11-20", "2026-11-21"]  # two days ago, yesterday, today, tomorrow

    def rows_made() -> list[Any]:
        return budget_db.execute("SELECT count(*) FROM budget_scopes WHERE period = ANY(:days)", {"days": days})

    stale_principal = budget.scope_keys(run.identity)
    stale_principal[1] = stale_principal[1].model_copy(update={"period": "2026-11-18"})
    stale_deployment = budget.scope_keys(run.identity)
    stale_deployment[0] = stale_deployment[0].model_copy(update={"period": "2026-11-18"})
    refused = {
        "two days ago": (budget.scope_keys(run.identity, now=now - timedelta(days=2)), "today's"),
        "tomorrow": (budget.scope_keys(run.identity, now=now + timedelta(days=1)), "today's"),
        "principal two days ago": (stale_principal, "principal key"),
        "deployment two days ago": (stale_deployment, "deployment key"),
    }
    for name, (keys, match) in refused.items():
        with pytest.raises(ValueError, match=match):
            admit(budget_db, budget, run, f"attempt-dk-{name}", keys=keys)
    assert rows_made() == [(0,)]
    assert budget_db.reservations(run) == [] and recorder.drafts == []

    # Yesterday's keys, made at 23:59:59 and admitted at noon: on yesterday's rows.
    late = datetime(2026, 11, 19, 23, 59, 59, tzinfo=timezone.utc)
    yesterdays = budget.scope_keys(run.identity, now=late)
    assert yesterdays == [deployment_key(days[1]), principal_scope("t1", "u-mona", days[1]), run.root_key]
    admitted = admit(budget_db, budget, run, "attempt-dk-1", bound=100_000, keys=yesterdays)
    assert isinstance(admitted, Admitted) and admitted.reservation.scopes == tuple(yesterdays)
    assert money(day_row(budget_db, DEPLOYMENT, "c1", days[1])) == (100_000, 0)
    assert money(day_row(budget_db, PRINCIPAL, mona, days[1])) == (100_000, 0)

    # Today's keys: on today's rows.
    assert isinstance(admit(budget_db, budget, run, "attempt-dk-2", bound=50_000), Admitted)
    assert money(day_row(budget_db, DEPLOYMENT, "c1", days[2])) == (50_000, 0)
    assert money(day_row(budget_db, PRINCIPAL, mona, days[2])) == (50_000, 0)
    assert rows_made() == [(4,)]


def test_a_principal_row_is_never_reached_from_another_tenant(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """A principal row's key carries the tenant (`principal_key`), because `budget_scopes`'s key (`client_id,
    kind, key, period`) has no tenant column and a subject id is unique only within its tenant. A bare subject
    id would make one row for `u-same` in every tenant: the second tenant's admissions would all be
    `NotFound`, a denial of service that also tells it the id exists in the first. So the same subject in two
    tenants gets two rows, each in its own tenant, and both are admitted; a run of t1 handed t2's principal
    key is refused (`ValueError`, it is not the run's own) before anything is written."""
    now, day = noon(9), "2026-11-09"
    budget = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(1_000_000)),
                         now=now)
    first, second = seed(budget_db, now, "t1", "u-same"), seed(budget_db, now, "t2", "u-same")
    first_row, second_row = principal_key("t1", "u-same"), principal_key("t2", "u-same")
    assert first_row != second_row
    assert budget.scope_keys(first.identity)[1] == BudgetScopeKey(kind=PRINCIPAL, key=first_row, period=day)
    assert budget.scope_keys(second.identity)[1] == BudgetScopeKey(kind=PRINCIPAL, key=second_row, period=day)

    assert isinstance(admit(budget_db, budget, first, "attempt-ct-1", bound=100_000), Admitted)
    assert isinstance(admit(budget_db, budget, second, "attempt-ct-2", bound=200_000), Admitted)
    made = {"currency": "USD", "allowance": 1_000_000, "settled": 0, "max_model_requests": None, "max_tool_calls": None,
            "model_requests": 1, "tool_calls": 0}
    assert day_row(budget_db, PRINCIPAL, first_row, day) == {**made, "tenant_id": "t1", "held": 100_000}
    assert day_row(budget_db, PRINCIPAL, second_row, day) == {**made, "tenant_id": "t2", "held": 200_000}
    assert money(day_row(budget_db, DEPLOYMENT, "c1", day)) == (300_000, 0)
    assert budget_db.root_row(second) == {"settled": 0, "held": 200_000, "model_requests": 1, "tool_calls": 0}

    # A t1 run handed t2's principal key (or the bare subject id) is refused; nothing is written for it.
    deployment, _, root = budget.scope_keys(first.identity)
    for foreign in (second_row, "u-same"):
        stranger = BudgetScopeKey(kind=PRINCIPAL, key=foreign, period=day)
        with pytest.raises(ValueError, match="principal key"):
            admit(budget_db, budget, first, "attempt-ct-3", keys=[deployment, stranger, root])
    assert day_row(budget_db, PRINCIPAL, first_row, day) == {**made, "tenant_id": "t1", "held": 100_000}
    assert day_row(budget_db, PRINCIPAL, second_row, day) == {**made, "tenant_id": "t2", "held": 200_000}
    assert day_row(budget_db, PRINCIPAL, "u-same", day) is None
    assert [row["attempt_id"] for row in budget_db.reservations(first)] == ["attempt-ct-1"]


def test_principal_keys_of_different_tenant_subject_pairs_never_collide(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """The key is a JSON array, not a `/` join: the pair (`t1`, `u/x`) and the pair (`t1/u`, `x`) would both
    be `t1/u/x`, so the second would be refused as another tenant's row. Each pair gets its own key and its
    own row, and both are admitted."""
    now, day = noon(10), "2026-11-10"
    budget = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(1_000_000)),
                         now=now)
    pairs = [("t1", "u/x"), ("t1/u", "x")]
    assert principal_key(*pairs[0]) != principal_key(*pairs[1])
    for i, (tenant, subject) in enumerate(pairs):
        run = seed(budget_db, now, tenant, subject)
        assert isinstance(admit(budget_db, budget, run, f"attempt-co-{i}", bound=100_000 * (i + 1)), Admitted)
    for i, (tenant, subject) in enumerate(pairs):
        row = day_row(budget_db, PRINCIPAL, principal_key(tenant, subject), day)
        assert row is not None and (row["tenant_id"], row["held"]) == (tenant, 100_000 * (i + 1))
    assert money(day_row(budget_db, DEPLOYMENT, "c1", day)) == (300_000, 0)


def test_count_tool_calls_without_a_limit_is_counted(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """A NULL `max_tool_calls` or `max_model_requests` is no limit (`BudgetScope`: `None` where the row has
    none): `count_tool_calls` counts whatever `n`, `admit` counts requests past what a limit would have
    allowed, and `remaining` reports no limit (`None`)."""
    run = budget_db.seed_run(tool_calls=1, model_requests=1)
    budget_db.execute(
        "UPDATE budget_scopes SET max_tool_calls = NULL, max_model_requests = NULL WHERE kind = 'root_run' AND key = :k",
        {"k": run.run_id},
    )
    budget = make_budget(recorder)

    def count(n: int) -> Counted | Refused:
        return budget_db.in_uow(lambda uow: budget.count_tool_calls(uow, run.run_id, n), scope=run.scope)

    assert count(2) == Counted(2)
    assert count(1_000) == Counted(1_002)
    for attempt_id in ("attempt-nl-1", "attempt-nl-2"):
        assert isinstance(admit(budget_db, budget, run, attempt_id, bound=1), Admitted)
    assert budget_db.root_row(run) == {"settled": 0, "held": 2, "model_requests": 2, "tool_calls": 1_002}
    left = budget_db.in_uow(lambda uow: budget.remaining(uow, run.run_id), scope=run.scope)
    assert (left.model_requests_left, left.tool_calls_left) == (None, None)


def test_period_allowances_are_costs_of_one_currency() -> None:
    """`PeriodAllowances` takes a `Cost` (integer micro-units) or `None` per scope, in one currency."""
    assert PeriodAllowances() == PeriodAllowances(deployment_day=None, principal_day=None)
    assert PeriodAllowances(principal_day=usd(5)).of(PRINCIPAL) == usd(5)
    assert PeriodAllowances(principal_day=usd(5)).of(ROOT_RUN) is None
    with pytest.raises(TypeError, match="Cost"):
        PeriodAllowances(deployment_day=5_000_000)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="one currency"):
        PeriodAllowances(deployment_day=usd(5), principal_day=Cost(amount=5, currency="EUR"))


# --- the spend check ---


def test_prod_requires_finite_limits() -> None:
    """Design section 9.2 L925 (ceiling is not built: `check` rejects `mode: ceiling`), section 9.1 L921 (MUST:
    production sets finite limits on every scope it uses; only `dev` may go without) and the environments
    table of section 10.3 (L1035-1039: `test` finite too), with the per-run amount and its currency in
    every environment, `dev` included, so dev may go without the deployment day only. `check_spend` returns the
    problems, empty when fine. The schema cannot write an unlimited amount (`inf`, `NaN` and negatives are
    refused) nor `mode: ceiling`, so dev's leniency is an amount left out, and ceiling reaches `check_spend`
    only on a record that skipped validation."""
    finite = BudgetSpec(currency="USD", per_run=Decimal("2.00"), per_deployment_day=Decimal("50.00"))
    for env in ("dev", "test", "prod"):
        assert check_spend(finite, env) == []

    with pytest.raises(ValidationError):
        BudgetSpec.model_validate({"mode": "ceiling", "currency": "USD", "per_run": "2.00"})
    ceiling = finite.model_copy(update={"mode": "ceiling"})
    assert ceiling.mode != BudgetMode.BRAKE
    for env in ("dev", "test", "prod"):
        problems = check_spend(ceiling, env)
        assert len(problems) == 1 and "ceiling" in problems[0], env

    for env in ("prod", "test", "staging"):
        problems = check_spend(BudgetSpec(), env)
        assert len(problems) == 3, env
        assert "per_run" in problems[0] and "currency" in problems[1] and "per_deployment_day" in problems[2]
        assert [problem for problem in check_spend(BudgetSpec(currency="USD", per_run=Decimal("2")), env)
                if "per_deployment_day" in problem] != []
        assert [problem for problem in check_spend(BudgetSpec(currency="USD", per_deployment_day=Decimal("2")), env)
                if "per_run" in problem] != []
    dev_problems = check_spend(BudgetSpec(), "dev")  # Dev too
    assert len(dev_problems) == 2 and "per_run" in dev_problems[0] and "currency" in dev_problems[1]
    assert check_spend(BudgetSpec(currency="USD", per_run=Decimal("2")), "dev") == []

    for unlimited in ("inf", "Infinity", "NaN", "-1", float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            BudgetSpec.model_validate({"currency": "USD", "per_run": unlimited})

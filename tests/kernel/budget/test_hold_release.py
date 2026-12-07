"""H1-07, the operator's release of a hold of unknown usage (design section 9.3 L953: "Holds are released
only with evidence: a usage report, or an operator decision recorded with its reason").

A cut, stalled or abandoned stream keeps its whole bound held on the deployment, principal and run rows, because its usage
is unknown; the day cap then stays used up by money nobody spent. `Budget.release_hold` is the operator's decision, recorded
with its reason as a `hold.released` event in the unit that frees the hold. It is the budget component's, which writes
`reservations` and `budget_scopes`. It records no usage: the attempt stays unsettled (`actual` is None), so a usage report that
comes later still settles it, and the money released is never counted as spent.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from budget_harness import BudgetDb, RecordingEmit, SeededRun, make_budget

from agentogami.contracts import Cost, LimitReason, NotFound, ReservationPurpose, ReservationStatus, Scope
from agentogami.kernel.budget import Admitted, Budget, PeriodAllowances, Refused
from agentogami.kernel.budget.scopes import principal_key

pytestmark = pytest.mark.postgres

DAY_CAP = 1_000_000


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def noon(day: int) -> datetime:
    """12:00 UTC on 2027-02-`day`: each test takes a day of its own."""
    return datetime(2027, 2, day, 12, 0, tzinfo=timezone.utc)


def start(db: BudgetDb, recorder: RecordingEmit, day: int, tenant: str = "t1") -> tuple[Budget, SeededRun, str]:
    now = noon(day)
    budget = make_budget(recorder, allowances=PeriodAllowances(deployment_day=usd(9_000_000), principal_day=usd(DAY_CAP)), now=now)
    run = db.seed_run(tenant_id=tenant, subject_id="u-cut", lease_expires_at=now + timedelta(seconds=30), active_since=now)
    return budget, run, f"2027-02-{day:02d}"


def admit(db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, bound: int) -> Admitted | Refused:
    keys = budget.scope_keys(run.identity)
    return db.in_uow(lambda uow: budget.admit(
        uow, attempt_id, keys, usd(bound), ReservationPurpose.MAIN, fence=run.fence, segment_id=run.segment_id,
        role="main", model="anthropic:claude-opus-4-6"), scope=run.scope)


def release(db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, reason: Any, scope: Scope | None = None):
    return db.in_uow(lambda uow: budget.release_hold(uow, attempt_id, reason=reason, operator="cli"), scope=scope or run.scope)


def held(db: BudgetDb, run: SeededRun, day: str) -> tuple[int, int, int]:
    """The held money of the deployment, principal and root-run rows."""
    rows = {row.kind: row.held for row in db.execute(
        "SELECT kind, held FROM budget_scopes WHERE client_id = 'c1' AND ((kind IN ('deployment', 'principal') AND period = :day) "
        "OR (kind = 'root_run' AND key = :run))", {"day": day, "run": run.run_id})}
    return rows["deployment"], rows["principal"], rows["root_run"]


def reservation(db: BudgetDb, run: SeededRun, attempt_id: str) -> tuple[str, int, int | None]:
    [row] = [row for row in db.reservations(run) if row["attempt_id"] == attempt_id]
    return row["status"], row["held"], row["actual"]


def released_events(db: BudgetDb, run: SeededRun) -> list[dict[str, Any]]:
    return [event for event in db.events(run) if event["type"] == "hold.released"]


def test_a_released_hold_frees_the_day_cap(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """Two cut streams hold 1.2 USD of a 1 USD day cap, so the client's next request is refused. The operator releases one
    (its stream was cut, nothing was billed): the cap is free again for the next request, and the other hold stays."""
    budget, run, day = start(budget_db, recorder, 1)
    assert isinstance(admit(budget_db, budget, run, "attempt-rel-a1", 600_000), Admitted)
    assert isinstance(admit(budget_db, budget, run, "attempt-rel-a2", 600_000), Admitted)
    assert admit(budget_db, budget, run, "attempt-rel-a3", 100_000) == Refused(LimitReason.BUDGET)    # the cap is used up
    assert held(budget_db, run, day) == (1_200_000, 1_200_000, 1_200_000)

    released = release(budget_db, budget, run, "attempt-rel-a1", "stream cut at the proxy; the provider billed nothing")
    assert released.held == usd(0) and released.actual is None and released.status is ReservationStatus.HELD
    assert held(budget_db, run, day) == (600_000, 600_000, 600_000)           # on every row the attempt held
    assert reservation(budget_db, run, "attempt-rel-a1") == ("held", 0, None)  # unknown usage is not turned into spend
    assert reservation(budget_db, run, "attempt-rel-a2") == ("held", 600_000, None)
    assert isinstance(admit(budget_db, budget, run, "attempt-rel-a4", 100_000), Admitted)   # the next request is admitted


def test_a_release_is_an_event_with_its_reason_and_operator(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    budget, run, _ = start(budget_db, recorder, 2)
    assert isinstance(admit(budget_db, budget, run, "attempt-rel-b1", 300_000), Admitted)
    release(budget_db, budget, run, "attempt-rel-b1", "  provider console shows no charge  ")
    [event] = released_events(budget_db, run)
    assert (event["run_id"], event["attempt_id"]) == (run.run_id, "attempt-rel-b1")
    assert event["payload"] == {"released": 300_000, "currency": "USD", "operator": "cli",
                                "reason": "provider console shows no charge"}


@pytest.mark.parametrize(("reason", "on_day"), [("", 3), ("   ", 8), (None, 9), (7, 10), ("x" * 2001, 11)],
                         ids=["empty", "blank", "none", "not-text", "over-2000-chars"])
def test_a_release_without_a_reason_is_refused_and_writes_nothing(budget_db: BudgetDb, recorder: RecordingEmit, reason: Any, on_day: int) -> None:
    """The design lets an operator release a hold only with the decision's reason on record."""
    budget, run, day = start(budget_db, recorder, on_day)
    assert isinstance(admit(budget_db, budget, run, f"attempt-rel-c{on_day}", 300_000), Admitted)
    with pytest.raises(ValueError, match="reason"):
        release(budget_db, budget, run, f"attempt-rel-c{on_day}", reason)
    assert held(budget_db, run, day) == (300_000, 300_000, 300_000)
    assert reservation(budget_db, run, f"attempt-rel-c{on_day}") == ("held", 300_000, None)
    assert released_events(budget_db, run) == []


def test_a_release_twice_or_after_settlement_frees_and_records_nothing_more(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    budget, run, day = start(budget_db, recorder, 4)
    for attempt in ("attempt-rel-d1", "attempt-rel-d2"):
        assert isinstance(admit(budget_db, budget, run, attempt, 300_000), Admitted)
    release(budget_db, budget, run, "attempt-rel-d1", "cut")
    release(budget_db, budget, run, "attempt-rel-d1", "cut again")                       # already free
    budget_db.in_uow(lambda uow: budget.settle(uow, "attempt-rel-d2", usd(120_000)), scope=run.scope)
    release(budget_db, budget, run, "attempt-rel-d2", "too late: it settled")           # nothing is held
    assert [event["attempt_id"] for event in released_events(budget_db, run)] == ["attempt-rel-d1"]
    assert held(budget_db, run, day) == (0, 0, 0)


def test_a_usage_report_after_a_release_settles_the_attempt_without_freeing_twice(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """The release is not the usage: when the report of the cut stream's real cost arrives it is recorded as spent, and the hold
    that was already released is not taken off the rows a second time."""
    budget, run, day = start(budget_db, recorder, 5)
    assert isinstance(admit(budget_db, budget, run, "attempt-rel-e1", 300_000), Admitted)
    assert isinstance(admit(budget_db, budget, run, "attempt-rel-e2", 200_000), Admitted)
    release(budget_db, budget, run, "attempt-rel-e1", "cut")
    settled = budget_db.in_uow(lambda uow: budget.settle(uow, "attempt-rel-e1", usd(50_000)), scope=run.scope)
    assert (settled.status, settled.actual) == (ReservationStatus.SETTLED, usd(50_000))
    [row] = budget_db.execute("SELECT held, settled FROM budget_scopes WHERE client_id = 'c1' AND kind = 'principal' AND key = :key "
                              "AND period = :day", {"key": principal_key("t1", "u-cut"), "day": day})
    assert (row.held, row.settled) == (200_000, 50_000)    # e2's hold is still there; e1's was released once


def test_a_release_in_another_tenants_scope_finds_nothing(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    budget, run, day = start(budget_db, recorder, 6)
    assert isinstance(admit(budget_db, budget, run, "attempt-rel-f1", 300_000), Admitted)
    with pytest.raises(NotFound):
        release(budget_db, budget, run, "attempt-rel-f1", "not mine", scope=Scope(client_id="c1", tenant_id="t-other"))
    assert held(budget_db, run, day) == (300_000, 300_000, 300_000)

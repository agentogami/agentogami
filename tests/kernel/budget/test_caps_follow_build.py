"""A host that starts on a build whose day limit differs from today's deployment row moves the row to it at once
(`kernel/budget/caps.py:follow_files_today`, the budget's own writer, the way a save of the caps moves today's row).

Attack-asserting: a higher limit lets the stopped agent answer again the same day; a lower one stops new work at once; spent and
held never change; a start on the same build changes nothing; an operator's saved cap wins over the build; a day with no row yet
gets none (its first admission makes it with the build's limit); another client's row is never touched. Every test works on a
UTC day of its own and starts with no saved caps.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from budget_harness import BudgetDb, RecordingEmit, SeededRun, make_budget

from agentogami.contracts import Cost, LimitReason, ReservationPurpose, Scope
from agentogami.kernel.budget import Admitted, Budget, PeriodAllowances, Refused
from agentogami.kernel.budget.caps import follow_files_today, save_caps

pytestmark = pytest.mark.postgres

OPS = Scope(client_id="c1", tenant_id="t9")


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def noon(day: int) -> datetime:
    return datetime(2027, 7, day, 12, 0, tzinfo=timezone.utc)


def files(day_limit: int) -> PeriodAllowances:
    return PeriodAllowances(deployment_day=usd(day_limit))


@pytest.fixture(autouse=True)
def no_saved_caps(budget_db: BudgetDb) -> None:
    budget_db.execute("DELETE FROM budget_caps")


def start(db: BudgetDb, day_limit: int, now: datetime, client_id: str = "c1"):
    return db.in_uow(lambda uow: follow_files_today(uow, files(day_limit), client_id=client_id, now=now),
                     scope=Scope(client_id=client_id, tenant_id="t9"))


def seed(db: BudgetDb, now: datetime) -> SeededRun:
    return db.seed_run(tenant_id="visitors", subject_id="widget-1", lease_expires_at=now + timedelta(seconds=30), active_since=now)


def admit(db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, bound: int) -> Admitted | Refused:
    keys = budget.scope_keys(run.identity)
    return db.in_uow(lambda uow: budget.admit(
        uow, attempt_id, keys, usd(bound), ReservationPurpose.MAIN, fence=run.fence, segment_id=run.segment_id,
        role="main", model="anthropic:claude-opus-4-6"), scope=run.scope)


def row(db: BudgetDb, day: str, client_id: str = "c1"):
    found = db.execute("SELECT allowance, held, settled FROM budget_scopes WHERE client_id = :c AND kind = 'deployment' "
                       "AND period = :day", {"c": client_id, "day": day})
    return found[0] if found else None


def test_a_higher_limit_lets_a_stopped_agent_answer_again_the_same_day(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(1), "2027-07-01"
    old = make_budget(recorder, allowances=files(2_000_000), now=now)
    run = seed(budget_db, now)
    assert isinstance(admit(budget_db, old, run, "f-1", 2_000_000), Admitted)
    assert admit(budget_db, old, run, "f-2", 1) == Refused(LimitReason.BUDGET), "the day limit is spent"
    before = row(budget_db, day)
    assert start(budget_db, 5_000_000, now) == 5_000_000
    after = row(budget_db, day)
    assert (after.allowance, after.held, after.settled) == (5_000_000, before.held, before.settled), "only the allowance moves"
    new = make_budget(recorder, allowances=files(5_000_000), now=now)
    assert isinstance(admit(budget_db, new, run, "f-3", 1_000_000), Admitted), "it answers again today"


def test_a_lower_limit_stops_new_work_at_once_and_refunds_nothing(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(2), "2027-07-02"
    budget = make_budget(recorder, allowances=files(5_000_000), now=now)
    run = seed(budget_db, now)
    assert isinstance(admit(budget_db, budget, run, "l-1", 3_000_000), Admitted)
    assert start(budget_db, 1_000_000, now) == 1_000_000
    lowered = row(budget_db, day)
    assert (lowered.allowance, lowered.held) == (1_000_000, 3_000_000), "below what is held: the row just stops admitting"
    low = make_budget(recorder, allowances=files(1_000_000), now=now)
    assert admit(budget_db, low, run, "l-2", 1) == Refused(LimitReason.BUDGET)


def test_a_start_on_the_same_build_changes_nothing(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(3), "2027-07-03"
    budget = make_budget(recorder, allowances=files(2_000_000), now=now)
    assert isinstance(admit(budget_db, budget, seed(budget_db, now), "s-1", 2_000_000), Admitted)
    before = budget_db.execute("SELECT * FROM budget_scopes WHERE client_id = 'c1' ORDER BY kind, key, period")
    assert start(budget_db, 2_000_000, now) is None
    assert start(budget_db, 2_000_000, now + timedelta(hours=3)) is None
    assert budget_db.execute("SELECT * FROM budget_scopes WHERE client_id = 'c1' ORDER BY kind, key, period") == before


def test_a_day_with_no_row_gets_none_and_its_first_admission_takes_the_build(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(4), "2027-07-04"
    assert start(budget_db, 5_000_000, now) is None
    assert row(budget_db, day) is None
    budget = make_budget(recorder, allowances=files(5_000_000), now=now)
    assert isinstance(admit(budget_db, budget, seed(budget_db, now), "n-1", 1), Admitted)
    assert row(budget_db, day).allowance == 5_000_000


def test_an_operators_saved_cap_wins_over_the_build(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(5), "2027-07-05"
    budget = make_budget(recorder, allowances=files(2_000_000), now=now)
    assert isinstance(admit(budget_db, budget, seed(budget_db, now), "o-1", 1), Admitted)
    budget_db.in_uow(lambda uow: save_caps(uow, files(2_000_000), {"platform_day": 3_000_000, "trial_day": None,
                                                                    "paid_day": None, "paid_accounts": [], "revision": 0},
                                           client_id="c1", updated_by="u9", now=now), scope=OPS)
    assert row(budget_db, day).allowance == 3_000_000
    assert start(budget_db, 9_000_000, now) is None, "the operator's cap stays: the build does not move it"
    assert row(budget_db, day).allowance == 3_000_000


def test_another_clients_row_is_never_touched(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(6), "2027-07-06"
    budget = make_budget(recorder, allowances=files(2_000_000), now=now)
    assert isinstance(admit(budget_db, budget, seed(budget_db, now), "c-1", 1), Admitted)
    assert start(budget_db, 9_000_000, now, client_id="c2") is None
    assert row(budget_db, day).allowance == 2_000_000

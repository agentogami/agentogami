"""(8), B1-13: two plans, each a per-client day cap (design section 9.1 L909-921).

The principal's day row takes its allowance from its client's plan when its day's first admission makes it:
the paid plan's cap for a principal of an account the plans file (`hosts/plans.py`) puts on `paid`, the default (`trial`) cap
for every other. The deployment's day row is one for all clients and stays what the spec says. Every test works on a UTC day of its
own and the clock is the budget's fake one.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from budget_harness import BudgetDb, RecordingEmit, SeededRun, make_budget

from agentogami.contracts import BudgetScopeKind, Cost, LimitReason, ReservationPurpose
from agentogami.kernel.budget import Admitted, Budget, PeriodAllowances, Refused
from agentogami.kernel.budget.scopes import principal_key

pytestmark = pytest.mark.postgres

TRIAL, PAID, DEPLOYMENT_DAY = 2_000_000, 50_000_000, 5_000_000_000   # micro-USD: the owner's $2 and $50, the brain's $5,000


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def noon(day: int) -> datetime:
    return datetime(2027, 1, day, 12, 0, tzinfo=timezone.utc)


def seed(db: BudgetDb, now: datetime, tenant: str, subject: str) -> SeededRun:
    return db.seed_run(tenant_id=tenant, subject_id=subject, lease_expires_at=now + timedelta(seconds=30), active_since=now)


def plans() -> PeriodAllowances:
    return PeriodAllowances(deployment_day=usd(DEPLOYMENT_DAY), principal_day=usd(TRIAL),
                            principal_day_by_tenant={"acme": usd(PAID)})


def admit(db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, bound: int) -> Admitted | Refused:
    keys = budget.scope_keys(run.identity)
    return db.in_uow(lambda uow: budget.admit(
        uow, attempt_id, keys, usd(bound), ReservationPurpose.MAIN, fence=run.fence, segment_id=run.segment_id,
        role="main", model="anthropic:claude-opus-4-6"), scope=run.scope)


def allowance_of(db: BudgetDb, tenant: str, subject: str, day: str) -> int:
    [row] = db.execute("SELECT allowance FROM budget_scopes WHERE client_id = 'c1' AND kind = 'principal' "
                       "AND key = :key AND period = :day", {"key": principal_key(tenant, subject), "day": day})
    return row.allowance


def test_a_principals_day_row_takes_the_cap_of_its_plan(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(1), "2027-01-01"
    budget = make_budget(recorder, allowances=plans(), now=now)
    paid, teammate = seed(budget_db, now, "acme", "paid-user"), seed(budget_db, now, "acme", "teammate")
    trial = seed(budget_db, now, "elsewhere", "someone")
    for index, run in enumerate((paid, teammate, trial)):
        assert isinstance(admit(budget_db, budget, run, f"attempt-plan-first-{index}", 100_000), Admitted)
    assert allowance_of(budget_db, "acme", "paid-user", day) == PAID
    assert allowance_of(budget_db, "acme", "teammate", day) == PAID       # the plan is the account's: every user of it
    assert allowance_of(budget_db, "elsewhere", "someone", day) == TRIAL  # an account on no plan: the default
    [deployment] = budget_db.execute("SELECT allowance FROM budget_scopes WHERE client_id = 'c1' AND kind = 'deployment' "
                                     "AND period = :day", {"day": day})
    assert deployment.allowance == DEPLOYMENT_DAY                         # one row for every client, no plan touches it


def test_a_trial_client_is_stopped_at_its_two_dollars_while_a_paid_client_goes_on(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now = noon(2)
    budget = make_budget(recorder, allowances=plans(), now=now)
    paid, trial = seed(budget_db, now, "acme", "paid-user"), seed(budget_db, now, "elsewhere", "trial-user")
    # Each admission holds $1: the second brings the trial client to its $2, so its third is refused by the brake.
    assert isinstance(admit(budget_db, budget, trial, "attempt-plan-t1", 1_000_000), Admitted)
    assert isinstance(admit(budget_db, budget, trial, "attempt-plan-t2", 1_000_000), Admitted)
    assert admit(budget_db, budget, trial, "attempt-plan-t3", 1_000_000) == Refused(LimitReason.BUDGET)
    # The paid client goes well past the trial cap: ten holds of $1 are admitted.
    for index in range(10):
        assert isinstance(admit(budget_db, budget, paid, f"attempt-plan-p{index}", 1_000_000), Admitted), index
    # The deployment's one day row holds both and does not stop either before their own caps.
    [deployment] = budget_db.execute("SELECT held, allowance FROM budget_scopes WHERE client_id = 'c1' "
                                     "AND kind = 'deployment' AND period = '2027-01-02'")
    assert (deployment.held, deployment.allowance) == (12_000_000, DEPLOYMENT_DAY)


def test_a_day_row_keeps_the_cap_it_was_made_with_when_a_plan_changes(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """A day's row takes the allowance in force when its first admission makes it (`PeriodAllowances`): a client moved from
    trial to paid mid-day has the paid cap from the next UTC day."""
    now, day = noon(3), "2027-01-03"
    run = seed(budget_db, now, "acme", "paid-user")
    trial_only = PeriodAllowances(deployment_day=usd(DEPLOYMENT_DAY), principal_day=usd(TRIAL))
    assert isinstance(admit(budget_db, make_budget(recorder, allowances=trial_only, now=now), run, "attempt-plan-c1", 1_000), Admitted)
    assert isinstance(admit(budget_db, make_budget(recorder, allowances=plans(), now=now), run, "attempt-plan-c2", 1_000), Admitted)
    assert allowance_of(budget_db, "acme", "paid-user", day) == TRIAL
    later = make_budget(recorder, allowances=plans(), now=now + timedelta(days=1))
    assert isinstance(admit(budget_db, later, seed(budget_db, now + timedelta(days=1), "acme", "paid-user"), "attempt-plan-c3", 1_000), Admitted)
    assert allowance_of(budget_db, "acme", "paid-user", "2027-01-04") == PAID

"""(billing; spec docs/refactor/specs/billing-credits-affiliates.md B2): `budget_caps.subscribed_accounts`, the second list of the
operator's caps row. An active paid subscription puts an account on the paid day cap beside the accounts the operator marks by hand
(a comped account). `set_subscribed` is the one writer of the column; a caps save never touches it.

From the contract, attack-asserting: a subscription moves the account in and out of the list and today's day row follows; the list
does not need an operator save first; a hand-marked account stays paid when its subscription ends; a save made after a subscription
neither drops the subscriber from the list nor lowers their cap today; a deployment with no paid cap gives a subscription nothing; a
bad account name is refused and writes nothing; the subscribed accounts are not "comped" (they pay and are charged).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from budget_harness import BudgetDb, RecordingEmit, SeededRun, make_budget
from sqlalchemy import text

from agentogami.contracts import Cost, LimitReason, ReservationPurpose, Scope
from agentogami.kernel.budget import Admitted, Budget, PeriodAllowances, Refused
from agentogami.kernel.budget.caps import (CapsInvalid, comped_accounts, effective_allowances, read_caps, save_caps, set_subscribed)
from agentogami.kernel.budget.scopes import principal_key

pytestmark = pytest.mark.postgres

DEPLOYMENT, TRIAL, PAID = 5_000_000_000, 2_000_000, 50_000_000
OPS = Scope(client_id="c1", tenant_id="t9")


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def noon(day: int) -> datetime:
    return datetime(2027, 8, day, 12, 0, tzinfo=timezone.utc)


FILES = PeriodAllowances(deployment_day=usd(DEPLOYMENT), principal_day=usd(TRIAL), paid_day=usd(PAID),
                         principal_day_by_tenant={"acme": usd(PAID)})
NO_PAID = PeriodAllowances(deployment_day=usd(DEPLOYMENT), principal_day=usd(TRIAL))


@pytest.fixture(autouse=True)
def no_saved_caps(budget_db: BudgetDb) -> None:
    budget_db.execute("DELETE FROM budget_caps")


def subscribe(db: BudgetDb, account: str, on: bool, now: datetime, files: PeriodAllowances = FILES) -> bool:
    return db.in_uow(lambda uow: set_subscribed(uow, account, on, now, client_id="c1", files=files), scope=OPS)


def saved(db: BudgetDb) -> Any:
    return db.in_uow(lambda uow: read_caps(uow, "c1"), scope=OPS)


def body(**change: Any) -> dict[str, Any]:
    return {"platform_day": DEPLOYMENT, "trial_day": TRIAL, "paid_day": PAID, "paid_accounts": ["acme"], "revision": 0, **change}


def seed(db: BudgetDb, now: datetime, tenant: str, subject: str = "u1") -> SeededRun:
    return db.seed_run(tenant_id=tenant, subject_id=subject, lease_expires_at=now + timedelta(seconds=30), active_since=now)


def admit(db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, bound: int) -> Admitted | Refused:
    keys = budget.scope_keys(run.identity)
    return db.in_uow(lambda uow: budget.admit(uow, attempt_id, keys, usd(bound), ReservationPurpose.MAIN, fence=run.fence,
                                              segment_id=run.segment_id, role="main", model="m"), scope=run.scope)


def principal_allowance(db: BudgetDb, tenant: str, subject: str, day: str) -> int:
    [row] = db.execute("SELECT allowance FROM budget_scopes WHERE client_id = 'c1' AND kind = 'principal' AND key = :key AND period = :day",
                       {"key": principal_key(tenant, subject), "day": day})
    return row.allowance


def test_a_subscription_makes_the_row_with_the_files_amounts_and_the_account_has_the_paid_cap(budget_db: BudgetDb) -> None:
    now = noon(1)
    assert saved(budget_db) is None and subscribe(budget_db, "subco", True, now) is True
    row = saved(budget_db)
    assert (row.subscribed_accounts, row.paid_accounts, row.revision, row.updated_by) == (("subco",), (), 1, "billing")
    assert (row.platform_day, row.trial_day, row.paid_day) == (None, None, PAID), "the files' amounts stay the files' (NULL), plus the paid cap"
    in_force = effective_allowances(FILES, row)
    assert in_force.principal_day_by_tenant == {"subco": usd(PAID)} and in_force.deployment_day == FILES.deployment_day
    assert in_force.principal_day == FILES.principal_day, "the trial cap is untouched"
    assert subscribe(budget_db, "subco", True, now) is False, "already there: nothing changes"
    [stored] = budget_db.execute("SELECT tenant_id, currency FROM budget_caps WHERE client_id = 'c1'")
    assert (stored.tenant_id, stored.currency) == ("*", "USD")


def test_the_end_of_a_subscription_takes_the_account_off_and_a_hand_marked_one_stays_paid(budget_db: BudgetDb) -> None:
    now = noon(2)
    budget_db.in_uow(lambda uow: save_caps(uow, FILES, body(paid_accounts=["acme"]), client_id="c1", updated_by="u9", now=now), scope=OPS)
    assert subscribe(budget_db, "subco", True, now) and subscribe(budget_db, "acme", True, now)
    assert set(saved(budget_db).subscribed_accounts) == {"subco", "acme"}
    assert subscribe(budget_db, "acme", False, now) and subscribe(budget_db, "subco", False, now)
    row = saved(budget_db)
    assert row.subscribed_accounts == () and row.paid_accounts == ("acme",)
    assert set(effective_allowances(FILES, row).principal_day_by_tenant) == {"acme"}, "the operator's mark is not a subscription's"
    assert subscribe(budget_db, "never-subscribed", False, now) is False
    assert row.revision == 1, "a subscription is not an operator save: the revision an admin loaded stays valid"


def test_todays_principal_row_follows_the_subscription_and_the_brake_admits_up_to_the_new_cap(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(3), "2027-08-03"
    budget = make_budget(recorder, allowances=FILES, now=now)
    run = seed(budget_db, now, "subco")
    assert isinstance(admit(budget_db, budget, run, "sub-a1", TRIAL), Admitted)
    assert admit(budget_db, budget, run, "sub-a2", 1) == Refused(LimitReason.BUDGET), "the trial cap is spent"
    assert principal_allowance(budget_db, "subco", "u1", day) == TRIAL
    assert subscribe(budget_db, "subco", True, now)
    assert principal_allowance(budget_db, "subco", "u1", day) == PAID, "the day cap follows at once"
    assert isinstance(admit(budget_db, budget, run, "sub-a3", 10_000_000), Admitted)
    assert subscribe(budget_db, "subco", False, now)
    assert principal_allowance(budget_db, "subco", "u1", day) == TRIAL, "and back when the subscription ends"
    assert admit(budget_db, budget, run, "sub-a4", 1) == Refused(LimitReason.BUDGET), "work admitted stays held; new work is refused"


def test_a_caps_save_after_a_subscription_keeps_the_subscriber_on_the_list_and_on_the_paid_cap(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(4), "2027-08-04"
    budget = make_budget(recorder, allowances=FILES, now=now)
    assert isinstance(admit(budget_db, budget, seed(budget_db, now, "subco"), "keep-a1", 1), Admitted)
    assert isinstance(admit(budget_db, budget, seed(budget_db, now, "plain"), "keep-a2", 1), Admitted)
    subscribe(budget_db, "subco", True, now)
    revision = saved(budget_db).revision
    budget_db.in_uow(lambda uow: save_caps(uow, FILES, body(trial_day=3_000_000, paid_accounts=["acme", "bolt"], revision=revision),
                                           client_id="c1", updated_by="u9", now=now), scope=OPS)
    row = saved(budget_db)
    assert row.subscribed_accounts == ("subco",) and row.paid_accounts == ("acme", "bolt"), "a save never writes the subscribed list"
    assert principal_allowance(budget_db, "subco", "u1", day) == PAID, "the save did not drop the subscriber to the trial cap"
    assert principal_allowance(budget_db, "plain", "u1", day) == 3_000_000


def test_a_deployment_with_no_paid_cap_gives_a_subscription_no_cap_and_no_files_means_nothing_written(budget_db: BudgetDb) -> None:
    now = noon(5)
    assert subscribe(budget_db, "subco", True, now, NO_PAID) is True
    assert effective_allowances(NO_PAID, saved(budget_db)).principal_day_by_tenant == {}, "no paid plan: every account is on the trial cap"
    budget_db.execute("DELETE FROM budget_caps")
    nothing = PeriodAllowances()
    assert subscribe(budget_db, "subco", True, now, nothing) is False and saved(budget_db) is None, "no day caps at all: nothing to follow"
    assert subscribe(budget_db, "ghost", False, now) is False and saved(budget_db) is None, "ending a subscription never makes a row"


@pytest.mark.parametrize("account", ["", "   ", "*", "x" * 129, None, 7])
def test_a_bad_account_name_is_refused_and_writes_nothing(budget_db: BudgetDb, account: Any) -> None:
    with pytest.raises(CapsInvalid):
        subscribe(budget_db, account, True, noon(6))
    assert saved(budget_db) is None


def test_the_subscribed_accounts_are_not_comped(budget_db: BudgetDb) -> None:
    now = noon(7)
    budget_db.in_uow(lambda uow: save_caps(uow, FILES, body(paid_accounts=["acme"]), client_id="c1", updated_by="u9", now=now), scope=OPS)
    subscribe(budget_db, "subco", True, now)
    row = saved(budget_db)
    assert comped_accounts(FILES, row) == frozenset({"acme"}), "comped = the operator's hand-marked list only"
    assert comped_accounts(FILES, None) == frozenset({"acme"}), "no saved row: the files' accounts"
    assert set(effective_allowances(FILES, row).principal_day_by_tenant) == {"acme", "subco"}


def test_the_schema_default_is_an_empty_list_and_only_a_list_is_accepted(budget_db: BudgetDb) -> None:
    now = noon(8)
    budget_db.in_uow(lambda uow: save_caps(uow, FILES, body(), client_id="c1", updated_by="u9", now=now), scope=OPS)
    assert saved(budget_db).subscribed_accounts == ()
    with pytest.raises(Exception, match="ck_budget_caps_subscribed_accounts"):
        budget_db.execute(text("UPDATE budget_caps SET subscribed_accounts = '{}'::jsonb WHERE client_id = 'c1'"))

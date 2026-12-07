"""The brain's per-run spend limit and the background-task limit are saved with the operator's caps
(`kernel/budget/caps.py`; design section 9.1 L909-921, section 8.1 one writer).

From the contract, attack-asserting: both values save with the day caps in one unit and one revision (a stale save is
`CapsConflict` and writes nothing); every refused value (zero, negative, text, bool, fraction, above the platform's day cap,
below the Home turn's spend, a task limit of zero, above the bound or text, a limit the files do not use) is `CapsInvalid`
naming its field and writes nothing; `null` is the file's value and shows as not saved; a save without `LimitFiles` (the People
page's plan change) and `set_subscribed` leave both columns as they were; a saved row in another currency is not in force for
the run limit. Every test starts with no saved caps.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from budget_harness import BudgetDb

from agentogami.contracts import Cost, Scope
from agentogami.kernel.budget import PeriodAllowances
from agentogami.kernel.budget.caps import (
    CapsConflict,
    CapsInvalid,
    LimitFiles,
    caps_view,
    effective_per_run,
    effective_task_runs,
    read_caps,
    save_caps,
    saved_per_run,
    saved_task_runs,
    set_subscribed,
)

pytestmark = pytest.mark.postgres

DEPLOYMENT, TRIAL, PAID = 5_000_000_000, 2_000_000, 50_000_000
RUN, FLOOR, TASKS, BOUND = 5_000_000, 1_000_000, 5, 7   # the file's USD 5 run, the Home turn's USD 1, the file's 5 tasks, claim_limit 8 - 1
OPS = Scope(client_id="c1", tenant_id="t9")
FILES = PeriodAllowances(deployment_day=Cost(amount=DEPLOYMENT, currency="USD"), principal_day=Cost(amount=TRIAL, currency="USD"),
                         paid_day=Cost(amount=PAID, currency="USD"), principal_day_by_tenant={"acme": Cost(amount=PAID, currency="USD")})
LIMITS = LimitFiles(per_run=RUN, task_runs=TASKS, task_runs_bound=BOUND, per_run_floor=FLOOR)


def noon(day: int) -> datetime:
    return datetime(2027, 9, day, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_saved_caps(budget_db: BudgetDb) -> None:
    budget_db.execute("DELETE FROM budget_caps")


def body(**change: Any) -> dict[str, Any]:
    return {"platform_day": DEPLOYMENT, "trial_day": TRIAL, "paid_day": PAID, "paid_accounts": ["acme"], "per_run": None,
            "task_runs_max": None, "revision": 0, **change}


def save(db: BudgetDb, raw: Any, limits: LimitFiles | None = LIMITS, files: PeriodAllowances = FILES) -> Any:
    return db.in_uow(lambda uow: save_caps(uow, files, raw, client_id="c1", updated_by="u9", now=noon(1), limits=limits), scope=OPS)


def view(db: BudgetDb, limits: LimitFiles | None = LIMITS) -> dict[str, Any]:
    return db.in_uow(lambda uow: caps_view(uow, FILES, client_id="c1", currency="USD", now=noon(1), limits=limits), scope=OPS)


def written(db: BudgetDb) -> list[Any]:
    return [db.execute("SELECT * FROM budget_caps ORDER BY client_id"), db.execute("SELECT * FROM budget_scopes ORDER BY client_id, kind, key, period")]


def test_both_limits_save_with_a_revision_and_read_back_as_saved_values_with_the_files_as_defaults(budget_db: BudgetDb) -> None:
    shown = view(budget_db)
    assert (shown["per_run"], shown["per_run_file"], shown["per_run_saved"], shown["per_run_min"]) == (RUN, RUN, False, FLOOR)
    assert (shown["task_runs_max"], shown["task_runs_max_file"], shown["task_runs_max_saved"], shown["task_runs_max_upper"]) == (TASKS, TASKS, False, BOUND)
    saved = save(budget_db, body(per_run=2_000_000, task_runs_max=2))
    assert (saved.revision, saved.per_run, saved.task_runs_max) == (1, 2_000_000, 2)
    shown = view(budget_db)
    assert (shown["per_run"], shown["per_run_file"], shown["per_run_saved"]) == (2_000_000, RUN, True)
    assert (shown["task_runs_max"], shown["task_runs_max_file"], shown["task_runs_max_saved"]) == (2, TASKS, True)
    [row] = budget_db.execute("SELECT per_run, task_runs_max, currency FROM budget_caps WHERE client_id = 'c1'")
    assert (row.per_run, row.task_runs_max, row.currency) == (2_000_000, 2, "USD")
    assert budget_db.in_uow(lambda uow: saved_per_run(uow, "c1", "USD"), scope=OPS) == 2_000_000
    assert budget_db.in_uow(lambda uow: saved_task_runs(uow, "c1"), scope=OPS) == 2
    # The limit equal to the platform's day cap is allowed (the bound is inclusive); one micro-unit above is not.
    assert save(budget_db, body(per_run=DEPLOYMENT, task_runs_max=BOUND, revision=1)).per_run == DEPLOYMENT


def test_null_returns_a_limit_to_the_files_value(budget_db: BudgetDb) -> None:
    save(budget_db, body(per_run=2_000_000, task_runs_max=2))
    cleared = save(budget_db, body(per_run=None, task_runs_max=2, revision=1))
    assert (cleared.per_run, cleared.task_runs_max) == (None, 2)
    shown = view(budget_db)
    assert (shown["per_run"], shown["per_run_saved"], shown["task_runs_max"], shown["task_runs_max_saved"]) == (RUN, False, 2, True)
    assert budget_db.in_uow(lambda uow: saved_per_run(uow, "c1", "USD"), scope=OPS) is None
    save(budget_db, body(per_run=None, task_runs_max=None, revision=2))
    assert budget_db.in_uow(lambda uow: saved_task_runs(uow, "c1"), scope=OPS) is None
    assert effective_task_runs(TASKS, None) == TASKS and effective_per_run(RUN, None, "USD") == RUN


def test_a_stale_save_of_the_run_limits_is_refused_and_writes_nothing(budget_db: BudgetDb) -> None:
    save(budget_db, body(per_run=2_000_000, task_runs_max=2))
    before = written(budget_db)
    for stale in (0, 2, 9):
        with pytest.raises(CapsConflict):
            save(budget_db, body(per_run=3_000_000, task_runs_max=3, revision=stale))
        assert written(budget_db) == before
    assert save(budget_db, body(per_run=3_000_000, task_runs_max=3, revision=1)).per_run == 3_000_000


@pytest.mark.parametrize(("change", "field"), [
    pytest.param({"per_run": 0}, "per_run", id="run-zero"),
    pytest.param({"per_run": -1}, "per_run", id="run-negative"),
    pytest.param({"per_run": "5000000"}, "per_run", id="run-string"),
    pytest.param({"per_run": True}, "per_run", id="run-bool"),
    pytest.param({"per_run": 1.5}, "per_run", id="run-fraction"),
    pytest.param({"per_run": 2**63}, "per_run", id="run-past-bigint"),
    pytest.param({"per_run": DEPLOYMENT + 1}, "per_run", id="run-above-the-platform-day-cap"),
    pytest.param({"per_run": FLOOR - 1}, "per_run", id="run-below-the-home-turn"),
    pytest.param({"platform_day": 4_000_000, "per_run": 4_000_001}, "per_run", id="run-above-the-platform-cap-saved-with-it"),
    pytest.param({"task_runs_max": 0}, "task_runs_max", id="tasks-zero"),
    pytest.param({"task_runs_max": -3}, "task_runs_max", id="tasks-negative"),
    pytest.param({"task_runs_max": BOUND + 1}, "task_runs_max", id="tasks-above-the-bound"),
    pytest.param({"task_runs_max": 2**31}, "task_runs_max", id="tasks-past-the-integer-column"),
    pytest.param({"task_runs_max": "3"}, "task_runs_max", id="tasks-string"),
    pytest.param({"task_runs_max": 2.5}, "task_runs_max", id="tasks-fraction"),
    pytest.param({"task_runs_max": True}, "task_runs_max", id="tasks-bool"),
])
def test_a_refused_run_limit_names_its_field_and_writes_nothing(budget_db: BudgetDb, change: dict[str, Any], field: str) -> None:
    before = written(budget_db)
    with pytest.raises(CapsInvalid) as refused:
        save(budget_db, body(**change))
    assert refused.value.field == field and str(refused.value).startswith(field)
    assert written(budget_db) == before


def test_a_run_limit_cannot_exceed_the_platform_day_cap_only_when_that_cap_is_used(budget_db: BudgetDb) -> None:
    no_platform = PeriodAllowances(principal_day=Cost(amount=TRIAL, currency="USD"))
    saved = save(budget_db, body(platform_day=None, trial_day=TRIAL, paid_day=None, paid_accounts=[], per_run=DEPLOYMENT * 2),
                 files=no_platform)
    assert saved.per_run == DEPLOYMENT * 2


def test_a_limit_the_files_do_not_use_must_be_null(budget_db: BudgetDb) -> None:
    off = LimitFiles(per_run=None, task_runs=None, task_runs_bound=BOUND, per_run_floor=FLOOR)
    before = written(budget_db)
    for change, field in (({"per_run": 2_000_000}, "per_run"), ({"task_runs_max": 2}, "task_runs_max")):
        with pytest.raises(CapsInvalid) as refused:
            save(budget_db, body(**change), off)
        assert refused.value.field == field
    assert written(budget_db) == before
    assert save(budget_db, body(), off).revision == 1
    shown = view(budget_db, off)
    assert (shown["per_run"], shown["task_runs_max"], shown["task_runs_max_saved"]) == (None, None, False)


def test_an_absent_run_limit_keeps_its_saved_value_null_clears_and_a_value_sets(budget_db: BudgetDb) -> None:
    """An older page (or the billing hooks' own caps saves) sends only the day caps: the run limits stay as saved, set or null."""
    def only_days(**change: Any) -> dict[str, Any]:
        return {name: value for name, value in body(**change).items() if name not in ("per_run", "task_runs_max")}
    # nothing saved: absent stays null (the files')
    first = save(budget_db, only_days())
    assert (first.revision, first.per_run, first.task_runs_max) == (1, None, None)
    # saved values survive a save that does not carry them
    save(budget_db, body(per_run=2_000_000, task_runs_max=2, revision=1))
    kept = save(budget_db, only_days(revision=2, trial_day=3_000_000))
    assert (kept.revision, kept.trial_day, kept.per_run, kept.task_runs_max) == (3, 3_000_000, 2_000_000, 2)
    # one carried, one absent: only the carried one moves
    half = save(budget_db, {**only_days(revision=3), "per_run": None})
    assert (half.per_run, half.task_runs_max) == (None, 2), "an explicit null clears; the absent one stays"
    cleared = save(budget_db, {**only_days(revision=4), "task_runs_max": None})
    assert (cleared.per_run, cleared.task_runs_max) == (None, None)
    # a save from revision 0 with neither field makes the row with both null
    budget_db.execute("DELETE FROM budget_caps")
    assert save(budget_db, only_days()).per_run is None


def test_a_kept_per_run_must_still_fit_under_the_platform_cap_being_saved(budget_db: BudgetDb) -> None:
    save(budget_db, body(per_run=2_000_000))
    before = written(budget_db)
    low = {name: value for name, value in body(revision=1, platform_day=1_500_000).items() if name not in ("per_run", "task_runs_max")}
    with pytest.raises(CapsInvalid) as refused:
        save(budget_db, low)
    assert refused.value.field == "per_run" and written(budget_db) == before


def test_neither_limit_is_a_field_without_limit_files(budget_db: BudgetDb) -> None:
    before = written(budget_db)
    with pytest.raises(CapsInvalid) as refused:
        save(budget_db, body(), limits=None)   # the People page's save does not carry them: a body that does is refused
    assert refused.value.field in ("per_run", "task_runs_max")
    assert written(budget_db) == before


def test_a_save_without_limit_files_and_set_subscribed_leave_both_columns_as_they_were(budget_db: BudgetDb) -> None:
    save(budget_db, body(per_run=2_000_000, task_runs_max=2))
    plain = {name: value for name, value in body(revision=1, trial_day=3_000_000).items() if name not in ("per_run", "task_runs_max")}
    assert save(budget_db, plain, limits=None).revision == 2
    assert budget_db.in_uow(lambda uow: set_subscribed(uow, "subco", True, noon(2), client_id="c1", files=FILES), scope=OPS) is True
    row = budget_db.in_uow(lambda uow: read_caps(uow, "c1"), scope=OPS)
    assert (row.trial_day, row.per_run, row.task_runs_max, row.subscribed_accounts) == (3_000_000, 2_000_000, 2, ("subco",))
    assert budget_db.in_uow(lambda uow: set_subscribed(uow, "subco", False, noon(3), client_id="c1", files=FILES), scope=OPS) is True
    row = budget_db.in_uow(lambda uow: read_caps(uow, "c1"), scope=OPS)
    assert (row.per_run, row.task_runs_max, row.subscribed_accounts) == (2_000_000, 2, ())


def test_a_row_made_by_a_subscription_has_no_run_limits(budget_db: BudgetDb) -> None:
    assert budget_db.in_uow(lambda uow: set_subscribed(uow, "subco", True, noon(2), client_id="c1", files=FILES), scope=OPS)
    row = budget_db.in_uow(lambda uow: read_caps(uow, "c1"), scope=OPS)
    assert (row.per_run, row.task_runs_max) == (None, None)
    assert view(budget_db)["per_run"] == RUN, "the files' value until an operator saves"


def test_a_saved_run_limit_in_another_currency_is_not_in_force(budget_db: BudgetDb) -> None:
    save(budget_db, body(per_run=2_000_000))
    budget_db.execute("UPDATE budget_caps SET currency = 'EUR' WHERE client_id = 'c1'")
    assert budget_db.in_uow(lambda uow: saved_per_run(uow, "c1", "USD"), scope=OPS) is None
    saved = budget_db.in_uow(lambda uow: read_caps(uow, "c1"), scope=OPS)
    assert effective_per_run(RUN, saved, "USD") == RUN
    assert view(budget_db)["per_run"] == RUN and view(budget_db)["per_run_saved"] is False


def test_the_database_itself_refuses_a_zero_or_negative_run_limit(budget_db: BudgetDb) -> None:
    save(budget_db, body())
    for column, value in (("per_run", 0), ("per_run", -5), ("task_runs_max", 0), ("task_runs_max", -1)):
        with pytest.raises(Exception, match="ck_budget_caps"):
            budget_db.execute(f"UPDATE budget_caps SET {column} = {value} WHERE client_id = 'c1'")


def test_a_deployment_whose_files_use_no_day_cap_has_no_row_to_save_even_for_the_run_limits(budget_db: BudgetDb) -> None:
    """Review: the run limits do not open a way round the day caps' refusal (a currency fallback once let such a save through, bounded
    only by the column's type)."""
    none = PeriodAllowances()
    before = written(budget_db)
    for per_run in (None, 2_000_000, 2**62):
        with pytest.raises(CapsInvalid) as refused:
            save(budget_db, body(platform_day=None, trial_day=None, paid_day=None, paid_accounts=[], per_run=per_run), files=none)
        assert refused.value.field == "platform_day"
    assert written(budget_db) == before

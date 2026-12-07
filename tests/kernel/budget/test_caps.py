"""The operator's money caps, saved in the admin panel, replace the files' at run time with no restart (design section 9.1
L909-921, section 9.2 the brake, section 8.1 one writer; `kernel/budget/caps.py`).

From the contract, attack-asserting: with no saved row the files decide; a save applies at once to today's rows and to a brake
built before it (no copy, no restart); raising lets refused work start, lowering refuses new admissions while held, settled and
reservations stay as they are; a new day's first row takes the saved value; moving an account to paid changes its row today; the
operator step's door (`OperatorAttempts`) obeys it; a stale or invalid save is refused and writes nothing; of two concurrent
saves from one revision exactly one lands (a barrier); and a save racing a day's first admission is never lost. Every test
works on a UTC day of its own and starts with no saved caps.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from budget_harness import BudgetDb, RecordingEmit, SeededRun, make_budget
from sqlalchemy import text

from agentogami.contracts import (
    Cost,
    LimitReached,
    LimitReason,
    Principal,
    PrincipalKind,
    ReservationPurpose,
    Scope,
)
from agentogami.kernel.budget import Admitted, Budget, PeriodAllowances, Refused
from agentogami.kernel.budget.caps import (
    CapsConflict,
    CapsInvalid,
    caps_view,
    effective_allowances,
    read_caps,
    save_caps,
)
from agentogami.kernel.budget.operator import OperatorAttempts
from agentogami.kernel.budget.scopes import principal_key
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres

DEPLOYMENT, TRIAL, PAID = 5_000_000_000, 2_000_000, 50_000_000   # micro-USD: the brain's USD 5,000, the owner's 2 and 50
OPS = Scope(client_id="c1", tenant_id="t9")                       # the operator's own tenant: its save reaches every tenant


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def noon(day: int) -> datetime:
    return datetime(2027, 6, day, 12, 0, tzinfo=timezone.utc)


FILES = PeriodAllowances(deployment_day=usd(DEPLOYMENT), principal_day=usd(TRIAL), paid_day=usd(PAID),
                         principal_day_by_tenant={"acme": usd(PAID)})


@pytest.fixture(autouse=True)
def no_saved_caps(budget_db: BudgetDb) -> None:
    budget_db.execute("DELETE FROM budget_caps")


def body(**change: Any) -> dict[str, Any]:
    return {"platform_day": DEPLOYMENT, "trial_day": TRIAL, "paid_day": PAID, "paid_accounts": ["acme"], "revision": 0,
            **change}


def save(db: BudgetDb, raw: Any, now: datetime, files: PeriodAllowances = FILES) -> Any:
    return db.in_uow(lambda uow: save_caps(uow, files, raw, client_id="c1", updated_by="u9", now=now), scope=OPS)


def view(db: BudgetDb, now: datetime, files: PeriodAllowances = FILES) -> dict[str, Any]:
    return db.in_uow(lambda uow: caps_view(uow, files, client_id="c1", currency="USD", now=now), scope=OPS)


def seed(db: BudgetDb, now: datetime, tenant: str, subject: str) -> SeededRun:
    return db.seed_run(tenant_id=tenant, subject_id=subject, lease_expires_at=now + timedelta(seconds=30), active_since=now)


def admit(db: BudgetDb, budget: Budget, run: SeededRun, attempt_id: str, bound: int) -> Admitted | Refused:
    keys = budget.scope_keys(run.identity)
    return db.in_uow(lambda uow: budget.admit(
        uow, attempt_id, keys, usd(bound), ReservationPurpose.MAIN, fence=run.fence, segment_id=run.segment_id,
        role="main", model="anthropic:claude-opus-4-6"), scope=run.scope)


def principal_row(db: BudgetDb, tenant: str, subject: str, day: str) -> Any:
    [row] = db.execute("SELECT allowance, held, settled FROM budget_scopes WHERE client_id = 'c1' AND kind = 'principal' "
                       "AND key = :key AND period = :day", {"key": principal_key(tenant, subject), "day": day})
    return row


def deployment_row(db: BudgetDb, day: str) -> Any:
    [row] = db.execute("SELECT allowance, held, settled FROM budget_scopes WHERE client_id = 'c1' AND kind = 'deployment' "
                       "AND period = :day", {"day": day})
    return row


def written(db: BudgetDb) -> list[Any]:
    """Every row a save may touch: nothing written means this is unchanged."""
    return [db.execute("SELECT * FROM budget_caps ORDER BY client_id"),
            db.execute("SELECT * FROM budget_scopes ORDER BY client_id, kind, key, period"),
            db.execute("SELECT * FROM reservations ORDER BY attempt_id")]


def test_with_no_saved_row_the_files_decide_and_the_view_says_so(budget_db: BudgetDb) -> None:
    assert budget_db.in_uow(lambda uow: read_caps(uow, "c1")) is None
    assert effective_allowances(FILES, None) is FILES
    shown = view(budget_db, noon(1))
    assert shown == {"currency": "USD", "platform_day": DEPLOYMENT, "trial_day": TRIAL, "paid_day": PAID,
                     "paid_accounts": ["acme"], "revision": 0, "source": "files", "updated_by": None, "updated_at": None,
                     "today": {"period": "2027-06-01", "platform_spent": 0, "platform_held": 0}}
    # A scope the files turn off is null; no paid plan is a null paid cap with no accounts.
    trial_only = PeriodAllowances(principal_day=usd(TRIAL))
    shown = view(budget_db, noon(1), trial_only)
    assert (shown["platform_day"], shown["trial_day"], shown["paid_day"], shown["paid_accounts"]) == (None, TRIAL, None, [])


def test_a_save_is_recorded_and_shown_with_who_and_when(budget_db: BudgetDb) -> None:
    now = noon(2)
    saved = save(budget_db, body(platform_day=7_000_000_000, paid_accounts=["acme", "bolt"]), now)
    assert (saved.revision, saved.updated_by, saved.updated_at, saved.paid_accounts) == (1, "u9", now, ("acme", "bolt"))
    shown = view(budget_db, now)
    assert (shown["source"], shown["revision"], shown["updated_by"], shown["updated_at"]) == ("admin", 1, "u9", now.isoformat())
    assert (shown["platform_day"], shown["paid_accounts"]) == (7_000_000_000, ["acme", "bolt"])
    [row] = budget_db.execute("SELECT tenant_id, currency FROM budget_caps WHERE client_id = 'c1'")
    assert (row.tenant_id, row.currency) == ("*", "USD")   # a client-wide row in the deployment's currency


def test_raising_lets_refused_work_start_and_lowering_refuses_new_work_without_touching_holds(
        budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(3), "2027-06-03"
    budget = make_budget(recorder, allowances=FILES, now=now)    # built BEFORE any save: no restart below
    run = seed(budget_db, now, "elsewhere", "trial-user")
    assert isinstance(admit(budget_db, budget, run, "caps-r1", 1_000_000), Admitted)
    assert isinstance(admit(budget_db, budget, run, "caps-r2", 1_000_000), Admitted)
    assert admit(budget_db, budget, run, "caps-r3", 1_000_000) == Refused(LimitReason.BUDGET)   # the file's USD 2
    save(budget_db, body(trial_day=5_000_000), now)
    assert principal_row(budget_db, "elsewhere", "trial-user", day).allowance == 5_000_000
    assert isinstance(admit(budget_db, budget, run, "caps-r3", 1_000_000), Admitted), "raising lets new work start"
    reservations = budget_db.execute("SELECT * FROM reservations WHERE run_id = :r ORDER BY attempt_id", {"r": run.run_id})
    held = principal_row(budget_db, "elsewhere", "trial-user", day)
    deployment = deployment_row(budget_db, day)
    save(budget_db, body(trial_day=1_000_000, platform_day=DEPLOYMENT - 1, revision=1), now)
    lowered = principal_row(budget_db, "elsewhere", "trial-user", day)
    assert (lowered.allowance, lowered.held, lowered.settled) == (1_000_000, held.held, held.settled) == (1_000_000, 3_000_000, 0)
    assert (deployment_row(budget_db, day).held, deployment_row(budget_db, day).settled) == (deployment.held, deployment.settled)
    assert deployment_row(budget_db, day).allowance == DEPLOYMENT - 1
    assert budget_db.execute("SELECT * FROM reservations WHERE run_id = :r ORDER BY attempt_id", {"r": run.run_id}) == reservations
    assert admit(budget_db, budget, run, "caps-r4", 1) == Refused(LimitReason.BUDGET), "lowering stops new admissions"
    # The platform cap binds every client: lowered under today's spend, a paid client is refused too.
    paid = seed(budget_db, now, "acme", "paid-user")
    assert isinstance(admit(budget_db, budget, paid, "caps-p1", 1_000_000), Admitted)
    save(budget_db, body(platform_day=4_000_000, revision=2), now)
    assert admit(budget_db, budget, paid, "caps-p2", 1) == Refused(LimitReason.BUDGET)


def test_a_new_days_first_row_takes_the_saved_value(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now = noon(4)
    save(budget_db, body(platform_day=7_000_000_000, trial_day=3_000_000, paid_day=60_000_000), now)
    later = now + timedelta(days=1)
    budget = make_budget(recorder, allowances=FILES, now=later)
    for tenant, subject in (("elsewhere", "someone"), ("acme", "paid-user")):
        assert isinstance(admit(budget_db, budget, seed(budget_db, later, tenant, subject), f"caps-new-{tenant}", 1_000), Admitted)
    assert deployment_row(budget_db, "2027-06-05").allowance == 7_000_000_000
    assert principal_row(budget_db, "elsewhere", "someone", "2027-06-05").allowance == 3_000_000
    assert principal_row(budget_db, "acme", "paid-user", "2027-06-05").allowance == 60_000_000


def test_moving_an_account_to_paid_changes_its_row_today(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    now, day = noon(6), "2027-06-06"
    budget = make_budget(recorder, allowances=FILES, now=now)
    for tenant, subject in (("bolt", "u1"), ("bolt", "u2"), ("acme", "u1"), ("other", "u1")):
        assert isinstance(admit(budget_db, budget, seed(budget_db, now, tenant, subject), f"caps-move-{tenant}-{subject}", 1), Admitted)
    assert principal_row(budget_db, "bolt", "u1", day).allowance == TRIAL and principal_row(budget_db, "acme", "u1", day).allowance == PAID
    save(budget_db, body(paid_accounts=["bolt"]), now)
    assert principal_row(budget_db, "bolt", "u1", day).allowance == PAID     # every user of the account
    assert principal_row(budget_db, "bolt", "u2", day).allowance == PAID
    assert principal_row(budget_db, "acme", "u1", day).allowance == TRIAL    # taken off paid: back on the trial cap
    assert principal_row(budget_db, "other", "u1", day).allowance == TRIAL
    # Yesterday's rows are not today's: a save changes only today's.
    assert budget_db.execute("SELECT count(*) AS n FROM budget_scopes WHERE client_id = 'c1' AND kind = 'principal' "
                             "AND period <> :day AND allowance = :paid AND tenant_id = 'bolt'", {"day": day, "paid": PAID})[0].n == 0


def test_the_operator_steps_door_obeys_a_save_made_after_it_was_built(budget_db: BudgetDb) -> None:
    operator = Principal(client_id="c1", tenant_id="t1", subject_id="cli", kind=PrincipalKind.SERVICE, scopes=frozenset())
    now = noon(7)

    async def step(engine: Any) -> None:
        attempts = OperatorAttempts(SqlUnitOfWorkFactory(engine), operator, allowances=FILES, limit=usd(5_000_000),
                                    step="knowledge-load", clock=lambda: now)
        await attempts.admit(usd(400_000), model="embedding-test:embed-test")
        async with SqlUnitOfWorkFactory(engine)(OPS) as uow:
            await save_caps(uow, FILES, body(platform_day=400_000), client_id="c1", updated_by="u9", now=now)
        with pytest.raises(LimitReached) as stopped:
            await attempts.admit(usd(1), model="embedding-test:embed-test")
        assert stopped.value.reason is LimitReason.BUDGET
    budget_db.run(step)


def test_a_stale_save_is_refused_and_writes_nothing(budget_db: BudgetDb) -> None:
    now = noon(8)
    save(budget_db, body(), now)
    before = written(budget_db)
    for stale in (0, 2, 7):
        with pytest.raises(CapsConflict):
            save(budget_db, body(trial_day=9, revision=stale), now)
        assert written(budget_db) == before
    assert save(budget_db, body(trial_day=9, revision=1), now).revision == 2


@pytest.mark.parametrize("revision", [0, 1])
def test_two_concurrent_saves_from_one_revision_exactly_one_lands(budget_db: BudgetDb, revision: int) -> None:
    """The ratchet's barrier: both saves read the same revision and are inside their transactions before either writes."""
    now = noon(9)
    if revision:
        save(budget_db, body(), now)

    async def race(engine: Any) -> list[str]:
        units = SqlUnitOfWorkFactory(engine)
        barrier = asyncio.Barrier(2)

        async def one(trial: int) -> str:
            try:
                async with units(OPS) as uow:
                    seen = await read_caps(uow, "c1")
                    assert (0 if seen is None else seen.revision) == revision
                    await barrier.wait()
                    await save_caps(uow, FILES, body(trial_day=trial, revision=revision), client_id="c1", updated_by="u9", now=now)
                return f"saved {trial}"
            except CapsConflict:
                return "conflict"
        return await asyncio.gather(one(3_000_000), one(4_000_000))

    outcomes = budget_db.run(race)
    assert sorted(outcome == "conflict" for outcome in outcomes) == [False, True], outcomes
    [row] = budget_db.execute("SELECT revision, trial_day FROM budget_caps WHERE client_id = 'c1'")
    winner = int(next(outcome for outcome in outcomes if outcome != "conflict").split()[1])
    assert (row.revision, row.trial_day) == (revision + 1, winner)


def test_a_save_racing_a_days_first_admission_is_never_lost(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """An admission makes today's rows from the old caps and has not committed; the save waits for it at the deployment row,
    then its principal UPDATE sees the committed row. Both rows end on the saved caps (`caps.py`, lock order)."""
    now, day = noon(10), "2027-06-10"
    budget = make_budget(recorder, allowances=FILES, now=now)
    run = seed(budget_db, now, "elsewhere", "first")

    async def race(engine: Any) -> None:
        units = SqlUnitOfWorkFactory(engine)
        made, release = asyncio.Event(), asyncio.Event()

        async def admission() -> None:
            async with units(run.scope) as uow:
                decision = await budget.admit(uow, "caps-race", budget.scope_keys(run.identity), usd(1),
                                              ReservationPurpose.MAIN, fence=run.fence, segment_id=run.segment_id,
                                              role="main", model="anthropic:claude-opus-4-6")
                assert isinstance(decision, Admitted)
                made.set()
                await release.wait()

        save_pid: list[int] = []
        pid_known = asyncio.Event()

        async def saving() -> None:
            await made.wait()
            async with units(OPS) as uow:
                save_pid.append((await uow.session.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                pid_known.set()
                await save_caps(uow, FILES, body(platform_day=6_000_000_000, trial_day=3_000_000), client_id="c1",
                                updated_by="u9", now=now)

        async def waiting() -> None:   # the save's own backend is blocked on the admission's rows: then let the admission commit
            await pid_known.wait()     # (review round 1: only the save's pid, never another lane's wait on the shared server)
            for _ in range(200):
                async with engine.connect() as conn:
                    if (await conn.execute(text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND NOT granted"),
                                           {"pid": save_pid[0]})).scalar_one():
                        break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("the save never waited for the admission")
            release.set()

        await asyncio.gather(admission(), saving(), waiting())

    budget_db.run(race)
    assert deployment_row(budget_db, day).allowance == 6_000_000_000
    assert principal_row(budget_db, "elsewhere", "first", day).allowance == 3_000_000


@pytest.mark.parametrize(("change", "field"), [
    pytest.param({"platform_day": 0}, "platform_day", id="platform-zero"),
    pytest.param({"platform_day": -1}, "platform_day", id="platform-negative"),
    pytest.param({"platform_day": 2**63}, "platform_day", id="platform-past-bigint"),
    pytest.param({"platform_day": "5000"}, "platform_day", id="platform-string"),
    pytest.param({"platform_day": True}, "platform_day", id="platform-bool"),
    pytest.param({"platform_day": 1.5}, "platform_day", id="platform-fraction"),
    pytest.param({"platform_day": None}, "platform_day", id="platform-null-while-on"),
    pytest.param({"trial_day": 0}, "trial_day", id="trial-zero"),
    pytest.param({"trial_day": None}, "trial_day", id="trial-null-while-on"),
    pytest.param({"paid_day": 0}, "paid_day", id="paid-zero"),
    pytest.param({"paid_day": None}, "paid_accounts", id="accounts-without-a-paid-cap"),
    pytest.param({"paid_accounts": "acme"}, "paid_accounts", id="accounts-not-a-list"),
    pytest.param({"paid_accounts": ["  "]}, "paid_accounts", id="account-blank"),
    pytest.param({"paid_accounts": ["x" * 129]}, "paid_accounts", id="account-too-long"),
    pytest.param({"paid_accounts": ["*"]}, "paid_accounts", id="account-client-wide"),
    pytest.param({"paid_accounts": ["acme", "acme"]}, "paid_accounts", id="account-twice"),
    pytest.param({"paid_accounts": [1]}, "paid_accounts", id="account-not-text"),
    pytest.param({"revision": -1}, "revision", id="revision-negative"),
    pytest.param({"revision": "0"}, "revision", id="revision-string"),
    pytest.param({"revision": 2**31 - 1}, "revision", id="revision-past-the-integer-column"),   # review round 1: was a 500
    pytest.param({"revision": 2**63}, "revision", id="revision-huge"),
    pytest.param({"currency": "EUR"}, "currency", id="currency-cannot-change"),
])
def test_an_invalid_value_is_refused_naming_its_field_and_writes_nothing(budget_db: BudgetDb, change: dict[str, Any],
                                                                         field: str) -> None:
    before = written(budget_db)
    with pytest.raises(CapsInvalid) as refused:
        save(budget_db, body(**change), noon(11))
    assert refused.value.field == field and str(refused.value).startswith(field)
    assert written(budget_db) == before


def test_a_cap_for_a_scope_the_files_turn_off_is_refused(budget_db: BudgetDb) -> None:
    trial_only = PeriodAllowances(principal_day=usd(TRIAL))
    before = written(budget_db)
    with pytest.raises(CapsInvalid) as refused:
        save(budget_db, body(paid_day=None, paid_accounts=[]), noon(12), trial_only)
    assert refused.value.field == "platform_day" and written(budget_db) == before
    for missing in ("revision", "paid_accounts"):
        raw = body()
        del raw[missing]
        with pytest.raises(CapsInvalid) as refused:
            save(budget_db, raw, noon(12))
        assert refused.value.field == missing
    with pytest.raises(CapsInvalid) as refused:
        save(budget_db, ["not", "an", "object"], noon(12))
    assert written(budget_db) == before
    # The edges that are allowed: the BIGINT maximum, and a paid cap with no account on it yet.
    assert save(budget_db, body(platform_day=2**63 - 1, paid_accounts=[]), noon(12)).paid_accounts == ()


def test_a_save_never_touches_another_clients_caps_or_rows(budget_db: BudgetDb) -> None:
    """Review round 1: the save is the client's own; client c2's caps row and today's day rows stay exactly as they were."""
    now, day = noon(13), "2027-06-13"
    budget_db.execute(
        "INSERT INTO budget_caps (client_id, tenant_id, currency, platform_day, trial_day, paid_day, paid_accounts, revision, "
        "updated_by, updated_at) VALUES ('c2', '*', 'USD', 11, 12, 13, '[\"acme\"]', 4, 'someone', :now)", {"now": now})
    for tenant, kind, key in (("*", "deployment", "c2"), ("acme", "principal", principal_key("acme", "u1")),
                              ("other", "principal", principal_key("other", "u1"))):
        budget_db.execute(
            "INSERT INTO budget_scopes (client_id, tenant_id, kind, key, period, currency, allowance, settled, held, "
            "model_requests, tool_calls) VALUES ('c2', :tenant, :kind, :key, :day, 'USD', 7, 1, 2, 0, 0)",
            {"tenant": tenant, "kind": kind, "key": key, "day": day})

    def theirs() -> list[Any]:
        return [budget_db.execute("SELECT * FROM budget_caps WHERE client_id = 'c2'"),
                budget_db.execute("SELECT * FROM budget_scopes WHERE client_id = 'c2' ORDER BY kind, key, period")]
    before = theirs()
    save(budget_db, body(platform_day=9_000_000_000, trial_day=9_000_000, paid_accounts=["acme", "other"]), now)
    assert theirs() == before
    assert budget_db.execute("SELECT revision FROM budget_caps WHERE client_id = 'c1'")[0].revision == 1
    budget_db.execute("DELETE FROM budget_caps WHERE client_id = 'c2'")
    budget_db.execute("DELETE FROM budget_scopes WHERE client_id = 'c2'")

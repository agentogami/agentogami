"""Two self-tests of one person share that person's day room, and the brake is what decides it (production 2026-12-11).

Every case and judge run of a self-test is a root run of the person's own principal, so each of its model calls is admitted against
the same principal day row (`Budget.scope_keys`). The brake admits a call while `settled + held < allowance` on every row and then
holds the call's whole request bound; it never asks how many runs or self-tests there are. These tests prove, at the brake: two
runs admitting at once are admitted exactly as far as the room goes and no further, a refusal writes nothing (so asking again
after a release is safe), a released hold lets the next call in, and a refusal names the row that refused (`Refused.scope`,
recorded on `run.limit_reached` as `limit_scope`).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from budget_harness import NOW, make_budget, new_id

from agentogami.contracts import BudgetScopeKind, Cost, LimitReached, LimitReason, ReservationPurpose
from agentogami.kernel.budget import Admitted, PeriodAllowances, Refused
from agentogami.kernel.budget.scopes import principal_key

pytestmark = pytest.mark.postgres

DAY, BOUND = 2_000_000, 47_000      # an unpaid person's USD 2.00 day; one case or judge model call's bound, USD 0.047
SETTLED = 1_826_000                 # what production's person had settled that day before the self-test


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def _seed(db, subject, *, spend: int = 800_000):
    """A case run of the person `subject` (each test its own person, so its own day row)."""
    return db.seed_run(spend=spend, lease_expires_at=NOW + timedelta(seconds=30), active_since=NOW, subject_id=subject)


def _admit(db, budget, run, attempt_id, bound=BOUND):
    keys = budget.scope_keys(run.identity)
    return db.in_uow(lambda uow: budget.admit(uow, attempt_id, keys, usd(bound), ReservationPurpose.MAIN, fence=run.fence,
                                              segment_id=run.segment_id, role="main", model="anthropic:claude-opus-4-6"),
                     scope=run.scope)


def _row(db, subject):
    [row] = db.execute("SELECT allowance, held, settled FROM budget_scopes WHERE client_id = 'c1' AND kind = 'principal' "
                       "AND key = :key", {"key": principal_key("t1", subject)})
    return row


def _set_settled(db, subject, settled):
    db.execute("UPDATE budget_scopes SET settled = :s WHERE kind = 'principal' AND key = :key",
               {"s": settled, "key": principal_key("t1", subject)})


def _brake(recorder):
    return make_budget(recorder, allowances=PeriodAllowances(principal_day=usd(DAY)))


def test_two_self_tests_of_one_person_admitting_at_once_never_take_more_than_the_room(budget_db, recorder):
    """Attack: two self-tests' runs of the same person ask for calls at the same moment on a nearly used day. The brake admits
    exactly the calls the room takes (each while settled + held is below the allowance), whatever the interleaving; every other
    call is refused and wrote nothing; the room is never exceeded by more than the one call admitted last. Plant: a check
    outside the row lock (both runs admitted past the room)."""
    budget = _brake(recorder)
    person = new_id("person")
    first, second = _seed(budget_db, person), _seed(budget_db, person)
    warm = new_id("warm")
    assert isinstance(_admit(budget_db, budget, first, warm), Admitted)   # makes today's row
    budget_db.in_uow(lambda uow: budget.settle(uow, warm, usd(0), final=True), scope=first.scope)
    _set_settled(budget_db, person, SETTLED)
    attempts = [(run, new_id(name)) for index in range(6) for run, name in ((first, "a"), (second, "b"))]
    with ThreadPoolExecutor(max_workers=6) as pool:
        decisions = list(pool.map(lambda item: _admit(budget_db, budget, *item), attempts))
    admitted = [decision for decision in decisions if isinstance(decision, Admitted)]
    refused = [decision for decision in decisions if isinstance(decision, Refused)]
    room = DAY - SETTLED
    assert len(admitted) == -(-room // BOUND), 'admitted while settled + held stayed below the allowance, and no further'
    assert all(item == Refused(LimitReason.BUDGET, BudgetScopeKind.PRINCIPAL) for item in refused) and refused
    row = _row(budget_db, person)
    assert row.held == len(admitted) * BOUND and row.settled == SETTLED and row.held + row.settled < DAY + BOUND
    held = budget_db.execute("SELECT attempt_id FROM reservations WHERE run_id IN (:a, :b) AND status = 'held'",
                             {"a": first.run_id, "b": second.run_id})
    assert len(held) == len(admitted), 'a refused call wrote no reservation'


def test_a_refusal_writes_nothing_and_a_released_hold_lets_the_same_call_in(budget_db, recorder):
    """A call refused because another run's call holds the last room wrote nothing (no reservation, the rows as they were), so
    asking again is safe; once the other call settles at its actual cost, the same call is admitted. A refusal by the person's
    row names it, and the run's stop carries it (`LimitReached.scope`). Plant: a refusal that keeps a reservation or a held
    amount (asking again would hold twice)."""
    budget = _brake(recorder)
    person = new_id("person")
    holder, waiter = _seed(budget_db, person), _seed(budget_db, person)
    warm, first, second = new_id("warm"), new_id("wait"), new_id("wait")
    assert isinstance(_admit(budget_db, budget, holder, warm), Admitted)
    _set_settled(budget_db, person, DAY - BOUND)
    before = budget_db.execute("SELECT * FROM budget_scopes ORDER BY kind, key")
    refused = _admit(budget_db, budget, waiter, first)
    assert refused == Refused(LimitReason.BUDGET, BudgetScopeKind.PRINCIPAL)
    stop = refused.stop()
    assert isinstance(stop, LimitReached) and (stop.reason, stop.scope) == (LimitReason.BUDGET, BudgetScopeKind.PRINCIPAL)
    assert budget_db.execute("SELECT * FROM budget_scopes ORDER BY kind, key") == before
    assert not budget_db.execute("SELECT 1 FROM reservations WHERE attempt_id = :a", {"a": first})
    budget_db.in_uow(lambda uow: budget.settle(uow, warm, usd(500), final=True), scope=holder.scope)
    assert isinstance(_admit(budget_db, budget, waiter, second), Admitted), 'the released hold lets the call in'


def test_a_run_stopped_by_its_own_allowance_names_its_own_row(budget_db, recorder):
    """The refusing row is named structurally: a run whose own allowance is used is refused by its root-run row, not by the
    person's day (which has room). Plant: name every budget refusal as the person's day."""
    budget = _brake(recorder)
    run = _seed(budget_db, new_id("person"), spend=BOUND)
    assert isinstance(_admit(budget_db, budget, run, new_id("own")), Admitted)
    assert _admit(budget_db, budget, run, new_id("own")) == Refused(LimitReason.BUDGET, BudgetScopeKind.ROOT_RUN)

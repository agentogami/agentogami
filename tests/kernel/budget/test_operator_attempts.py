"""A2-07, a model request of an operator step that is not a run (`agentogami knowledge load`'s re-embedding) is an
admitted, recorded attempt under the operator's budget scope (design I2: "every model request is admitted and recorded
before it is sent"; section 9.3).

`OperatorAttempts` is the budget component's door for such a step. It admits each request through `Budget.admit`, the one
brake the runs use: the attempt is a `reservations` row holding its bound before the request is sent, on the deployment's and
the operator principal's day rows and on a root-run row of its own for the step, which carries the step's cap; it settles with
the usage the route reports, or keeps its hold when the usage is unknown. A refusal writes nothing. The step has no
run, so it queues no event; the reservation is its record. Every test works on a UTC day of its own.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from budget_harness import BudgetDb, RecordingEmit, make_budget

from agentogami.contracts import Cost, LimitReached, LimitReason, Principal, PrincipalKind, ReservationPurpose
from agentogami.kernel.budget import Admitted, PeriodAllowances
from agentogami.kernel.budget.operator import OperatorAttempts
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres

OPERATOR = Principal(client_id="c1", tenant_id="t1", subject_id="cli", kind=PrincipalKind.SERVICE, scopes=frozenset())


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def noon(day: int) -> datetime:
    return datetime(2027, 4, day, 12, 0, tzinfo=timezone.utc)


def attempts_for(engine: Any, day: int, *, deployment: int = 9_000_000, limit: int = 5_000_000) -> OperatorAttempts:
    """One operator step (one `OperatorAttempts`, so one root-run row) with its day allowances, on the budget's engine."""
    allowances = PeriodAllowances(deployment_day=usd(deployment), principal_day=usd(9_000_000))
    return OperatorAttempts(SqlUnitOfWorkFactory(engine), OPERATOR, allowances=allowances, limit=usd(limit),
                            step="knowledge-load", clock=lambda: noon(day))


def rows(db: BudgetDb, attempt_id: str) -> dict[str, Any]:
    """The attempt's reservation and the scope rows it recorded, by kind."""
    [reservation] = db.execute("SELECT * FROM reservations WHERE attempt_id = :id", {"id": attempt_id})
    scopes = {}
    for key in reservation.scopes:
        [row] = db.execute("SELECT held, settled, allowance FROM budget_scopes WHERE client_id = 'c1' AND kind = :kind "
                           "AND key = :key AND period = :period", key)
        scopes[key["kind"]] = row
    return {"reservation": reservation, "scopes": scopes}


def test_an_operator_attempt_is_recorded_before_the_request_and_settled_with_its_usage(budget_db: BudgetDb) -> None:
    async def admit(engine):
        return await attempts_for(engine, 1).admit(usd(400_000), model="embedding-test:embed-test")
    attempt = budget_db.run(admit)
    held = rows(budget_db, attempt)
    reservation = held["reservation"]
    assert (reservation.status, reservation.held, reservation.actual, reservation.bound) == ("held", 400_000, None, 400_000)
    assert (reservation.purpose, reservation.role, reservation.model) == ("main", "embedding", "embedding-test:embed-test")
    assert (reservation.client_id, reservation.tenant_id) == ("c1", "t1")
    assert reservation.run_id == reservation.root_run_id and reservation.run_id.startswith("operator:knowledge-load:")
    assert sorted(held["scopes"]) == ["deployment", "principal", "root_run"], "the deployment day, the operator's day, the step's own"
    assert {kind: row.held for kind, row in held["scopes"].items()} == {"deployment": 400_000, "principal": 400_000, "root_run": 400_000}
    assert held["scopes"]["root_run"].allowance == 5_000_000 and held["scopes"]["deployment"].allowance == 9_000_000

    async def settle(engine):
        await attempts_for(engine, 1).settle(attempt, usd(120), usage={"input_tokens": 6, "output_tokens": 0})
    budget_db.run(settle)
    settled = rows(budget_db, attempt)
    assert (settled["reservation"].status, settled["reservation"].held, settled["reservation"].actual) == ("settled", 0, 120)
    assert {kind: (row.held, row.settled) for kind, row in settled["scopes"].items()} == {
        "deployment": (0, 120), "principal": (0, 120), "root_run": (0, 120)}


def test_an_unknown_usage_attempt_keeps_its_hold(budget_db: BudgetDb) -> None:
    async def go(engine):
        operator = attempts_for(engine, 2)
        attempt = await operator.admit(usd(400_000), model="embed")
        await operator.settle(attempt, None)
        return attempt
    kept = rows(budget_db, budget_db.run(go))
    assert (kept["reservation"].status, kept["reservation"].held, kept["reservation"].actual) == ("held", 400_000, None)
    assert kept["scopes"]["deployment"].held == 400_000


def test_an_operator_attempt_is_refused_when_the_deployments_day_is_spent_and_writes_nothing(
        budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """The re-embedding counts against the deployment's day like a run's request: a day a run has used up refuses it."""
    now = noon(3)
    allowances = PeriodAllowances(deployment_day=usd(1_000_000), principal_day=usd(9_000_000))
    budget = make_budget(recorder, allowances=allowances, now=now)
    other = budget_db.seed_run(tenant_id="t2", subject_id="u-busy", lease_expires_at=datetime(2027, 4, 3, 12, 5, tzinfo=timezone.utc),
                               active_since=now)
    keys = budget.scope_keys(other.identity)
    assert isinstance(budget_db.in_uow(lambda uow: budget.admit(
        uow, "attempt-op-busy", keys, usd(1_000_000), ReservationPurpose.MAIN, fence=other.fence, segment_id=other.segment_id,
        role="main", model="m"), scope=other.scope), Admitted)
    before = budget_db.execute("SELECT count(*) AS n FROM reservations WHERE role = 'embedding'")[0].n

    async def go(engine):
        with pytest.raises(LimitReached) as refused:
            await attempts_for(engine, 3, deployment=1_000_000).admit(usd(1_000), model="embed")
        return refused.value.reason
    assert budget_db.run(go) is LimitReason.BUDGET
    assert budget_db.execute("SELECT count(*) AS n FROM reservations WHERE role = 'embedding'")[0].n == before


def test_a_step_stops_at_its_own_cap(budget_db: BudgetDb) -> None:
    """The step's root-run row carries its cap (the agent's own per-run cap): the brake admits while settled + held is under
    it, so the request that reaches it is the last."""
    async def go(engine):
        operator = attempts_for(engine, 4, limit=1_000)
        first = await operator.admit(usd(1_500), model="embed")
        with pytest.raises(LimitReached) as refused:
            await operator.admit(usd(1), model="embed")
        return first, refused.value.reason
    first, reason = budget_db.run(go)
    assert first and reason is LimitReason.BUDGET

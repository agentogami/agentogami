"""T02.64 wiring: the gateway admits each attempt against the scope keys the budget names for the run
(work item 02.64; gateway-budget.md section 4 `budget.admit`, section 2 L18 and L22; design section 9.1
L909-921, section 7.2 step 2).

Before this wiring `GovernedModel._admit` passed the root-run key alone, so any configured deployment or
principal allowance made every admission fail with `ValueError: the principal scope is configured ...`
(fail closed, nothing sent). Now `_admit` asks `Budget.scope_keys(identity)` for every attempt:

- `test_gateway_admits_every_attempt_against_the_runs_scope_keys`: with day allowances configured, the
  reservation records the deployment, principal and root-run keys in lock order and settlement moves all
  three rows; a principal allowance that is spent refuses the next attempt with `limit_reached(budget)`,
  and nothing is sent.
- `test_gateway_asks_scope_keys_again_for_each_attempt`: the keys are never cached on the model or the run:
  a run that spans midnight charges the new day's rows from its first attempt after it.

Each test works on a UTC day of its own, because a deployment's row of a day is shared by every run of the
client in that day. The budget's clock is a fake one: no test sleeps.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from gateway_harness import BOUND, WIRES, BudgetDb, gateway, run_deps
from budget_harness import RecordingEmit, fence_check, make_budget
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import Cost, LimitReached, LimitReason
from agentogami.kernel.budget import Budget, PeriodAllowances
from agentogami.kernel.budget.scopes import principal_key
from agentogami.kernel.gateway import Wire
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import Text

pytestmark = pytest.mark.postgres

ANSWER_COST = 120 * 2 + 30 * 5  # the stub prices in the harness: 2 per input token, 5 per output token


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def utc(day: int, hour: int = 12, minute: int = 0, second: int = 0) -> datetime:
    """A UTC instant of 2026-12-`day`."""
    return datetime(2026, 12, day, hour, minute, second, tzinfo=timezone.utc)


def keys_of(reservation: dict[str, Any]) -> list[tuple[str, str, str]]:
    """The scope keys a reservation row records, as (kind, key, period) in the order recorded."""
    return [(key["kind"], key["key"], key["period"]) for key in reservation["scopes"]]


@pytest.mark.parametrize("wire", WIRES)
def test_gateway_admits_every_attempt_against_the_runs_scope_keys(gateway_db: BudgetDb, wire: Wire) -> None:
    """With the deployment's and the principal's day allowances configured, the gateway admits each attempt
    against the keys `Budget.scope_keys` names (the deployment's day row, the principal's day row, the
    root-run row, in lock order), the reservation records them, and settlement moves exactly those rows.
    The principal's day allowance is exactly one answer's cost (120 in, 30 out: 390 micro-units) while the
    deployment's day and the run's allowance are far off: the first attempt is admitted and spends it, and
    the second is refused by the principal row alone, `limit_reached(budget)`, with nothing sent and
    nothing written."""
    now = utc(11 if wire == "anthropic" else 12)
    day = now.strftime("%Y-%m-%d")
    budget = make_budget(
        RecordingEmit(), allowances=PeriodAllowances(deployment_day=usd(9_000_000), principal_day=usd(ANSWER_COST)), now=now
    )
    run = gateway_db.seed_run(lease_expires_at=now + timedelta(seconds=30), active_since=now)

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(
            wire, [Text("hello", input_tokens=120, output_tokens=30), Text("never sent")], SqlUnitOfWorkFactory(engine),
            budget=budget,
        )
        await gw.agent.run("hi", deps=run_deps(run))
        with pytest.raises(LimitReached) as caught:
            await gw.agent.run("again", deps=run_deps(run))
        return gw, caught.value

    gw, refusal = gateway_db.run(go)
    assert refusal.reason is LimitReason.BUDGET

    [reservation] = gateway_db.reservations(run)
    assert keys_of(reservation) == [
        ("deployment", "c1", day), ("principal", principal_key("t1", "u1"), day), ("root_run", run.run_id, "run"),
    ]
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("settled", 0, ANSWER_COST)
    spent = {"settled": ANSWER_COST, "held": 0, "model_requests": 1, "tool_calls": 0}
    assert gateway_db.scope_row("deployment", "c1", day) == spent
    assert gateway_db.scope_row("principal", principal_key("t1", "u1"), day) == spent
    assert gateway_db.root_row(run) == spent

    assert len(gw.transport.requests) == 1, "the refused attempt sent nothing"
    assert gw.transport.check([reservation["attempt_id"]]) == []
    assert [event["type"] for event in gateway_db.events(run)] == ["attempt.admitted", "attempt.settled"]
    assert BOUND.amount > ANSWER_COST, "the refusal is the brake on settled + held, not the bound"


@pytest.mark.parametrize("wire", WIRES)
def test_gateway_asks_scope_keys_again_for_each_attempt(gateway_db: BudgetDb, wire: Wire) -> None:
    """The keys are asked of the budget for every attempt, never cached on the model or the run (design
    section 9.1: a day scope is the UTC day of the admission). One governed model serves a run that spans
    midnight: its first attempt, at 23:59:50, is admitted against the first day's rows; its second, at
    00:00:10, against the new day's, which the new day's first admission makes. Each settles on the day it
    was admitted in, and the run's own row takes both."""
    first_day = 13 if wire == "anthropic" else 15
    before, after = utc(first_day, 23, 59, 50), utc(first_day + 1, 0, 0, 10)
    clock = {"now": before}
    budget = Budget(
        emit=RecordingEmit(), fence=fence_check, clock=lambda: clock["now"],
        allowances=PeriodAllowances(deployment_day=usd(9_000_000), principal_day=usd(9_000_000)),
    )
    run = gateway_db.seed_run(lease_expires_at=before + timedelta(minutes=10), active_since=before)

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Text("first"), Text("second")], SqlUnitOfWorkFactory(engine), budget=budget)
        await gw.agent.run("hi", deps=run_deps(run))
        clock["now"] = after
        await gw.agent.run("again", deps=run_deps(run))
        return gw

    gw = gateway_db.run(go)
    days = (before.strftime("%Y-%m-%d"), after.strftime("%Y-%m-%d"))
    assert days[0] != days[1]
    first, second = gateway_db.reservations(run)
    for reservation, day in ((first, days[0]), (second, days[1])):
        assert keys_of(reservation) == [
            ("deployment", "c1", day), ("principal", principal_key("t1", "u1"), day), ("root_run", run.run_id, "run"),
        ]
        assert (reservation["status"], reservation["held"], reservation["actual"]) == ("settled", 0, 100 * 2 + 20 * 5)
    each_day = {"settled": 300, "held": 0, "model_requests": 1, "tool_calls": 0}
    for day in days:
        assert gateway_db.scope_row("deployment", "c1", day) == each_day
        assert gateway_db.scope_row("principal", principal_key("t1", "u1"), day) == each_day
    assert gateway_db.root_row(run) == {"settled": 600, "held": 0, "model_requests": 2, "tool_calls": 0}
    assert gw.transport.check([first["attempt_id"], second["attempt_id"]]) == []

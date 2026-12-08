"""Review MINOR-4 of reference run 9's hang fix (root decision 2026-10-22): a model request's admission that meets a busy
lock is retried as a whole new admission, never failed.

The admission unit takes the client's policy lock (the host's admission guard: `TaskControls.admission_guard`,
`current_revision`), now bounded by 's 2 s (`kernel.state.advisory.LockBusy`). A refused unit committed nothing,
so the gateway admits again with a NEW attempt id (I7; design 7.2 step 6), at most REFERENCE-PARAMETERS
"retries / provider" (3, backoff 2.0 s x2.0, jitter uniform(0, 0.5 delay)); past them, or once the run is stopping,
`StateUnavailable(commit_unknown=False)`: the run is interrupted and the scanner recovers it.
"""
from __future__ import annotations

from typing import Any

import pytest
from budget_harness import RecordingEmit, make_budget
from gateway_harness import BudgetDb, gateway, run_deps
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import Cancelled, LimitReached, StateUnavailable
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import Text
from agentogami.testing.lock_busy import policy_lock_held


def _guarded(engine: AsyncEngine, held: list[int]):
    """A budget whose admission guard takes the client's policy lock (as `TaskControls.admission_guard` does) while
    another connection holds it EXCLUSIVE for the first `held[0]` admissions."""
    budget = make_budget(RecordingEmit())
    tries: list[int] = []

    async def guard(uow, run):
        tries.append(1)
        if len(tries) <= held[0]:
            async with policy_lock_held(engine, uow.scope.client_id):
                await current_revision(uow)
        else:
            await current_revision(uow)

    budget._admission_guard = guard
    return budget, tries


def test_a_busy_admission_is_retried_as_a_new_attempt_and_the_request_goes_on(gateway_db: BudgetDb) -> None:
    """The first admission meets a held policy lock: nothing is written for it, the gateway waits its backoff and
    admits again with a new attempt id, and the request is sent once under that one. Plant: no retry (the code
    before this fix): the busy refusal fails the run."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        budget, tries = _guarded(engine, [1])
        gw = gateway("anthropic", [Text("hello", input_tokens=10, output_tokens=5)], SqlUnitOfWorkFactory(engine),
                     budget=budget)
        result = await gw.agent.run("hi", deps=run_deps(run))
        return gw, result, tries

    gw, result, tries = gateway_db.run(go)
    assert result.output == "hello"
    assert len(tries) == 2
    assert len(gw.waits) == 1 and 2.0 <= gw.waits[0] <= 3.0, gw.waits
    [request] = gw.transport.requests
    [reservation] = gateway_db.reservations(run)
    assert request.attempt_ids == (reservation["attempt_id"],)


def test_a_busy_admission_past_its_retries_interrupts_the_run_and_sends_nothing(gateway_db: BudgetDb) -> None:
    """Every admission meets the held lock: three retries (2, 4 and 8 s, each with up to half again of jitter), then
    `StateUnavailable(commit_unknown=False)`, never the raw store error; nothing admitted, nothing sent."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        budget, tries = _guarded(engine, [99])
        gw = gateway("anthropic", [Text("never sent")], SqlUnitOfWorkFactory(engine), budget=budget)
        with pytest.raises(StateUnavailable) as caught:
            await gw.agent.run("hi", deps=run_deps(run))
        return gw, caught.value, tries

    gw, raised, tries = gateway_db.run(go)
    assert raised.commit_unknown is False
    assert len(tries) == 4
    assert len(gw.waits) == 3 and all(base <= wait <= base * 1.5 for wait, base in zip(gw.waits, (2.0, 4.0, 8.0))), gw.waits
    assert gw.transport.requests == [] and gateway_db.reservations(run) == []


@pytest.mark.parametrize(("reason", "outcome"), [("cancelled", Cancelled), ("deadline", LimitReached)])
def test_a_busy_admission_of_a_stopping_run_ends_with_the_stops_own_outcome(gateway_db: BudgetDb, reason: str,
                                                                              outcome: type) -> None:
    """The run's stop signal is set (a cancel or a limit elsewhere): the busy admission is not retried and the request
    ends with that stop's own outcome (Cancelled, or LimitReached with its reason), as every other admission of a
    stopping run does, never `StateUnavailable` (which interrupts the run for recovery); nothing is sent (re-look M-3,
    ). Plant: the stop answered StateUnavailable."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        budget, tries = _guarded(engine, [99])
        gw = gateway("anthropic", [Text("never sent")], SqlUnitOfWorkFactory(engine), budget=budget)
        deps = run_deps(run)
        deps.stop.set(reason)
        with pytest.raises(outcome) as caught:
            await gw.agent.run("hi", deps=deps)
        return gw, caught.value, tries

    gw, raised, tries = gateway_db.run(go)
    assert len(tries) == 1 and gw.waits == []
    assert not isinstance(raised, LimitReached) or raised.reason.value == reason
    assert gw.transport.requests == []

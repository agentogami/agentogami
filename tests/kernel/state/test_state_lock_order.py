"""T02.11: the lock-order rule (work item 02.11; state-events.md section 4 "Rules"; design section 9.1
"Lock order" and section 7.8 L758).

Inside any transaction: the `runs` row (the fence), then the `budget_scopes` rows in design section
9.1 order, then `event_sequences`, always last, because the unit of work flushes events in
`before_commit`. The rule is `agentogami.kernel.state.lock_order`; the concurrency test takes all
three locks the way budget and events will, through 02.10's unit of work and engine, and 50
transactions over shared rows all commit with none deadlocked.
"""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import BudgetScopeKey, BudgetScopeKind, Scope
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.lock_order import LOCK_ORDER, SCOPE_KIND_ORDER, scope_lock_key

SCOPE = Scope(client_id="c1", tenant_id="t1")
TRANSACTIONS = 50
RUNS = 4
PRINCIPALS = ("u1", "u2")
DAY = "2026-10-12"


def test_lock_order_rule_is_run_requests_then_runs_then_budget_scopes_in_section_9_1_order_then_event_sequences() -> None:
    """The rule is written once: a start's request key (02.30), the fence, the budget rows, the event
    counter. The scopes go deployment, principal, root run, child run (design section 9.1), which is not
    alphabetical order (`child_run` sorts first); within a kind, by key and then period, so every
    transaction sorts the same rows to the same sequence whatever order it came to them in."""
    assert LOCK_ORDER == ("run_requests", "runs", "budget_scopes", "event_sequences")
    assert [kind.value for kind in SCOPE_KIND_ORDER] == ["deployment", "principal", "root_run", "child_run"]
    assert set(SCOPE_KIND_ORDER) == set(BudgetScopeKind), "a new scope kind needs a place in the lock order"
    in_order = [
        BudgetScopeKey(kind=BudgetScopeKind.DEPLOYMENT, key="c1", period="2026-10-12"),
        BudgetScopeKey(kind=BudgetScopeKind.DEPLOYMENT, key="c1", period="2026-10-13"),
        BudgetScopeKey(kind=BudgetScopeKind.PRINCIPAL, key="u1", period="2026-10-12"),
        BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key="run-1", period="run"),
        BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key="run-2", period="run"),
        BudgetScopeKey(kind=BudgetScopeKind.CHILD_RUN, key="run-1.1", period="run"),
    ]
    for seed in range(5):
        shuffled = random.Random(seed).sample(in_order, k=len(in_order))
        assert sorted(shuffled, key=scope_lock_key) == in_order


def _seed(state_db: Any) -> tuple[list[str], str]:
    """Runs with their event counters, and the budget rows they share: one deployment row, two principal
    rows and a root-run row per run. Returns the run ids and the deployment key."""
    run_ids = []
    for _ in range(RUNS):
        row = state_db.run_row()
        state_db.insert(tables.runs, row)
        state_db.insert(tables.event_sequences, {"client_id": "c1", "tenant_id": "t1", "run_id": row["run_id"], "last_seq": 0})
        run_ids.append(row["run_id"])
    deployment = state_db.new_id("deployment")
    scopes = [(BudgetScopeKind.DEPLOYMENT, deployment, DAY), *((BudgetScopeKind.PRINCIPAL, p, DAY) for p in PRINCIPALS),
              *((BudgetScopeKind.ROOT_RUN, run_id, "run") for run_id in run_ids)]
    for kind, key, period in scopes:
        state_db.insert(tables.budget_scopes, {
            "client_id": "c1", "tenant_id": "t1", "kind": kind.value, "key": key, "period": period, "currency": "USD",
            "allowance": 10**12, "settled": 0, "held": 0, "max_model_requests": None, "max_tool_calls": None,
            "model_requests": 0, "tool_calls": 0,
        })
    return run_ids, deployment


@pytest.mark.postgres
def test_lock_order_no_deadlock_fence_budget_emit(state_db: Any) -> None:
    """50 concurrent transactions over 4 runs, 2 principals and one deployment row, each taking all
    three locks in the rule's order: the `runs` row FOR UPDATE, then its scope rows (the deployment, a
    principal and its run, handed over in a shuffled order and sorted by the rule), each held by a
    counter update, then the event counter's `UPDATE ... RETURNING` in a `before_commit` hook, which
    runs last. All 50 commit and none deadlocks; no hold, no sequence number and no event is lost."""
    run_ids, deployment = _seed(state_db)

    def plan(i: int) -> tuple[str, str]:
        """The run and the principal of transaction `i`: every run meets both principals, and the
        transactions of different runs share the principal and deployment rows."""
        return run_ids[i % RUNS], PRINCIPALS[(i // RUNS) % 2]

    async def transaction(factory: SqlUnitOfWorkFactory, i: int) -> None:
        run_id, principal = plan(i)
        wanted = [
            BudgetScopeKey(kind=BudgetScopeKind.DEPLOYMENT, key=deployment, period=DAY),
            BudgetScopeKey(kind=BudgetScopeKind.PRINCIPAL, key=principal, period=DAY),
            BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=run_id, period="run"),
        ]
        random.Random(i).shuffle(wanted)  # the caller reaches its scopes in any order; the rule orders them
        async with factory(SCOPE) as uow:
            session = uow.session
            await session.execute(text("SELECT generation FROM runs WHERE run_id = :r FOR UPDATE"), {"r": run_id})
            for scope in sorted(wanted, key=scope_lock_key):
                await session.execute(
                    text("UPDATE budget_scopes SET held = held + 1 "
                         "WHERE client_id = 'c1' AND kind = :kind AND key = :key AND period = :period"),
                    {"kind": scope.kind.value, "key": scope.key, "period": scope.period},
                )
                # Hold what it has for a moment before it asks for the next: this is where two
                # transactions that ask in opposite orders would each wait on the other.
                await session.execute(text("SELECT pg_sleep(0.001)"))

            async def emit() -> None:
                seq = (await session.execute(
                    text("UPDATE event_sequences SET last_seq = last_seq + 1 WHERE run_id = :r RETURNING last_seq"),
                    {"r": run_id},
                )).scalar_one()
                await session.execute(insert(tables.outbox_events).values(
                    client_id="c1", tenant_id="t1", event_id=f"event-{i}", schema_version=1, seq=seq,
                    ts=datetime.now(timezone.utc), type="attempt.admitted", session_id="session-1", run_id=run_id,
                    segment_id=None, root_run_id=run_id, parent_run_id=None, op_id=None, attempt_id=f"attempt-{i}",
                    payload={"i": i},
                ))

            uow.before_commit(emit)

    async def go(engine: AsyncEngine) -> list[BaseException | None]:
        factory = SqlUnitOfWorkFactory(engine)
        return await asyncio.wait_for(
            asyncio.gather(*(transaction(factory, i) for i in range(TRANSACTIONS)), return_exceptions=True), timeout=60
        )

    failures = [outcome for outcome in state_db.run(go) if outcome is not None]
    assert failures == []  # a deadlock would show here as `DeadlockDetected` (SQLSTATE 40P01)

    per_run = Counter(plan(i)[0] for i in range(TRANSACTIONS))
    per_principal = Counter(plan(i)[1] for i in range(TRANSACTIONS))
    for run_id, count in sorted(per_run.items()):
        seqs = [seq for (seq,) in state_db.execute("SELECT seq FROM outbox_events WHERE run_id = :r ORDER BY seq", {"r": run_id})]
        assert seqs == list(range(1, count + 1)), run_id  # contiguous: no gap, no repeat
        assert state_db.execute("SELECT last_seq FROM event_sequences WHERE run_id = :r", {"r": run_id}) == [(count,)]
    held = {(kind, key): n for kind, key, n in state_db.execute(
        "SELECT kind, key, held FROM budget_scopes WHERE key = ANY(:keys)", {"keys": [deployment, *PRINCIPALS, *run_ids]}
    )}
    assert held[("deployment", deployment)] == TRANSACTIONS
    assert {p: held[("principal", p)] for p in PRINCIPALS} == per_principal
    assert {run_id: held[("root_run", run_id)] for run_id in run_ids} == per_run

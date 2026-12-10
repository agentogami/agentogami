"""The brake's settlement observer. The host's charge runs AFTER the settling unit has
committed (never inside it), once per attempt that settled for a real cost, with what the settlement recorded; and nothing runs when
the host set nothing, when the settlement rolled back, when it was a repeat, when the cost is zero or when usage is unknown.

Contract-first and attack-asserting: the observer sees the committed row (read on another connection), a rolled-back settlement calls
nobody, a second settle of the same attempt calls nobody, and an observer that raises leaves the settlement committed (the host's
sweep finds the attempt again).
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import text
from budget_harness import BudgetDb, SeededRun, make_budget, RecordingEmit

from agentogami.contracts import Cost, ReservationPurpose
from agentogami.kernel.budget import Admitted, PeriodAllowances
from agentogami.kernel.budget.hooks import SettledAttempt, StartRefused

pytestmark = pytest.mark.postgres


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


def admitted(db: BudgetDb, budget: Any, run: SeededRun, attempt_id: str, model: str = "claude-opus-4-6") -> None:
    keys = budget.scope_keys(run.identity)
    result = db.in_uow(lambda uow: budget.admit(uow, attempt_id, keys, usd(1_000_000), ReservationPurpose.MAIN, fence=run.fence,
                                                segment_id=run.segment_id, role="main", model=model), scope=run.scope)
    assert isinstance(result, Admitted)


def new_budget(recorder: RecordingEmit) -> Any:
    return make_budget(recorder, allowances=PeriodAllowances())


def test_nothing_is_called_when_the_host_set_nothing(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    budget = new_budget(recorder)
    assert budget._settlement_observer is None and budget._start_gate is None and budget._usage_observer is None, (
        "billing off: the seams are empty")
    run = budget_db.seed_run()
    admitted(budget_db, budget, run, "hook-none")
    assert budget_db.in_uow(lambda uow: budget.settle(uow, "hook-none", usd(1_000)), scope=run.scope).actual == usd(1_000)


def test_the_observer_runs_after_the_commit_with_what_the_settlement_recorded(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    budget, seen = new_budget(recorder), []

    async def observer(attempt: SettledAttempt) -> None:
        # a connection of its own: the row must already be committed to be seen from here
        engine = budget_db.schema.engine()
        try:
            async with engine.connect() as conn:
                row = (await conn.execute(text("SELECT status, actual FROM reservations WHERE attempt_id = :a"),
                                          {"a": attempt.attempt_id})).one()
        finally:
            await engine.dispose()
        seen.append((attempt, row.status, row.actual))

    budget._settlement_observer = observer
    run = budget_db.seed_run(tenant_id="acme", subject_id="u7")
    admitted(budget_db, budget, run, "hook-ok")
    usage = {"input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 1000, "cache_write_tokens": 100}
    budget_db.in_uow(lambda uow: budget.settle(uow, "hook-ok", usd(4_321), usage=usage), scope=run.scope)
    [(attempt, status, actual)] = seen
    assert (status, actual) == ("settled", 4_321), "the observer saw a committed settlement"
    assert attempt == SettledAttempt(attempt_id="hook-ok", client_id="c1", tenant_id="acme", run_id=run.run_id, purpose="main",
                                     model="claude-opus-4-6", currency="USD", actual=4_321, usage=usage, role="main")


def test_a_rolled_back_settlement_a_repeat_a_zero_cost_and_an_unknown_usage_call_nobody(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    budget, seen = new_budget(recorder), []

    async def observer(attempt: SettledAttempt) -> None:
        seen.append(attempt.attempt_id)

    budget._settlement_observer = observer
    run = budget_db.seed_run()
    for name in ("hook-rb", "hook-twice", "hook-zero", "hook-unknown"):
        admitted(budget_db, budget, run, name)

    async def settle_then_fail(uow: Any) -> None:
        await budget.settle(uow, "hook-rb", usd(900))
        raise RuntimeError("the unit fails after settling")

    with pytest.raises(RuntimeError):
        budget_db.in_uow(settle_then_fail, scope=run.scope)
    assert seen == [], "a rolled-back settlement charges nobody"
    budget_db.in_uow(lambda uow: budget.settle(uow, "hook-twice", usd(700)), scope=run.scope)
    budget_db.in_uow(lambda uow: budget.settle(uow, "hook-twice", usd(700)), scope=run.scope)
    budget_db.in_uow(lambda uow: budget.settle(uow, "hook-zero", usd(0)), scope=run.scope)
    budget_db.in_uow(lambda uow: budget.settle(uow, "hook-unknown", None), scope=run.scope)
    assert seen == ["hook-twice"], "once per attempt, only for a real cost"


def test_an_observer_that_raises_leaves_the_settlement_committed_for_the_sweep(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    budget = new_budget(recorder)

    async def observer(attempt: SettledAttempt) -> None:
        raise ConnectionError("billing is down")

    budget._settlement_observer = observer
    run = budget_db.seed_run()
    admitted(budget_db, budget, run, "hook-down")
    budget_db.in_uow(lambda uow: budget.settle(uow, "hook-down", usd(2_000)), scope=run.scope)
    [row] = budget_db.execute("SELECT status, actual FROM reservations WHERE attempt_id = 'hook-down'")
    assert (row.status, row.actual) == ("settled", 2_000)


def test_the_usage_observer_sees_every_settlement_a_zero_cost_one_too_but_never_a_rollback_a_repeat_or_unknown_usage(
        budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """The usage rollups' seam: an attempt on the tenant's own key or a local server settles at zero and is still usage, so it reaches
    the usage observer (and never billing's); a rolled-back settlement, a repeat and an unknown usage reach neither."""
    budget, used, charged = new_budget(recorder), [], []

    async def usage(attempt: SettledAttempt) -> None:
        used.append((attempt.attempt_id, attempt.actual, attempt.role))

    async def charge(attempt: SettledAttempt) -> None:
        charged.append(attempt.attempt_id)

    budget._usage_observer, budget._settlement_observer = usage, charge
    run = budget_db.seed_run()
    for name in ("use-rb", "use-zero", "use-paid", "use-unknown"):
        admitted(budget_db, budget, run, name)

    async def settle_then_fail(uow: Any) -> None:
        await budget.settle(uow, "use-rb", usd(0))
        raise RuntimeError("the unit fails after settling")

    with pytest.raises(RuntimeError):
        budget_db.in_uow(settle_then_fail, scope=run.scope)
    tokens = {"input_tokens": 10, "output_tokens": 2, "cache_read_tokens": 0, "cache_write_tokens": 0}
    budget_db.in_uow(lambda uow: budget.settle(uow, "use-zero", usd(0), usage=tokens), scope=run.scope)
    budget_db.in_uow(lambda uow: budget.settle(uow, "use-zero", usd(0), usage=tokens), scope=run.scope)
    budget_db.in_uow(lambda uow: budget.settle(uow, "use-paid", usd(500), usage=tokens), scope=run.scope)
    budget_db.in_uow(lambda uow: budget.settle(uow, "use-unknown", None), scope=run.scope)
    assert used == [("use-zero", 0, "main"), ("use-paid", 500, "main")]
    assert charged == ["use-paid"], "billing still sees only a real cost"


def test_a_rerank_settles_with_its_search_count(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """Regression: the rerank gateway settles `{input_tokens, output_tokens, unit_count}` (a provider prices a rerank per search),
    which the brake refused as a malformed usage, so a real rerank attempt could never settle. Any other extra bucket is still refused."""
    budget = new_budget(recorder)
    run = budget_db.seed_run()
    admitted(budget_db, budget, run, "rerank-ok", model="rerank-v3.5")
    admitted(budget_db, budget, run, "rerank-bad", model="rerank-v3.5")
    usage = {"input_tokens": 50, "output_tokens": 0, "unit_count": 1}
    assert budget_db.in_uow(lambda uow: budget.settle(uow, "rerank-ok", usd(20), usage=usage), scope=run.scope).actual == usd(20)
    with pytest.raises(ValueError, match="settlement usage"):
        budget_db.in_uow(lambda uow: budget.settle(uow, "rerank-bad", usd(20), usage={**usage, "searches": 1}), scope=run.scope)


def test_a_refused_start_is_one_fixed_402_body() -> None:
    refused = StartRefused("insufficient_credits", "You are out of credits.", upgrade_url="/pricing")
    assert refused.status == 402 and refused.body() == {"code": "insufficient_credits", "message": "You are out of credits.",
                                                        "upgrade_url": "/pricing"}


def test_the_kernel_imports_neither_the_billing_library_nor_the_payment_sdk() -> None:
    """B2: the rule is in `.importlinter` (and `lint-imports` enforces it in CI), and this reads the source on its own, so the rule
    cannot be loosened without this failing: no module under `agentogami/kernel` or `agentogami/contracts.py` imports billingkit or stripe,
    inside a function or out."""
    import ast
    import configparser
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    parser = configparser.ConfigParser()
    parser.read(root / ".importlinter", encoding="utf-8")
    contract = parser["importlinter:contract:kernel-imports-no-billing-library"]
    assert contract["type"] == "forbidden"
    assert set(contract["source_modules"].split()) == {"agentogami.kernel", "agentogami.contracts"}
    assert set(contract["forbidden_modules"].split()) == {"billingkit", "stripe"}
    offenders = []
    for path in [*(root / "agentogami" / "kernel").rglob("*.py"), root / "agentogami" / "contracts.py"]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            offenders += [f"{path.relative_to(root)}: {name}" for name in names if name.split(".")[0] in ("billingkit", "stripe")]
    assert offenders == []

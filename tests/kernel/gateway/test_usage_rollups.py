"""The daily usage rollups (`usage_daily_rollups`) are written as attempts settle (`hosts/usage_ledger.UsageRollups`, the brake's
usage observer), end to end on the composer, the real budget and Postgres, offline over the census transport.

- an agent on the tenant's own key: its zero-cost attempt is one `agent_llm` / `byok` row on the tenant's provider and model, with
  its tokens, an estimate of what the tenant's provider bills only where the catalog knows the rate, and no run counted (runs are the allowance's counter);
- the brain's own run is `brain_eval` / `managed` on the deploy file's provider, under `_studio`;
- a local server's attempt is counted at zero estimated cost, `local`;
- embedding and rerank attempts are their own categories, and an evaluation kernel's model calls are `brain_eval`;
- the rows outlive the run's events and reservations (what erasing a workspace removes), and the usage summary reads them.
"""
from __future__ import annotations

from typing import Any

import pytest
from budget_harness import RecordingEmit, make_budget
from gateway_harness import BudgetDb
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from test_byok_model_chain import (
    BYOK,
    LIMITS,
    CLIENT,
    DEV_DEPLOY,
    KEK,
    WID,
    _ceiling,
    _deps,
    _secrets,
    _spec,
)

from agentogami.contracts import Scope
from agentogami.hosts.byok_runtime import AgentModelChoices
from agentogami.hosts.tenant_providers import TenantProviderStore
from agentogami.hosts.usage_ledger import UsageRollups, provider_index, report_credits_with, summarize_usage
from agentogami.kernel.budget.hooks import SettledAttempt
from agentogami.kernel.compose import Composer, load_deploy
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import CensusTransport, Text

import httpx

pytestmark = pytest.mark.postgres

LOCAL = {"model_id": "ollama:qwen3:8b", "provider": "ollama", "billing_mode": "local", "max_output_tokens": 1024}


def _rig(units: SqlUnitOfWorkFactory, census: CensusTransport, tenant: str, saved: dict[str, Any] | None,
         mode: str = "cloud") -> tuple[Composer, UsageRollups]:
    choices = AgentModelChoices(client_id=CLIENT, units=units, store=TenantProviderStore(kek=KEK),
                                owner_of=lambda wid: tenant if wid == WID else None, settings_of=lambda wid: saved,
                                deployment_mode=mode)
    deploy = load_deploy(DEV_DEPLOY)
    budget = make_budget(RecordingEmit())
    rollups = UsageRollups(CLIENT, units, index=provider_index(deploy), settings_of=choices.settings)
    budget._usage_observer = rollups
    made = Composer(client_id=CLIENT, deploy=deploy, units=units, budget=budget, secrets=_secrets(), ceiling=_ceiling,
                    http_client=httpx.AsyncClient(transport=census), _model_choice_for=choices)
    return made, rollups


async def _run_as(engine: AsyncEngine, run: Any, spec_hash: str) -> None:
    """The seeded run is a run of the registered spec (the observer finds the agent by the run's spec)."""
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET spec_hash = :h WHERE run_id = :r"), {"h": spec_hash, "r": run.run_id})


async def _rows(engine: AsyncEngine, tenant: str) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        found = await conn.execute(text("SELECT * FROM usage_daily_rollups WHERE tenant_id = :t ORDER BY category, provider_id"),
                                   {"t": tenant})
        return [dict(row) for row in found.mappings()]


def test_a_byok_attempt_is_counted_at_zero_platform_cost_on_the_tenants_provider_and_outlives_the_runs_events(
        gateway_db: BudgetDb) -> None:
    tenant = "t-roll-byok"
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run(tenant_id=tenant)

    async def go(engine: AsyncEngine) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        units = SqlUnitOfWorkFactory(engine)
        store = TenantProviderStore(kek=KEK)
        async with units(Scope.system(CLIENT)) as uow:
            await store.set_key(uow.session, client_id=CLIENT, tenant_id=tenant, provider_id="openrouter",
                                raw_key="sk-or-roll-fake-0123456789", base_url=None, updated_by="owner", deployment_mode="cloud")
        made, rollups = _rig(units, census, tenant, BYOK)
        ref = await made.register(_spec())
        await _run_as(engine, run, ref.spec_hash)
        assembled = await made.assemble(ref)
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        await rollups.drain()
        rows = await _rows(engine, tenant)
        # what erasing the workspace removes: the run's events and its reservations
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM outbox_events WHERE run_id = :r"), {"r": run.run_id})
            await conn.execute(text("DELETE FROM reservations WHERE run_id = :r"), {"r": run.run_id})
        async with units(Scope.system(CLIENT)) as uow:
            summary = await summarize_usage(uow.session, client_id=CLIENT, tenant_id=tenant, days=7)
        return rows, summary

    rows, summary = gateway_db.run(go)
    left = gateway_db.reservations(run)
    [row] = rows
    assert (row["workspace_id"], row["category"], row["provider_id"], row["model_id"], row["billing_mode"]) == (
        WID, "agent_llm", "openrouter", "openai/gpt-4.1-mini", "byok")
    assert (row["attempt_count"], row["run_count"], row["credits_billed"]) == (1, 0, 0)
    assert row["input_tokens"] > 0 and row["output_tokens"] > 0
    assert row["est_provider_cost_micros"] is None, "the catalog has no rate for this model: unknown, never made up"
    assert left == [], "the run's reservations are gone"
    agent = next(s for s in summary["subsystems"] if s["category"] == "agent_llm")
    assert agent["attempt_count"] == 1 and agent["input_tokens"] == row["input_tokens"], "the summary reads the rollups"
    assert summary["totals"]["byok_tokens"] == row["input_tokens"] + row["output_tokens"] and summary["totals"]["byok_rate_unknown"]


def test_the_brains_own_run_is_brain_eval_on_the_deploy_files_provider_under_studio(gateway_db: BudgetDb) -> None:
    tenant = "t-roll-brain"
    census = CensusTransport("anthropic", [Text("hi")])
    run = gateway_db.seed_run(tenant_id=tenant)

    async def go(engine: AsyncEngine) -> list[dict[str, Any]]:
        units = SqlUnitOfWorkFactory(engine)
        made, rollups = _rig(units, census, tenant, None)
        ref = await made.register(_spec("brain-designer"))
        await _run_as(engine, run, ref.spec_hash)
        assembled = await made.assemble(ref)
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        await rollups.drain()
        return await _rows(engine, tenant)

    [row] = gateway_db.run(go)
    assert (row["workspace_id"], row["category"], row["provider_id"], row["model_id"], row["billing_mode"]) == (
        "_studio", "brain_eval", "anthropic", "claude-opus-4-6", "managed")
    assert row["attempt_count"] == 1 and row["est_provider_cost_micros"] > 0


def test_a_local_servers_attempt_is_counted_at_zero_estimated_cost(gateway_db: BudgetDb) -> None:
    tenant = "t-roll-local"
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run(tenant_id=tenant)

    async def go(engine: AsyncEngine) -> list[dict[str, Any]]:
        units = SqlUnitOfWorkFactory(engine)
        made, rollups = _rig(units, census, tenant, LOCAL, mode="self_hosted")
        ref = await made.register(_spec())
        await _run_as(engine, run, ref.spec_hash)
        assembled = await made.assemble(ref)
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        await rollups.drain()
        return await _rows(engine, tenant)

    [row] = gateway_db.run(go)
    assert (row["category"], row["provider_id"], row["billing_mode"], row["attempt_count"]) == ("agent_llm", "ollama", "local", 1)
    assert row["est_provider_cost_micros"] == 0 and row["input_tokens"] > 0


def test_embedding_and_rerank_are_their_own_categories_and_an_evaluation_kernels_calls_are_brain_eval(gateway_db: BudgetDb) -> None:
    tenant = "t-roll-kinds"
    run = gateway_db.seed_run(tenant_id=tenant)

    def attempt(n: int, role: str, model: str, usage: dict[str, int] | None, actual: int = 10, purpose: str = "main") -> SettledAttempt:
        return SettledAttempt(attempt_id=f"roll-{n}", client_id=CLIENT, tenant_id=tenant, run_id=run.run_id, purpose=purpose,
                              model=model, currency="USD", actual=actual, usage=usage, role=role)

    async def go(engine: AsyncEngine) -> tuple[list[dict[str, Any]], list[bool]]:
        units = SqlUnitOfWorkFactory(engine)
        made, rollups = _rig(units, CensusTransport("openai", []), tenant, None)
        ref = await made.register(_spec())
        await _run_as(engine, run, ref.spec_hash)
        written = [
            await rollups.record(attempt(1, "embedding", "text-embedding-3-small", {"input_tokens": 40, "output_tokens": 0})),
            await rollups.record(attempt(2, "rerank", "rerank-v3.5", {"input_tokens": 50, "output_tokens": 0, "unit_count": 1})),
            await rollups.for_evaluation().record(attempt(3, "main", "claude-opus-4-6", {
                "input_tokens": 9, "output_tokens": 3, "cache_read_tokens": 0, "cache_write_tokens": 0})),
            await rollups.record(attempt(4, "main", "claude-opus-4-6", None)),          # a priced tool: not usage
            await rollups.record(attempt(5, "main", "claude-opus-4-6", {"input_tokens": 1, "output_tokens": 1}, purpose="child")),
        ]
        return await _rows(engine, tenant), written

    rows, written = gateway_db.run(go)
    assert written == [True, True, True, False, False]
    assert [(r["category"], r["workspace_id"], r["unit_count"]) for r in rows] == [
        ("brain_eval", WID, 0), ("embedding", WID, 0), ("rerank", WID, 1)]
    assert {r["billing_mode"] for r in rows} == {"managed"}


# ---- the credits a billing provider bills, shown beside the tokens (`UsageRollups.credits_from`) --------------------------------


class _Billed:
    """A billing provider's answer for one settled attempt: what it bills, here a fixed price for anything with a cost."""

    def __init__(self, price: int, *, fails: bool = False) -> None:
        self.price, self.fails, self.asked = price, fails, []

    async def __call__(self, attempt: SettledAttempt) -> int:
        self.asked.append(attempt.attempt_id)
        if self.fails:
            raise RuntimeError("provider down: secret-ish detail that must not be logged")
        return self.price if attempt.actual > 0 else 0


def test_without_a_billing_provider_every_attempt_is_counted_at_zero_credits(gateway_db: BudgetDb) -> None:
    rollups = UsageRollups(CLIENT, units=None)
    assert rollups._credits_of is None and rollups.for_evaluation()._credits_of is None


def test_a_charged_attempt_shows_the_credits_billing_answers_in_its_row_and_in_the_summary(gateway_db: BudgetDb) -> None:
    tenant = "t-roll-billed"
    census = CensusTransport("anthropic", [Text("hi")])
    run = gateway_db.seed_run(tenant_id=tenant)
    billed = _Billed(61)

    async def go(engine: AsyncEngine) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        units = SqlUnitOfWorkFactory(engine)
        made, rollups = _rig(units, census, tenant, None)
        report_credits_with(made._budget, billed)
        ref = await made.register(_spec("brain-designer"))
        await _run_as(engine, run, ref.spec_hash)
        assembled = await made.assemble(ref)
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        await rollups.drain()
        async with units(Scope.system(CLIENT)) as uow:
            summary = await summarize_usage(uow.session, client_id=CLIENT, tenant_id=tenant, days=7)
        return await _rows(engine, tenant), summary

    [row], summary = gateway_db.run(go)
    assert len(billed.asked) == 1, "asked once, for the one settled attempt"
    assert (row["category"], row["billing_mode"], row["attempt_count"], row["credits_billed"]) == ("brain_eval", "managed", 1, 61)
    brain = next(s for s in summary["subsystems"] if s["category"] == "brain_eval")
    assert brain["credits_billed"] == 61 and summary["totals"]["credits_billed"] == 61
    assert [p["credits_billed"] for p in summary["providers"]] == [61]


def test_an_own_key_attempt_is_marked_own_key_at_zero_credits_with_a_provider_registered(gateway_db: BudgetDb) -> None:
    tenant = "t-roll-billed-byok"
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run(tenant_id=tenant)
    billed = _Billed(61)

    async def go(engine: AsyncEngine) -> list[dict[str, Any]]:
        units = SqlUnitOfWorkFactory(engine)
        store = TenantProviderStore(kek=KEK)
        async with units(Scope.system(CLIENT)) as uow:
            await store.set_key(uow.session, client_id=CLIENT, tenant_id=tenant, provider_id="openrouter",
                                raw_key="sk-or-roll-fake-0123456789", base_url=None, updated_by="owner", deployment_mode="cloud")
        made, rollups = _rig(units, census, tenant, BYOK)
        report_credits_with(made._budget, billed)
        ref = await made.register(_spec())
        await _run_as(engine, run, ref.spec_hash)
        assembled = await made.assemble(ref)
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        await rollups.drain()
        return await _rows(engine, tenant)

    [row] = gateway_db.run(go)
    assert (row["billing_mode"], row["attempt_count"], row["credits_billed"]) == ("byok", 1, 0)


def test_a_failing_billing_answer_still_counts_the_attempt_at_zero_and_logs_no_detail(gateway_db: BudgetDb, caplog) -> None:
    tenant = "t-roll-billed-fails"
    run = gateway_db.seed_run(tenant_id=tenant)
    billed = _Billed(61, fails=True)

    async def go(engine: AsyncEngine) -> tuple[list[bool], list[dict[str, Any]]]:
        units = SqlUnitOfWorkFactory(engine)
        _, rollups = _rig(units, CensusTransport("openai", []), tenant, None)
        rollups.credits_from(billed)
        settled = SettledAttempt(attempt_id="roll-fail-1", client_id=CLIENT, tenant_id=tenant, run_id=run.run_id, purpose="main",
                                 model="claude-opus-4-6", currency="USD", actual=10, usage={"input_tokens": 9, "output_tokens": 3},
                                 role="main")
        tool = SettledAttempt(attempt_id="roll-fail-2", client_id=CLIENT, tenant_id=tenant, run_id=run.run_id, purpose="main",
                              model=None, currency="USD", actual=10, usage=None, role=None)
        return [await rollups.record(settled), await rollups.for_evaluation().record(tool)], await _rows(engine, tenant)

    with caplog.at_level("WARNING", logger="agentogami.hosts.usage_ledger"):
        written, rows = gateway_db.run(go)
    assert written == [True, False]
    assert [(r["attempt_count"], r["credits_billed"]) for r in rows] == [(1, 0)], "the usage is not lost with the answer"
    assert billed.asked == ["roll-fail-1"], "an attempt that is not usage (a priced tool) is never asked about"
    assert "credits of attempt roll-fail-1 not known (RuntimeError)" in caplog.text and "secret-ish" not in caplog.text


def test_credits_charged_later_are_added_to_the_same_row_and_count_no_second_attempt(gateway_db: BudgetDb) -> None:
    tenant = "t-roll-billed-later"
    run = gateway_db.seed_run(tenant_id=tenant)

    async def go(engine: AsyncEngine) -> tuple[list[bool], list[dict[str, Any]]]:
        units = SqlUnitOfWorkFactory(engine)
        made, rollups = _rig(units, CensusTransport("openai", []), tenant, None)
        assert report_credits_with(made._budget, _Billed(0)) is rollups
        assert report_credits_with(object(), _Billed(0)) is None, "a host that counts no usage: nothing to register on"
        settled = SettledAttempt(attempt_id="roll-later-1", client_id=CLIENT, tenant_id=tenant, run_id=run.run_id, purpose="main",
                                 model="claude-opus-4-6", currency="USD", actual=10, usage={"input_tokens": 9, "output_tokens": 3},
                                 role="main")
        child = SettledAttempt(attempt_id="roll-later-2", client_id=CLIENT, tenant_id=tenant, run_id=run.run_id, purpose="child",
                               model="claude-opus-4-6", currency="USD", actual=10, usage={"input_tokens": 9, "output_tokens": 3},
                               role="main")
        written = [await rollups.record(settled), await rollups.add_credits(settled, 44), await rollups.add_credits(settled, 0),
                   await rollups.add_credits(child, 44)]
        return written, await _rows(engine, tenant)

    written, rows = gateway_db.run(go)
    assert written == [True, True, False, False]
    assert [(r["attempt_count"], r["input_tokens"], r["credits_billed"]) for r in rows] == [(1, 9, 44)]

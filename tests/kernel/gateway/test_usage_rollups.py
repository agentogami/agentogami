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


def test_a_live_agents_own_key_call_through_the_egress_proxy_lands_in_the_rollups_and_the_summary(gateway_db: BudgetDb) -> None:
    """Live traffic of an agent on its owner's key: the egress proxy files the provider's reported tokens under the agent's
    workspace and its owner, own key, 0 credits, no run (runs are counted where they start); the usage summary shows them."""
    import json
    from types import SimpleNamespace

    from fastapi import FastAPI

    from agentogami.contracts import Secret
    from agentogami.hosts.byok_egress import GATEWAY_HEADER, byok_egress_router, egress_token, invalidate_byok_cache

    tenant, master = "t-roll-live", "m" * 64

    class _Store:
        async def resolve_key(self, session: Any, **_: Any):
            return Secret("sk-or-live-fake-0123456789"), "openai", "https://openrouter.ai/api/v1"

    reported = {"model": "openai/gpt-4.1-mini", "usage": {"prompt_tokens": 1302, "completion_tokens": 24}}

    class _Body(httpx.AsyncByteStream):      # streamed, as a provider answers
        async def __aiter__(self):
            yield json.dumps(reported).encode()

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "application/json"}, stream=_Body())))

    async def owner(ws: str) -> str | None:
        return tenant if ws == WID else None

    async def go(engine: AsyncEngine) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        units = SqlUnitOfWorkFactory(engine)
        kernel = SimpleNamespace(host=SimpleNamespace(settings=SimpleNamespace(client_id=CLIENT), units=units))
        app = FastAPI()
        app.include_router(byok_egress_router(kernel, _Store(), gateway_master_secret=master, workspace_owner_fn=owner,
                                              http_client=upstream))
        invalidate_byok_cache(CLIENT, tenant)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://platform") as agent:
            answer = await agent.post(f"/internal/byok-egress/{WID}/openrouter/v1/chat/completions",
                                      headers={GATEWAY_HEADER: egress_token(master, WID)}, json={"model": "openai/gpt-4.1-mini"})
            assert answer.status_code == 200
        async with units(Scope.system(CLIENT)) as uow:
            summary = await summarize_usage(uow.session, client_id=CLIENT, tenant_id=tenant, days=7)
        return await _rows(engine, tenant), summary

    rows, summary = gateway_db.run(go)
    [row] = rows
    assert (row["workspace_id"], row["category"], row["provider_id"], row["model_id"], row["billing_mode"]) == (
        WID, "agent_llm", "openrouter", "openai/gpt-4.1-mini", "byok")
    assert (row["attempt_count"], row["run_count"], row["credits_billed"], row["input_tokens"], row["output_tokens"]) == (1, 0, 0, 1302, 24)
    assert summary["totals"]["byok_tokens"] == 1326
    [listed] = [item for item in summary["providers"] if item["billing_mode"] == "byok"]
    assert (listed["provider_id"], listed["input_tokens"], listed["credits_billed"]) == ("openrouter", 1302, 0)


def test_cache_writes_show_in_the_summary_by_part_and_by_model_and_in_the_csv(gateway_db: BudgetDb) -> None:
    """A turn whose whole prompt was written to the provider's cache is billed at the write rate (more than plain input); the Usage view
    showed only cache reads, so such a turn read as uncached input. The writes are counted beside the reads, part by part, model by
    model, in the totals and in the CSV export."""
    from agentogami.hosts.usage_ledger import export_usage_csv

    tenant = "t-roll-cache-writes"
    run = gateway_db.seed_run(tenant_id=tenant)

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        units = SqlUnitOfWorkFactory(engine)
        _, rollups = _rig(units, CensusTransport("openai", []), tenant, None)
        for n, (reads, writes) in enumerate(((0, 11_000), (11_000, 0))):   # the first turn writes the prompt, the next reads it
            await rollups.for_evaluation().record(SettledAttempt(
                attempt_id=f"roll-cw-{n}", client_id=CLIENT, tenant_id=tenant, run_id=run.run_id, purpose="main",
                model="claude-opus-4-6", currency="USD", actual=10, role="main",
                usage={"input_tokens": 11_013, "output_tokens": 70, "cache_read_tokens": reads, "cache_write_tokens": writes}))
        async with units(Scope.system(CLIENT)) as uow:
            return await summarize_usage(uow.session, client_id=CLIENT, tenant_id=tenant, days=7)

    summary = gateway_db.run(go)
    brain = next(s for s in summary["subsystems"] if s["category"] == "brain_eval")
    assert (brain["cache_read_tokens"], brain["cache_write_tokens"]) == (11_000, 11_000)
    assert [(p["cache_read_tokens"], p["cache_write_tokens"]) for p in summary["providers"]] == [(11_000, 11_000)]
    assert summary["totals"]["cache_write_tokens"] == 11_000
    assert all(s["cache_write_tokens"] == 0 for s in summary["subsystems"] if s["category"] != "brain_eval")
    header, row = export_usage_csv(summary).splitlines()[:2]
    assert header.split(",")[-1] == "cache_write_tokens" and row.split(",")[-1] == "11000", "a new last column: old readers keep theirs"


# ---- a live agent on the server's managed models: its usage is pulled and charged by the platform (hosts/billing_agents.py) ----

LIVE_WID = "ws_4adc3e1a17cc"
LIVE_UPSTREAM = "http://agent-ws-4adc3e1a17cc:8080"


def _report(*attempts: dict[str, Any], cursor: str = "v1.page-1") -> dict[str, Any]:
    return {"attempts": list(attempts), "next_cursor": cursor}


def _live_attempt(attempt_id: str, *, role: str = "main", cost: int = 6_000, model: str = "anthropic:claude-sonnet-4-6",
                  tokens: dict[str, int | None] | None = None) -> dict[str, Any]:
    from datetime import datetime, timezone
    return {"attempt_id": attempt_id, "model": model, "role": role, "purpose": "main", "currency": "USD", "cost_micro": cost,
            "settled_at": datetime.now(timezone.utc).isoformat(),
            "tokens": tokens if tokens is not None else {"input": 1_200, "output": 80, "cache_read": 900, "cache_write": 300}}


class _LiveBilling:
    """The billing provider as the pull uses it: one charge per idempotency key (a repeat is a duplicate), drained to what the
    account holds (`allow_partial`), and the credits a key's charge took (`credits_under`)."""

    def __init__(self, kernel: Any, *, comped: bool = False, price: int = 18, balance: int = 1_000) -> None:
        self.kernel, self.client_id, self._comped, self._price, self.balance = kernel, CLIENT, comped, price, balance
        self.charges: dict[str, int] = {}
        self.asked: list[str] = []

    async def comped(self, tenant_id: str) -> bool:
        return self._comped

    async def consume_attempt(self, tenant_id: str, attempt: Any, *, idempotency_key: str, action: str, metadata: Any) -> bool:
        self.asked.append(idempotency_key)
        if idempotency_key in self.charges:
            return False
        taken = min(self._price, self.balance)
        self.balance -= taken
        self.charges[idempotency_key] = taken
        return True

    async def credits_under(self, tenant_id: str, idempotency_key: str) -> int:
        return self.charges.get(idempotency_key, 0)


def _puller(units: SqlUnitOfWorkFactory, pages: list[dict[str, Any]], tenant: str, **billing: Any):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from agentogami.hosts.billing_agents import AgentUsage

    kernel = SimpleNamespace(host=SimpleNamespace(units=units, settings=SimpleNamespace(client_id=CLIENT)),
                             clock=lambda: datetime.now(timezone.utc))
    bill = _LiveBilling(kernel, **billing)
    served = list(pages)

    def answer(request: httpx.Request) -> httpx.Response:
        # each test's own cursors: the cursor table is shared by the module's tests (one agent id)
        page = dict(served.pop(0)) if served else _report(cursor=None)
        if page["next_cursor"] is not None:
            page["next_cursor"] = f"v1.{tenant}.{page['next_cursor']}"
        return httpx.Response(200, json=page)

    async def owners(wid: str) -> str | None:
        return tenant if wid == LIVE_WID else None

    golive = SimpleNamespace(gateway=SimpleNamespace(gateway_secret=lambda wid: "g" * 64))
    return AgentUsage(bill, golive, owners=owners, transport=httpx.MockTransport(answer)), bill


async def _summary(units: SqlUnitOfWorkFactory, tenant: str) -> dict[str, Any]:
    async with units(Scope.system(CLIENT)) as uow:
        return await summarize_usage(uow.session, client_id=CLIENT, tenant_id=tenant, days=7)


def test_a_live_managed_turn_is_charged_once_and_lands_in_the_rollups_and_the_summary_with_the_credits_it_was_charged(
        gateway_db: BudgetDb) -> None:
    """Production: a live customer agent on the managed models answered on its public page; the platform charged its owner
    (the pull of the agent's usage report) but no usage row was written, so the Usage view's Live agents row and the summary's
    agent_llm part stayed 0. Each answered call is one `agent_llm` / `managed` attempt under the agent's workspace and its owner,
    with its tokens (cache reads and writes included) and the credits its charge took; an embedding call is `embedding`."""
    tenant = "t-roll-managed"
    page = _report(_live_attempt("att-main-1"), _live_attempt("att-embed-1", role="embedding", cost=40, model="openrouter:baai/bge-m3",
                                                             tokens={"input": 500, "output": 0, "cache_read": None, "cache_write": None}))

    async def go(engine: AsyncEngine):
        units = SqlUnitOfWorkFactory(engine)
        puller, bill = _puller(units, [page], tenant)
        await puller.pull(LIVE_WID, LIVE_UPSTREAM)
        await puller.close()
        return bill, await _rows(engine, tenant), await _summary(units, tenant)

    bill, rows, summary = gateway_db.run(go)
    assert bill.charges == {f"agent:{LIVE_WID}:att-main-1": 18, f"agent:{LIVE_WID}:att-embed-1": 18}, "one charge per answered call"
    by = {row["category"]: row for row in rows}
    assert set(by) == {"agent_llm", "embedding"}
    main = by["agent_llm"]
    assert (main["workspace_id"], main["billing_mode"], main["provider_id"], main["model_id"]) == (
        LIVE_WID, "managed", "anthropic", "claude-sonnet-4-6")
    assert (main["attempt_count"], main["run_count"], main["input_tokens"], main["output_tokens"], main["cache_read_tokens"],
            main["cache_write_tokens"], main["credits_billed"]) == (1, 0, 1_200, 80, 900, 300, 18)
    assert main["est_provider_cost_micros"] == 6_000, "what the call actually cost, not an estimate"
    assert (by["embedding"]["input_tokens"], by["embedding"]["credits_billed"]) == (500, 18)
    [part] = [item for item in summary["subsystems"] if item["category"] == "agent_llm"]
    assert (part["attempt_count"], part["input_tokens"], part["credits_billed"]) == (1, 1_200, 18)


def test_a_page_read_again_after_a_lost_cursor_charges_nothing_twice_and_counts_each_call_once(gateway_db: BudgetDb) -> None:
    """The cursor and the page's usage rows commit together: a pull that stops before its cursor is saved has written no row, and
    the next pull reads the page again; its charges are duplicates (nothing charged twice) and its rows are written once, with
    the credits the first charge took."""
    tenant = "t-roll-replay"
    page = _report(_live_attempt("att-r-1"))

    async def go(engine: AsyncEngine):
        units = SqlUnitOfWorkFactory(engine)
        puller, bill = _puller(units, [page, page], tenant)
        real = puller._save_page

        async def lost(*args: Any, **kwargs: Any) -> None:
            raise ConnectionError("the database went away before the cursor was saved")

        puller._save_page = lost
        with pytest.raises(ConnectionError):
            await puller.pull(LIVE_WID, LIVE_UPSTREAM)
        before = await _rows(engine, tenant)
        puller._save_page = real
        await puller.pull(LIVE_WID, LIVE_UPSTREAM)
        await puller.close()
        return bill, before, await _rows(engine, tenant)

    bill, before, rows = gateway_db.run(go)
    assert before == [], "nothing is counted before the cursor commits"
    assert bill.asked == [f"agent:{LIVE_WID}:att-r-1"] * 2 and bill.charges == {f"agent:{LIVE_WID}:att-r-1": 18}
    [row] = rows
    assert (row["attempt_count"], row["input_tokens"], row["credits_billed"]) == (1, 1_200, 18)


def test_a_comped_owner_is_not_charged_but_the_live_turn_is_still_counted_at_zero_credits(gateway_db: BudgetDb) -> None:
    tenant = "t-roll-comped"

    async def go(engine: AsyncEngine):
        units = SqlUnitOfWorkFactory(engine)
        puller, bill = _puller(units, [_report(_live_attempt("att-c-1"))], tenant, comped=True)
        await puller.pull(LIVE_WID, LIVE_UPSTREAM)
        await puller.close()
        return bill, await _rows(engine, tenant)

    bill, rows = gateway_db.run(go)
    assert bill.asked == [] and bill.charges == {}
    [row] = rows
    assert (row["category"], row["billing_mode"], row["attempt_count"], row["input_tokens"], row["credits_billed"]) == (
        "agent_llm", "managed", 1, 1_200, 0)


def test_attack_a_free_call_or_a_malformed_report_counts_nothing_as_answered(gateway_db: BudgetDb) -> None:
    """A call that cost nothing is not the managed path (an own-key call is counted where the egress proxy forwards it, so the same
    turn is never counted twice), and a report that is not one is refused whole: no charge, no row, the cursor stays."""
    tenant = "t-roll-attack"

    async def go(engine: AsyncEngine):
        from agentogami.hosts.billing_agents import ReportRefused
        units = SqlUnitOfWorkFactory(engine)
        puller, bill = _puller(units, [_report(_live_attempt("att-free", cost=0))], tenant)
        await puller.pull(LIVE_WID, LIVE_UPSTREAM)
        free_rows = await _rows(engine, tenant)
        bad, bad_bill = _puller(units, [_report(_live_attempt("att-ok"), {"attempt_id": "x y", "tokens": "lots"})], tenant)
        with pytest.raises(ReportRefused):
            await bad.pull(LIVE_WID, LIVE_UPSTREAM)
        await puller.close()
        await bad.close()
        return free_rows, bad_bill, await _rows(engine, tenant)

    free_rows, bad_bill, rows = gateway_db.run(go)
    assert free_rows == [] and rows == [] and bad_bill.charges == {}

"""The hosted-run allowance of live agents on the tenant's own key (`hosts/byok_runtime.ByokRunGate`), on Postgres (migration 0066).

The allowance comes only from the billing plan's `features`; the runs of the month are counted from `usage_daily_rollups`, the durable
counter the usage summary reads. Attack-asserting:

- over the included runs without overage, the run is refused `byok_run_limit_reached`, nothing is charged and nothing is counted;
- with overage turned on, the overage is charged once per run, and a replay of the same request is neither charged nor counted again;
- a plan without the allowance is refused `byok_not_in_plan`, and an overage the billing service refuses refuses the run;
- an account the operator comps, a deployment with billing off and a managed agent are not limited.
"""
from __future__ import annotations

import itertools
from typing import Any

import pytest
from gateway_harness import BudgetDb
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import Scope
from agentogami.hosts.byok_runtime import AgentModelChoices, ByokRunGate
from agentogami.hosts.billing_port import account_of
from agentogami.hosts.tenant_providers import TenantProviderStore, WorkspaceModelDefaults
from agentogami.hosts.usage_ledger import monthly_byok_runs, usage_daily_rollups
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres

CLIENT = "c1"
WID = "ws_0a0b0c0d0e0f"
KEK = b"k" * 32
BYOK = {"model_id": "openrouter:openai/gpt-4.1-mini", "provider": "openrouter", "billing_mode": "byok"}
MANAGED = {"model_id": "anthropic:claude-sonnet-4-6", "billing_mode": "managed"}
_tenants = itertools.count()


class _Plan:
    def __init__(self, features: dict[str, Any]) -> None:
        self.features = features


class _Service:
    """The billing service's `consume`, idempotent by key as the real one is: a repeated key answers `duplicate` and charges nothing."""

    def __init__(self, plans: dict[str, dict[str, Any]], *, broke: bool = False) -> None:
        self.config = type("C", (), {"plans": {k: _Plan(v) for k, v in plans.items()}})()
        self.charges: list[tuple[str, int, str]] = []
        self._keys: set[str] = set()
        self._broke = broke

    async def consume(self, account: str, credits: int, *, action: str, idempotency_key: str, allow_partial: bool,
                      metadata: dict[str, Any]) -> Any:
        assert action == "byok_run" and allow_partial is False
        if self._broke:
            raise RuntimeError("insufficient credits")
        duplicate = idempotency_key in self._keys
        if not duplicate:
            self._keys.add(idempotency_key)
            self.charges.append((account, credits, idempotency_key))
        return type("R", (), {"duplicate": duplicate})()


class _Billing:
    def __init__(self, plan: str, plans: dict[str, dict[str, Any]], *, comped: bool = False, broke: bool = False) -> None:
        self._plan, self._comped = plan, comped
        self.service = _Service(plans, broke=broke)

    async def comped(self, tenant_id: str) -> bool:
        return self._comped

    async def plans_of(self, tenant_ids: Any) -> dict[str, str]:
        return {t: self._plan for t in tenant_ids}


def _gate(units: SqlUnitOfWorkFactory, billing: Any, tenant: str, saved: dict[str, Any] | None = BYOK) -> ByokRunGate:
    choices = AgentModelChoices(client_id=CLIENT, units=units, store=TenantProviderStore(kek=KEK),
                                owner_of=lambda wid: tenant if wid == WID else None, settings_of=lambda wid: saved,
                                deployment_mode="cloud")
    return ByokRunGate(billing, choices)


async def _used(units: SqlUnitOfWorkFactory, tenant: str) -> int:
    async with units(Scope.system(CLIENT)) as uow:
        return await monthly_byok_runs(uow.session, client_id=CLIENT, tenant_id=tenant)


async def _opt_in(units: SqlUnitOfWorkFactory, tenant: str) -> None:
    async with units(Scope.system(CLIENT)) as uow:
        await TenantProviderStore(kek=KEK).set_defaults(uow.session, client_id=CLIENT, tenant_id=tenant, updated_by="owner",
                                                        defaults=WorkspaceModelDefaults(byok_overage_opt_in=True))


def _tenant() -> str:
    return f"t-cap-{next(_tenants)}"


def test_attack_over_the_included_runs_without_overage_is_refused_and_nothing_is_charged_or_counted(gateway_db: BudgetDb) -> None:
    tenant = _tenant()
    billing = _Billing("team", {"team": {"byok_included_runs": 2, "byok_overage_credits_per_run": 3}})

    async def go(engine: AsyncEngine) -> tuple[list[str | None], int]:
        units = SqlUnitOfWorkFactory(engine)
        gate = _gate(units, billing, tenant)
        answers = [await gate.admit(WID, f"r{i}") for i in range(3)]
        return answers, await _used(units, tenant)

    answers, used = gateway_db.run(go)
    assert answers == [None, None, "byok_run_limit_reached"]
    assert used == 2, "the refused run is not counted"
    assert billing.service.charges == [], "included runs and refused runs charge nothing"


def test_attack_an_opted_in_overage_is_charged_exactly_once_and_a_replay_is_neither_charged_nor_counted(gateway_db: BudgetDb) -> None:
    tenant = _tenant()
    billing = _Billing("team", {"team": {"byok_included_runs": 1, "byok_overage_credits_per_run": 3}})

    async def go(engine: AsyncEngine) -> tuple[list[str | None], int]:
        units = SqlUnitOfWorkFactory(engine)
        await _opt_in(units, tenant)
        gate = _gate(units, billing, tenant)
        answers = [await gate.admit(WID, "included"), await gate.admit(WID, "over"), await gate.admit(WID, "over")]
        return answers, await _used(units, tenant)

    answers, used = gateway_db.run(go)
    assert answers == [None, None, None]
    assert billing.service.charges == [(account_of(tenant), 3, f"byok-run:{WID}:over")]
    assert used == 2, "the replay is not a second run"


def test_attack_overage_the_billing_service_refuses_refuses_the_run_and_counts_nothing(gateway_db: BudgetDb) -> None:
    tenant = _tenant()
    billing = _Billing("team", {"team": {"byok_included_runs": 0, "byok_overage_credits_per_run": 3}}, broke=True)

    async def go(engine: AsyncEngine) -> tuple[str | None, int]:
        units = SqlUnitOfWorkFactory(engine)
        await _opt_in(units, tenant)
        return await _gate(units, billing, tenant).admit(WID, "r"), await _used(units, tenant)

    assert gateway_db.run(go) == ("byok_run_limit_reached", 0)


@pytest.mark.parametrize("plans", [{"free": {"live_agents": 0}}, {"free": {"byok_included_runs": "lots"}}])
def test_attack_a_plan_without_the_allowance_is_refused(gateway_db: BudgetDb, plans: dict[str, Any]) -> None:
    tenant = _tenant()
    billing = _Billing("free", plans)

    async def go(engine: AsyncEngine) -> tuple[str | None, int]:
        units = SqlUnitOfWorkFactory(engine)
        return await _gate(units, billing, tenant).admit(WID), await _used(units, tenant)

    assert gateway_db.run(go) == ("byok_not_in_plan", 0)
    assert billing.service.charges == []


def test_a_comped_account_is_unrestricted_and_its_runs_are_still_counted(gateway_db: BudgetDb) -> None:
    tenant = _tenant()
    billing = _Billing("free", {"free": {}}, comped=True)

    async def go(engine: AsyncEngine) -> tuple[list[str | None], int, list[Any]]:
        units = SqlUnitOfWorkFactory(engine)
        gate = _gate(units, billing, tenant)
        answers = [await gate.admit(WID) for _ in range(3)]
        async with units(Scope.system(CLIENT)) as uow:
            rows = (await uow.session.execute(select(usage_daily_rollups).where(usage_daily_rollups.c.tenant_id == tenant))).all()
        return answers, await _used(units, tenant), rows

    answers, used, rows = gateway_db.run(go)
    assert answers == [None, None, None] and used == 3 and billing.service.charges == []
    [row] = rows
    assert (row.workspace_id, row.category, row.provider_id, row.model_id, row.billing_mode, row.attempt_count) == (
        WID, "agent_llm", "openrouter", "openai/gpt-4.1-mini", "byok", 0)


@pytest.mark.parametrize("billing, saved", [(None, BYOK), ("plan-refused", MANAGED), ("plan-refused", None)])
def test_billing_off_a_managed_agent_and_an_agent_without_settings_are_not_limited(gateway_db: BudgetDb, billing: Any,
                                                                                   saved: Any) -> None:
    tenant = _tenant()
    host = None if billing is None else _Billing("free", {"free": {}})

    async def go(engine: AsyncEngine) -> tuple[str | None, int]:
        units = SqlUnitOfWorkFactory(engine)
        return await _gate(units, host, tenant, saved).admit(WID), await _used(units, tenant)

    assert gateway_db.run(go) == (None, 0)

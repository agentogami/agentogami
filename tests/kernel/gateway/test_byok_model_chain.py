"""The owner's saved model settings take effect when an agent runs (Models & Providers, the run-time side).

End to end on the composer, the real tenant vault (migration 0066) and Postgres, offline over the census transport:

- an agent set to `byok` runs its main role on the tenant's own key and stored address, with no fallback link at all (the spec's
  platform fallback is not in the chain), and its attempt settles at zero platform spend;
- attack: the same agent with its key removed is refused at assembly with the typed error that points to Models & Providers, and
  NOTHING is sent, on the platform's key or any other;
- attack: a key removed after assembly stops the next attempt before anything is admitted or sent, named by provider only;
- a `managed` choice keeps the spec's own provider row and fallback, and only tunes the main model;
- the brain's own spec (no workspace name) is never touched.
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from budget_harness import DEADLINE, RecordingEmit, SeededRun, make_budget
from gateway_harness import FAKE_KEY, BudgetDb, StopFlag
from pydantic_ai.usage import UsageLimits
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.adapters.secrets.env import EnvSecretResolver, variable_for
from agentogami.contracts import (
    AgentSpec,
    Limits,
    Principal,
    PrincipalKind,
    RunDeps,
    RunIdentity,
    RunScope,
    Scope,
    SecretRef,
    SecretUnavailable,
)
from agentogami.hosts.byok_runtime import AgentModelChoices, ByokKeyUnavailable
from agentogami.hosts.tenant_providers import TenantProviderStore, WorkspaceModelDefaults
from agentogami.kernel.compose import Composer, load_deploy
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import CensusTransport, Text

from pathlib import Path

pytestmark = pytest.mark.postgres

REPO = Path(__file__).resolve().parents[3]
DEV_DEPLOY = REPO / "deploy" / "dev.yaml"
CLIENT = "c1"
TENANT = "t-owner"
WID = "ws_0123456789ab"
TENANT_KEY = "sk-or-tenant-own-key-0123456789"   # a literal fake, never a real credential
ROTATED_KEY = "sk-or-tenant-rotated-key-98765432"
KEK = b"k" * 32
LIMITS = UsageLimits(count_tokens_before_request=False)
BUDGET = {"mode": "brake", "currency": "USD", "per_run": 0.5, "per_deployment_day": 50.0}


def _spec(name: str = WID) -> AgentSpec:
    return AgentSpec.model_validate({
        "spec_version": 1, "name": name, "version": "1.0", "profile": "assist",
        "models": {"main": {"model": "anthropic:claude-opus-4-6", "max_output_tokens": 8192,
                            "fallback": ["anthropic:claude-sonnet-4-6"]}},
        "instructions": "Answer in one word.", "budget": BUDGET,
    })


def _secrets() -> EnvSecretResolver:
    return EnvSecretResolver(environ={variable_for(SecretRef(secret="anthropic_api_key")): FAKE_KEY,
                                      variable_for(SecretRef(secret="openai_api_key")): FAKE_KEY})


async def _ceiling(spec: AgentSpec) -> RunScope:
    return RunScope(allowed_tools=frozenset(), depth=0, deadline=DEADLINE,
                    limits=Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=5_000_000))


def _deps(run: SeededRun, scope: RunScope) -> RunDeps:
    identity = RunIdentity(
        principal=Principal(client_id=CLIENT, tenant_id=run.tenant_id, subject_id=run.subject_id, kind=PrincipalKind.USER,
                            scopes=frozenset()),
        acting_as=None, session_id=run.session_id, run_id=run.run_id, segment_id=run.segment_id, root_run_id=run.run_id,
        parent_run_id=None, policy_revision=0, generation=run.fence.generation)
    return RunDeps(identity=identity, scope=scope, stop=StopFlag())


def _choices(units: SqlUnitOfWorkFactory, store: TenantProviderStore, saved: dict[str, Any] | None) -> AgentModelChoices:
    return AgentModelChoices(client_id=CLIENT, units=units, store=store, owner_of=lambda wid: TENANT if wid == WID else None,
                             settings_of=lambda wid: saved, deployment_mode="cloud")


def _composer(units: SqlUnitOfWorkFactory, census: CensusTransport, hook: Any) -> Composer:
    return Composer(client_id=CLIENT, deploy=load_deploy(DEV_DEPLOY), units=units, budget=make_budget(RecordingEmit()),
                    secrets=_secrets(), ceiling=_ceiling, http_client=httpx.AsyncClient(transport=census), _model_choice_for=hook)


BYOK = {"model_id": "openrouter:openai/gpt-4.1-mini", "provider": "openrouter", "billing_mode": "byok",
        "max_output_tokens": 2048}


async def _save_key(units: SqlUnitOfWorkFactory, store: TenantProviderStore, key: str = TENANT_KEY) -> None:
    async with units(Scope.system(CLIENT)) as uow:
        await store.set_key(uow.session, client_id=CLIENT, tenant_id=TENANT, provider_id="openrouter", raw_key=key,
                            base_url=None, updated_by="owner", deployment_mode="cloud")


async def _drop_key(units: SqlUnitOfWorkFactory, store: TenantProviderStore) -> None:
    async with units(Scope.system(CLIENT)) as uow:
        await store.delete_key(uow.session, client_id=CLIENT, tenant_id=TENANT, provider_id="openrouter")


def test_a_byok_agent_runs_on_the_tenants_key_with_no_platform_link_and_zero_platform_spend(gateway_db: BudgetDb) -> None:
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run()
    store = TenantProviderStore(kek=KEK)

    async def go(engine: AsyncEngine) -> tuple[Any, Any]:
        units = SqlUnitOfWorkFactory(engine)
        await _save_key(units, store)
        made = _composer(units, census, _choices(units, store, BYOK))
        assembled = await made.assemble(await made.register(_spec()))
        result = await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        await _drop_key(units, store)
        return result.output, assembled.engine.model

    output, model = gateway_db.run(go)
    assert output == "hi"
    assert len(model.chain) == 1, "no fallback link: the spec's platform fallback is not in a BYOK chain"
    [request] = census.requests
    url = urlsplit(request.url)
    assert (url.scheme, url.hostname, url.path) == ("https", "openrouter.ai", "/api/v1/chat/completions")
    assert request.header("authorization") == (f"Bearer {TENANT_KEY}",)
    assert FAKE_KEY not in json.dumps(request.header("authorization")) and FAKE_KEY.encode() not in request.body
    body = json.loads(request.body)
    assert (body["model"], body["max_completion_tokens"]) == ("openai/gpt-4.1-mini", 2048)
    [reservation] = gateway_db.reservations(run)
    assert (reservation["status"], reservation["actual"]) == ("settled", 0), "the tenant's provider bills it, not the platform"


def test_attack_a_byok_agent_without_its_key_is_refused_and_nothing_runs_on_the_platform_key(gateway_db: BudgetDb) -> None:
    census = CensusTransport("anthropic", [Text("never")])
    store = TenantProviderStore(kek=KEK)

    async def go(engine: AsyncEngine) -> ByokKeyUnavailable:
        units = SqlUnitOfWorkFactory(engine)
        made = _composer(units, census, _choices(units, store, BYOK))
        ref = await made.register(_spec())
        with pytest.raises(ByokKeyUnavailable) as refused:
            await made.assemble(ref)
        return refused.value

    refused = gateway_db.run(go)
    assert census.requests == [], "no request at all, on the platform's key or any other"
    assert (refused.code, refused.settings_url, refused.provider_id) == ("byok_key_unavailable", "/settings/models", "openrouter")
    assert "Models & Providers" in refused.report["refusals"][0] and FAKE_KEY not in str(refused.report)


def test_attack_a_key_removed_after_assembly_stops_the_next_attempt_before_anything_is_sent(gateway_db: BudgetDb) -> None:
    census = CensusTransport("openai", [Text("first"), Text("never")])
    runs = [gateway_db.seed_run(), gateway_db.seed_run()]
    store = TenantProviderStore(kek=KEK)

    async def go(engine: AsyncEngine) -> tuple[str, SecretUnavailable]:
        units = SqlUnitOfWorkFactory(engine)
        await _save_key(units, store)
        made = _composer(units, census, _choices(units, store, BYOK))
        assembled = await made.assemble(await made.register(_spec()))
        first = await assembled.engine.run("One.", deps=_deps(runs[0], assembled.ceiling), usage_limits=LIMITS)
        await _drop_key(units, store)
        with pytest.raises(SecretUnavailable) as stopped:
            await assembled.engine.run("Two.", deps=_deps(runs[1], assembled.ceiling), usage_limits=LIMITS)
        return first.output, stopped.value

    first, stopped = gateway_db.run(go)
    assert first == "first" and len(census.requests) == 1, "the second attempt sent nothing"
    assert stopped.name == "byok:openrouter" and TENANT_KEY not in str(stopped) and TENANT_KEY not in repr(stopped)
    assert gateway_db.reservations(runs[1]) == [], "nothing admitted for the stopped attempt"


def test_a_rotated_key_is_used_from_the_next_attempt_without_a_restart(gateway_db: BudgetDb) -> None:
    census = CensusTransport("openai", [Text("one"), Text("two")])
    runs = [gateway_db.seed_run(), gateway_db.seed_run()]
    store = TenantProviderStore(kek=KEK)

    async def go(engine: AsyncEngine) -> None:
        units = SqlUnitOfWorkFactory(engine)
        await _save_key(units, store)
        made = _composer(units, census, _choices(units, store, BYOK))
        assembled = await made.assemble(await made.register(_spec()))
        await assembled.engine.run("One.", deps=_deps(runs[0], assembled.ceiling), usage_limits=LIMITS)
        await _save_key(units, store, ROTATED_KEY)
        await assembled.engine.run("Two.", deps=_deps(runs[1], assembled.ceiling), usage_limits=LIMITS)
        await _drop_key(units, store)

    gateway_db.run(go)
    assert [r.header("authorization") for r in census.requests] == [(f"Bearer {TENANT_KEY}",), (f"Bearer {ROTATED_KEY}",)]


def test_a_managed_choice_keeps_the_specs_row_and_fallback_and_only_tunes_the_main_model(gateway_db: BudgetDb) -> None:
    census = CensusTransport("anthropic", [Text("hi")])
    run = gateway_db.seed_run()
    store = TenantProviderStore(kek=KEK)
    managed = {"model_id": "anthropic:claude-opus-4-6", "provider": "anthropic", "billing_mode": "managed", "temperature": 0.2}

    async def go(engine: AsyncEngine) -> Any:
        units = SqlUnitOfWorkFactory(engine)
        made = _composer(units, census, _choices(units, store, managed))
        assembled = await made.assemble(await made.register(_spec()))
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        return assembled.engine.model

    model = gateway_db.run(go)
    assert len(model.chain) == 2, "the spec's own fallback stays"
    [request] = census.requests
    assert urlsplit(request.url).hostname == "api.anthropic.com" and request.header("x-api-key") == (FAKE_KEY,)
    assert json.loads(request.body)["temperature"] == 0.2
    [reservation] = gateway_db.reservations(run)
    assert reservation["actual"] > 0, "a managed run is the platform's spend, as before"


def test_the_brains_own_spec_and_an_agent_with_no_settings_and_managed_defaults_are_untouched(gateway_db: BudgetDb) -> None:
    store = TenantProviderStore(kek=KEK)

    async def go(engine: AsyncEngine) -> tuple[Any, Any]:
        units = SqlUnitOfWorkFactory(engine)
        hook = _choices(units, store, None)
        brain = await hook(type("Ref", (), {"name": "brain-designer"})())
        plain = await hook(type("Ref", (), {"name": WID})())
        return brain, plain

    assert gateway_db.run(go) == (None, None)


def test_byok_workspace_defaults_apply_to_an_agent_with_no_settings_of_its_own(gateway_db: BudgetDb) -> None:
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run()
    store = TenantProviderStore(kek=KEK)

    async def go(engine: AsyncEngine) -> None:
        units = SqlUnitOfWorkFactory(engine)
        await _save_key(units, store)
        async with units(Scope.system(CLIENT)) as uow:
            await store.set_defaults(uow.session, client_id=CLIENT, tenant_id=TENANT, updated_by="owner", defaults=WorkspaceModelDefaults(
                billing_mode="byok", default_llm="openrouter:openai/gpt-4.1-mini"))
        made = _composer(units, census, _choices(units, store, None))
        assembled = await made.assemble(await made.register(_spec()))
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        await _drop_key(units, store)
        async with units(Scope.system(CLIENT)) as uow:
            await store.set_defaults(uow.session, client_id=CLIENT, tenant_id=TENANT, updated_by="owner",
                                     defaults=WorkspaceModelDefaults())

    gateway_db.run(go)
    [request] = census.requests
    assert urlsplit(request.url).hostname == "openrouter.ai" and request.header("authorization") == (f"Bearer {TENANT_KEY}",)

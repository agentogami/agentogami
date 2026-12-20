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
from agentogami.kernel.events.registry import RUN_FAILURE_REASONS, SHOWN_FAILURE_REASONS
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


def _composer(units: SqlUnitOfWorkFactory, census: CensusTransport, hook: Any, chains: Any = None) -> Composer:
    return Composer(client_id=CLIENT, deploy=load_deploy(DEV_DEPLOY), units=units, budget=make_budget(RecordingEmit()),
                    secrets=_secrets(), ceiling=_ceiling, http_client=httpx.AsyncClient(transport=census), _model_choice_for=hook,
                    _model_chains=chains)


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
    # the registry's named reason, which a refused start and the run's `run.failed` carry for Studio's words
    assert refused.run_failure_reason == "byok_key_unavailable" in RUN_FAILURE_REASONS & SHOWN_FAILURE_REASONS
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
    # runtime's `_fail` copies this onto the run's `run.failed` (`reason`), so the Try chat says why, not "could not finish"
    assert getattr(stopped, "run_failure_reason", None) == "byok_key_unavailable"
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


# ---- managed defaults and models take effect (each test on its own tenant: the module shares one schema) ----------------------

def _spec_with_fallback(name: str = WID) -> AgentSpec:
    return AgentSpec.model_validate({
        "spec_version": 1, "name": name, "version": "1.0", "profile": "assist",
        "models": {"main": {"model": "anthropic:claude-opus-4-6", "max_output_tokens": 8192, "fallback": ["openai:gpt-5.4"]}},
        "instructions": "Answer in one word.", "budget": BUDGET,
    })


def _tenant_choices(units: SqlUnitOfWorkFactory, store: TenantProviderStore, tenant: str, saved: dict[str, Any] | None,
                    brain: str | None = None) -> AgentModelChoices:
    return AgentModelChoices(client_id=CLIENT, units=units, store=store, owner_of=lambda wid: tenant if wid == WID else None,
                             settings_of=lambda wid: saved, deployment_mode="cloud", brain_name=brain)


async def _save_defaults(units: SqlUnitOfWorkFactory, store: TenantProviderStore, tenant: str, **fields: Any) -> None:
    async with units(Scope.system(CLIENT)) as uow:
        await store.set_defaults(uow.session, client_id=CLIENT, tenant_id=tenant, updated_by="owner",
                                 defaults=WorkspaceModelDefaults(**fields))


def _run_managed(gateway_db: BudgetDb, census: CensusTransport, tenant: str, saved: dict[str, Any] | None,
                 defaults: dict[str, Any] | None, chains: Any = None) -> Any:
    run = gateway_db.seed_run()
    store = TenantProviderStore(kek=KEK)

    async def go(engine: AsyncEngine) -> Any:
        units = SqlUnitOfWorkFactory(engine)
        if defaults is not None:
            await _save_defaults(units, store, tenant, **defaults)
        made = _composer(units, census, _tenant_choices(units, store, tenant, saved), chains)
        assembled = await made.assemble(await made.register(_spec_with_fallback()))
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        return assembled.engine.model

    return gateway_db.run(go), gateway_db.reservations(run)


def test_a_saved_managed_default_model_runs_an_agent_without_settings_priced_and_with_the_normal_fallback(gateway_db: BudgetDb) -> None:
    census = CensusTransport("anthropic", [Text("hi")])
    model, [reservation] = _run_managed(gateway_db, census, "t-managed-default", None,
                                        {"billing_mode": "managed", "default_llm": "anthropic:claude-sonnet-4-6"})
    assert len(model.chain) == 2, "the spec's own fallback stays behind the chosen model"
    [request] = census.requests
    assert urlsplit(request.url).hostname == "api.anthropic.com" and request.header("x-api-key") == (FAKE_KEY,)
    assert json.loads(request.body)["model"] == "claude-sonnet-4-6", "the default, not the spec's claude-opus-4-6"
    assert reservation["status"] == "settled" and reservation["actual"] > 0, "a managed run is priced on the default's own row"


def test_a_managed_model_the_deployment_names_a_chain_for_runs_with_that_chain_not_the_specs(gateway_db: BudgetDb) -> None:
    """The owner's order (2026-12-19): an agent set to a model runs on it, then on the chain the deployment names for THAT model
    (the same model on the other gateway first), not the chain its build had for another model. Less the chosen model itself."""
    census = CensusTransport("openai", [Text("hi")])
    saved = {"model_id": "openai:gpt-5.4-mini", "provider": "openai", "billing_mode": "managed"}
    chains = {"openai:gpt-5.4-mini": ("anthropic:claude-sonnet-4-6", "openai:gpt-5.4-mini", "openai:gpt-5.4")}
    model, _ = _run_managed(gateway_db, census, "t-chain", saved, None, chains)
    assert [link.model_name for link in model.chain] == ["gpt-5.4-mini", "claude-sonnet-4-6", "gpt-5.4"]
    [request] = census.requests
    assert json.loads(request.body)["model"] == "gpt-5.4-mini"


def test_attack_a_managed_model_with_no_chain_of_its_own_keeps_the_specs_fallback(gateway_db: BudgetDb) -> None:
    """A per-model chain for another model never applies: the spec's own fallback stays, as before."""
    census = CensusTransport("anthropic", [Text("hi")])
    saved = {"model_id": "anthropic:claude-sonnet-4-6", "provider": "anthropic", "billing_mode": "managed"}
    chains = {"openai:gpt-5.4-mini": ("anthropic:claude-opus-4-6",)}
    model, _ = _run_managed(gateway_db, census, "t-no-chain", saved, None, chains)
    assert [link.model_name for link in model.chain] == ["claude-sonnet-4-6", "gpt-5.4"]


def test_without_saved_defaults_the_agent_keeps_the_model_it_was_built_with(gateway_db: BudgetDb) -> None:
    census = CensusTransport("anthropic", [Text("hi")])
    _run_managed(gateway_db, census, "t-never-saved", None, None)
    [request] = census.requests
    assert json.loads(request.body)["model"] == "claude-opus-4-6"


def test_an_agents_own_managed_model_takes_effect_over_the_default(gateway_db: BudgetDb) -> None:
    census = CensusTransport("openai", [Text("hi")])
    saved = {"model_id": "openai:gpt-5.4-mini", "provider": "openai", "billing_mode": "managed"}
    model, [reservation] = _run_managed(gateway_db, census, "t-agent-managed", saved,
                                        {"billing_mode": "managed", "default_llm": "anthropic:claude-sonnet-4-6"})
    [request] = census.requests
    assert urlsplit(request.url).hostname == "api.openai.com" and json.loads(request.body)["model"] == "gpt-5.4-mini"
    assert reservation["actual"] > 0


def test_attack_a_managed_model_the_deployment_does_not_serve_is_refused_and_nothing_is_sent(gateway_db: BudgetDb) -> None:
    """Never run on another model than the one chosen: a name no deploy row serves stops the assembly, naming Models & Providers."""
    from agentogami.contracts import SpecRejected
    census = CensusTransport("anthropic", [Text("hi")])
    saved = {"model_id": "anthropic:claude-unknown-9", "provider": "anthropic", "billing_mode": "managed"}
    with pytest.raises(SpecRejected, match="Models & Providers"):
        _run_managed(gateway_db, census, "t-unserved", saved, None)
    assert census.requests == []


def test_the_brain_default_applies_to_the_tenant_whose_run_is_assembled_and_to_no_other(gateway_db: BudgetDb) -> None:
    from agentogami.kernel.runtime.lifecycle import ASSEMBLY_SCOPE
    census = CensusTransport("anthropic", [Text("hi")])
    store = TenantProviderStore(kek=KEK)
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> tuple[Any, Any, Any, Any]:
        units = SqlUnitOfWorkFactory(engine)
        await _save_defaults(units, store, "t-brain", default_brain_model="anthropic:claude-sonnet-4-6")
        hook = _tenant_choices(units, store, "t-brain", None, brain="brain-designer")
        ref = type("Ref", (), {"name": "brain-designer", "spec_hash": "none"})()
        outside = await hook(ref)
        token = ASSEMBLY_SCOPE.set(Scope(client_id=CLIENT, tenant_id="t-other"))
        try:
            other = await hook(ref)
        finally:
            ASSEMBLY_SCOPE.reset(token)
        made = _composer(units, census, hook)
        brain_ref = await made.register(_spec_with_fallback("brain-designer"))
        token = ASSEMBLY_SCOPE.set(Scope(client_id=CLIENT, tenant_id="t-brain"))
        try:
            mine = await hook(brain_ref)
            assembled = await made.assemble(brain_ref)
        finally:
            ASSEMBLY_SCOPE.reset(token)
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        return outside, other, mine, assembled.engine.model

    outside, other, mine, model = gateway_db.run(go)
    assert outside is None and other is None, "outside a run's assembly, or for a tenant without saved defaults: the brain's own"
    assert mine.model == "anthropic:claude-sonnet-4-6" and mine.billing_mode == "managed"
    [request] = census.requests
    assert json.loads(request.body)["model"] == "claude-sonnet-4-6" and len(model.chain) == 2


def test_regression_a_tenant_that_saved_only_the_overage_switch_keeps_the_brains_and_agents_models(gateway_db: BudgetDb) -> None:
    """Saving defaults with no model chosen (empty ids, as the settings route stores a save of the overage switch alone) moves
    neither the brain nor an agent without settings of its own: both run on the models they ran on before."""
    from agentogami.kernel.runtime.lifecycle import ASSEMBLY_SCOPE
    census = CensusTransport("anthropic", [Text("hi"), Text("hi")])
    store = TenantProviderStore(kek=KEK)
    runs = (gateway_db.seed_run(), gateway_db.seed_run())

    async def go(engine: AsyncEngine) -> None:
        units = SqlUnitOfWorkFactory(engine)
        await _save_defaults(units, store, "t-overage-only", byok_overage_opt_in=True)
        hook = _tenant_choices(units, store, "t-overage-only", None, brain="brain-designer")
        made = _composer(units, census, hook)
        for spec, run in zip((_spec_with_fallback("brain-designer"), _spec_with_fallback()), runs):
            ref = await made.register(spec)
            token = ASSEMBLY_SCOPE.set(Scope(client_id=CLIENT, tenant_id="t-overage-only"))
            try:
                assembled = await made.assemble(ref)
            finally:
                ASSEMBLY_SCOPE.reset(token)
            await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)

    gateway_db.run(go)
    assert [json.loads(request.body)["model"] for request in census.requests] == ["claude-opus-4-6", "claude-opus-4-6"]


def test_regression_a_managed_agent_default_saved_as_byok_still_runs_managed(gateway_db: BudgetDb) -> None:
    """The click-through's failed run: a managed agent default stored with `billing_mode: byok` (an older client took the mode from
    the own-key embedding default) stopped every agent without settings with "not a provider that takes your own key", and nothing was
    sent. The mode follows the agent model's own provider, so the agent runs on the managed row."""
    census = CensusTransport("anthropic", [Text("hi")])
    _, [reservation] = _run_managed(gateway_db, census, "t-saved-as-byok", None, {
        "billing_mode": "byok", "default_llm": "managed:claude-sonnet-4-6", "default_embedding": "openrouter:baai/bge-m3"})
    [request] = census.requests
    assert urlsplit(request.url).hostname == "api.anthropic.com" and json.loads(request.body)["model"] == "claude-sonnet-4-6"
    assert reservation["actual"] > 0


def test_the_live_export_resolves_the_same_managed_choice_as_a_studio_run(gateway_db: BudgetDb) -> None:
    """`managed_main` (what Go live and Refresh put the main role on) reads the same effective settings as a run: the agent's own
    managed model, else the tenant's saved managed default; nothing for an own-key agent (its own route) or with no choice."""
    store = TenantProviderStore(kek=KEK)

    async def go(engine: AsyncEngine) -> list[Any]:
        units = SqlUnitOfWorkFactory(engine)
        own = {"model_id": "openai:gpt-5.4-mini", "provider": "openai", "billing_mode": "managed"}
        found = [await _tenant_choices(units, store, "t-live-none", None).managed_main(WID),
                 await _tenant_choices(units, store, "t-live-own", own).managed_main(WID),
                 await _tenant_choices(units, store, "t-live-own", BYOK).managed_main(WID)]
        await _save_defaults(units, store, "t-live-default", default_llm="managed:claude-sonnet-4-6")
        found.append(await _tenant_choices(units, store, "t-live-default", None).managed_main(WID))
        return found

    assert gateway_db.run(go) == [None, "openai:gpt-5.4-mini", None, "managed:claude-sonnet-4-6"]


def test_regression_a_saved_choice_on_an_agent_whose_own_model_is_no_longer_served_is_refused_by_name(
        gateway_db: BudgetDb, tmp_path: Path) -> None:
    """The agent was built on a row this deployment no longer serves, and the tenant saved a served managed model. The assembly
    refuses the spec by name before any choice is applied (it answered a KeyError 'main' before): nothing admitted, nothing sent."""
    from agentogami.contracts import SpecRejected
    retired = tmp_path / "deploy.yaml"
    retired.write_text(DEV_DEPLOY.read_text(encoding="utf-8").replace("claude-opus-4-6:", "claude-opus-retired:", 1),
                       encoding="utf-8")
    census = CensusTransport("anthropic", [Text("hi")])
    run = gateway_db.seed_run()
    store = TenantProviderStore(kek=KEK)
    saved = {"model_id": "anthropic:claude-sonnet-4-6", "provider": "anthropic", "billing_mode": "managed"}

    async def go(engine: AsyncEngine) -> None:
        units = SqlUnitOfWorkFactory(engine)
        ref = await _composer(units, census, None).register(_spec_with_fallback())
        later = Composer(client_id=CLIENT, deploy=load_deploy(retired), units=units, budget=make_budget(RecordingEmit()),
                         secrets=_secrets(), ceiling=_ceiling, http_client=httpx.AsyncClient(transport=census),
                         _model_choice_for=_tenant_choices(units, store, "t-retired-row", saved))
        with pytest.raises(SpecRejected) as refused:
            await later.assemble(ref)
        assert "claude-opus-4-6" in json.dumps(refused.value.report), "the refusal names the agent's own unserved model"

    gateway_db.run(go)
    assert census.requests == [], "nothing is sent"
    assert gateway_db.reservations(run) == [], "nothing is admitted"

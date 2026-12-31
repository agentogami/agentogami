"""Provider configuration tests for the shipped `deploy/dev.yaml` and client templates.

Verifies:
- `deploy/dev.yaml` declares the standard `anthropic` and `openai` providers with explicit windows, output ceilings,
  list prices, price sources/dates, and vault `SecretRef` keys;
- deploy-file providers act as a strict allowlist (unknown providers, unlisted models, missing key references, and
  unsupported wires are refused cleanly without leaking credentials);
- base URLs come solely from the deploy file (`ANTHROPIC_BASE_URL` / `OPENAI_BASE_URL` environment variables never
  divert traffic), SDK clients run with `max_retries=0`, and validation/assembly never fetch live model catalogs;
- `prod` refuses unpriced models, every shipped deploy file targets only declared vendor endpoints, and assembled roles
  execute offline over `CensusTransport` with exact reservation settlement.
"""
from __future__ import annotations

import json
import urllib.request
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
import yaml
from budget_harness import DEADLINE, RecordingEmit, SeededRun, make_budget
from gateway_harness import FAKE_KEY, BudgetDb, StopFlag, offline
from pydantic_ai.models.wrapper import WrapperModel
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
    Secret,
    SecretErrorKind,
    SecretRef,
    SecretUnavailable,
    SpecRejected,
)
from agentogami.hosts.new import create_client
from agentogami.kernel.compose import Composer, DeploySpec, load_deploy, validate
from agentogami.kernel.compose.validation import checked
from agentogami.kernel.gateway import GovernedModel, ProviderModel, build_model
from agentogami.kernel.gateway.pricing import Prices, request_bound, usage_cost
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import CensusTransport, Text

REPO = Path(__file__).resolve().parents[3]
DEV_DEPLOY = REPO / "deploy" / "dev.yaml"
SHIPPED_PROVIDERS = ("anthropic", "openai")
OPUS = "claude-opus-4-6"
SONNET = "claude-sonnet-4-6"
GPT_MAIN = "gpt-5.4"
GPT_MINI = "gpt-5.4-mini"
ANTHROPIC_KEY_REF = SecretRef(secret="anthropic_api_key")
OPENAI_KEY_REF = SecretRef(secret="openai_api_key")
OTHER_KEY = "sk-another-variable-not-the-reference"
BUDGET = {"mode": "brake", "currency": "USD", "per_run": 0.5, "per_deployment_day": 50.0}
LIMITS = UsageLimits(count_tokens_before_request=False)

PROVIDER_MODELS = {
    "anthropic": {"primary": (OPUS, 8192), "secondary": (SONNET, 4096)},
    "openai": {"primary": (GPT_MAIN, 8192), "secondary": (GPT_MINI, 4096)},
}
APPROVED_VENDOR_HOSTS = {
    "anthropic": ("https", "api.anthropic.com", ""),
    "openai": ("https", "api.openai.com", "/v1"),
    "openrouter": ("https", "openrouter.ai", "/api/v1"),
}


def _spec(model: str, max_output_tokens: int, *, fallback: Sequence[str] = (), name: str = "provider-probe") -> AgentSpec:
    return AgentSpec.model_validate({
        "spec_version": 1,
        "name": name,
        "version": "1.0",
        "profile": "assist",
        "models": {"main": {"model": model, "max_output_tokens": max_output_tokens, "fallback": list(fallback)}},
        "instructions": "You are a probe of the shipped provider config. Answer in one word.",
        "budget": BUDGET,
    })


def _role_spec(role: str, provider: str) -> AgentSpec:
    model, max_output_tokens = PROVIDER_MODELS[provider][role]
    return _spec(f"{provider}:{model}", max_output_tokens, name=f"{role}-{provider}")


def _raw() -> dict[str, Any]:
    return load_deploy(DEV_DEPLOY).model_dump(mode="json")


def _in(environment: str, raw: dict[str, Any] | None = None) -> DeploySpec:
    data = _raw() if raw is None else raw
    return DeploySpec.model_validate({**data, "environment": environment})


def _load_edited(tmp_path: Path, raw: dict[str, Any]) -> DeploySpec:
    path = tmp_path / "deploy" / "dev.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(yaml.safe_dump(raw).encode("utf-8"))
    return load_deploy(path)


def _rules(report: Any) -> list[tuple[str, str]]:
    return [(refusal.rule, refusal.where) for refusal in report.refusals]


def _prices(deploy: DeploySpec, provider: str, model: str) -> Prices:
    return Prices(**deploy.providers[provider].models[model].prices.model_dump())


def _build(units: SqlUnitOfWorkFactory, deploy: DeploySpec, provider: str, model: str, max_output_tokens: int,
           http_client: httpx.AsyncClient) -> GovernedModel:
    spec = deploy.providers[provider]
    prices = _prices(deploy, provider, model)
    return build_model(
        "main",
        ProviderModel(wire=spec.wire, base_url=spec.base_url, model_name=model, api_key=Secret(FAKE_KEY),
                      max_output_tokens=max_output_tokens, unbilled_errors_source=spec.unbilled_errors_source,
                      window=spec.models[model].window),
        budget=make_budget(RecordingEmit()),
        units=units,
        bound=request_bound(prices, max_output_tokens),
        cost=usage_cost(prices),
        http_client=http_client,
    )


class _CountingSecrets(EnvSecretResolver):
    def __init__(self, environ: dict[str, str]) -> None:
        super().__init__(environ=environ)
        self.resolved: list[str] = []

    async def resolve(self, ref: SecretRef) -> Secret:
        self.resolved.append(ref.secret)
        return await super().resolve(ref)


def _scope() -> RunScope:
    return RunScope(
        allowed_tools=frozenset(),
        limits=Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=5_000_000),
        depth=0,
        deadline=DEADLINE,
    )


async def _ceiling(spec: AgentSpec) -> RunScope:
    return _scope()


def _composer(units: SqlUnitOfWorkFactory, deploy: DeploySpec, secrets: EnvSecretResolver,
              census: CensusTransport) -> Composer:
    return Composer(client_id="c1", deploy=deploy, units=units, budget=make_budget(RecordingEmit()), secrets=secrets,
                    ceiling=_ceiling, http_client=httpx.AsyncClient(transport=census))


def _deps(run: SeededRun, scope: RunScope) -> RunDeps:
    identity = RunIdentity(
        principal=Principal(client_id="c1", tenant_id=run.tenant_id, subject_id=run.subject_id,
                            kind=PrincipalKind.USER, scopes=frozenset()),
        acting_as=None,
        session_id=run.session_id,
        run_id=run.run_id,
        segment_id=run.segment_id,
        root_run_id=run.run_id,
        parent_run_id=None,
        policy_revision=0,
        generation=run.fence.generation,
    )
    return RunDeps(identity=identity, scope=scope, stop=StopFlag())


def _shipped_keys() -> dict[str, str]:
    return {
        variable_for(ANTHROPIC_KEY_REF): FAKE_KEY,
        variable_for(OPENAI_KEY_REF): FAKE_KEY,
        "ANTHROPIC_API_KEY": OTHER_KEY,
        "OPENAI_API_KEY": OTHER_KEY,
    }


def test_the_shipped_dev_file_holds_standard_provider_config() -> None:
    deploy = load_deploy(DEV_DEPLOY)
    assert deploy.environment == "dev"
    assert tuple(deploy.providers) == SHIPPED_PROVIDERS
    wires = {name: (spec.wire, spec.base_url, spec.api_key) for name, spec in deploy.providers.items()}
    assert wires == {
        "anthropic": ("anthropic", "https://api.anthropic.com", ANTHROPIC_KEY_REF),
        "openai": ("openai", "https://api.openai.com/v1", OPENAI_KEY_REF),
    }
    assert variable_for(ANTHROPIC_KEY_REF) == "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY"
    assert variable_for(OPENAI_KEY_REF) == "AGENTOGAMI_SECRET_OPENAI_API_KEY"
    assert tuple(deploy.providers["anthropic"].models) == (OPUS, SONNET)
    assert tuple(deploy.providers["openai"].models) == (GPT_MAIN, GPT_MINI)
    assert deploy.providers["anthropic"].models[OPUS].window == 200_000
    assert deploy.providers["anthropic"].models[OPUS].max_output == 64_000
    assert deploy.providers["anthropic"].models[SONNET].price_date == date(2026, 11, 6)
    assert deploy.providers["openai"].models[GPT_MAIN].price_date == date(2026, 11, 18)


def test_the_shipped_roles_validate_in_every_environment() -> None:
    for environment in ("dev", "test", "prod"):
        deploy = _in(environment)
        for provider in SHIPPED_PROVIDERS:
            for role in PROVIDER_MODELS[provider]:
                report = validate(_role_spec(role, provider), deploy)
                assert (environment, provider, role, report.refusals) == (environment, provider, role, ())


@pytest.mark.parametrize("other", ["openrouter", "gemini", "Anthropic", "OPENAI", "anthropic "])
def test_a_provider_off_the_shipped_file_is_refused(other: str) -> None:
    deploy = load_deploy(DEV_DEPLOY)
    if other != other.strip():
        for model, fallback in ((f"{other}:{OPUS}", []), (f"anthropic:{OPUS}", [f"{other}:{SONNET}"])):
            with pytest.raises(ValueError, match="pattern"):
                _spec(model, 8192, fallback=fallback)
        return
    picks = {
        "main": _spec(f"{other}:{OPUS}", 8192),
        "fallback": _spec(f"anthropic:{OPUS}", 8192, fallback=[f"{other}:{SONNET}"]),
    }
    for where, spec in picks.items():
        roles, report = checked(spec, deploy)
        at = "models.main" if where == "main" else "models.main.fallback.0"
        assert _rules(report) == [("model-unresolved", at)]
        [refusal] = report.refusals
        assert f"the deploy file has no provider {other}" in refusal.message
        assert "its providers are the allowlist" in (refusal.hint or "")
        text = json.dumps(report.as_report())
        assert ANTHROPIC_KEY_REF.secret not in text and OPENAI_KEY_REF.secret not in text
        if where == "main":
            assert roles == {}
        else:
            assert roles["main"].fallbacks == ()
        with pytest.raises(SpecRejected) as refused:
            offline(lambda units, spec=spec: _composer(units, deploy, _CountingSecrets({}), CensusTransport(
                "anthropic", [])).register(spec))
        assert [item["rule"] for item in refused.value.report["refusals"]] == ["model-unresolved"]  # type: ignore[index]


@pytest.mark.parametrize(
    "model",
    [
        "openrouter/anthropic/claude-sonnet-5",
        "api/claude-opus-4-6",
        "unlisted-model-v1",
        "claude-haiku-unlisted",
    ],
)
def test_a_model_the_shipped_file_does_not_list_is_refused(model: str) -> None:
    deploy = load_deploy(DEV_DEPLOY)
    for provider in SHIPPED_PROVIDERS:
        roles, report = checked(_spec(f"{provider}:{model}", 4096), deploy)
        assert _rules(report) == [("model-unresolved", "models.main")]
        assert f"provider {provider} lists no model {model}" in report.refusals[0].message
        assert roles == {}


@pytest.mark.parametrize(
    "key",
    [
        pytest.param(None, id="missing"),
        pytest.param({"secret": ""}, id="blank-reference"),
        pytest.param({"secret": "   "}, id="spaces-reference"),
        pytest.param(OTHER_KEY, id="a-value-in-place-of-a-reference"),
        pytest.param({}, id="empty-mapping"),
    ],
)
def test_a_provider_without_a_key_reference_is_refused(tmp_path: Path, key: Any) -> None:
    raw = _raw()
    if key is None:
        del raw["providers"]["anthropic"]["api_key"]
    else:
        raw["providers"]["anthropic"]["api_key"] = key
    with pytest.raises(SpecRejected) as refused:
        _load_edited(tmp_path, raw)
    text = " | ".join(refused.value.report["refusals"])  # type: ignore[index]
    assert "providers.anthropic.api_key" in text
    assert OTHER_KEY not in text and OTHER_KEY not in repr(refused.value)


@pytest.mark.parametrize("wire", ["google", "bedrock", "Anthropic", "openai-responses", "Gemini", ""])
def test_a_wrong_wire_is_refused(tmp_path: Path, wire: str) -> None:
    raw = _raw()
    raw["providers"]["anthropic"]["wire"] = wire
    with pytest.raises(SpecRejected) as refused:
        _load_edited(tmp_path, raw)
    assert refused.value.report == {  # type: ignore[comparison-overlap]
        "refusals": ["dev.yaml: providers.anthropic.wire: Input should be 'anthropic', 'openai' or 'gemini'"]
    }


def _sdk_model(model: Any) -> Any:
    inner = model.wrapped
    while isinstance(inner, WrapperModel):
        inner = inner.wrapped
    return inner


def test_the_base_urls_are_the_deploy_files_and_no_env_moves_them(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"):
        monkeypatch.setenv(name, "https://elsewhere.test/api")
    shipped = load_deploy(DEV_DEPLOY)
    raw = _raw()
    raw["providers"]["anthropic"]["base_url"] = "https://gw.test/api/anthropic/"
    raw["providers"]["openai"]["base_url"] = "https://gw.test/api/openai/v1"
    edited = DeploySpec.model_validate(raw)

    async def go(units: SqlUnitOfWorkFactory) -> dict[str, tuple[str, str, int]]:
        seen = {}
        for label, deploy in (("shipped", shipped), ("edited", edited)):
            for provider in SHIPPED_PROVIDERS:
                model_name = PROVIDER_MODELS[provider]["primary"][0]
                census = CensusTransport(deploy.providers[provider].wire, [])
                model = _build(units, deploy, provider, model_name, 8192, httpx.AsyncClient(transport=census))
                sdk_model = _sdk_model(model)
                client = sdk_model.client  # type: ignore[attr-defined]
                seen[f"{label} {provider}"] = (type(sdk_model).__name__, str(client.base_url), client.max_retries)
        return seen

    assert offline(go) == {
        "shipped anthropic": ("AnthropicModel", "https://api.anthropic.com", 0),
        "shipped openai": ("_CacheWriteChatModel", "https://api.openai.com/v1/", 0),
        "edited anthropic": ("AnthropicModel", "https://gw.test/api/anthropic/", 0),
        "edited openai": ("_CacheWriteChatModel", "https://gw.test/api/openai/v1/", 0),
    }


def test_validate_and_build_fetch_no_model_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    def no_call(*args: Any, **kwargs: Any) -> None:
        calls.append(args)
        raise OSError("blocked")

    monkeypatch.setattr(urllib.request, "urlopen", no_call)
    deploy = load_deploy(DEV_DEPLOY)
    census = {wire: CensusTransport(wire, []) for wire in ("anthropic", "openai")}

    async def go(units: SqlUnitOfWorkFactory) -> None:
        for provider in SHIPPED_PROVIDERS:
            for role, (model, max_output_tokens) in PROVIDER_MODELS[provider].items():
                assert validate(_role_spec(role, provider), deploy).ok
                wire = deploy.providers[provider].wire
                _build(units, deploy, provider, model, max_output_tokens, httpx.AsyncClient(transport=census[wire]))

    offline(go)
    assert calls == []
    assert [transport.requests for transport in census.values()] == [[], []]


def test_unpriced_model_refused_in_prod(tmp_path: Path) -> None:
    for provider in SHIPPED_PROVIDERS:
        for role in PROVIDER_MODELS[provider]:
            assert validate(_role_spec(role, provider), _in("prod")).ok
    raw = _raw()
    raw["providers"]["anthropic"]["models"][OPUS]["prices"].update(input=0, output=0)
    spec = _role_spec("primary", "anthropic")
    for environment in ("dev", "test", "prod"):
        report = validate(spec, _in(environment, raw))
        expected = [("unpriced", "models.main")] if environment == "prod" else []
        assert (environment, _rules(report)) == (environment, expected)
    [refusal] = validate(spec, _in("prod", raw)).refusals
    assert f"anthropic:{OPUS} is unpriced in prod" in refusal.message
    for missing in ("prices", "price_source", "price_date"):
        for environment in ("dev", "prod"):
            edited = _raw()
            edited["environment"] = environment
            del edited["providers"]["anthropic"]["models"][OPUS][missing]
            with pytest.raises(SpecRejected) as refused:
                _load_edited(tmp_path, edited)
            assert refused.value.report == {  # type: ignore[comparison-overlap]
                "refusals": [f"dev.yaml: providers.anthropic.models.{OPUS}.{missing}: Field required"]
            }


def test_every_shipped_deploy_file_uses_declared_vendor_endpoints_only(tmp_path: Path) -> None:
    files = (
        sorted((REPO / "deploy").glob("*.yaml"))
        + sorted((REPO / "examples").glob("*/deploy/*.yaml"))
        + sorted(
            path
            for path in list((REPO / "clients").glob("*/deploy/*.yaml")) + list((REPO / "clients").glob("*/deploy/presets/*/*.yaml"))
            if not path.name.endswith((".plans.yaml", ".models.yaml"))
        )
    )
    assert DEV_DEPLOY in files
    assert REPO / "clients" / "brain" / "deploy" / "dev.yaml" in files
    generated = create_client("template-probe", tmp_path / "template-probe").target
    template = sorted((generated / "deploy").glob("*.yaml"))
    assert [path.name for path in template] == ["dev.yaml", "prod.yaml"]
    # A model server of the stack itself (`server: ollama` or `vllm`): plain http to a service that a compose file of deploy/ runs,
    # so a shipped file never sends a prompt to a server outside this machine under a local name.
    services = {name for compose in (REPO / "deploy").glob("compose.*.yml")
                for name in yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]}
    problems = []
    for path in files + template:
        where = f"agentogami new template-probe: {path.relative_to(generated).as_posix()}" if path in template else path.relative_to(REPO).as_posix()
        for name, provider in load_deploy(path).providers.items():
            url = urlsplit(provider.base_url)
            expected = APPROVED_VENDOR_HOSTS.get(name)
            if provider.server != "gateway" and url.hostname in services:
                expected = ("http", url.hostname, "/v1")
            if expected is None or (url.scheme, url.hostname, url.path.rstrip("/")) != expected:
                problems.append(f"{where}: provider {name} ({provider.wire}) has unexpected base_url {provider.base_url!r}")
    assert problems == []


@pytest.mark.postgres
@pytest.mark.parametrize("provider", SHIPPED_PROVIDERS)
def test_the_shipped_roles_build_and_reach_vendor_wire_on_the_census(gateway_db: BudgetDb, provider: str) -> None:
    deploy = load_deploy(DEV_DEPLOY)
    wire = deploy.providers[provider].wire
    key_ref = deploy.providers[provider].api_key
    roles = PROVIDER_MODELS[provider]
    census = CensusTransport(wire, [Text("hi") for _ in roles])
    secrets = _CountingSecrets(_shipped_keys())
    runs = {role: gateway_db.seed_run() for role in roles}

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        made = _composer(SqlUnitOfWorkFactory(engine), deploy, secrets, census)
        seen = {}
        for role in roles:
            assembled = await made.assemble(await made.register(_role_spec(role, provider)))
            result = await assembled.engine.run("Say hi.", deps=_deps(runs[role], assembled.ceiling), usage_limits=LIMITS)
            sdk_m = _sdk_model(assembled.engine.model)
            seen[role] = (result.output, sdk_m.client.max_retries)  # type: ignore[union-attr]
        return seen

    seen = gateway_db.run(go)
    assert seen == {role: ("hi", 0) for role in roles}
    assert secrets.resolved == [key_ref.secret] * (2 * len(roles))
    expected_host = {"anthropic": "api.anthropic.com", "openai": "api.openai.com"}[provider]
    expected_path = {"anthropic": "/v1/messages", "openai": "/v1/chat/completions"}[wire]
    auth = {"anthropic": ("x-api-key", FAKE_KEY), "openai": ("authorization", f"Bearer {FAKE_KEY}")}[wire]
    limit_key = {"anthropic": "max_tokens", "openai": "max_completion_tokens"}[wire]
    reservations = {role: gateway_db.reservations(runs[role]) for role in roles}
    assert len(census.requests) == len(roles)
    assert census.check(row["attempt_id"] for rows in reservations.values() for row in rows) == []
    for (role, (model_name, limit)), request in zip(roles.items(), census.requests):
        url = urlsplit(request.url)
        body = json.loads(request.body)
        assert (role, url.scheme, url.hostname, url.path) == (role, "https", expected_host, expected_path)
        assert (role, request.model, body[limit_key]) == (role, model_name, limit)
        assert request.header(auth[0]) == (auth[1],)
        assert OTHER_KEY.encode() not in request.body and FAKE_KEY.encode() not in request.body
        [reservation] = reservations[role]
        assert request.attempt_ids == (reservation["attempt_id"],)
        p_spec = deploy.providers[provider].models[model_name].prices
        # Census `Text` reports 100 input and 20 output tokens.
        expected_cost = (100 * p_spec.input + 20 * p_spec.output) // 1_000_000
        assert (role, reservation["status"], reservation["actual"]) == (role, "settled", expected_cost)
        assert reservation["bound"] >= reservation["actual"]


@pytest.mark.postgres
def test_a_stale_selection_never_runs_and_is_never_swapped(gateway_db: BudgetDb) -> None:
    shipped = load_deploy(DEV_DEPLOY)
    raw = _raw()
    raw["providers"]["elsewhere"] = {**raw["providers"]["openai"], "base_url": "https://elsewhere.test/api/v1"}
    older = DeploySpec.model_validate(raw)
    census = CensusTransport("openai", [Text("never")])
    secrets = _CountingSecrets(_shipped_keys())
    spec = _spec(f"elsewhere:{GPT_MINI}", 4096, fallback=[f"openai:{GPT_MINI}"], name="stale-pick")

    async def go(engine: AsyncEngine) -> SpecRejected:
        units = SqlUnitOfWorkFactory(engine)
        ref = await _composer(units, older, secrets, census).register(spec)
        with pytest.raises(SpecRejected) as refused:
            await _composer(units, shipped, secrets, census).assemble(ref)
        return refused.value

    refused = gateway_db.run(go)
    [refusal] = refused.report["refusals"]  # type: ignore[index]
    assert (refusal["rule"], refusal["where"]) == ("model-unresolved", "models.main")
    assert "the deploy file has no provider elsewhere" in refusal["message"]
    assert secrets.resolved == [] and census.requests == []


@pytest.mark.postgres
def test_an_unresolvable_key_is_refused_and_never_swapped(gateway_db: BudgetDb) -> None:
    environ = {"ANTHROPIC_API_KEY": OTHER_KEY, "OPENAI_API_KEY": OTHER_KEY}
    secrets = _CountingSecrets(environ)
    census = CensusTransport("anthropic", [Text("never")])
    spec = _spec(f"anthropic:{OPUS}", 8192, fallback=[f"anthropic:{SONNET}"], name="keyless")

    async def go(engine: AsyncEngine) -> SecretUnavailable:
        made = _composer(SqlUnitOfWorkFactory(engine), load_deploy(DEV_DEPLOY), secrets, census)
        ref = await made.register(spec)
        with pytest.raises(SecretUnavailable) as unavailable:
            await made.assemble(ref)
        return unavailable.value

    error = gateway_db.run(go)
    assert (error.name, error.kind) == (ANTHROPIC_KEY_REF.secret, SecretErrorKind.NOT_CONFIGURED)
    assert OTHER_KEY not in str(error) and OTHER_KEY not in repr(error)
    assert secrets.resolved == [ANTHROPIC_KEY_REF.secret]
    assert census.requests == []

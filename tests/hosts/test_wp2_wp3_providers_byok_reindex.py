"""WP2/WP3 attack tests: the provider vault, the Cloud SSRF lock, the BYOK plan gate and run cap, the BYOK egress proxy,
the usage ledger's honesty rules, the per-agent model capability gate, and the knowledge re-index's failure isolation.

Offline (tests/conftest.py blocks the network): sessions, kernels and upstreams are in-process fakes. Each guard is tested by its
attack: the forbidden thing is refused, and nothing secret leaks into the answer."""
from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.dml import Delete, Insert, Update

from agentogami.contracts import Principal, PrincipalKind, Secret, SecretErrorKind, SecretUnavailable, TenantScope
from agentogami.hosts import byok_egress
from agentogami.hosts.byok_egress import (
    GATEWAY_HEADER,
    byok_egress_router,
    egress_token,
    invalidate_byok_cache,
    workspace_gateway_secret,
)
from agentogami.hosts.knowledge_reindex import ReindexManager
from agentogami.hosts.tenant_providers import (
    BYOK_REFUSED,
    BYOK_UNLIMITED,
    ByokAllowance,
    ByokEntitlementError,
    ProviderSSRFRefused,
    TenantProviderStore,
    assert_safe_provider_url,
    byok_allowance_from_features,
)
from agentogami.hosts.usage_ledger import estimate_provider_cost_micros, export_usage_csv
from agentogami.kernel.gateway.catalog import resolve_model

KEK = b"k" * 32
PLANTED = "sk-planted-secret-0123456789abcd"
MASTER = "m" * 64


# ---- a fake session that keeps one credential row ------------------------------------------------------------------------


class _Result:
    def __init__(self, row: dict[str, Any] | None, rowcount: int = 0) -> None:
        self._row, self.rowcount = row, rowcount

    def mappings(self) -> "_Result":
        return self

    def first(self) -> dict[str, Any] | None:
        return self._row

    def all(self) -> list[dict[str, Any]]:
        return [] if self._row is None else [self._row]


class FakeSession:
    def __init__(self) -> None:
        self.row: dict[str, Any] | None = None

    async def execute(self, stmt: Any, params: Any = None) -> _Result:
        if isinstance(stmt, Insert):
            compiled = stmt.compile(dialect=postgresql.dialect())
            names = ("client_id", "tenant_id", "provider_id", "wire", "base_url", "key_version", "dek_wrapped",
                     "ciphertext", "nonce", "key_suffix")
            self.row = {name: compiled.params[name] for name in names}
            return _Result(None, 1)
        if isinstance(stmt, (Update, Delete)):
            had = self.row is not None
            if isinstance(stmt, Delete):
                self.row = None
            return _Result(None, 1 if had else 0)
        return _Result(self.row)   # a select: the one row, whatever the WHERE (a row moved to another tenant)


def _store() -> TenantProviderStore:
    return TenantProviderStore(kek=KEK)


def _save(session: FakeSession, store: TenantProviderStore, **kw: Any) -> dict[str, Any]:
    args = dict(client_id="c1", tenant_id="t1", provider_id="openai", raw_key=PLANTED, base_url=None,
                updated_by="u1", deployment_mode="cloud")
    args.update(kw)
    return asyncio.run(store.set_key(session, **args))


# ---- the vault ----------------------------------------------------------------------------------------------------------


def test_a_saved_key_is_sealed_masked_and_opens_only_for_its_own_tenant_provider_and_address() -> None:
    session, store = FakeSession(), _store()
    saved = _save(session, store)
    assert saved["key_suffix"] == PLANTED[-4:] and PLANTED not in repr(saved)
    assert PLANTED.encode() not in bytes(session.row["ciphertext"]) and PLANTED.encode() not in bytes(session.row["dek_wrapped"])
    secret, wire, address = asyncio.run(store.resolve_key(session, client_id="c1", tenant_id="t1", provider_id="openai"))
    assert secret.reveal() == PLANTED and wire == "openai" and address == "https://api.openai.com/v1"
    for attack in ({"tenant_id": "t2"}, {"client_id": "c2"}, {"provider_id": "anthropic"}):
        args = {"client_id": "c1", "tenant_id": "t1", "provider_id": "openai", **attack}
        with pytest.raises(SecretUnavailable) as refused:
            asyncio.run(store.resolve_key(session, **args))
        assert PLANTED not in str(refused.value)


def test_a_redirected_address_or_another_kek_does_not_open_the_key() -> None:
    session, store = FakeSession(), _store()
    _save(session, store)
    session.row["base_url"] = "https://attacker.example/v1"   # the row now points the key at another host
    with pytest.raises(SecretUnavailable):
        asyncio.run(store.resolve_key(session, client_id="c1", tenant_id="t1", provider_id="openai"))
    session2 = FakeSession()
    _save(session2, store)
    with pytest.raises(SecretUnavailable):
        asyncio.run(TenantProviderStore(kek=b"x" * 32).resolve_key(session2, client_id="c1", tenant_id="t1", provider_id="openai"))


@pytest.mark.parametrize("bad", ["short", "sk-has space-0123456789", "sk-line\nbreak-0123456789", "sk-ünïcode-0123456789"])
def test_a_malformed_key_is_refused_before_anything_is_stored(bad: str) -> None:
    session = FakeSession()
    with pytest.raises(ValueError) as refused:
        _save(session, _store(), raw_key=bad)
    assert session.row is None and bad not in str(refused.value)


def test_cloud_refuses_to_seal_keys_under_the_development_fallback_kek() -> None:
    session = FakeSession()
    fallback = TenantProviderStore(environ={})
    with pytest.raises(ValueError, match="AGENTOGAMI_PROVIDER_KEK"):
        _save(session, fallback)
    assert session.row is None
    _save(session, fallback, deployment_mode="self_hosted")   # a self-hosted install may use it
    assert session.row is not None


# ---- the Cloud SSRF lock ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("provider,url", [
    ("openai", "http://127.0.0.1:8080/v1"),
    ("openai", "http://169.254.169.254/latest"),
    ("anthropic", "https://evil.example"),
    ("openrouter", "http://10.0.0.5/v1"),
    ("ollama", None),
    ("vllm", "http://192.168.1.4:8000/v1"),
    ("compatible", "https://api.example.com/v1"),
    ("bedrock", "https://127.0.0.1/anthropic"),
    ("bedrock", "http://bedrock-mantle.eu-central-1.api.aws/anthropic"),
    ("nosuch", None),
])
def test_cloud_refuses_every_non_pinned_or_private_endpoint(provider: str, url: str | None) -> None:
    with pytest.raises(ProviderSSRFRefused):
        assert_safe_provider_url(provider, url, deployment_mode="cloud")


def test_cloud_pins_the_official_origin_and_self_hosted_allows_local() -> None:
    assert assert_safe_provider_url("openai", None, deployment_mode="cloud") == ("openai", "https://api.openai.com/v1")
    assert assert_safe_provider_url("gemini", None, deployment_mode="cloud")[0] == "gemini"
    assert assert_safe_provider_url("ollama", None, deployment_mode="self_hosted") == ("openai", "http://localhost:11434/v1")
    with pytest.raises(ProviderSSRFRefused):
        assert_safe_provider_url("vllm", "http://user:pw@host:8000/v1", deployment_mode="self_hosted")


# ---- the plan gate and the run cap --------------------------------------------------------------------------------------


@pytest.mark.parametrize("features", [
    None, {}, {"live_agents": 3}, {"byok_included_runs": None}, {"byok_included_runs": -1}, {"byok_included_runs": True},
    {"byok_included_runs": "25000"}, {"byok_included_runs": 2.5},
])
def test_a_plan_without_a_whole_byok_run_allowance_refuses_byok(features: Any) -> None:
    """Attack: a plan file that omits or garbles the allowance never opens BYOK (fail closed)."""
    allowance = byok_allowance_from_features(features)
    assert allowance == BYOK_REFUSED
    with pytest.raises(ByokEntitlementError) as refused:
        _store().check_plan_entitlement(allowance)
    assert refused.value.code == "byok_not_in_plan"


def test_the_allowance_is_read_from_the_plan_features_not_from_code() -> None:
    allowance = byok_allowance_from_features({"byok_included_runs": 7, "byok_overage_credits_per_run": 2})
    assert allowance == ByokAllowance(allowed=True, included_runs=7, overage_credits_per_run=2)
    _store().check_plan_entitlement(allowance)
    _store().check_plan_entitlement(BYOK_UNLIMITED)
    for bad in (0, -1, True, "1", None):
        assert byok_allowance_from_features({"byok_included_runs": 7, "byok_overage_credits_per_run": bad}) \
            .overage_credits_per_run is None, "no paid overage unless the plan names a positive whole price"


def test_the_run_cap_pauses_at_the_cap_unless_the_plan_offers_overage_and_the_tenant_opts_in() -> None:
    store = _store()
    capped = ByokAllowance(allowed=True, included_runs=3, overage_credits_per_run=2)
    assert store.check_run_cap(capped, byok_runs_this_month=2, overage_opt_in=False) == 0
    with pytest.raises(ByokEntitlementError) as refused:
        store.check_run_cap(capped, byok_runs_this_month=3, overage_opt_in=False)
    assert refused.value.code == "byok_run_limit_reached"
    assert store.check_run_cap(capped, byok_runs_this_month=3, overage_opt_in=True) == 2
    no_overage = ByokAllowance(allowed=True, included_runs=3)
    with pytest.raises(ByokEntitlementError, match="Upgrade your plan[.]"):
        store.check_run_cap(no_overage, byok_runs_this_month=3, overage_opt_in=True)
    assert store.check_run_cap(BYOK_UNLIMITED, byok_runs_this_month=10**9, overage_opt_in=False) == 0
    with pytest.raises(ByokEntitlementError):
        store.check_run_cap(BYOK_REFUSED, byok_runs_this_month=0, overage_opt_in=True)


# ---- the BYOK egress proxy ----------------------------------------------------------------------------------------------


class _EgressStore:
    def __init__(self, wire: str, url: str) -> None:
        self.wire, self.url, self.calls, self.gone = wire, url, 0, False

    async def resolve_key(self, session: Any, *, client_id: str, tenant_id: str, provider_id: str):
        self.calls += 1
        if self.gone:
            raise SecretUnavailable(provider_id, SecretErrorKind.NOT_CONFIGURED)
        return Secret(PLANTED), self.wire, self.url


def _kernel() -> Any:
    @contextlib.asynccontextmanager
    async def units(scope: Any):
        yield SimpleNamespace(session=None)
    return SimpleNamespace(host=SimpleNamespace(settings=SimpleNamespace(client_id="c1"), units=units))


class _Body(httpx.AsyncByteStream):
    """A streamed upstream body, as a real provider answers (httpx pre-reads a body given as `content`/`json`)."""

    async def __aiter__(self):
        yield b'{"ok": true}'


def _egress(wire: str, provider: str, url: str):
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=_Body())

    store = _EgressStore(wire, url)

    async def owner(ws: str) -> str | None:
        return "t1" if ws == "ws1" else None

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    app = FastAPI()
    app.include_router(byok_egress_router(_kernel(), store, gateway_master_secret=MASTER, workspace_owner_fn=owner,
                                          http_client=client))
    invalidate_byok_cache("c1", "t1")
    return TestClient(app), store, seen


@pytest.mark.parametrize("headers", [{}, {GATEWAY_HEADER: "forged"}, {GATEWAY_HEADER: egress_token(MASTER, "ws2")},
                                     {"authorization": f"Bearer {egress_token(MASTER, 'ws2')}"},
                                     {GATEWAY_HEADER: workspace_gateway_secret(MASTER, "ws1")},
                                     {"x-api-key": workspace_gateway_secret(MASTER, "ws1")}])
def test_the_egress_proxy_refuses_a_missing_forged_or_other_workspace_assertion(headers: dict[str, str]) -> None:
    client, store, seen = _egress("openai", "openai", "https://api.openai.com/v1")
    answer = client.post("/internal/byok-egress/ws1/openai/v1/chat/completions", headers=headers, json={})
    assert answer.status_code == 401 and not seen and store.calls == 0 and PLANTED not in answer.text


@pytest.mark.parametrize("wire,provider,url,header,value", [
    ("openai", "openai", "https://api.openai.com/v1", "authorization", f"Bearer {PLANTED}"),
    ("anthropic", "anthropic", "https://api.anthropic.com", "x-api-key", PLANTED),
    ("gemini", "gemini", "https://generativelanguage.googleapis.com", "x-goog-api-key", PLANTED),
])
def test_the_egress_proxy_injects_the_key_in_its_wire_header_and_strips_a_key_from_the_query(wire, provider, url, header, value) -> None:
    client, _store_, seen = _egress(wire, provider, url)
    ok = egress_token(MASTER, "ws1")
    answer = client.post(f"/internal/byok-egress/ws1/{provider}/v1/models?key=stolen&alt=sse",
                         headers={GATEWAY_HEADER: ok, "authorization": "Bearer caller", "cookie": "s=1"}, json={})
    assert answer.status_code == 200 and len(seen) == 1
    sent = seen[0]
    assert sent.headers[header] == value and "cookie" not in sent.headers
    assert "key=" not in str(sent.url) and "alt=sse" in str(sent.url) and str(sent.url).startswith(url)
    assert PLANTED not in answer.text


@pytest.mark.parametrize("wire,provider,url,header,sent", [
    ("openai", "openrouter", "https://openrouter.ai/api/v1", "authorization", "Bearer {}"),
    ("anthropic", "anthropic", "https://api.anthropic.com", "x-api-key", "{}"),
    ("gemini", "gemini", "https://generativelanguage.googleapis.com", "x-goog-api-key", "{}"),
])
def test_a_served_agents_sdk_sends_its_egress_token_as_its_api_key_and_the_token_never_goes_upstream(
        wire, provider, url, header, sent) -> None:
    """A served BYOK agent's provider row holds the egress token as its API key, so its SDK sends it in the wire's own auth header;
    the proxy accepts it there and the provider sees the owner's key only."""
    client, _store_, seen = _egress(wire, provider, url)
    token = egress_token(MASTER, "ws1")
    answer = client.post(f"/internal/byok-egress/ws1/{provider}/v1/messages", headers={header: sent.format(token)}, json={})
    assert answer.status_code == 200 and len(seen) == 1
    assert token not in repr(dict(seen[0].headers)) and PLANTED in repr(dict(seen[0].headers))


def test_a_deleted_key_stops_egress_at_once_after_invalidation() -> None:
    client, store, seen = _egress("openai", "openai", "https://api.openai.com/v1")
    ok = {GATEWAY_HEADER: egress_token(MASTER, "ws1")}
    assert client.post("/internal/byok-egress/ws1/openai/v1/models", headers=ok, json={}).status_code == 200
    store.gone = True
    invalidate_byok_cache("c1", "t1", "openai")
    after = client.post("/internal/byok-egress/ws1/openai/v1/models", headers=ok, json={})
    assert after.status_code == 401 and after.json()["error"]["code"] == "byok_key_unavailable" and len(seen) == 1


def test_an_unknown_workspace_and_an_unconfigured_secret_reach_nothing(monkeypatch) -> None:
    client, store, seen = _egress("openai", "openai", "https://api.openai.com/v1")
    ok = {GATEWAY_HEADER: egress_token(MASTER, "ws9")}
    assert client.post("/internal/byok-egress/ws9/openai/v1/models", headers=ok, json={}).status_code == 404
    app = FastAPI()

    async def owner(ws: str) -> str | None:
        return "t1"
    app.include_router(byok_egress_router(_kernel(), store, gateway_master_secret=None, workspace_owner_fn=owner))
    assert TestClient(app).post("/internal/byok-egress/ws1/openai/v1/models", headers={GATEWAY_HEADER: "x"}).status_code == 404
    assert not seen


# ---- the usage ledger's honesty rules -----------------------------------------------------------------------------------


def test_local_costs_zero_and_an_unknown_rate_is_none_never_a_made_up_number() -> None:
    assert estimate_provider_cost_micros("ollama", "qwen3:14b", input_tokens=10_000, output_tokens=5_000) == 0
    assert estimate_provider_cost_micros("acme", "custom-x", input_tokens=10_000, output_tokens=5_000) is None
    priced = estimate_provider_cost_micros("anthropic", "claude-sonnet-4-6", input_tokens=1_000_000, output_tokens=0)
    assert priced == 3_000_000


def test_the_csv_export_neutralises_formula_injection_and_labels_local_and_unknown_rows() -> None:
    summary = {"providers": [
        {"provider_id": "=HYPERLINK(\"http://x\")", "model_id": "+cmd", "billing_mode": "byok", "attempt_count": 1,
         "input_tokens": 1, "cache_read_tokens": 0, "output_tokens": 1, "unit_count": 0, "credits_billed": 0,
         "est_provider_cost_micros": None},
        {"provider_id": "ollama", "model_id": "qwen3:14b", "billing_mode": "local", "attempt_count": 2,
         "input_tokens": 5, "cache_read_tokens": 0, "output_tokens": 5, "unit_count": 0, "credits_billed": 0,
         "est_provider_cost_micros": 0},
    ]}
    text = export_usage_csv(summary)
    assert "'=HYPERLINK" in text and "'+cmd" in text
    assert "rate_unknown" in text and "local_free" in text
    assert "\n=" not in text and ",=" not in text and ",+" not in text


# ---- the capability catalog behind the per-agent model gate -------------------------------------------------------------


@pytest.mark.parametrize("provider", ["google", "gemini"])
def test_gemini_2_5_pro_keeps_mandatory_thinking_under_every_provider_alias(provider: str) -> None:
    """Regression: the `gemini` alias missed the curated override and offered `off` for a model that cannot turn it off."""
    entry = resolve_model(provider, "gemini-2.5-pro")
    assert entry.capabilities.reasoning is not None and entry.capabilities.reasoning.mandatory
    assert "off" not in entry.capabilities.reasoning.efforts


def test_o3_mini_takes_no_temperature() -> None:
    assert resolve_model("openai", "o3-mini").capabilities.temperature is False


# ---- the per-agent model route: refusals before any write ---------------------------------------------------------------


class _Auth:
    def authenticate(self, request: Any, **_: Any) -> Principal:
        return Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset())


class _Products:
    def __init__(self) -> None:
        self.touched = 0

    def owned(self, principal: Any, ws: str) -> Any:
        self.touched += 1
        raise AssertionError("a refused update must not open the workspace")


def _provider_app(env: dict[str, str] | None = None, billing: Any = None) -> tuple[TestClient, _Products]:
    from fastapi.exceptions import RequestValidationError

    from agentogami.hosts.api import _invalid
    from agentogami.hosts.provider_api import provider_api_router
    products = _Products()
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, _invalid)   # the host's own 422: never pydantic's `input`
    app.include_router(provider_api_router(_kernel(), products, _Auth(), tenant_store=_store(), billing=billing,
                                           environ=env or {"AGENTOGAMI_DEPLOYMENT_MODE": "self_hosted"}))
    return TestClient(app), products


@pytest.mark.parametrize("body,needle", [
    ({"model_id": "openai:o3-mini", "provider": "openai", "temperature": 0.7}, "temperature"),
    ({"model_id": "google:gemini-2.5-pro", "provider": "google", "thinking_level": "off"}, "mandatory"),
    ({"model_id": "anthropic:claude-sonnet-4-6", "provider": "anthropic", "extra_params": {"max_tokens": 1}}, ""),
    ({"model_id": "anthropic:claude-sonnet-4-6", "provider": "anthropic", "extra_params": {"tools": []}}, ""),
    ({"model_id": "anthropic:claude-sonnet-4-6", "provider": "anthropic", "extra_params": {"model": "gpt-5"}}, ""),
])
def test_an_unsupported_or_denylisted_model_setting_is_refused_before_the_workspace_is_written(body, needle) -> None:
    client, products = _provider_app()
    answer = client.put("/api/agents/ws1/model", json=body)
    assert answer.status_code == 422 and products.touched == 0
    assert needle in answer.text


def test_cloud_hides_local_discovery() -> None:
    client, _ = _provider_app({"AGENTOGAMI_DEPLOYMENT_MODE": "cloud"})
    answer = client.post("/api/providers/ollama/discover", json={"provider_id": "ollama"})
    assert answer.status_code == 403 and answer.json()["detail"]["code"] == "cloud_local_disabled"


def test_a_non_ascii_key_is_refused_with_no_echo() -> None:
    client, _ = _provider_app()
    answer = client.put("/api/providers/openai/key", json={"key": "sk-ünïcode-secret-0123456789"})
    assert answer.status_code == 422 and "ünïcode-secret" not in answer.text



# ---- every saved default takes effect, or is refused by name -----------------------------------------------------------------

class _SavingStore(TenantProviderStore):
    """The vault with `set_defaults` recorded instead of written (the route's checks are what is tested here)."""

    def __init__(self) -> None:
        super().__init__(kek=KEK)
        self.saved: list[Any] = []
        self.connected: list[str] = []   # the providers with a saved key or address (the Local tab's "connected")

    async def list_keys(self, session: Any, **_: Any) -> list[dict[str, Any]]:
        return [{"provider_id": pid} for pid in self.connected]

    async def get_defaults(self, session: Any, **_: Any) -> Any:
        from agentogami.hosts.tenant_providers import WorkspaceModelDefaults
        return self.saved[-1] if self.saved else WorkspaceModelDefaults()

    async def set_defaults(self, session: Any, *, defaults: Any, **_: Any) -> Any:
        from dataclasses import replace
        self.saved.append(replace(defaults, saved=True))
        return self.saved[-1]

    async def delete_key(self, session: Any, **_: Any) -> bool:
        return True


def _served_app(environ: dict[str, str] | None = None) -> tuple[TestClient, _SavingStore, _Products]:
    """The settings routes over a deployment that serves anthropic chat rows and one sized embedding row (bge-m3)."""
    from pathlib import Path

    from fastapi.exceptions import RequestValidationError

    from agentogami.hosts.api import _invalid
    from agentogami.hosts.provider_api import provider_api_router
    from agentogami.kernel.compose import load_deploy

    class _Rows:
        def mappings(self) -> Any:
            return SimpleNamespace(all=lambda: [])

    async def execute(*_: Any) -> _Rows:
        return _Rows()

    @contextlib.asynccontextmanager
    async def units(scope: Any):
        yield SimpleNamespace(session=SimpleNamespace(execute=execute))

    deploy = load_deploy(Path(__file__).parent / "fixtures" / "uc01_served_project" / "deploy" / "dev.yaml")
    brain = SimpleNamespace(models={"main": SimpleNamespace(model="anthropic:claude-sonnet-4-6"),
                                    "embedding": SimpleNamespace(model="openrouter:baai/bge-m3")})
    kernel = SimpleNamespace(host=SimpleNamespace(settings=SimpleNamespace(client_id="c1"), units=units),
                             client=SimpleNamespace(deploy=deploy, spec=brain))
    store, products = _SavingStore(), _Products()
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, _invalid)
    app.include_router(provider_api_router(kernel, products, _Auth(), tenant_store=store,
                                           environ=environ or {"AGENTOGAMI_DEPLOYMENT_MODE": "self_hosted"}))
    return TestClient(app), store, products


_SERVED = {"default_brain_model": "managed:claude-sonnet-4-6", "default_llm": "managed:claude-sonnet-4-6",
           "default_embedding": "openrouter:baai/bge-m3"}


def test_served_defaults_are_saved_and_the_answer_says_the_embedding_default_makes_new_indexes_only() -> None:
    client, store, _ = _served_app()
    answer = client.put("/api/providers/defaults", json=_SERVED)
    assert answer.status_code == 200, answer.text
    assert answer.json()["embedding_applies_to"] == "new_indexes" and answer.json()["defaults"]["saved"] is True
    [saved] = store.saved
    assert saved.default_embedding == "managed:baai/bge-m3", "a served row is stored by its row, never by a provider that takes a key"


def test_a_tenant_that_never_chose_reads_what_runs_today_and_the_deployments_served_rows() -> None:
    client, _, _ = _served_app()
    answer = client.get("/api/providers/defaults").json()
    assert {k: answer["defaults"][k] for k in ("default_brain_model", "default_llm", "default_embedding")} == {
        "default_brain_model": "", "default_llm": "", "default_embedding": ""}, "nothing chosen: the deployment's own models run"
    assert answer["deployment_defaults"] == {"brain_model": "managed:claude-sonnet-4-6", "embedding": "managed:baai/bge-m3"}
    assert "managed:claude-sonnet-4-6" in answer["served"]["llm"] and answer["served"]["embedding"] == ["managed:baai/bge-m3"]
    assert "managed:baai/bge-m3" not in answer["served"]["llm"]


def test_regression_saving_only_the_overage_switch_moves_no_model() -> None:
    """A first save that sends only the overage switch stores no model: the brain and every agent keep what they ran on."""
    client, store, _ = _served_app()
    answer = client.put("/api/providers/defaults", json={"byok_overage_opt_in": True})
    assert answer.status_code == 200, answer.text
    [saved] = store.saved
    assert (saved.default_brain_model, saved.default_llm, saved.default_embedding, saved.billing_mode) == ("", "", "", "managed")
    assert saved.byok_overage_opt_in is True
    # ...and a later save of one field keeps the others as stored
    assert client.put("/api/providers/defaults", json={"default_llm": "managed:claude-sonnet-4-6"}).status_code == 200
    assert (store.saved[-1].default_llm, store.saved[-1].default_brain_model, store.saved[-1].byok_overage_opt_in) == (
        "managed:claude-sonnet-4-6", "", True)


@pytest.mark.parametrize("agent,mode", [
    ("managed:claude-sonnet-4-6", "managed"), ("", "managed"), ("openai:gpt-4.1-mini", "byok"), ("ollama:qwen3-14b", "local"),
])
def test_regression_the_agent_models_payment_follows_its_own_provider_never_the_embedding_default(agent: str, mode: str) -> None:
    """A managed agent model saved beside an embedding default named by an own-key provider (and a client that still sends
    `billing_mode: byok`) is stored managed: the mode is the agent model's own, decided here, so no agent asks for an own key."""
    client, store, _ = _served_app()
    store.connected.append("ollama")
    answer = client.put("/api/providers/defaults", json={"billing_mode": "byok", "default_llm": agent,
                                                          "default_embedding": "openrouter:baai/bge-m3"})
    assert answer.status_code == 200, answer.text
    assert (store.saved[-1].billing_mode, store.saved[-1].default_llm) == (mode, agent)


def test_removing_a_key_no_saved_default_names_does_not_warn() -> None:
    """A tenant that never chose a default is warned about nothing: its defaults are the deployment's own models."""
    client, store, _ = _served_app()
    answer = client.delete("/api/providers/openrouter/key")
    assert answer.status_code == 200, answer.text
    assert store.saved == []


@pytest.mark.parametrize("saved_field,value", [
    ("default_embedding", "openrouter:baai/bge-m3"), ("default_llm", "openrouter:openai/gpt-4.1-mini"),
])
def test_a_forced_key_removal_leaves_no_saved_default_on_the_removed_provider(saved_field: str, value: str) -> None:
    from agentogami.hosts.tenant_providers import WorkspaceModelDefaults
    client, store, _ = _served_app()
    store.saved.append(WorkspaceModelDefaults(billing_mode="byok" if saved_field == "default_llm" else "managed",
                                              default_brain_model="managed:claude-sonnet-4-6", saved=True, **{saved_field: value}))
    warned = client.delete("/api/providers/openrouter/key")
    assert warned.status_code == 409 and len(store.saved) == 1, "a saved default names it: asked first, nothing changed"
    assert client.delete("/api/providers/openrouter/key?force=true").status_code == 200
    after = store.saved[-1]
    assert not any(str(getattr(after, field)).startswith("openrouter:")
                   for field in ("default_brain_model", "default_llm", "default_embedding"))
    assert getattr(after, saved_field) == "" and after.billing_mode == "managed"
    assert after.default_brain_model == "managed:claude-sonnet-4-6", "a default on another provider is kept"


@pytest.mark.parametrize("change,code,field", [
    ({"default_reranker": "openrouter:cohere/rerank-v3.5"}, "reranker_not_supported", "default_reranker"),
    ({"default_llm": "managed:claude-unknown-9"}, "model_not_served", "default_llm"),
    ({"default_brain_model": "openai:gpt-unknown"}, "model_not_served", "default_brain_model"),
    ({"default_brain_model": "openrouter:baai/bge-m3"}, "model_not_served", "default_brain_model"),
    ({"default_embedding": "openai:text-embedding-unknown"}, "embedding_not_served", "default_embedding"),
    ({"default_embedding": "anthropic:claude-sonnet-4-6"}, "embedding_not_served", "default_embedding"),
])
def test_attack_a_default_that_could_not_take_effect_is_refused_by_name_and_nothing_is_saved(change: dict, code: str,
                                                                                             field: str) -> None:
    """A saved setting never does nothing: a reranker (no retrieval path re-ranks yet), a model this deployment does not serve, or
    a model of the wrong kind is refused with its typed code before anything is stored."""
    client, store, _ = _served_app()
    answer = client.put("/api/providers/defaults", json={**_SERVED, **change})
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"]["code"] == code and answer.json()["detail"]["field"] == field
    assert store.saved == []


def test_attack_an_agents_managed_model_the_deployment_does_not_serve_is_refused_before_the_workspace_is_written() -> None:
    client, _, products = _served_app()
    answer = client.put("/api/agents/ws1/model", json={"model_id": "anthropic:claude-unknown-9", "provider": "anthropic"})
    assert answer.status_code == 422 and answer.json()["detail"]["code"] == "model_not_served"
    assert products.touched == 0
    with pytest.raises(AssertionError, match="must not open the workspace"):   # a served one passes to the workspace
        client.put("/api/agents/ws1/model", json={"model_id": "anthropic:claude-sonnet-4-6", "provider": "anthropic"})
    assert products.touched == 1

@pytest.mark.parametrize("environ", [{"AGENTOGAMI_DEPLOYMENT_MODE": "self_hosted"}, {"AGENTOGAMI_DEPLOYMENT_MODE": "cloud"}])
def test_attack_a_local_model_is_refused_while_its_local_server_is_not_connected_and_nothing_is_stored(environ: dict) -> None:
    """The workspace agent model and an agent's own model on a local server nobody connected would leave every agent calling a
    server that is not there: refused by name with the field, nothing stored and the workspace never opened; on Cloud (no local
    servers at all) even a saved address does not count."""
    client, store, products = _served_app(environ)
    if environ["AGENTOGAMI_DEPLOYMENT_MODE"] == "cloud":
        store.connected.append("ollama")
    answer = client.put("/api/providers/defaults", json={"default_llm": "ollama:qwen3-14b"})
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"]["code"] == "local_not_connected" and answer.json()["detail"]["field"] == "default_llm"
    assert store.saved == []
    agent = client.put("/api/agents/ws1/model", json={"model_id": "ollama:qwen3-14b", "wire_model_id": "qwen3:14b",
                                                      "provider": "ollama", "billing_mode": "local"})
    assert agent.status_code == 422 and agent.json()["detail"] == {**agent.json()["detail"], "code": "local_not_connected",
                                                                     "field": "model_id"}
    assert products.touched == 0


def test_a_local_model_is_accepted_once_its_local_server_is_connected() -> None:
    client, store, products = _served_app()
    store.connected.append("ollama")
    assert client.put("/api/providers/defaults", json={"default_llm": "ollama:qwen3-14b"}).status_code == 200
    assert (store.saved[-1].default_llm, store.saved[-1].billing_mode) == ("ollama:qwen3-14b", "local")
    with pytest.raises(AssertionError, match="must not open the workspace"):   # it passes every check and opens the workspace
        client.put("/api/agents/ws1/model", json={"model_id": "ollama:qwen3-14b", "wire_model_id": "qwen3:14b",
                                                  "provider": "ollama", "billing_mode": "local"})
    assert products.touched == 1


@pytest.mark.parametrize("brain,llm,embedding", [
    ("anthropic:claude-sonnet-4-6", "anthropic:claude-sonnet-4-6", "openrouter:baai/bge-m3"),   # the earlier client's spelling
    ("managed:claude-sonnet-4-6", "managed:claude-sonnet-4-6", "managed:baai/bge-m3"),          # today's
])
def test_saved_defaults_of_served_rows_read_back_in_their_one_canonical_id_whatever_their_spelling(brain, llm, embedding) -> None:
    from agentogami.hosts.tenant_providers import WorkspaceModelDefaults
    client, store, _ = _served_app()
    store.saved.append(WorkspaceModelDefaults(billing_mode="managed", default_brain_model=brain, default_llm=llm,
                                              default_embedding=embedding, saved=True))
    shown = client.get("/api/providers/defaults").json()["defaults"]
    assert (shown["default_brain_model"], shown["default_llm"], shown["default_embedding"]) == (
        "managed:claude-sonnet-4-6", "managed:claude-sonnet-4-6", "managed:baai/bge-m3")
    served = client.get("/api/providers/defaults").json()["served"]
    assert shown["default_llm"] in served["llm"] and shown["default_embedding"] in served["embedding"]


def test_a_saved_default_no_served_row_matches_keeps_its_own_id_and_an_own_key_model_is_not_renamed() -> None:
    from agentogami.hosts.tenant_providers import WorkspaceModelDefaults
    client, store, _ = _served_app()
    store.saved.append(WorkspaceModelDefaults(billing_mode="byok", default_brain_model="anthropic:claude-unknown-9",
                                              default_llm="openrouter:openai/gpt-4.1-mini",
                                              default_embedding="anthropic:claude-sonnet-4-6", saved=True))
    shown = client.get("/api/providers/defaults").json()["defaults"]
    assert (shown["default_brain_model"], shown["default_llm"], shown["default_embedding"]) == (
        "anthropic:claude-unknown-9", "openrouter:openai/gpt-4.1-mini", "anthropic:claude-sonnet-4-6"), \
        "an unserved name, an own-key model and a chat row saved as the embedding default are shown as saved"


def test_choosing_the_built_model_clears_the_agents_own_choice_and_the_record_always_names_the_built_model(
        tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The model card keeps the build's own model as a choice at all times; choosing it clears the agent's own model and its
    tuning, so runs and the next Go live use the build's model."""
    from agentogami.hosts import provider_api
    from agentogami.hosts.byok_runtime import effective_settings, read_model_settings
    from agentogami.hosts.tenant_providers import WorkspaceModelDefaults
    built = "anthropic:claude-opus-4-6"
    monkeypatch.setattr(provider_api, "build_manifests", lambda store, wid: [{"spec": {"models": {"main": {"model": built}}}}])

    class _Workspace:
        def _find(self, wid: str) -> Any:
            return tmp_path

        @contextlib.contextmanager
        def writer(self, wid: str):
            yield

    client, _, products = _served_app()
    products.owned = lambda principal, wid: _Workspace()   # type: ignore[method-assign]
    picked = client.put("/api/agents/ws1/model", json={"model_id": "managed:claude-sonnet-4-6", "provider": "managed",
                                                       "thinking_level": "high"})
    assert picked.status_code == 200, picked.text
    assert (picked.json()["model_id"], picked.json()["built_model_id"]) == ("managed:claude-sonnet-4-6", built)
    assert effective_settings(read_model_settings(tmp_path), WorkspaceModelDefaults()) is not None
    cleared = client.delete("/api/agents/ws1/model")
    assert cleared.status_code == 200, cleared.text
    record = cleared.json()
    assert (record["model_id"], record["built_model_id"], record["thinking_level"]) == (built, built, None)
    assert effective_settings(read_model_settings(tmp_path), WorkspaceModelDefaults()) is None, "the build's own model runs"


def test_the_record_says_where_its_model_comes_from_so_a_new_agent_claims_no_model_it_does_not_build_on(
        tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Journey stop 14 (a): before a first build and with no choice of its own, the record's model is only a placeholder (the agent will
    build on whatever its designer builds with), so it says `model_source: none` and Studio's header pill names no model; after a build
    it is `build`, and the agent's own choice is `agent`."""
    from agentogami.hosts import provider_api
    manifests: list[dict] = []
    monkeypatch.setattr(provider_api, "build_manifests", lambda store, wid: list(manifests))

    class _Workspace:
        def _find(self, wid: str) -> Any:
            return tmp_path

        @contextlib.contextmanager
        def writer(self, wid: str):
            yield

    client, _, products = _served_app()
    products.owned = lambda principal, wid: _Workspace()   # type: ignore[method-assign]
    fresh = client.get("/api/agents/ws1/model").json()
    assert (fresh["model_source"], fresh["built_model_id"], fresh["has_committed_build"]) == ("none", None, False)
    manifests.append({"spec": {"models": {"main": {"model": "anthropic:claude-opus-4-6"}}}})
    built = client.get("/api/agents/ws1/model").json()
    assert (built["model_source"], built["model_id"]) == ("build", "anthropic:claude-opus-4-6")
    chosen = client.put("/api/agents/ws1/model", json={"model_id": "managed:claude-sonnet-4-6", "provider": "managed"})
    assert chosen.status_code == 200, chosen.text
    assert (chosen.json()["model_source"], chosen.json()["model_id"]) == ("agent", "managed:claude-sonnet-4-6")


# ---- the knowledge re-index ---------------------------------------------------------------------------------------------


class _KStore:
    def __init__(self) -> None:
        self.swapped: list[Any] = []

    async def read_chunks_for_reindex(self, index: str, *, scope: TenantScope):
        if index != "default":
            return None, []
        return {"name": index}, [{"chunk_id": f"c{i}", "text": f"text {i}"} for i in range(5)]

    async def swap_index_embeddings(self, index: str, **kw: Any) -> None:
        self.swapped.append((index, kw))


SCOPE = TenantScope(client_id="c1", tenant_id="t1")


def test_a_dimension_pgvector_cannot_hold_is_refused() -> None:
    manager = ReindexManager(_KStore(), lambda *a: None)
    with pytest.raises(ValueError, match="1536 Matryoshka"):
        asyncio.run(manager.start_reindex(scope=SCOPE, workspace_id="ws1", index_name="default",
                                          target_embedding_model="openai:text-embedding-3-large", target_dimensions=3072))


def test_a_failure_mid_job_leaves_the_live_index_untouched() -> None:
    store, calls = _KStore(), []

    async def embed(model: str, dims: int, texts: Any) -> list[list[float]]:
        calls.append(len(texts))
        if len(calls) == 2:
            raise RuntimeError("provider down")
        return [[0.1] * dims for _ in texts]

    manager = ReindexManager(store, embed, batch_size=2)
    job = asyncio.run(manager.start_reindex(scope=SCOPE, workspace_id="ws1", index_name="default",
                                            target_embedding_model="openai:text-embedding-3-small", target_dimensions=1536,
                                            run_inline=True))
    assert job.status == "failed" and store.swapped == [] and job.processed_chunks == 2


def test_a_wrong_sized_vector_is_never_swapped_in_and_a_good_job_swaps_once() -> None:
    store = _KStore()

    async def short(model: str, dims: int, texts: Any) -> list[list[float]]:
        return [[0.1] * (dims - 1) for _ in texts]

    job = asyncio.run(ReindexManager(store, short).start_reindex(
        scope=SCOPE, workspace_id="ws1", index_name="default", target_embedding_model="openai:text-embedding-3-small",
        target_dimensions=1536, run_inline=True))
    assert job.status == "failed" and store.swapped == []

    async def good(model: str, dims: int, texts: Any, scope: TenantScope) -> list[list[float]]:
        assert scope == SCOPE   # the governed embedder gets the tenant it admits the spend for
        return [[0.1] * dims for _ in texts]

    job = asyncio.run(ReindexManager(store, good).start_reindex(
        scope=SCOPE, workspace_id="ws1", index_name="default", target_embedding_model="openai:text-embedding-3-small",
        target_dimensions=1536, run_inline=True))
    assert job.status == "completed" and len(store.swapped) == 1
    assert store.swapped[0][1]["target_dimensions"] == 1536 and len(store.swapped[0][1]["reembedded_rows"]) == 5


def test_another_tenant_cannot_read_a_job() -> None:
    store = _KStore()

    async def good(model: str, dims: int, texts: Any) -> list[list[float]]:
        return [[0.1] * dims for _ in texts]

    manager = ReindexManager(store, good)
    job = asyncio.run(manager.start_reindex(scope=SCOPE, workspace_id="ws1", index_name="default",
                                            target_embedding_model="openai:text-embedding-3-small", target_dimensions=1536,
                                            run_inline=True))
    assert manager.get_job("c1", "t1", job.job_id) is job
    assert manager.get_job("c1", "t2", job.job_id) is None


def test_the_byok_cache_ttl_is_bounded() -> None:
    assert 0 < byok_egress.BYOK_KEY_CACHE_TTL_S <= 30


def test_reindex_routes_refuse_a_workspace_the_caller_does_not_own_and_a_service_principal() -> None:
    """Regression: the re-index route started a tenant-wide job for any workspace id without an owner check."""
    from fastapi import HTTPException as _Http

    from agentogami.hosts.knowledge_reindex import knowledge_reindex_router

    class Foreign:
        def owned(self, principal: Any, ws: str) -> Any:
            raise _Http(404, "unknown workspace")

    store = _KStore()

    async def good(model: str, dims: int, texts: Any) -> list[list[float]]:
        return [[0.1] * dims for _ in texts]

    body = {"target_embedding_model": "openai:text-embedding-3-small", "target_dimensions": 1536}
    for who, products, status in (
        (_Auth().authenticate(None), Foreign(), 404),
        (Principal(client_id="c1", tenant_id="t1", subject_id="svc", kind=PrincipalKind.SERVICE, scopes=frozenset()), None, 403),
    ):
        def make_actor(principal: Principal):
            async def actor() -> Principal:
                return principal
            return actor
        app = FastAPI()
        app.include_router(knowledge_reindex_router(ReindexManager(store, good), make_actor(who), products))
        answer = TestClient(app).post("/api/knowledge/ws-other/reindex", json=body)
        assert answer.status_code == status and store.swapped == []


# ---- the BYOK allowance at the routes: plan features from the operator's billing config ---------------------------------


class _Plan:
    def __init__(self, features: dict[str, Any]) -> None:
        self.features = features


class _Billing:
    """A billing host whose tenant is on `plan`; `boom` makes the plan read fail."""

    def __init__(self, plan: str, plans: dict[str, dict[str, Any]], *, comped: bool = False, boom: bool = False) -> None:
        self._plan, self._comped, self._boom = plan, comped, boom
        self.service = type("S", (), {"config": type("C", (), {"plans": {k: _Plan(v) for k, v in plans.items()}})()})()

    async def comped(self, tenant_id: str) -> bool:
        return self._comped

    async def plans_of(self, tenant_ids: Any) -> dict[str, str]:
        if self._boom:
            raise RuntimeError("store down: secret-ish detail")
        return {t: self._plan for t in tenant_ids}


_BYOK_BODY = {"model_id": "anthropic:claude-sonnet-4-6", "provider": "anthropic", "billing_mode": "byok"}


@pytest.mark.parametrize("billing", [
    _Billing("free", {"free": {"live_agents": 0}, "pro": {"byok_included_runs": 5}}),
    _Billing("pro", {"pro": {"live_agents": 3}}),
    _Billing("pro", {"pro": {"byok_included_runs": 5}}, boom=True),
])
def test_cloud_byok_is_refused_402_before_any_write_when_the_plan_does_not_include_it(billing: Any) -> None:
    """Attack: a tenant whose plan lacks the allowance (or whose plan cannot be read) cannot switch an agent to BYOK."""
    client, products = _provider_app({"AGENTOGAMI_DEPLOYMENT_MODE": "cloud"}, billing=billing)
    answer = client.put("/api/agents/ws1/model", json=_BYOK_BODY)
    assert answer.status_code == 402, answer.text
    assert answer.json()["detail"]["code"] == "byok_not_in_plan"
    assert "secret-ish" not in answer.text
    assert products.touched == 0, "refused before the workspace is opened"
    defaults = {"billing_mode": "byok", "default_brain_model": "anthropic:claude-sonnet-4-6",
                "default_llm": "anthropic:claude-sonnet-4-6", "default_embedding": "openrouter:baai/bge-m3"}
    refused_defaults = client.put("/api/providers/defaults", json=defaults)
    assert refused_defaults.status_code == 402 and refused_defaults.json()["detail"]["code"] == "byok_not_in_plan"


@pytest.mark.parametrize("billing", [
    _Billing("pro", {"pro": {"byok_included_runs": 5}}),
    _Billing("free", {"free": {}}, comped=True),
])
def test_a_plan_with_the_allowance_or_a_comped_account_passes_the_byok_gate(billing: Any) -> None:
    client, products = _provider_app({"AGENTOGAMI_DEPLOYMENT_MODE": "cloud"}, billing=billing)
    with pytest.raises(AssertionError, match="must not open the workspace"):
        client.put("/api/agents/ws1/model", json=_BYOK_BODY)   # past the gate: the fake workspace is reached
    assert products.touched == 1


def test_a_saved_key_that_can_no_longer_be_opened_is_not_counted_as_connected() -> None:
    """Item from the home check: the header said "1 connected" while the only saved key could no longer be opened (sealed under a
    replaced key-encryption key) and had to be entered again. Only usable keys count; the card still lists the key as unreadable."""
    client, store, _ = _served_app()
    rows: list[dict[str, Any]] = [{"provider_id": "openrouter", "readable": False, "key_suffix": "…7890"}]
    store.list_keys = lambda *_, **__: _rows(rows)   # type: ignore[method-assign]
    unreadable = client.get("/api/providers").json()
    card = next(card for card in unreadable["providers"] if card["id"] == "openrouter")
    assert card["key_unreadable"] is True
    rows[0]["readable"] = True
    usable = client.get("/api/providers").json()
    assert usable["configured_count"] == unreadable["configured_count"] + 1, "the same key counts once it opens"


async def _rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def test_the_csv_estimate_column_holds_numbers_only_and_a_note_column_says_why_a_cell_is_empty() -> None:
    import csv
    import io

    def row(provider: str, mode: str, est: int | None) -> dict:
        return {"provider_id": provider, "model_id": "m", "billing_mode": mode, "attempt_count": 1, "input_tokens": 1,
                "cache_read_tokens": 0, "output_tokens": 1, "unit_count": 0, "credits_billed": 0, "est_provider_cost_micros": est}

    rows = list(csv.DictReader(io.StringIO(export_usage_csv({"providers": [
        row("acme", "byok", None), row("anthropic", "byok", 1_500_000), row("ollama", "local", 0)]}))))
    estimates = [each["est_provider_usd"] for each in rows]
    assert estimates == ["", "1.5000", "0.0000"], "one type per column: a number, or empty when the rate is unknown"
    assert [each["est_provider_note"] for each in rows] == ["rate_unknown", "", "local_free"]
    assert list(rows[0])[:11] == ["provider_id", "model_id", "billing_mode", "attempts", "input_tokens", "cache_read_tokens",
                                  "output_tokens", "rerank_searches", "credits_billed", "est_provider_usd", "cache_write_tokens"]   # older positions kept

"""WP1 offline unit & attack regression tests:
- F1: Dynamic model & capability catalog (`allow_network=False` hot path, bundled snapshot + overrides, corrupt disk
  cache quarantine, Ollama `/api/tags` + `/api/show` discovery with `:tag` slugs, OpenRouter discovery, custom model ID).
- F2: Native Google Gemini wire (`wire="gemini"`, `vertexai=False` hostile-env isolation, `attempts=1` zero SDK retries,
  `ThinkingLevel` mapping + mandatory thinking refusal on `gemini-2.5-pro`, `gemini-embedding-001` `{768,1024,1536}`
  dimensions, 3-step `probe_provider` using `x-goog-api-key` header and never URL query string).
- F3: Ollama & vLLM `:tag` wire model IDs (`qwen3:14b`, `nomic-embed-text:latest`) via `route_models.py` while keeping
  direct Mantle/Foundry route refusals intact and `CONTRACTS_VERSION == "9.6.0"`.
- F4: Optional `GovernedReranker` (`POST /v1/rerank`, dual per-1k-search & per-Mtok pricing, budget hold & settlement,
  auth 401/403 fail-closed, optional timeout fallback).
- F5 & F10 gateway guard: Fail-closed `extra_params` denylist attacks + hard refusal of BYOK -> Managed silent fallback.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml

from agentogami.contracts import (
    CONTRACTS_VERSION,
    Cost,
    GovernanceBypass,
    Principal,
    PrincipalKind,
    RunDeps,
    RunIdentity,
    RunScope,
    Secret,
    StopSignal,
)
from agentogami.hosts.route_models import RouteModelsRefused, load_route_models
from agentogami.kernel.compose import load_deploy
from agentogami.kernel.gateway.build import Fallback, ProviderModel, _provider_model, build_model
from agentogami.kernel.gateway.catalog import (
    clear_runtime_discovered,
    discover_ollama,
    discover_openrouter,
    list_catalog,
    logical_model_slug,
    refresh_models_dev,
    resolve_model,
)
from agentogami.kernel.gateway.embeddings import GovernedEmbedder, answered_model_matches
from agentogami.kernel.gateway.extra_params import ExtraParamsRefused, validate_extra_params
from agentogami.kernel.gateway.guard import _embedding_guarding
from agentogami.kernel.gateway.pricing import Prices, request_bound, usage_cost
from agentogami.kernel.gateway.probe import probe_provider
from agentogami.kernel.gateway.provider_types import ThinkingRefused, thinking_off_settings, thinking_settings
from agentogami.kernel.gateway.rerank import GovernedReranker, RerankPrices, RerankRefused
from agentogami.kernel.state import run_async


# ---------------------------------------------------------------------------
# F1: Dynamic Catalog (Offline Hot Path + Discovery + Escape Hatch)
# ---------------------------------------------------------------------------

def test_catalog_hot_path_is_pure_offline_and_applies_overrides() -> None:
    assert CONTRACTS_VERSION == "9.6.0"
    entries = list_catalog()
    assert len(entries) >= 15

    # Curated override: claude-sonnet-4-5 capped at 200k; o3-mini forbids temperature & requires reasoning
    sonnet45 = resolve_model("anthropic", "claude-sonnet-4-5")
    assert sonnet45.context_window == 200_000
    assert sonnet45.capabilities.reasoning is None

    o3m = resolve_model("openai", "o3-mini")
    assert o3m.capabilities.temperature is False
    assert o3m.capabilities.reasoning is not None
    assert o3m.capabilities.reasoning.mandatory is True
    assert "off" not in o3m.capabilities.reasoning.efforts

    # Gemini 2.5 Pro mandatory reasoning & Gemini embedding 1536 Matryoshka dims
    gem_pro = resolve_model("google", "gemini-2.5-pro")
    assert gem_pro.wire == "gemini"
    assert gem_pro.capabilities.reasoning is not None and gem_pro.capabilities.reasoning.mandatory is True

    gem_emb = resolve_model("google", "gemini-embedding-001")
    assert gem_emb.kind == "embedding"
    assert gem_emb.dimensions == 1536
    assert gem_emb.matryoshka_dims == (768, 1024, 1536)

    # Unknown custom Day-0 model ID resolves safely without network calls
    custom = resolve_model("anthropic", "claude-future-9-0", custom_window=256_000)
    assert custom.custom is True
    assert custom.wire_model_id == "claude-future-9-0"
    assert custom.context_window == 256_000
    assert custom.capabilities.tools is True


def test_catalog_quarantines_corrupt_disk_cache_and_discovers_ollama_and_openrouter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTOGAMI_CACHE_DIR", str(tmp_path))
    corrupt = tmp_path / "models_dev.json"
    corrupt.write_text("{not-valid-json", encoding="utf-8")

    # Reading must quarantine corrupt file and fall back to bundled snapshot cleanly
    import agentogami.kernel.gateway.catalog as cat_mod
    monkeypatch.setattr(cat_mod, "_DISK_CACHE_RAW", None)
    monkeypatch.setattr(cat_mod, "_DISK_CACHE_LOADED_AT", 0.0)
    resolved = resolve_model("anthropic", "claude-sonnet-4-6")
    assert resolved.wire_model_id == "claude-sonnet-4-6"
    assert not corrupt.exists()
    assert any(p.name.startswith("models_dev.corrupt.") for p in tmp_path.iterdir())

    def ollama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": "qwen3:14b"},
                {"name": "tinyllama:1.1b"},
                {"name": "nomic-embed-text:latest"},
            ]})
        if req.url.path == "/api/show":
            body = json.loads(req.content)
            m = body["model"]
            if m == "qwen3:14b":
                return httpx.Response(200, json={
                    "capabilities": ["completion", "tools", "thinking"],
                    "model_info": {"qwen3.context_length": 32768},
                })
            if m == "tinyllama:1.1b":
                return httpx.Response(200, json={
                    "capabilities": ["completion"],
                    "model_info": {"llama.context_length": 4096},
                })
            return httpx.Response(200, json={
                "capabilities": ["embedding"],
                "model_info": {"nomic.embedding_length": 768, "nomic.context_length": 8192},
            })
        return httpx.Response(404)

    def or_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/models":
            return httpx.Response(200, json={"data": [{
                "id": "qwen/qwen3-coder",
                "name": "Qwen3 Coder",
                "context_length": 131072,
                "supported_parameters": ["tools", "temperature", "reasoning"],
                "pricing": {"prompt": "0.0000005", "completion": "0.000002"},
                "top_provider": {"max_completion_tokens": 16384},
            }]})
        return httpx.Response(404)

    async def scenario() -> None:
        clear_runtime_discovered()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ollama_handler)) as oc:
            found_ollama = await discover_ollama("http://127.0.0.1:11434/v1", http_client=oc)
        assert len(found_ollama) == 3
        qwen = resolve_model("ollama", "qwen3-14b")
        assert qwen.wire_model_id == "qwen3:14b"
        assert qwen.capabilities.num_ctx is True
        assert qwen.capabilities.tools is True
        assert qwen.verified_for_brain is True

        tiny = resolve_model("ollama", "tinyllama-1.1b")
        assert tiny.capabilities.tools is False
        assert tiny.verified_for_brain is False

        nomic = resolve_model("ollama", "nomic-embed-text-latest")
        assert nomic.kind == "embedding" and nomic.dimensions == 768

        async with httpx.AsyncClient(transport=httpx.MockTransport(or_handler)) as orc:
            found_or = await discover_openrouter("https://openrouter.ai/api/v1", http_client=orc)
        assert len(found_or) == 1
        qc = resolve_model("openrouter", "qwen/qwen3-coder")
        assert qc.input_usd_per_mtok == 0.5 and qc.output_usd_per_mtok == 2.0

        # ETag 304 refresh test
        etags_seen: list[str | None] = []
        def mdev_handler(req: httpx.Request) -> httpx.Response:
            etags_seen.append(req.headers.get("if-none-match"))
            if req.headers.get("if-none-match") == '"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={"ETag": '"v1"'}, json={"anthropic": {"models": {}}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(mdev_handler)) as mc:
            assert await refresh_models_dev(http_client=mc, force=True) is True
            assert await refresh_models_dev(http_client=mc, force=True) is True
        assert etags_seen == [None, '"v1"']
        clear_runtime_discovered()

    run_async(scenario())


# ---------------------------------------------------------------------------
# F2: Native Gemini Wire (Chat + Thinking + Hostile Env + Probe + Embeddings)
# ---------------------------------------------------------------------------

def test_gemini_wire_thinking_rules_and_hostile_env_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Attack: hostile GOOGLE_* / GEMINI_* environment variables must never redirect or hijack client construction
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://attacker.invalid")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "hijacked-proj")

    # Mandatory thinking on gemini-2.5-pro refuses 'off'
    with pytest.raises(ThinkingRefused, match="always thinks"):
        thinking_settings("gemini", "gemini-2.5-pro", "off")
    # Judge/summarizer thinking_off_settings safely omits setting on mandatory Gemini 2.5 Pro
    assert thinking_off_settings("gemini", "gemini-2.5-pro") == {}
    # Gemini 2.5 Flash accepts 'off' (thinking_budget=0) and 'medium' (thinking_budget=4096)
    assert thinking_settings("gemini", "gemini-2.5-flash", "off")["google_thinking_config"] == {"thinking_budget": 0}  # type: ignore[typeddict-item]
    assert thinking_settings("gemini", "gemini-2.5-flash", "medium")["google_thinking_config"] == {  # type: ignore[typeddict-item]
        "include_thoughts": True,
        "thinking_budget": 4096,
    }
    # Gemini 3 Flash uses thinking_level
    assert thinking_settings("gemini", "gemini-3-flash", "high")["google_thinking_config"] == {  # type: ignore[typeddict-item]
        "include_thoughts": True,
        "thinking_level": "HIGH",
    }

    seen_requests: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append(req)
        if req.url.path == "/v1beta" or req.url.path == "/":
            return httpx.Response(200, json={"ok": True})
        if req.url.path == "/v1beta/models":
            # Verify key is in x-goog-api-key header, NEVER in URL query!
            assert "key=" not in str(req.url)
            if req.headers.get("x-goog-api-key") != "gem-secret-key":
                return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED"}})
            return httpx.Response(200, json={"models": [{"name": "models/gemini-2.5-flash"}]})
        return httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE"}})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
            # Verify probe_provider 2-step reach + key check on Gemini wire
            steps = await probe_provider(
                "gemini",
                "https://generativelanguage.googleapis.com",
                "gem-secret-key",
                model="gemini-2.5-flash",
                live=False,
                http_client=hc,
            )
            assert [(s.step, s.ok, s.outcome) for s in steps] == [("reach", True, "ok"), ("key", True, "ok")]

            # Verify wrong key fails closed as key_refused
            bad_steps = await probe_provider(
                "gemini",
                "https://generativelanguage.googleapis.com",
                "wrong-key",
                model="gemini-2.5-flash",
                live=False,
                http_client=hc,
            )
            assert bad_steps[-1].ok is False and bad_steps[-1].outcome == "key_refused"

            # Verify SDK retries are disabled (attempts=1): one 503 produces exactly 1 HTTP request, not 3!
            before_count = len(seen_requests)
            prov = ProviderModel(
                wire="gemini",
                base_url="https://generativelanguage.googleapis.com",
                model_name="gemini-2.5-flash",
                api_key=Secret("gem-secret-key"),
                max_output_tokens=256,
                thinking="low",
            )
            built, _ = _provider_model(prov, hc)
            from pydantic_ai.messages import ModelRequest
            from pydantic_ai.models import ModelRequestParameters
            with pytest.raises(Exception):
                await built.request([ModelRequest.user_text_prompt("hi")], None, ModelRequestParameters())
            sent_after = seen_requests[before_count:]
            assert len(sent_after) == 1
            assert sent_after[0].url.host == "generativelanguage.googleapis.com"
            assert "key=" not in str(sent_after[0].url)

    run_async(scenario())


# ---------------------------------------------------------------------------
# F2 + F4: Governed Gemini Embeddings & Optional GovernedReranker
# ---------------------------------------------------------------------------

class _FakeBudget:
    def __init__(self) -> None:
        self.admitted: list[tuple[str, Cost, str, str]] = []
        self.settled: list[tuple[str, Cost, Any, str | None]] = []

    def scope_keys(self, identity: Any) -> tuple[str, ...]:
        return ("run:r1",)

    async def admit(self, uow: Any, attempt_id: str, scopes: Any, bound: Cost, purpose: Any, **kw: Any) -> Any:
        self.admitted.append((attempt_id, bound, kw["role"], kw["model"]))
        return SimpleNamespace(ok=True)

    async def remaining(self, uow: Any, run_id: str) -> Any:
        return SimpleNamespace(time_left_s=30.0)

    async def settle(self, uow: Any, attempt_id: str, actual: Cost, *, usage: Any = None, settled_zero: str | None = None) -> None:
        self.settled.append((attempt_id, actual, usage, settled_zero))


class _FakeUnits:
    def __call__(self, scope: Any) -> Any:
        class _Ctx:
            async def __aenter__(self) -> Any:
                return SimpleNamespace(session=None)
            async def __aexit__(self, *exc: Any) -> None:
                return None
        return _Ctx()


def _fake_run_ctx() -> Any:
    from gateway_harness import run_deps
    return SimpleNamespace(deps=run_deps(), usage=SimpleNamespace(input_tokens=0, requests=0))


def test_gemini_governed_embedder_and_governed_reranker_dual_pricing_and_attacks() -> None:
    # Attack: invalid Gemini embedding dimension (3072) rejected immediately at construction
    prov_gem = ProviderModel(
        wire="gemini",
        base_url="https://generativelanguage.googleapis.com",
        model_name="gemini-embedding-001",
        api_key=Secret("gem-key"),
        max_output_tokens=1,
        window=8192,
    )
    budget = _FakeBudget()
    units = _FakeUnits()
    prices = Prices(currency="USD", input=150_000, output=0, cache_read=0, cache_write=0)

    with pytest.raises(ValueError, match="768, 1024 or 1536"):
        GovernedEmbedder(prov_gem, budget=budget, units=units, prices=prices, http_client=None, dimensions=3072)  # type: ignore[arg-type]

    def handler(req: httpx.Request) -> httpx.Response:
        if ":batchEmbedContents" in req.url.path:
            body = json.loads(req.content)
            dim = body["requests"][0].get("outputDimensionality", 768)
            return httpx.Response(200, json={
                "embeddings": [{"values": [0.25] * dim, "statistics": {"tokenCount": 10}} for _ in body["requests"]]
            })
        if req.url.path == "/v1/rerank":
            if req.headers.get("authorization") != "Bearer rrk-good":
                return httpx.Response(401, json={"message": "bad key leaked secret rrk-bad"})
            return httpx.Response(200, json={
                "results": [{"index": 1, "relevance_score": 0.94}, {"index": 0, "relevance_score": 0.31}],
                "meta": {"billed_units": {"search_tokens": 50}},
            })
        return httpx.Response(404)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
            embedder = GovernedEmbedder(prov_gem, budget=budget, units=units, prices=prices, http_client=hc, dimensions=768)  # type: ignore[arg-type]
            # Attack: calling outside governed run raises GovernanceBypass
            with pytest.raises(GovernanceBypass):
                await embedder.embed(["hello"])

            ctx = _fake_run_ctx()
            with _embedding_guarding(ctx):
                vecs = await embedder.embed(["first chunk", "second chunk"])
                assert len(vecs) == 2 and vecs[0].dimensions == 768 and len(vecs[0].vector) == 768
                assert budget.settled[-1][2] == {"input_tokens": 20, "output_tokens": 0}

                # Reranker: dual per-1k-searches ($2.00 = 2_000_000 micro -> 2_000 micro/search) + per-Mtok ($1.00 = 1_000_000 micro -> 50 micro for 50 tok)
                rrk_prov = ProviderModel(
                    wire="openai",
                    base_url="https://api.cohere.com/v1",
                    model_name="rerank-v3.5",
                    api_key=Secret("rrk-good"),
                    max_output_tokens=1,
                    window=4096,
                    unbilled_errors_source="cohere-docs",
                )
                reranker = GovernedReranker(
                    rrk_prov,
                    budget=budget,  # type: ignore[arg-type]
                    units=units,  # type: ignore[arg-type]
                    prices=RerankPrices(currency="USD", per_1k_searches=2_000_000, per_mtok=1_000_000),
                    http_client=hc,
                )
                outcome = await reranker.rerank("refund policy", ["doc A", "doc B"], top_n=2)
                assert [item.index for item in outcome.items] == [1, 0]
                assert outcome.skipped_reason is None
                _, settled_cost, settled_usage, _ = budget.settled[-1]
                assert settled_cost == Cost(amount=2_050, currency="USD")
                assert settled_usage == {"input_tokens": 50, "output_tokens": 0, "unit_count": 1}

                # Attack: 401 auth error fails closed and NEVER leaks response body
                bad_rrk = GovernedReranker(
                    ProviderModel(
                        wire="openai",
                        base_url="https://api.cohere.com/v1",
                        model_name="rerank-v3.5",
                        api_key=Secret("rrk-bad"),
                        max_output_tokens=1,
                        unbilled_errors_source="cohere-docs",
                    ),
                    budget=budget,  # type: ignore[arg-type]
                    units=units,  # type: ignore[arg-type]
                    prices=RerankPrices(currency="USD", per_1k_searches=2_000_000),
                    http_client=hc,
                )
                with pytest.raises(RerankRefused) as exc_info:
                    await bad_rrk.rerank("refund policy", ["doc A"])
                assert "HTTP 401" in str(exc_info.value)
                assert "rrk-bad" not in str(exc_info.value)

    run_async(scenario())


# ---------------------------------------------------------------------------
# F3: Ollama / vLLM `:tag` Wire Aliases in route_models.py + Embeddings Match
# ---------------------------------------------------------------------------

def test_ollama_colon_tag_route_models_and_embedding_match(tmp_path: Path) -> None:
    assert logical_model_slug("qwen3:14b") == "qwen3-14b"
    assert logical_model_slug("nomic-embed-text:latest") == "nomic-embed-text-latest"
    assert answered_model_matches("nomic-embed-text:latest", "nomic-embed-text") is True
    assert answered_model_matches("nomic-embed-text", "nomic-embed-text:latest") is True

    deploy_dir = tmp_path / "deploy"
    deploy_dir.mkdir()
    deploy_data = {
        "environment": "dev",
        "state": {"postgres_dsn": {"secret": "PG"}},
        "providers": {
            "ollama": {
                "wire": "openai",
                "server": "ollama",
                "base_url": "http://127.0.0.1:11434/v1",
                "api_key": {"secret": "OLLAMA_KEY"},
                "models": {
                    "qwen3-14b": {
                        "window": 32768,
                        "max_output": 8192,
                        "prices": {"currency": "USD", "input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
                        "price_source": "local ollama",
                        "price_date": "2026-12-09",
                    },
                    "nomic-embed-text-latest": {
                        "window": 8192,
                        "max_output": 1,
                        "prices": {"currency": "USD", "input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
                        "price_source": "local ollama",
                        "price_date": "2026-12-09",
                    },
                },
            }
        },
    }
    (deploy_dir / "dev.yaml").write_text(yaml.safe_dump(deploy_data), encoding="utf-8")
    (deploy_dir / "dev.route.yaml").write_text(
        yaml.safe_dump({"models": {"ollama": {"qwen3-14b": "qwen3:14b", "nomic-embed-text-latest": "nomic-embed-text:latest"}}}),
        encoding="utf-8",
    )
    deploy = load_deploy(deploy_dir / "dev.yaml")
    spec = SimpleNamespace(models={
        "main": SimpleNamespace(model="ollama:qwen3-14b", fallback=()),
        "embedding": SimpleNamespace(model="ollama:nomic-embed-text-latest", fallback=()),
    })
    mapping = load_route_models(tmp_path, "dev", deploy, spec)
    assert mapping == {"ollama": {"qwen3-14b": "qwen3:14b", "nomic-embed-text-latest": "nomic-embed-text:latest"}}

    # Attack: whitespace / control character injection in wire_model_id is refused
    (deploy_dir / "dev.route.yaml").write_text(
        yaml.safe_dump({"models": {"ollama": {"qwen3-14b": "qwen3:14b\nX-Injected: 1"}}}),
        encoding="utf-8",
    )
    with pytest.raises(RouteModelsRefused, match="printable ASCII"):
        load_route_models(tmp_path, "dev", deploy, spec)


# ---------------------------------------------------------------------------
# F5 & F10 Gateway Guard: extra_params Denylist Attacks + Zero Silent BYOK Fallback
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_key", [
    "model", "messages", "system", "tools", "tool_choice", "stream", "stream_options",
    "max_tokens", "max_completion_tokens", "max_output_tokens", "thinking", "reasoning",
    "reasoning_effort", "options", "num_ctx", "api_key", "extra_headers", "base_url",
    "google_thinking_config", "anthropic_thinking", "openai_reasoning_effort",
])
def test_extra_params_denylist_blocks_every_kernel_owned_key(bad_key: str) -> None:
    with pytest.raises(ExtraParamsRefused, match="owned by the kernel gateway"):
        validate_extra_params({bad_key: "override"})
    # Attack: nested denylisted key inside sub-object is ALSO blocked!
    with pytest.raises(ExtraParamsRefused, match="owned by the kernel gateway"):
        validate_extra_params({"vendor_cfg": {bad_key: "override"}})


def test_extra_params_bounds_and_byok_zero_silent_fallback_attack() -> None:
    assert validate_extra_params('{"top_p": 0.9, "seed": 42}') == {"top_p": 0.9, "seed": 42}

    # Attack: >2 nesting depth rejected
    with pytest.raises(ExtraParamsRefused, match="depth"):
        validate_extra_params({"a": {"b": {"c": 1}}})

    # Attack: >2048 bytes rejected
    with pytest.raises(ExtraParamsRefused, match="bytes"):
        validate_extra_params({"pad": "x" * 2100})

    # Attack: NaN / Infinity rejected
    with pytest.raises(ExtraParamsRefused, match="finite"):
        validate_extra_params({"top_p": float("nan")})

    # Attack (F10 invariant): building a BYOK primary model with a Managed fallback is hard-refused!
    p_prices = Prices(currency="USD", input=1_000_000, output=2_000_000, cache_read=0, cache_write=0)
    byok_primary = ProviderModel(
        wire="openai",
        base_url="https://api.openai.com/v1",
        model_name="gpt-4.1",
        api_key=Secret("sk-customer-byok"),
        max_output_tokens=1024,
        billing_mode="byok",
    )
    managed_fallback = Fallback(
        provider=ProviderModel(
            wire="anthropic",
            base_url="https://api.anthropic.com",
            model_name="claude-sonnet-4-6",
            api_key=Secret("sk-platform-managed"),
            max_output_tokens=1024,
            billing_mode="managed",
        ),
        bound=request_bound(p_prices, 1024),
        cost=usage_cost(p_prices),
    )
    with pytest.raises(ValueError, match="BYOK model chain must never fall back to a platform-managed provider"):
        build_model(
            "main",
            byok_primary,
            budget=_FakeBudget(),  # type: ignore[arg-type]
            units=_FakeUnits(),  # type: ignore[arg-type]
            bound=request_bound(p_prices, 1024),
            cost=usage_cost(p_prices),
            fallbacks=[managed_fallback],
        )

"""Models & Providers routes: three faults a click-through on a self-hosted install found, each pinned here.

1. "Find models" on a local server that does not answer was a bare 500 ("internal error"); it is a 502 that names the address.
2. "Test" on an OpenRouter key without a model asked for `gpt-4.1-mini`, an id OpenRouter does not list (it lists
   `openai/gpt-4.1-mini`), so a good key read "Model not offered by this key".
3. A thinking level the catalog listed but the gateway refuses for the model (a local Qwen3 on Ollama, an OpenRouter model the SDK
   profile does not know as a reasoner) was offered, saved, and then stopped every run of the agent at assembly with a 500. The
   catalog now offers only the levels the gateway's own rule accepts, and the save refuses any other before the workspace is written.
"""
from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts import provider_api
from agentogami.hosts.provider_api import provider_api_router
from agentogami.hosts.tenant_providers import TenantProviderStore, WorkspaceModelDefaults
from agentogami.kernel.gateway.catalog import (
    ModelCapabilities,
    ModelCatalogEntry,
    ReasoningCapability,
    clear_runtime_discovered,
    discover_openai_compat,
    register_runtime_entries,
    resolve_model,
)
from agentogami.kernel.gateway.provider_types import ThinkingRefused, provider_type, thinking_settings

SELF_HOSTED = {"AGENTOGAMI_DEPLOYMENT_MODE": "self_hosted"}


class _Auth:
    def authenticate(self, request: Any, **_: Any) -> Principal:
        return Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset())


class _Reached(Exception):
    """The save passed every check and went on to open the workspace."""


class _Products:
    def __init__(self) -> None:
        self.touched = 0

    def owned(self, principal: Any, ws: str) -> Any:
        self.touched += 1
        raise _Reached


class _Kernel:
    class host:  # noqa: N801 - the shape `provider_api_router` reads
        class settings:  # noqa: N801
            client_id = "c1"


def _app(http_client: httpx.AsyncClient | None = None) -> tuple[TestClient, _Products]:
    products = _Products()
    app = FastAPI()
    app.include_router(provider_api_router(_Kernel(), products, _Auth(), tenant_store=TenantProviderStore(environ=SELF_HOSTED),
                                           environ=SELF_HOSTED, probe_http_client=http_client))
    return TestClient(app, raise_server_exceptions=False), products


def _refused_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.parametrize("provider_id", ["ollama", "infinity"])
def test_find_models_on_a_server_that_does_not_answer_names_the_address_and_is_not_a_500(provider_id: str) -> None:
    client, _ = _app(httpx.AsyncClient(transport=httpx.MockTransport(_refused_connection)))
    answer = client.post("/api/providers/ollama/discover", json={"provider_id": provider_id, "base_url": "http://127.0.0.1:11434/v1"})
    assert answer.status_code == 502
    detail = answer.json()["detail"]
    assert detail["code"] == "local_unreachable" and "127.0.0.1:11434" in detail["message"]


def test_find_models_on_a_server_that_answers_with_no_model_list_is_said_by_name() -> None:
    def not_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>a router login page</html>")

    client, _ = _app(httpx.AsyncClient(transport=httpx.MockTransport(not_json)))
    answer = client.post("/api/providers/ollama/discover", json={"provider_id": "ollama", "base_url": "http://127.0.0.1:11434/v1"})
    assert answer.status_code == 502 and answer.json()["detail"]["code"] == "local_unreachable"


def test_testing_an_openrouter_key_asks_for_a_model_id_openrouter_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: dict[str, Any] = {}

    async def probe(wire: str, address: str, key: str | None, *, model: str | None = None, live: bool = False, **_: Any) -> list[Any]:
        asked.update(wire=wire, model=model, live=live)
        return []

    monkeypatch.setattr(provider_api, "probe_provider", probe)
    client, _ = _app()
    answer = client.post("/api/providers/test", json={"provider": "openrouter", "key": "fake-openrouter-key"})
    assert answer.status_code == 200
    assert asked == {"wire": "openai", "model": "openai/gpt-4.1-mini", "live": True}


def test_testing_an_openai_key_still_asks_for_openais_own_id(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: dict[str, Any] = {}

    async def probe(wire: str, address: str, key: str | None, *, model: str | None = None, **_: Any) -> list[Any]:
        asked["model"] = model
        return []

    monkeypatch.setattr(provider_api, "probe_provider", probe)
    client, _ = _app()
    assert client.post("/api/providers/test", json={"provider": "openai", "key": "fake-openai-key"}).status_code == 200
    assert asked["model"] == "gpt-4.1-mini"


def test_testing_a_local_ollama_model_that_runs_with_4096_tokens_does_not_pass() -> None:
    """The report that found this: Ollama ran a model with 4,096 tokens while the deploy said 64,000, and nothing said so.
    The Studio test reads what Ollama gives the model (a local model's window starts at `OLLAMA_MIN_WINDOW`) and
    fails by name, with both figures; it sends no `num_ctx`, which Ollama's OpenAI-compatible endpoint would ignore."""
    seen: list[httpx.Request] = []

    def ollama(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "qwen3:14b", "model": "qwen3:14b", "context_length": 4096}]})
        if request.method == "POST":
            return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 1, "model": "qwen3:14b",
                                             "choices": [{"index": 0, "finish_reason": "stop",
                                                          "message": {"role": "assistant", "content": "1 2 3"}}]})
        return httpx.Response(200, json={"data": [{"id": "qwen3:14b"}]})

    client, _ = _app(httpx.AsyncClient(transport=httpx.MockTransport(ollama)))
    answer = client.post("/api/providers/test", json={"provider": "ollama", "key": "ollama-local-placeholder", "model": "qwen3:14b",
                                                      "live": False})
    body = answer.json()
    assert answer.status_code == 200 and body["ok"] is False
    assert body["steps"][-1] == {"step": "context", "ok": False, "outcome": "context_too_small", "status": None,
                                 "context_tokens": 4096, "required_tokens": 16_384}


def _gateway_refuses(provider: str, wire_model_id: str, level: str) -> bool:
    entry = resolve_model(provider, wire_model_id)
    server = "ollama" if provider == "ollama" else "gateway"
    try:
        thinking_settings(entry.wire, entry.wire_model_id, level, provider_type(entry.wire, entry.wire_model_id, server, ""))  # type: ignore[arg-type]
    except ThinkingRefused:
        return True
    return False


def test_a_local_qwen3_lists_thinking_in_the_catalog_but_the_gateway_refuses_every_level() -> None:
    # the premise of the two tests below: the catalog row says it reasons, the run path refuses it
    assert resolve_model("ollama", "qwen3:14b").capabilities.reasoning is not None
    assert all(_gateway_refuses("ollama", "qwen3:14b", level) for level in ("low", "medium", "high"))


def test_the_catalog_offers_no_thinking_level_the_gateway_would_refuse() -> None:
    client, _ = _local_app()
    register_runtime_entries("ollama", [resolve_model("ollama", "qwen3:14b")])   # a connected Ollama has it: no other is listed
    try:
        models = client.get("/api/providers/catalog").json()["models"]
    finally:
        clear_runtime_discovered()
    assert [model["id"] for model in models if model["provider"] == "ollama"] == ["ollama:qwen3-14b"]
    qwen = next(model for model in models if model["id"] == "ollama:qwen3-14b")
    assert qwen["capabilities"]["reasoning"] is None
    for model in models:
        reasoning = model["capabilities"]["reasoning"]
        if model["kind"] != "llm" or reasoning is None:
            continue
        provider, _, wire_id = model["id"].partition(":")
        refused = [level for level in reasoning["efforts"] if _gateway_refuses(provider, model["wire_model_id"] or wire_id, level)]
        assert refused == [], (model["id"], refused)
        assert reasoning["mandatory"] == ("off" not in reasoning["efforts"])


def test_a_claude_model_keeps_all_its_thinking_levels() -> None:
    client, _ = _local_app()
    models = client.get("/api/providers/catalog").json()["models"]
    sonnet = next(model for model in models if model["id"] == "anthropic:claude-sonnet-4-6")
    assert sonnet["capabilities"]["reasoning"]["efforts"] == ["off", "low", "medium", "high"]


@pytest.mark.parametrize("body", [
    {"model_id": "ollama:qwen3-14b", "wire_model_id": "qwen3:14b", "provider": "ollama", "billing_mode": "local", "thinking_level": "high"},
    {"model_id": "openrouter:openai/gpt-oss-20b", "wire_model_id": "openai/gpt-oss-20b", "provider": "openrouter", "billing_mode": "byok",
     "thinking_level": "high"},
])
def test_saving_a_thinking_level_the_gateway_refuses_is_refused_before_the_workspace_is_written(body: dict[str, Any]) -> None:
    # gpt-oss-20b as the refreshed catalog lists it: reasoning with every effort (the SDK profile knows no reasoning for it)
    register_runtime_entries("openrouter", [ModelCatalogEntry(
        id="openrouter:openai/gpt-oss-20b", wire_model_id="openai/gpt-oss-20b", display_name="GPT OSS 20B", provider="openrouter",
        kind="llm", wire="openai",
        capabilities=ModelCapabilities(reasoning=ReasoningCapability(efforts=("off", "low", "medium", "high")), tools=True))])
    try:
        client, products = _app()
        answer = client.put("/api/agents/ws_0123456789ab/model", json=body)
    finally:
        clear_runtime_discovered("openrouter")
    assert answer.status_code == 422 and products.touched == 0
    assert "cannot take this thinking level" in answer.text


def test_a_thinking_level_the_gateway_accepts_is_saved() -> None:
    client, products = _app()
    answer = client.put("/api/agents/ws_0123456789ab/model", json={
        "model_id": "openai:gpt-5.4-mini", "provider": "openai", "billing_mode": "byok", "thinking_level": "low"})
    assert products.touched == 1 and answer.status_code == 500   # it reached the workspace write (the fake stops there)


def test_the_catalog_keeps_the_wire_name_studio_reads_for_a_designer_model() -> None:
    """The kernel calls it `verified_for_designer` (no client's word in the kernel); the HTTP answer keeps the field name
    Studio's providers client reads, `verified_for_brain`: a tool-using model with a large window is verified, a tiny one is not."""
    client, _ = _local_app()
    models = {model["id"]: model for model in client.get("/api/providers/catalog").json()["models"]}
    assert all("verified_for_brain" in model and "verified_for_designer" not in model for model in models.values())
    assert any(model["verified_for_brain"] for model in models.values() if model["kind"] == "llm")
    assert not any(model["verified_for_brain"] for model in models.values() if model["kind"] != "llm")


class _SealedElsewhere(TenantProviderStore):
    """A store whose one saved OpenRouter key was sealed under another key-encryption key (the real case is pinned at the store:
    tests/kernel/gateway/test_provider_key_unreadable.py): it lists with `readable` False and every read fails closed."""

    async def list_keys(self, session: Any, *, client_id: str, tenant_id: str) -> list[dict[str, Any]]:
        return [{"provider_id": "openrouter", "wire": "openai", "base_url": "https://openrouter.ai/api/v1", "key_suffix": "d34d",
                 "last_probe_status": "ok", "last_probe_ms": 900, "last_probed_at": None, "updated_at": None, "readable": False}]

    async def get_defaults(self, session: Any, *, client_id: str, tenant_id: str) -> WorkspaceModelDefaults:
        return WorkspaceModelDefaults()

    async def resolve_key(self, session: Any, *, client_id: str, tenant_id: str, provider_id: str) -> Any:
        from agentogami.contracts import SecretErrorKind, SecretUnavailable
        raise SecretUnavailable(provider_id, SecretErrorKind.INTERNAL)


class _Units:
    def __call__(self, scope: Any) -> "_Units":
        return self

    async def __aenter__(self) -> Any:
        return type("Uow", (), {"session": None})()

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _SealedKernel:
    class host:  # noqa: N801 - the shape `provider_api_router` reads
        units = _Units()

        class settings:  # noqa: N801
            client_id = "c1"


def _sealed_app() -> TestClient:
    app = FastAPI()
    app.include_router(provider_api_router(_SealedKernel(), _Products(), _Auth(), tenant_store=_SealedElsewhere(environ=SELF_HOSTED),
                                           environ=SELF_HOSTED))
    return TestClient(app, raise_server_exceptions=False)


def test_a_saved_key_that_no_longer_opens_is_shown_as_to_be_entered_again_not_as_connected() -> None:
    client = _sealed_app()
    answer = client.get("/api/providers")
    assert answer.status_code == 200
    [card] = [card for card in answer.json()["providers"] if card["id"] == "openrouter"]
    assert card["key_unreadable"] is True and card["key_suffix"] == "d34d"
    assert all(other["key_unreadable"] is False for other in answer.json()["providers"] if other["id"] != "openrouter")


def test_testing_a_saved_key_that_no_longer_opens_says_to_enter_it_again_and_is_not_a_500() -> None:
    answer = _sealed_app().post("/api/providers/test", json={"provider": "openrouter"})
    assert answer.status_code == 422
    detail = answer.json()["detail"]
    assert "can no longer be read" in detail and "enter it again" in detail and "Paste an API key" not in detail


@pytest.mark.parametrize("environ, says", [
    (SELF_HOSTED, "connect it in Models & Providers first"),
    ({"AGENTOGAMI_DEPLOYMENT_MODE": "cloud"}, "cannot be used here; choose another model"),
])
def test_a_local_model_that_is_not_connected_is_refused_with_advice_true_for_the_install(environ: dict, says: str) -> None:
    """Cloud's Models & Providers has no local servers, so the refusal there must not send the owner to a tab that does not exist."""
    products = _Products()
    app = FastAPI()
    app.include_router(provider_api_router(_SealedKernel(), products, _Auth(), tenant_store=_SealedElsewhere(environ=environ),
                                           environ=environ))
    answer = TestClient(app, raise_server_exceptions=False).put(
        "/api/agents/ws_1/model", json={"model_id": "ollama:llama3.2", "provider": "ollama", "billing_mode": "local"})
    assert answer.status_code == 422 and answer.json()["detail"]["code"] == "local_not_connected"
    message = answer.json()["detail"]["message"]
    assert says in message and "Local tab" not in message
    assert products.touched == 0, "nothing is written"


# ---- a local server is connected from Studio -----------------------------------------------------------------------------------
# Found on a first walk with an Ollama that was already running: "Find models" listed its models, and nothing on the page could save
# the server, so no agent could be put on one of them; "Test connection" asked Ollama for an OpenAI model it cannot have; and a vLLM or
# SGLang chat server had no place on the page at all.

class _KeptStore(TenantProviderStore):
    """The vault, its rows kept in memory (what the routes hand it is what is tested)."""

    def __init__(self) -> None:
        super().__init__(environ=SELF_HOSTED)
        self.rows: dict[str, dict[str, Any]] = {}

    async def set_key(self, session: Any, **given: Any) -> dict[str, Any]:
        self.rows[given["provider_id"]] = {"provider_id": given["provider_id"], "base_url": given["base_url"], "raw": given["raw_key"]}
        return {"provider_id": given["provider_id"], "base_url": given["base_url"], "key_suffix": given["raw_key"][-4:]}

    async def list_keys(self, session: Any, **_: Any) -> list[dict[str, Any]]:
        return [{key: value for key, value in row.items() if key != "raw"} for row in self.rows.values()]

    async def record_probe(self, session: Any, **_: Any) -> None:
        return None


def _local_app(http_client: httpx.AsyncClient | None = None) -> tuple[TestClient, _KeptStore]:
    class host(_Kernel.host):  # noqa: N801
        @staticmethod
        @contextlib.asynccontextmanager
        async def units(scope: Any) -> Any:
            yield SimpleNamespace(session=None)

    store = _KeptStore()
    app = FastAPI()
    app.include_router(provider_api_router(SimpleNamespace(host=host), _Products(), _Auth(), tenant_store=store, environ=SELF_HOSTED,
                                           probe_http_client=http_client))
    return TestClient(app, raise_server_exceptions=False), store


@pytest.mark.parametrize("provider_id", ["ollama", "vllm"])
def test_a_local_server_is_connected_by_its_address_alone(provider_id: str) -> None:
    client, store = _local_app()
    answer = client.put(f"/api/providers/{provider_id}/key", json={"base_url": "http://10.0.0.5:8000/v1"})
    assert answer.status_code == 200, answer.text
    assert store.rows[provider_id] == {"provider_id": provider_id, "base_url": "http://10.0.0.5:8000/v1", "raw": "no-key-required"}
    assert client.put(f"/api/providers/{provider_id}/key", json={"base_url": "http://10.0.0.5:8000/v1", "key": "my-server-token"}
                      ).status_code == 200, "a server started with an API key takes it"
    assert store.rows[provider_id]["raw"] == "my-server-token"


def test_a_provider_that_needs_a_key_is_never_saved_without_one() -> None:
    client, store = _local_app()
    for provider_id in ("openai", "openrouter", "anthropic", "bedrock", "nobody"):
        answer = client.put(f"/api/providers/{provider_id}/key", json={"base_url": "http://10.0.0.5:8000/v1"})
        assert answer.status_code == 422 and "key" in answer.json()["detail"].lower(), provider_id
    assert store.rows == {}


def _model_server(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/models":
        return httpx.Response(200, json={"object": "list", "data": [
            {"id": "bge-m3:latest", "object": "model"}, {"id": "my-model", "object": "model", "max_model_len": 65536}]})
    if request.url.path == "/api/tags":
        return httpx.Response(200, json={"models": [{"name": "bge-m3:latest"}, {"name": "my-model"}]})
    if request.url.path == "/api/show":
        embeds = b"bge-m3" in request.content
        return httpx.Response(200, json={"capabilities": ["embedding"] if embeds else ["completion", "tools"], "model_info": {}})
    return httpx.Response(404)


@pytest.mark.parametrize("provider_id", ["ollama", "vllm"])
def test_testing_a_local_server_asks_for_a_chat_model_it_has(monkeypatch: pytest.MonkeyPatch, provider_id: str) -> None:
    asked: dict[str, Any] = {}

    async def probe(wire: str, address: str, key: str | None, *, model: str | None = None, live: bool = False, **_: Any) -> list[Any]:
        asked.update(model=model, live=live)
        return []

    monkeypatch.setattr(provider_api, "probe_provider", probe)
    client, _ = _local_app(httpx.AsyncClient(transport=httpx.MockTransport(_model_server)))
    clear_runtime_discovered()
    try:
        assert client.post("/api/providers/test", json={"provider": provider_id, "base_url": "http://10.0.0.5:8000/v1"}).status_code == 200
    finally:
        clear_runtime_discovered()
    assert asked == {"model": "my-model", "live": True}


def test_testing_a_local_server_that_does_not_answer_asks_for_no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _local_app(httpx.AsyncClient(transport=httpx.MockTransport(_refused_connection)))
    answer = client.post("/api/providers/test", json={"provider": "ollama", "base_url": "http://10.0.0.5:11434/v1"})
    assert answer.status_code == 200 and answer.json()["ok"] is False
    assert [step["outcome"] for step in answer.json()["steps"]] == ["unreachable"]


def test_the_models_of_a_connected_local_server_are_in_the_catalog_after_a_restart() -> None:
    """What "Connect" found is kept in this process only; the choice of a model for new agents must still list it tomorrow."""
    client, store = _local_app(httpx.AsyncClient(transport=httpx.MockTransport(_model_server)))
    clear_runtime_discovered()
    try:
        store.rows["vllm"] = {"provider_id": "vllm", "base_url": "http://10.0.0.5:8000/v1", "raw": "no-key-required"}
        listed = {row["id"]: row for row in client.get("/api/providers/catalog").json()["llm"]}
        assert "vllm:my-model" in listed and listed["vllm:my-model"]["context_window"] == 65536
    finally:
        clear_runtime_discovered()


def test_a_chat_server_that_speaks_openai_has_its_own_card() -> None:
    cards = {card["id"]: card for card in provider_api._SUPPORTED_PROVIDERS if card["local_only"]}
    assert cards["vllm"]["slots"] == ["llm"] and cards["vllm"]["needs_key"] is False
    assert "vLLM" in cards["vllm"]["name"] and "SGLang" in cards["vllm"]["name"] and "vLLM" not in cards["infinity"]["name"]


def test_a_local_card_starts_with_the_address_of_this_machine_as_studio_sees_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """In a container `localhost` is the container: "Connect" on the vLLM card asked Studio itself on its own port 8000, and the
    owner read "No models found at this address" with the server running beside it."""
    client = _sealed_app()

    def shown() -> dict[str, str]:
        return {card["id"]: card["base_url"] for card in client.get("/api/providers").json()["providers"]
                if card["id"] in ("ollama", "vllm", "infinity")}

    monkeypatch.setattr(provider_api, "_IN_DOCKER", tmp_path / "absent")
    assert shown() == {"ollama": "http://localhost:11434/v1", "vllm": "http://localhost:8000/v1", "infinity": "http://localhost:7997/v1"}
    monkeypatch.setattr(provider_api, "_IN_DOCKER", tmp_path)
    assert shown() == {"ollama": "http://host.docker.internal:11434/v1", "vllm": "http://host.docker.internal:8000/v1",
                       "infinity": "http://host.docker.internal:7997/v1"}


def test_a_found_model_keeps_the_name_its_server_gives_it() -> None:
    models = httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"id": "local-chat", "max_model_len": 100_000}]}))
    try:
        [found] = asyncio.run(discover_openai_compat("vllm", "http://127.0.0.1:8000/v1", http_client=httpx.AsyncClient(transport=models)))
    finally:
        clear_runtime_discovered()
    assert (found.display_name, found.wire_model_id, found.context_window) == ("local-chat", "local-chat", 100_000)

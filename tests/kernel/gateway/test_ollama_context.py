"""What an Ollama server gives a model, read from its native API (`kernel/gateway/ollama_context.py`), and the connection
test's context step that compares it with the window a role declares (`probe.py`).

Ollama's OpenAI-compatible endpoint ignores a request's `num_ctx`, so the window cannot be sent: it is read back. The
facts the tests are built on (docs.ollama.com/api/openai-compatibility "Setting the local context size", /context-length
and /api/ps; ollama v0.40.21): `GET /api/ps` lists the loaded models with the `context_length` each runs with, under
the name `ollama ps` shows (an untagged model as `<name>:latest`); `POST /api/show` has `serving_context_length` only when
configuration makes it known without loading the model.

Offline: an httpx MockTransport answers. The attack of the context step is the silent one: a model that runs with 4,096
tokens under a declared 64,000 is refused by name, with both figures, and a server that does not say is never passed as
verified.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from agentogami.kernel.gateway.ollama_context import ollama_context, ollama_root
from agentogami.kernel.gateway.probe import probe_provider
from agentogami.testing.census import CensusTransport, Text

BASE = "http://127.0.0.1:11434/v1"
NO_PS: dict[str, Any] = {"models": []}


def server(*, ps: Any = NO_PS, show: Any = None, ps_status: int = 200, show_status: int = 200, seen: list[httpx.Request] | None = None,
           listed: tuple[str, ...] = ("qwen3-8b",)) -> httpx.MockTransport:
    """An Ollama server: the OpenAI-compatible list and chat, and the native `/api/ps` and `/api/show`."""

    async def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if path == "/api/ps":
            return httpx.Response(ps_status, json=ps)
        if path == "/api/show":
            return httpx.Response(show_status, json=show if show is not None else {"model_info": {"qwen3.context_length": 40960}})
        if path.endswith("/chat/completions"):
            return await CensusTransport("openai", [Text("1 2 3")]).handle_async_request(request)
        return httpx.Response(200, json={"data": [{"id": name} for name in listed]})

    return httpx.MockTransport(handle)


def loaded(name: str, context: Any) -> dict[str, Any]:
    return {"models": [{"name": name, "model": name, "size": 6_000_000_000, "context_length": context}]}


def read(transport: httpx.MockTransport, model: str = "qwen3-8b", base_url: str = BASE, headers: dict[str, str] | None = None) -> int | None:
    async def go() -> int | None:
        async with httpx.AsyncClient(transport=transport) as client:
            return await ollama_context(base_url, model, client, headers)

    return asyncio.run(go())


def probe(transport: httpx.MockTransport, *, window: int | None = 64_000, live: bool = True, model: str | None = "qwen3-8b",
          server_kind: str = "ollama") -> list[dict]:
    async def go() -> list[dict]:
        async with httpx.AsyncClient(transport=transport) as client:
            steps = await probe_provider("openai", BASE, None, model=model, live=live, http_client=client, server=server_kind,  # type: ignore[arg-type]
                                         window=window)
            return [step.as_json() for step in steps]

    return asyncio.run(go())


# --------------------------------------------------------------------------------------------
# the read
# --------------------------------------------------------------------------------------------


def test_the_loaded_models_context_is_read_from_ps_under_its_untagged_name() -> None:
    """The contributor's case (Qwen3 8B, `ollama ps`: CONTEXT 4096): the request names `qwen3-8b`, `ollama ps` lists it as
    `qwen3-8b:latest`."""
    assert read(server(ps=loaded("qwen3-8b:latest", 4096))) == 4096
    assert read(server(ps=loaded("qwen3:8b", 65_536)), model="qwen3:8b") == 65_536


def test_another_loaded_model_is_not_this_ones_context() -> None:
    ps = {"models": [{"name": "llama3.3:70b", "model": "llama3.3:70b", "context_length": 131_072},
                     {"name": "qwen3-8b:latest", "model": "qwen3-8b:latest", "context_length": 4096}]}
    assert read(server(ps=ps)) == 4096
    assert read(server(ps=loaded("llama3.3:70b", 131_072), show={})) is None


def test_a_model_not_loaded_gets_the_figure_the_server_was_configured_with() -> None:
    """`/api/show`'s `serving_context_length` (set only when the environment variable or the Modelfile makes it known);
    the model's architecture maximum (`<arch>.context_length`) is what the model could do, never what it is given."""
    assert read(server(show={"serving_context_length": 65_536, "model_info": {"qwen3.context_length": 40960}})) == 65_536
    assert read(server(show={"model_info": {"qwen3.context_length": 40960}})) is None


def test_a_loaded_models_figure_beats_the_configured_one() -> None:
    assert read(server(ps=loaded("qwen3-8b:latest", 4096), show={"serving_context_length": 65_536})) == 4096


@pytest.mark.parametrize("answer", [
    {"models": "none"}, {"models": [None, 3, "x"]}, {"models": [{"name": "qwen3-8b:latest"}]},
    {"models": [{"name": "qwen3-8b:latest", "context_length": 0}]},
    {"models": [{"name": "qwen3-8b:latest", "context_length": -1}]},
    {"models": [{"name": "qwen3-8b:latest", "context_length": True}]},
    {"models": [{"name": "qwen3-8b:latest", "context_length": "4096"}]},
    ["not", "an", "object"], "text",
])
def test_an_answer_that_is_not_a_figure_is_not_known(answer: Any) -> None:
    assert read(server(ps=answer, show={})) is None


def test_an_old_or_hidden_native_api_is_not_known_never_guessed() -> None:
    """Ollama before v0.10.0 lists no context in `/api/ps`; a proxy may hide `/api` altogether."""
    assert read(server(ps_status=404, show_status=404)) is None
    assert read(server(ps_status=401, show_status=401)) is None
    assert read(server(ps_status=500, show_status=500)) is None


def test_a_server_that_is_down_is_not_known() -> None:
    async def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    assert read(httpx.MockTransport(refuse)) is None


def test_the_native_api_is_asked_at_the_address_without_v1_with_the_callers_headers() -> None:
    seen: list[httpx.Request] = []
    read(server(seen=seen), base_url="http://host.docker.internal:11434/v1/", headers={"Authorization": "Bearer token"})
    assert [(request.method, str(request.url), request.headers["authorization"]) for request in seen] == [
        ("GET", "http://host.docker.internal:11434/api/ps", "Bearer token"),
        ("POST", "http://host.docker.internal:11434/api/show", "Bearer token"),
    ]
    assert json.loads(seen[1].content) == {"model": "qwen3-8b"}
    assert ollama_root("http://127.0.0.1:11434/v1/") == ollama_root("http://127.0.0.1:11434") == "http://127.0.0.1:11434"


# --------------------------------------------------------------------------------------------
# the connection test
# --------------------------------------------------------------------------------------------


def test_a_model_running_with_4096_under_a_declared_64000_is_refused_by_name() -> None:
    """The attack: the report's model, which the engine's own floor says needs 64,000 and Ollama runs with 4,096. The test
    does not pass it, and says both figures, so the owner can raise the one that is wrong."""
    steps = probe(server(ps=loaded("qwen3-8b:latest", 4096)))
    assert [(step["step"], step["ok"], step["outcome"]) for step in steps] == [
        ("reach", True, "ok"), ("key", True, "ok"), ("live", True, "ok"), ("context", False, "context_too_small")]
    assert steps[-1]["context_tokens"] == 4096 and steps[-1]["required_tokens"] == 64_000


def test_the_live_request_sends_no_context_setting_and_the_context_is_read_after_it() -> None:
    seen: list[httpx.Request] = []
    probe(server(ps=loaded("qwen3-8b:latest", 4096), seen=seen))
    order = [request.url.path for request in seen]
    [chat] = [request for request in seen if request.url.path.endswith("/chat/completions")]
    assert "options" not in json.loads(chat.content), "the OpenAI endpoint would ignore it"
    assert order.index(chat.url.path) < order.index("/api/ps"), "the model is loaded by the live request, so ps lists it"


def test_a_model_given_the_declared_window_passes_with_both_figures() -> None:
    [*_, context] = probe(server(ps=loaded("qwen3-8b:latest", 65_536)))
    assert context == {"step": "context", "ok": True, "outcome": "ok", "status": None, "context_tokens": 65_536, "required_tokens": 64_000}
    [*_, exact] = probe(server(ps=loaded("qwen3-8b:latest", 64_000)))
    assert exact["ok"] and exact["context_tokens"] == 64_000


def test_a_server_that_does_not_say_is_not_passed_as_verified() -> None:
    """No figure (an old server, or a model not loaded): `ok` so the test is not blocked by what it cannot see, but never
    the `ok` outcome, which would claim the window was verified."""
    [*_, context] = probe(server(ps_status=404, show_status=404))
    assert (context["ok"], context["outcome"]) == (True, "context_unknown") and "context_tokens" not in context
    assert context["required_tokens"] == 64_000


def test_without_the_live_question_a_configured_server_is_still_checked() -> None:
    """Not live: nothing is loaded by the test, so the figure is `/api/show`'s, when the server was configured with one."""
    small = probe(server(show={"serving_context_length": 8192}), live=False)
    assert [(step["step"], step["outcome"]) for step in small] == [("reach", "ok"), ("key", "ok"), ("context", "context_too_small")]
    assert probe(server(show={"serving_context_length": 65_536}), live=False)[-1]["outcome"] == "ok"


def test_a_failed_live_step_ends_the_test_before_the_context_step() -> None:
    steps = probe(server(ps=loaded("qwen3-8b:latest", 4096), listed=("other",)), model="qwen3-8b", live=True)
    assert steps[1]["outcome"] == "not_listed"   # reported, not refused: the live request still goes
    refused = httpx.MockTransport(lambda request: httpx.Response(500, json={}) if request.url.path.endswith("/chat/completions")
                                  else httpx.Response(200, json={"data": [{"id": "qwen3-8b"}]}))
    steps = probe(refused)
    assert [step["step"] for step in steps] == ["reach", "key", "live"] and not steps[-1]["ok"]


def test_the_native_api_is_asked_only_of_an_ollama_server_for_a_named_model_and_window() -> None:
    for kwargs in ({"server_kind": "gateway"}, {"server_kind": "vllm"}, {"model": None, "live": False}, {"window": None}):
        seen: list[httpx.Request] = []
        steps = probe(server(ps=loaded("qwen3-8b:latest", 4096), seen=seen), **kwargs)
        assert "context" not in [step["step"] for step in steps], kwargs
        assert not [request for request in seen if request.url.path.startswith("/api/")], kwargs

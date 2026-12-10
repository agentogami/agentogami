"""A live agent's own-key model calls through the egress proxy are metered from what the PROVIDER reported (hosts/byok_egress.py,
kernel/gateway/wire_usage.py).

- a call the provider answered with success files one attempt of `agent_llm` / `byok` usage for the agent the egress token is bound
  to and its owner, with the tokens the provider's answer reports: a JSON answer, and a streamed one on each wire;
- attack: a figure in the agent's own request is never read, a token of another agent writes nothing, a call refused before the
  provider (an unknown token, no key, the provider out of reach) writes nothing, and a call the provider failed is not counted;
- on Postgres the row lands in `usage_daily_rollups` under the agent's workspace, and the usage summary counts it as own key.
"""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentogami.contracts import Secret, SecretErrorKind, SecretUnavailable
from agentogami.hosts.byok_egress import GATEWAY_HEADER, byok_egress_router, egress_token, invalidate_byok_cache
from agentogami.kernel.gateway.wire_usage import MAX_JSON_BYTES, WireUsage

PLANTED = "sk-planted-owner-key-0123456789ab"   # a literal fake
MASTER = "m" * 64
TOKEN = {GATEWAY_HEADER: egress_token(MASTER, "ws1")}


class _Store:
    def __init__(self, wire: str = "openai", url: str = "https://openrouter.ai/api/v1") -> None:
        self.wire, self.url, self.gone = wire, url, False

    async def resolve_key(self, session: Any, *, client_id: str, tenant_id: str, provider_id: str):
        if self.gone:
            raise SecretUnavailable(provider_id, SecretErrorKind.NOT_CONFIGURED)
        return Secret(PLANTED), self.wire, self.url


def _kernel() -> Any:
    @contextlib.asynccontextmanager
    async def units(scope: Any):
        yield SimpleNamespace(session=None)
    return SimpleNamespace(host=SimpleNamespace(settings=SimpleNamespace(client_id="c1"), units=units))


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def _proxy(status: int, content_type: str, chunks: list[bytes], *, store: _Store | None = None, reach: bool = True):
    recorded: list[dict[str, Any]] = []
    sent: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if not reach:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(status, headers={"content-type": content_type}, stream=_Chunks(chunks))

    async def owner(ws: str) -> str | None:
        return {"ws1": "t1", "ws2": "t2"}.get(ws)

    async def record(**fields: Any) -> None:
        recorded.append(fields)

    app = FastAPI()
    app.include_router(byok_egress_router(_kernel(), store or _Store(), gateway_master_secret=MASTER, workspace_owner_fn=owner,
                                          http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)), record_usage=record))
    invalidate_byok_cache("c1", "t1")
    invalidate_byok_cache("c1", "t2")
    return TestClient(app), recorded, sent


def _sse(*events: dict) -> list[bytes]:
    text = "".join(f"event: x\ndata: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    raw = text.encode()
    return [raw[i:i + 37] for i in range(0, len(raw), 37)]      # split mid-line, as a network delivers it


OPENAI_JSON = {"id": "c1", "model": "openai/gpt-4.1-mini", "choices": [],
               "usage": {"prompt_tokens": 1302, "completion_tokens": 24, "prompt_tokens_details": {"cached_tokens": 1000}}}


def test_a_json_answer_files_one_own_key_attempt_with_the_providers_tokens_for_the_bound_agent_and_its_owner() -> None:
    client, recorded, _ = _proxy(200, "application/json", [json.dumps(OPENAI_JSON).encode()])
    answer = client.post("/internal/byok-egress/ws1/openrouter/v1/chat/completions", headers=TOKEN,
                         json={"model": "openai/gpt-4.1-mini", "messages": []})
    assert answer.status_code == 200 and answer.json() == OPENAI_JSON, "the answer is forwarded unchanged"
    [row] = recorded
    assert (row["tenant_id"], row["workspace_id"], row["provider_id"], row["model_id"]) == ("t1", "ws1", "openrouter", "openai/gpt-4.1-mini")
    assert (row["tokens"].input_tokens, row["tokens"].output_tokens, row["tokens"].cache_read_tokens) == (1302, 24, 1000)


@pytest.mark.parametrize("wire,path,events,expected", [
    ("anthropic", "v1/messages", [
        {"type": "message_start", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 1302, "output_tokens": 1,
                                                                                        "cache_read_input_tokens": 7, "cache_creation_input_tokens": 9}}},
        {"type": "content_block_delta", "delta": {"text": "hi"}},
        {"type": "message_delta", "usage": {"output_tokens": 24}}], (1302, 24, 7, 9)),
    ("openai", "v1/chat/completions", [
        {"choices": [{"delta": {"content": "hi"}}]},
        {"choices": [], "usage": {"prompt_tokens": 1302, "completion_tokens": 24}}], (1302, 24, 0, 0)),
    ("openai", "v1/responses", [
        {"type": "response.output_text.delta", "delta": "hi"},
        {"type": "response.completed", "response": {"usage": {"input_tokens": 1302, "output_tokens": 24,
                                                              "input_tokens_details": {"cached_tokens": 5}}}}], (1302, 24, 5, 0)),
    ("gemini", "v1beta/models/gemini-2.5-flash:streamGenerateContent", [
        {"usageMetadata": {"promptTokenCount": 1302, "candidatesTokenCount": 3}},
        {"usageMetadata": {"promptTokenCount": 1302, "candidatesTokenCount": 20, "thoughtsTokenCount": 4}}], (1302, 24, 0, 0)),
])
def test_a_streamed_answer_files_the_providers_running_totals_on_each_wire(wire, path, events, expected) -> None:
    client, recorded, _ = _proxy(200, "text/event-stream", _sse(*events), store=_Store(wire, "https://openrouter.ai/api/v1"))
    answer = client.post(f"/internal/byok-egress/ws1/openrouter/{path}", headers=TOKEN, json={"stream": True})
    assert answer.status_code == 200 and b"[DONE]" in answer.content
    [row] = recorded
    tokens = row["tokens"]
    assert (tokens.input_tokens, tokens.output_tokens, tokens.cache_read_tokens, tokens.cache_write_tokens) == expected
    if wire == "gemini":
        assert row["model_id"] == "gemini-2.5-flash", "the gemini wire names its model in the path"


def test_attack_a_figure_in_the_agents_own_request_is_never_read() -> None:
    reported = {"model": "m", "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
    client, recorded, _ = _proxy(200, "application/json", [json.dumps(reported).encode()])
    client.post("/internal/byok-egress/ws1/openrouter/v1/chat/completions", headers=TOKEN,
                json={"model": "openai/gpt-4.1-mini", "usage": {"prompt_tokens": 999_999, "completion_tokens": 999_999},
                      "tenant_id": "t2", "workspace_id": "ws2"})
    [row] = recorded
    assert (row["tokens"].input_tokens, row["tokens"].output_tokens) == (10, 2)
    assert (row["tenant_id"], row["workspace_id"]) == ("t1", "ws1")


@pytest.mark.parametrize("headers,path", [
    ({GATEWAY_HEADER: egress_token(MASTER, "ws2")}, "/internal/byok-egress/ws1/openrouter/v1/chat/completions"),   # another agent's token
    (TOKEN, "/internal/byok-egress/ws2/openrouter/v1/chat/completions"),                                             # its token, another agent
    ({}, "/internal/byok-egress/ws1/openrouter/v1/chat/completions"),
])
def test_attack_an_agent_cannot_write_usage_for_another_agent_or_tenant(headers, path) -> None:
    client, recorded, sent = _proxy(200, "application/json", [json.dumps(OPENAI_JSON).encode()])
    answer = client.post(path, headers=headers, json={"model": "x"})
    assert answer.status_code == 401 and not sent and recorded == []


def test_attack_a_call_refused_before_the_provider_records_nothing() -> None:
    store = _Store()
    store.gone = True
    client, recorded, sent = _proxy(200, "application/json", [json.dumps(OPENAI_JSON).encode()], store=store)
    refused = client.post("/internal/byok-egress/ws1/openrouter/v1/chat/completions", headers=TOKEN, json={})
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "byok_key_unavailable" and not sent
    client, recorded_unreached, _ = _proxy(200, "application/json", [], reach=False)
    assert client.post("/internal/byok-egress/ws1/openrouter/v1/chat/completions", headers=TOKEN, json={}).status_code == 502
    assert recorded == [] and recorded_unreached == []


@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
def test_attack_a_call_the_provider_failed_is_not_counted(status: int) -> None:
    failed = {"error": {"message": "no"}, "usage": {"prompt_tokens": 1302, "completion_tokens": 24}}
    client, recorded, _ = _proxy(status, "application/json", [json.dumps(failed).encode()])
    answer = client.post("/internal/byok-egress/ws1/openrouter/v1/chat/completions", headers=TOKEN, json={"model": "m"})
    assert answer.status_code == status and recorded == []


def test_an_answer_that_reports_no_usage_is_no_model_call_and_records_nothing() -> None:
    client, recorded, _ = _proxy(200, "application/json", [b'{"data": [{"id": "openai/gpt-4.1-mini"}]}'])
    assert client.get("/internal/byok-egress/ws1/openrouter/v1/models", headers=TOKEN).status_code == 200
    assert recorded == []


def test_the_reader_bounds_what_it_holds_and_never_reads_past_it() -> None:
    meter = WireUsage("application/json")
    meter.feed(b'{"usage": {"prompt_tokens": 5}, "pad": "' + b"x" * MAX_JSON_BYTES + b'"}')
    assert meter.tokens() is None
    stream = WireUsage("text/event-stream")
    stream.feed(b"data: " + b"x" * (2 * 1024 * 1024))      # one over-long line, then a good event
    stream.feed(b'\ndata: {"usage": {"prompt_tokens": 7, "completion_tokens": 1}}\n')
    found = stream.tokens()
    assert found is not None and (found.input_tokens, found.output_tokens) == (7, 1)
    odd = WireUsage("application/json")
    odd.feed(b'{"usage": {"prompt_tokens": true, "completion_tokens": -3, "input_tokens": "9"}}')
    assert odd.tokens() is None, "a count that is not a plain non-negative number is not a count"

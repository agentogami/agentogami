"""The model screen's key check (`kernel/gateway/probe.py`; Docker feature step 4): three steps, classified by HTTP
status alone, never a body or the key in a result. Offline: an httpx MockTransport answers."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from agentogami.kernel.gateway.probe import PROBE_MAX_OUTPUT, probe_provider
from agentogami.testing.census import CensusTransport, Text

KEY = "sk-ant-planted-0123456789abcdef"


def transport(answers: dict[str, int], seen: list[httpx.Request], *, models=("claude-sonnet-4-5",), down=False):
    async def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if down:
            raise httpx.ConnectError("refused", request=request)
        path = request.url.path
        status = next((code for suffix, code in answers.items() if path.endswith(suffix)), 200)
        if request.method == "POST" and status == 200:   # the live step's streamed answer, in the wire's own events
            wire = "anthropic" if path.endswith("/messages") else "openai"
            return await CensusTransport(wire, [Text(f"echo {KEY}")]).handle_async_request(request)
        body = {"data": [{"id": m} for m in models]} if path.endswith("/models") else {"echo": KEY}
        return httpx.Response(status, json=body)
    return httpx.MockTransport(handle)


def run(wire, base_url, key, answers=None, **kwargs):
    seen: list[httpx.Request] = []
    down = kwargs.pop("down", False)
    models = kwargs.pop("models", ("claude-sonnet-4-5",))

    async def go():
        async with httpx.AsyncClient(transport=transport(answers or {}, seen, models=models, down=down)) as client:
            return await probe_provider(wire, base_url, key, http_client=client, **kwargs)

    return [s.as_json() for s in asyncio.run(go())], seen


def test_a_working_key_passes_all_three_steps_on_the_anthropic_wire() -> None:
    steps, seen = run("anthropic", "https://api.anthropic.com", KEY, model="claude-sonnet-4-5", live=True)
    assert [(s["step"], s["outcome"]) for s in steps] == [("reach", "ok"), ("key", "ok"), ("live", "ok")]
    listed, live = seen[1], seen[2]
    assert str(listed.url) == "https://api.anthropic.com/v1/models?limit=1000" and listed.headers["x-api-key"] == KEY
    assert listed.headers["anthropic-version"] and "authorization" not in listed.headers
    assert (live.url.host, live.url.path) == ("api.anthropic.com", "/v1/messages")  # the SDK's own URL (`?beta=true`)
    # A run's request (its output limit, streamed), no longer one token: one short answer, a fraction of a cent
    assert json.loads(live.content)["max_tokens"] == PROBE_MAX_OUTPUT and json.loads(live.content)["stream"] is True
    assert live.headers["x-api-key"] == KEY and "authorization" not in live.headers
    assert KEY not in json.dumps(steps)  # never the key, never a body (this one echoes the key)


def test_the_openai_wire_uses_a_bearer_and_its_own_paths() -> None:
    steps, seen = run("openai", "https://openrouter.ai/api/v1", KEY, model="claude-sonnet-4-5", live=True)
    assert all(s["ok"] for s in steps)
    assert str(seen[1].url) == "https://openrouter.ai/api/v1/models" and seen[1].headers["authorization"] == f"Bearer {KEY}"
    assert str(seen[2].url) == "https://openrouter.ai/api/v1/chat/completions"
    # the field the gateway's OpenAI chat model sends (pydantic-ai 1.107.1 models/openai.py: max_completion_tokens),
    # which reasoning models require: the live step asks what the agent will ask
    sent = json.loads(seen[2].content)
    assert sent["max_completion_tokens"] == PROBE_MAX_OUTPUT and "max_tokens" not in sent and sent["stream"] is True
    assert seen[2].headers["authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize(("status", "outcome"), [(401, "key_refused"), (403, "key_refused"), (402, "billing"),
                                                  (404, "not_found"), (418, "refused"), (503, "provider_error")])
def test_a_refused_key_stops_at_the_key_step_with_its_status(status, outcome) -> None:
    steps, seen = run("openai", "https://api.openai.com/v1", KEY, {"/models": status}, model="gpt-4o", live=True)
    assert steps[-1] == {"step": "key", "ok": False, "outcome": outcome, "status": status}
    assert len(seen) == 2  # no live request after a refused key


def test_rate_limited_means_the_key_works_and_no_live_request_is_free() -> None:
    steps, _ = run("openai", "https://api.openai.com/v1", KEY, {"/models": 429}, model="gpt-4o")
    assert steps[-1]["outcome"] == "rate_limited" and steps[-1]["ok"] is True
    steps, seen = run("openai", "https://api.openai.com/v1", KEY, model="gpt-4o")  # live not asked
    assert [s["step"] for s in steps] == ["reach", "key"] and len(seen) == 2


def test_a_model_the_list_does_not_name_is_reported_not_refused() -> None:
    steps, _ = run("openai", "https://api.openai.com/v1", KEY, model="gpt-9", models=("gpt-4o",))
    assert steps[-1]["outcome"] == "not_listed" and steps[-1]["ok"] is True


def test_an_unreachable_address_stops_at_reach() -> None:
    steps, _ = run("openai", "http://host.docker.internal:11434/v1", None, down=True)
    assert steps == [{"step": "reach", "ok": False, "outcome": "unreachable", "status": None}]


def test_a_failed_live_request_is_classified() -> None:
    steps, _ = run("anthropic", "https://api.anthropic.com/v1", KEY, {"/messages": 402}, model="claude-sonnet-4-5",
                   live=True)
    assert steps[-1] == {"step": "live", "ok": False, "outcome": "billing", "status": 402}


def test_a_keyless_local_server_sends_no_key_header() -> None:
    _, seen = run("openai", "http://host.docker.internal:11434/v1", None)
    assert "authorization" not in seen[1].headers


def test_an_anthropic_list_with_more_pages_never_claims_the_model_is_missing() -> None:
    """Hermes `hermes_cli/models.py:_anthropic_models_url`: the list is paged, 20 to a page by default. One page of the
    largest size is asked for, and a page that says more follow cannot say a model is not listed."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [{"id": "claude-haiku-4-5"}], "has_more": True, "last_id": "x"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await probe_provider("anthropic", "https://api.anthropic.com", KEY, model="claude-opus-4-1",
                                        http_client=client)

    steps = [s.as_json() for s in asyncio.run(go())]
    assert seen[1].url.params["limit"] == "1000"
    assert steps[-1] == {"step": "key", "ok": True, "outcome": "ok", "status": 200}


@pytest.mark.parametrize("status", [301, 302, 307])
def test_a_redirect_is_not_a_working_key(status) -> None:
    """The check follows no redirect (a key never goes to another address), so a 3xx is no answer from the API: a wrong
    scheme or address, reported as such."""
    steps, seen = run("openai", "http://api.openai.com/v1", KEY, {"/models": status}, model="gpt-4o", live=True)
    assert steps[-1] == {"step": "key", "ok": False, "outcome": "redirected", "status": status}
    assert len(seen) == 2


@pytest.mark.parametrize("page", [b"<html>sign in to the hotel wifi</html>", b'{"error": "nope"}', b"[]"])
def test_an_answer_that_is_not_a_model_list_is_not_a_working_key(page) -> None:
    """A captive portal, a proxy page or another server answers 200 with something else: no key was checked."""
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=page)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await probe_provider("openai", "https://api.openai.com/v1", KEY, model="gpt-4o", live=True,
                                        http_client=client)

    steps = [s.as_json() for s in asyncio.run(go())]
    assert steps[-1] == {"step": "key", "ok": False, "outcome": "unexpected_answer", "status": 200}


def test_the_live_request_is_an_accepted_exception_and_is_logged_before_it_is_sent(caplog: pytest.LogCaptureFixture) -> None:
    """A2-07, (9) (accepts (4)): the one-token key check is an operator step outside a run, so it has no attempt
    record (I2); it costs a fraction of a cent, and each one is logged, before it is sent, with its wire and model, never the key.
    A check that sends no live request logs none, and one the key step stopped sends (and logs) none."""
    with caplog.at_level("INFO", logger="agentogami.kernel.gateway.probe"):
        run("anthropic", "https://api.anthropic.com", KEY, model="claude-sonnet-4-5", live=True)
        run("anthropic", "https://api.anthropic.com", KEY, {"/messages": 429}, model="claude-sonnet-4-5", live=True)
        run("anthropic", "https://api.anthropic.com", KEY, {"/models": 401}, model="claude-sonnet-4-5", live=True)
        run("anthropic", "https://api.anthropic.com", KEY, model="claude-sonnet-4-5")
    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 2, "one line for each live request sent, none for a check that sends none"
    assert all("wire=anthropic" in line and "model=claude-sonnet-4-5" in line and "no attempt record" in line for line in lines)
    assert all(KEY not in line for line in lines)

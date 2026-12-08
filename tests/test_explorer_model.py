"""The Ring-4 explorer's driver `Model` (tests_e2e/agentic/explorer.py), offline: a fake `anthropic` module stands in
for the SDK, so no key is read, no network is touched and no model call is made.

05.74 ported the explorer off the legacy `AnthropicClient` / `errors.with_retry` onto the SDK called directly. This
file holds what it keeps (the cases of the retired `test_pass5_fixes.py::TestRing4Explorer` that are still its
behaviour): the live gate, the SDK built with no retries of its own, three attempts in all on a transient failure and
one on a refusal, the per-attempt bound, the spend meter at the shipped prices, and no key in the reply.
The script lives under tests_e2e (its own pytest.ini), so it is loaded by path, not imported as a package.
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import types
from contextlib import redirect_stdout
from pathlib import Path

import pytest

EXPLORER = Path(__file__).resolve().parents[1] / "tests_e2e" / "agentic" / "explorer.py"
FAKE_KEY = "acme-test-key-5e81d2-never-real"      # a stand-in; no real key in tests
SONNET = "claude-sonnet-4-6"

ASK = [{"role": "system", "content": "You drive a web browser. Reply with ONE json object."},
       {"role": "user", "content": "GOAL: build an agent"},
       {"role": "user", "content": "URL: /\nElements:\n0: <button> 'New agent'"}]


class StatusError(Exception):
    """An SDK error of the shape the anthropic SDK raises (status + httpx-style response)."""

    def __init__(self, status: int, headers: dict | None = None, text: str = "") -> None:
        super().__init__(text or f"Error code: {status}")
        self.status_code = status
        self.response = types.SimpleNamespace(status_code=status, headers=headers or {})


def fake_anthropic(fail=lambda n: None, *, hang: bool = False, usage: dict | None = None):
    """A stand-in `anthropic` module: records how the client was built and every request; `fail(n)` raises for
    request `n`; `hang` never answers."""
    mod = types.ModuleType("anthropic")
    mod.built, mod.bodies = [], []
    numbers = {"input_tokens": 1000, "output_tokens": 100, **(usage or {})}

    async def create(**body):
        mod.bodies.append(body)
        if hang:
            await asyncio.Event().wait()
        fail(len(mod.bodies))
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text='{"action": "done"}')],
                                     usage=types.SimpleNamespace(**numbers))

    class Client:
        def __init__(self, **kw) -> None:
            mod.built.append(kw)
            self.messages = types.SimpleNamespace(create=create)

    mod.AsyncAnthropic = Client
    return mod


def raising(error: Exception):
    def fail(_n: int) -> None:
        raise error
    return fail


@pytest.fixture
def ex(monkeypatch):
    """The explorer module (loaded by path), a clean gateway environment, a stand-in key and no real sleeping."""
    for name in ("EXPLORER_MODEL", "LEGACY_GATEWAY_BASE_URL", "LEGACY_VENDOR_API_KEY", "AGENTOGAMI_E2E_LIVE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LEGACY_ANTHROPIC_API_KEY", FAKE_KEY)
    spec = importlib.util.spec_from_file_location("ring4_explorer_under_test", EXPLORER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(mod.asyncio, "sleep", no_sleep)
    mod.waits = waits
    return mod


@pytest.fixture
def model_of(ex, monkeypatch):
    """Builds a `Model` with the gate open and the fake SDK installed."""
    made = []

    def make(sdk=None):
        monkeypatch.setenv("AGENTOGAMI_E2E_LIVE", "1")
        monkeypatch.setitem(__import__("sys").modules, "anthropic", sdk or fake_anthropic())
        made.append(ex.Model())
        return made[-1]

    yield make
    for m in made:
        m.close()


def test_the_gate_refuses_before_any_sdk_is_built(ex, monkeypatch) -> None:
    sdk = fake_anthropic()
    monkeypatch.setitem(__import__("sys").modules, "anthropic", sdk)
    with pytest.raises(RuntimeError, match="AGENTOGAMI_E2E_LIVE=1"):
        ex.Model()
    monkeypatch.setenv("AGENTOGAMI_E2E_LIVE", "0")
    with pytest.raises(RuntimeError, match="AGENTOGAMI_E2E_LIVE=1"):
        ex.Model()
    assert sdk.built == []
    out = io.StringIO()
    with redirect_stdout(out):
        assert ex.run(1.0, 1, False, False) == 2          # `run` exits with the message first, too
    assert "AGENTOGAMI_E2E_LIVE=1" in out.getvalue()


def test_the_sdk_is_built_with_no_retries_of_its_own_and_the_default_model_is_asked_for(model_of) -> None:
    sdk = fake_anthropic()
    reply = model_of(sdk).act(ASK)
    assert json.loads(reply["content"]) == {"action": "done"}
    assert sdk.built == [{"api_key": FAKE_KEY, "base_url": "https://api.anthropic.com", "max_retries": 0,
                          "timeout": 60.0}]
    body = sdk.bodies[0]
    assert body["model"] == SONNET and body["max_tokens"] == 400
    assert "ONE json object" in body["system"]
    assert [w["role"] for w in body["messages"]] == ["user", "user"]      # the system turn rides `system`, not a message


def test_the_overrides_and_the_old_key_name_are_honoured(model_of, monkeypatch) -> None:
    monkeypatch.setenv("EXPLORER_MODEL", "claude-opus-4-6")
    monkeypatch.setenv("LEGACY_GATEWAY_BASE_URL", "https://gw.example/api/")
    monkeypatch.delenv("LEGACY_ANTHROPIC_API_KEY")
    monkeypatch.setenv("LEGACY_VENDOR_API_KEY", FAKE_KEY)
    sdk = fake_anthropic()
    model_of(sdk).act(ASK)
    assert sdk.built[0]["base_url"] == "https://gw.example/api/anthropic" and sdk.built[0]["api_key"] == FAKE_KEY
    assert sdk.bodies[0]["model"] == "claude-opus-4-6"


@pytest.mark.parametrize("status", [429, 500, 503, 529])
def test_a_transient_failure_is_sent_three_times_in_all(model_of, ex, status) -> None:
    sdk = fake_anthropic(raising(StatusError(status)))
    reply = model_of(sdk).act(ASK)
    assert len(sdk.bodies) == 3                           # one try and two retries, never more
    assert ex.waits == [2.0, 4.0]                         # the legacy backoff: 2 s, doubling
    assert json.loads(reply["content"])["action"] == "wait"


def test_a_retry_after_is_honoured_and_a_transient_failure_that_clears_returns_its_reply(model_of, ex) -> None:
    def fail(n: int) -> None:
        if n == 1:
            raise StatusError(429, {"retry-after": "7"})

    sdk = fake_anthropic(fail)
    reply = model_of(sdk).act(ASK)
    assert len(sdk.bodies) == 2 and ex.waits == [7.0]
    assert json.loads(reply["content"]) == {"action": "done"}


@pytest.mark.parametrize("status", [400, 401, 402, 403])
def test_a_refusal_is_sent_once(model_of, ex, status) -> None:
    sdk = fake_anthropic(raising(StatusError(status)))
    reply = model_of(sdk).act(ASK)
    assert len(sdk.bodies) == 1 and ex.waits == []
    assert json.loads(reply["content"])["action"] == "wait"


def test_a_hung_call_is_bounded_and_retried(model_of, ex, monkeypatch) -> None:
    monkeypatch.setattr(ex, "CALL_TIMEOUT_S", 0.05)
    sdk = fake_anthropic(hang=True)
    reply = model_of(sdk).act(ASK)
    assert len(sdk.bodies) == 3
    assert "timeout" in json.loads(reply["content"])["thought"]


def test_the_spend_is_the_price_row(model_of) -> None:
    m = model_of(fake_anthropic(usage={"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 50_000}))
    m.act(ASK)
    m.act(ASK)
    assert m.spent_usd == pytest.approx(2 * (1000 * 0.40 + 100 * 2.00 + 50_000 * 0.04) / 1e6)


def test_a_failed_call_costs_nothing(model_of) -> None:
    m = model_of(fake_anthropic(raising(StatusError(401))))
    m.act(ASK)
    assert m.spent_usd == 0.0


def test_the_key_never_reaches_the_reply_or_the_console(model_of) -> None:
    leak = f"invalid x-api-key: {FAKE_KEY}"
    m = model_of(fake_anthropic(raising(StatusError(401, text=leak))))
    out = io.StringIO()
    with redirect_stdout(out):
        reply = m.act(ASK)
    assert FAKE_KEY not in reply["content"] and FAKE_KEY not in out.getvalue()
    assert "auth" in json.loads(reply["content"])["thought"]


def test_an_empty_reply_is_not_sent_back_and_a_window_starting_mid_exchange_starts_on_a_user_turn(model_of) -> None:
    sdk = fake_anthropic()
    model_of(sdk).act([ASK[0], {"role": "assistant", "content": "stale"}, ASK[1],
                       {"role": "assistant", "content": ""}, {"role": "user", "content": "elements 2"}])
    messages = sdk.bodies[0]["messages"]
    assert [w["role"] for w in messages] == ["user", "user"]
    assert all(block["text"] != "" for w in messages for block in w["content"])

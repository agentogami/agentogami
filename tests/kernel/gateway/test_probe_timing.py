"""part 3: the model screen's live check is sent the way a run sends its request, and says how fast it answered.

pilot_client's lesson: a provider default nobody had set cost 7 to 15 s per
answer for weeks, and a probe that used another client than production did not show it. So the live step now builds its
model with the run path's own builder (`build._provider_model`: the same SDK client with no retries, the role's output limit
and thinking level), streams, and measures on the gateway's progress clock (`ProgressClock`, as part 1's `timing`): the time
to the first word, the whole answer, whether the words came as a stream or in one burst, and whether the thinking level was
accepted. Offline: GETs are answered here, the live POST by a census transport, and a `VirtualClock` plays the waits."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from gateway_harness import WIRES, BudgetDb, gateway, run_deps
from sqlalchemy.ext.asyncio import AsyncEngine
from test_stream_progress import _closing, _delta, _opening, _run

from agentogami.kernel.gateway import Wire
from agentogami.kernel.gateway.probe import PROBE_PROMPT, PROBE_TIMEOUT_S, probe_provider
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import CensusTransport, Paced, Text, VirtualClock, keep_alives_only

KEY = "sk-planted-probe-0123456789"
BASE = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com/v1"}
THINKS = {"anthropic": "claude-sonnet-5-5", "openai": "gpt-5.1"}  # each takes an effort level (provider_types)


def _router(census: CensusTransport, models: tuple[str, ...]) -> httpx.MockTransport:
    """GETs (the reach and key steps) answered here; every POST goes to the census transport."""
    async def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": m} for m in models]})
        return await census.handle_async_request(request)
    return httpx.MockTransport(handle)


def probe(wire: Wire, replies: list[Any], *, model: str, clock: VirtualClock | None = None, **kwargs: Any):
    census = CensusTransport(wire, replies)

    async def go():
        async with httpx.AsyncClient(transport=_router(census, (model,))) as client:
            return await probe_provider(wire, BASE[wire], KEY, model=model, live=True, http_client=client,
                                        progress_clock=clock or VirtualClock(), **kwargs)

    steps = asyncio.run(go())
    return steps[-1].as_json(), [json.loads(sent.body) for sent in census.requests]


def _streamed(wire: Wire, clock: VirtualClock) -> Paced:
    """The provider opens after 0.4 s, the first word comes at 1.2 s, two more pieces follow, and the stream ends at 3.4 s."""
    opening = _opening(wire)
    frames = [(0.4, opening[0]), *[(0.0, frame) for frame in opening[1:]],
              (0.8, _delta(wire, "text", "1 2 3")), (1.0, _delta(wire, "text", " 4 5 6")), (1.0, _delta(wire, "text", " 7 8"))]
    closing = _closing(wire)
    return Paced((*frames, (0.2, closing[0]), *[(0.0, frame) for frame in closing[1:]]), clock)


def _burst(wire: Wire, clock: VirtualClock) -> Paced:
    """Nothing for 2.5 s, then the whole answer at once: a proxy that holds the stream until it is complete."""
    frames = [*_opening(wire), _delta(wire, "text", "1 2 3"), _delta(wire, "text", " 4 5 6"), *_closing(wire)]
    return Paced(((2.5, frames[0]), *[(0.0, frame) for frame in frames[1:]]), clock)


@pytest.mark.parametrize("wire", WIRES)
def test_a_streamed_answer_reports_its_first_word_its_total_and_an_accepted_thinking_level(wire: Wire) -> None:
    clock = VirtualClock()
    step, bodies = probe(wire, [_streamed(wire, clock)], model=THINKS[wire], clock=clock, thinking="low")
    assert step == {"step": "live", "ok": True, "outcome": "ok", "status": 200, "first_word_ms": 1200, "total_ms": 3400,
                    "delivery": "stream", "thinking": "low", "thinking_outcome": "accepted"}
    [body] = bodies
    assert body["stream"] is True  # streamed, as a run's answer is
    if wire == "anthropic":   # the role's level, in the SDK's own fields (gateway.thinking_settings)
        assert body["thinking"] == {"type": "adaptive"} and body["output_config"]["effort"] == "low"
    else:
        assert body["reasoning_effort"] == "low"


@pytest.mark.parametrize("wire", WIRES)
def test_an_answer_that_arrives_in_one_burst_is_reported_as_a_burst(wire: Wire) -> None:
    clock = VirtualClock()
    step, _ = probe(wire, [_burst(wire, clock)], model=THINKS[wire], clock=clock)
    assert (step["first_word_ms"], step["total_ms"], step["delivery"]) == (2500, 2500, "burst")
    assert "thinking" not in step and "thinking_outcome" not in step  # no level set: the provider's default, nothing sent


@pytest.mark.parametrize(("wire", "model", "level"), [("anthropic", "claude-opus-5-5", "off"), ("openai", "gpt-4o", "low")])
def test_a_thinking_level_the_model_cannot_take_is_refused_and_nothing_is_sent(wire: Wire, model: str, level: str) -> None:
    """The gateway's own refusal (`ThinkingRefused`, the one a run's compose raises), never a provider's message: Opus 5.5
    always thinks, gpt-4o takes no reasoning effort."""
    step, bodies = probe(wire, [Text("never sent")], model=model, thinking=level)
    assert step == {"step": "live", "ok": False, "outcome": "thinking_refused", "status": None, "thinking": level,
                    "thinking_outcome": "refused"}
    assert bodies == []


@pytest.mark.parametrize("wire", WIRES)
def test_a_provider_that_does_not_answer_in_time_is_a_timed_out_check(wire: Wire) -> None:
    clock = VirtualClock()
    step, bodies = probe(wire, [keep_alives_only(clock, 120.0)], model=THINKS[wire], clock=clock)
    assert (step["ok"], step["outcome"], step.get("first_word_ms")) == (False, "timed_out", None)
    assert step["total_ms"] == int(PROBE_TIMEOUT_S * 1000) and len(bodies) == 1


@pytest.mark.parametrize(("server", "outcome"), [("gateway", "timed_out"), ("ollama", "ok"), ("vllm", "ok")])
def test_a_local_server_that_loads_its_model_or_reads_a_long_prompt_first_gets_the_time_for_it(server: str, outcome: str) -> None:
    """A server on the owner's machine answered every chat, and "Test connection" said "Took too long" at 15 seconds: it was loading
    the model, or reading the Brain's own long prompt first."""
    clock = VirtualClock()
    frames = [*_opening("openai"), _delta("openai", "text", "1 2 3"), *_closing("openai")]
    late = Paced(((40.0, frames[0]), *[(0.0, frame) for frame in frames[1:]]), clock)
    step, _ = probe("openai", [late], model="local-chat", clock=clock, server=server)
    assert step["outcome"] == outcome



@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_the_probe_sends_the_body_a_run_sends_for_the_same_role(gateway_db: BudgetDb, wire: Wire) -> None:
    """The same model, output limit and thinking level, and the probe's prompt as the run's: the request bodies are equal."""
    run = gateway_db.seed_run()
    model = THINKS[wire]

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        gw = gateway(wire, [Text("1 2 3")], SqlUnitOfWorkFactory(engine), model_name=model,
                     provider_changes={model: {"thinking": "medium", "max_output_tokens": 4096}})
        await _run(gw, run_deps(run), prompt=PROBE_PROMPT)
        return json.loads(gw.transport.requests[0].body)

    ran = gateway_db.run(go)
    _, [probed] = probe(wire, [Text("1 2 3")], model=model, thinking="medium", max_output_tokens=4096)
    assert probed == ran


# The six requests of the live check ra2 on Stack 1 (`first_word_ms`, `total_ms`; no level, then `low`), whose client
# stream showed the first delta at the end on the no-level calls: a fixed 100 ms gap called 13,996 of 14,097 a stream.
OBSERVED = [((11_268, 11_317), "burst"), ((4_665, 5_689), "stream"), ((13_996, 14_097), "burst"),
            ((3_102, 3_931), "stream"), ((3_084, 3_779), "stream"), ((6_510, 6_713), "burst")]


@pytest.mark.parametrize(("times", "delivery"), OBSERVED)
def test_an_answer_whose_first_word_comes_in_the_last_tenth_of_its_time_is_a_burst(times: tuple[int, int], delivery: str) -> None:
    from agentogami.kernel.gateway.probe import delivery_of
    assert delivery_of(*times) == delivery

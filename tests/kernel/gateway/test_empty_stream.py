"""A model call that answers HTTP 200 with a stream that carries no event at all.

The pinned SDK reads the stream's first event while it opens the stream, and when there is none (an empty body, or only SSE
comments, anthropic pings or the openai wire's `[DONE]`) it raises `UnexpectedModelBehavior("Streamed response ended without
content or tool calls")` (pydantic_ai 1.107.1 `models/anthropic.py` L984, `models/openai.py` L1192). Before `classify`
did not know it: no retry, no fallback, the attempt kept its hold, and the run failed `UnexpectedModelBehavior`, which a
self-test counts as the agent's own fault (`hosts/quality_evidence.py:AGENT_CAUSED`).

Now:
1. it is `Transient(server)` (matched by class and the WHOLE sentence, pinned in tests/contracts/test_sdk_pins.py), retried
   and switched by 's rule, each try a new admitted attempt; exhausted, the run fails with the `Transient`;
2. its attempt settles at 0 when the provider records that it bills no error response and no usage was reported (C2-02's
   rule for an in-band error), and keeps its hold otherwise;
3. the warning of a stream that failed to open, and of one cut after it opened, names the in-band error's structured code
   (`[a-z_]{1,64}`), never its message or body;
4. 's progress window covers the time before the first event too: a 200 that sends only keep-alive comments is cut at
   the attempt's stale-read window and handled as a stale read.

Every provider request goes to the census transport on both anthropic wires, with the real brake on a migrated schema.
"""

from __future__ import annotations

from typing import Any

import pytest
from gateway_harness import BOUND, WIRES, BudgetDb, Gateway, gateway, run_deps
from budget_harness import CURRENCY
from pydantic_ai import AgentRunResultEvent, UnexpectedModelBehavior
from pydantic_ai.exceptions import ContentFilterError
from pydantic_ai.usage import RequestUsage
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import RunDeps
from agentogami.kernel.gateway import Transient, Wire, classify
from agentogami.kernel.gateway.errors import EMPTY_STREAM_SENTENCE, in_band_code, is_empty_stream
from agentogami.kernel.gateway.model import STALE_READ_S, _failed_response_cost
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import EMPTY_STREAM, InBandError, Recorded, Text, VirtualClock, keep_alives_only

MAIN = "census-model"
FALLBACK = "census-fallback"
UNBILLED = "anthropic billing notes: error responses are not billed (a test's stand-in)"
FOX = "the quick brown fox jumps"
COST = 120 * 2 + 30 * 5
LOGGER = "agentogami.kernel.gateway.model"


def _empty(wire: Wire, shape: str) -> Recorded:
    """A 200 stream with no SDK event: an empty body, only comments, or only what the SDK client drops itself (anthropic
    pings, the openai wire's `[DONE]`)."""
    if shape == "empty":
        return EMPTY_STREAM
    if shape == "comments":
        return Recorded(b": keep-alive\n\n" * 3)
    return Recorded(b'event: ping\ndata: {"type": "ping"}\n\n' * 2 if wire == "anthropic" else b"data: [DONE]\n\n")


SHAPES = ["empty", "comments", "dropped-by-the-client"]


async def _run(gw: Gateway, deps: RunDeps) -> Any:
    async with gw.agent.run_stream_events("hi", deps=deps) as stream:
        events = [event async for event in stream]
    [done] = [event for event in events if isinstance(event, AgentRunResultEvent)]
    return done.result


def _attempts(db: BudgetDb, gw: Gateway, run: Any) -> list[dict[str, Any]]:
    rows = db.reservations(run)
    assert gw.transport.check(row["attempt_id"] for row in rows) == []
    by_id = {row["attempt_id"]: row for row in rows}
    return [by_id[request.attempt_ids[0]] for request in gw.transport.requests]


def _seen(attempts: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(attempt["purpose"], attempt["model"]) for attempt in attempts]


def _held(attempt: dict[str, Any]) -> bool:
    return (attempt["status"], attempt["held"], attempt["actual"]) == ("held", BOUND.amount, None)


def _released(attempt: dict[str, Any]) -> bool:
    return (attempt["status"], attempt["held"], attempt["actual"]) == ("settled", 0, 0)


def _settled_events(db: BudgetDb, run: Any) -> list[str]:
    """The attempt IDs of the run's `attempt.settled` events, each with `actual` 0 in its payload when it released a hold."""
    return [event["attempt_id"] for event in db.events(run) if event["type"] == "attempt.settled"]


def _gateway_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


# --------------------------------------------------------------------------------------------
# (1) typed Transient(server), retried and switched by 's rule.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("wire", WIRES)
def test_an_empty_200_stream_is_retried_and_the_run_completes(
    gateway_db: BudgetDb, wire: Wire, shape: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Issue #160's case: a 200 stream with no event, then a normal answer. Two requests, admitted `main` and `retry` on the
    same model with one wait (a server error retries once before it switches), and the run completes with the retry's
    answer. With no recorded source the empty attempt keeps its hold. One warning names the failed open, its class
    and that it had no event; nothing of a body."""
    run = gateway_db.seed_run()
    caplog.set_level("WARNING", logger=LOGGER)

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_empty(wire, shape), Text(FOX, input_tokens=120, output_tokens=30)], SqlUnitOfWorkFactory(engine))
        return gw, await _run(gw, run_deps(run))

    gw, result = gateway_db.run(go)
    assert result.output == FOX
    first, second = _attempts(gateway_db, gw, run)
    assert _seen([first, second]) == [("main", MAIN), ("retry", MAIN)]
    assert _held(first) and (second["status"], second["actual"]) == ("settled", COST)
    assert len(gw.waits) == 1
    assert _gateway_lines(caplog) == [
        f"a model stream failed to open: model={MAIN} attempt={first['attempt_id']} error=UnexpectedModelBehavior "
        "(no stream event)"
    ]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_two_empty_streams_switch_to_the_fallback(gateway_db: BudgetDb, wire: Wire) -> None:
    """not an empty stream is a server error, so the model is retried once and the chain switches after the
    second failure ('s switch after one is only for a body that names `upstream_error`). The fallback answers."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [EMPTY_STREAM, EMPTY_STREAM, Text(FOX, input_tokens=120, output_tokens=30)],
                     SqlUnitOfWorkFactory(engine), fallbacks=[FALLBACK])
        return gw, await _run(gw, run_deps(run))

    gw, result = gateway_db.run(go)
    assert result.output == FOX
    assert _seen(_attempts(gateway_db, gw, run)) == [("main", MAIN), ("retry", MAIN), ("fallback", FALLBACK)]
    assert len(gw.waits) == 1


@pytest.mark.postgres
@pytest.mark.parametrize("source", [None, UNBILLED], ids=["no-source", "recorded-source"])
@pytest.mark.parametrize("wire", WIRES)
def test_empty_streams_with_no_retry_left_fail_the_run_with_the_transient(
    gateway_db: BudgetDb, wire: Wire, source: str | None
) -> None:
    """Three empty streams on a one-model chain spend 's three attempts, and the run fails with the gateway's
    `Transient(server)`, a provider's fault, not the SDK's `UnexpectedModelBehavior`, which a self-test counts as the
    agent's (`quality_evidence.AGENT_CAUSED`). Settlement: with the provider's recorded source every empty
    attempt settles at 0 and its hold is released, each with its `attempt.settled`; with none every hold stays and no
    `attempt.settled` is written."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [EMPTY_STREAM] * 3 + [Text("never sent")], SqlUnitOfWorkFactory(engine),
                     unbilled_errors_source=source)
        with pytest.raises(Exception) as caught:
            await _run(gw, run_deps(run))
        return gw, caught.value

    gw, error = gateway_db.run(go)
    assert isinstance(error, Transient) and error.kind == "server", repr(error)
    # runtime writes `type(error).__name__` on `run.failed`; a self-test then reruns the case as a provider fault, not the agent's
    from agentogami.hosts.quality_evidence import AGENT_CAUSED

    assert type(error).__name__ == "Transient" and type(error).__name__ not in AGENT_CAUSED
    attempts = _attempts(gateway_db, gw, run)
    assert _seen(attempts) == [("main", MAIN), ("retry", MAIN), ("retry", MAIN)]
    assert len(gw.waits) == 2
    if source is None:
        assert all(_held(attempt) for attempt in attempts)
        assert _settled_events(gateway_db, run) == []
    else:
        assert all(_released(attempt) for attempt in attempts)
        assert sorted(_settled_events(gateway_db, run)) == sorted(attempt["attempt_id"] for attempt in attempts)
        assert gateway_db.root_row(run)["held"] == 0


# --------------------------------------------------------------------------------------------
# What is not this case: an unknown in-band code; another sentence of the class.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_an_unknown_in_band_code_is_still_not_retried_and_its_code_is_logged(
    gateway_db: BudgetDb, wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    """An error event the classifier does not know is not retried (one request, a fallback set, no wait): only the exact
    empty stream is new. The open's warning names the event's structured code and never its message."""
    run = gateway_db.seed_run()
    caplog.set_level("WARNING", logger=LOGGER)
    message = "Relay channel 7 said something odd about customer 4711"

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [InBandError(code="relay_quirk", message=message, before_first_event=True), Text("never sent")],
                     SqlUnitOfWorkFactory(engine), fallbacks=[FALLBACK])
        with pytest.raises(Exception) as caught:
            await _run(gw, run_deps(run))
        return gw, caught.value

    gw, error = gateway_db.run(go)
    assert not isinstance(error, Transient)
    assert len(gw.transport.requests) == 1 and gw.waits == []
    [line] = _gateway_lines(caplog)
    assert "code=relay_quirk" in line and f"model={MAIN}" in line
    assert "Relay channel" not in line and "4711" not in line and "said something" not in line


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_the_cut_warning_names_the_in_band_code_and_never_the_message(
    gateway_db: BudgetDb, wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    """A transient error event after the stream opened (two text pieces, then `overloaded_error`) is cut and retried as
    before; the cut's warning now names the event's code, so the next relay fault can be told apart in the logs,
    and still holds no message."""
    run = gateway_db.seed_run()
    caplog.set_level("WARNING", logger=LOGGER)
    message = "Upstream channel 3 of 6 is overloaded for customer 4711"

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [InBandError(code="overloaded_error", message=message, text=FOX, chunk_chars=5, after_deltas=2),
                            Text(FOX)], SqlUnitOfWorkFactory(engine))
        return gw, await _run(gw, run_deps(run))

    gw, result = gateway_db.run(go)
    assert result.output == FOX
    first, _second = _attempts(gateway_db, gw, run)
    error_class = "ModelAPIError" if wire == "anthropic" else "APIError"   # the SDK's error as it reaches the gateway
    lines = _gateway_lines(caplog)
    assert lines == [f"a model stream was cut after it opened (P42): model={MAIN} attempt={first['attempt_id']} "
                     f"error={error_class} code=overloaded_error"], lines
    assert all("4711" not in line and "Upstream channel" not in line for line in lines)


def test_only_the_sdks_own_empty_stream_sentence_is_typed() -> None:
    """Invariant 8: the empty stream is recognised by its class and its WHOLE sentence, never a part of it. The SDK's
    error, with no body, is `Transient(server)`; the sentence with anything around it, with a body, or on another class
    (a content-filter refusal is a subclass) is not this case and stays unclassified."""
    assert EMPTY_STREAM_SENTENCE == "Streamed response ended without content or tool calls"
    typed = classify(UnexpectedModelBehavior(EMPTY_STREAM_SENTENCE), MAIN)
    assert isinstance(typed, Transient) and typed.kind == "server" and not typed.relayed_upstream
    assert is_empty_stream(UnexpectedModelBehavior(EMPTY_STREAM_SENTENCE))
    for other in (
        UnexpectedModelBehavior(EMPTY_STREAM_SENTENCE + "."),
        UnexpectedModelBehavior("Upstream says: " + EMPTY_STREAM_SENTENCE),
        UnexpectedModelBehavior(EMPTY_STREAM_SENTENCE.lower()),
        UnexpectedModelBehavior(EMPTY_STREAM_SENTENCE, body='{"error": "x"}'),
        ContentFilterError(EMPTY_STREAM_SENTENCE),
        RuntimeError(EMPTY_STREAM_SENTENCE),
    ):
        assert not is_empty_stream(other), repr(other)
        assert classify(other, MAIN) is None, repr(other)


def test_an_in_band_code_is_logged_only_in_its_plain_shape() -> None:
    """The code a warning names is the body's structured code, lower-cased, only when it is plain (`[a-z_]{1,64}`): any
    other shape (spaces, punctuation, digits, too long) could carry text, so none is named. An HTTP error and a transport
    error are not in-band and name none."""
    import anthropic
    import httpx
    import openai
    from pydantic_ai import ModelAPIError, ModelHTTPError

    request = httpx.Request("POST", "http://127.0.0.1/v1/messages")

    def event(code: Any) -> Exception:
        wrapper = ModelAPIError(MAIN, "wrapped")
        wrapper.__cause__ = anthropic.APIStatusError(
            "event", response=httpx.Response(200, request=request), body={"type": "error", "error": {"type": code, "message": "m"}})
        return wrapper

    assert in_band_code(event("upstream_error")) == "upstream_error"
    assert in_band_code(event("Overloaded_Error")) == "overloaded_error"
    assert in_band_code(openai.APIError("m", request, body={"message": "m", "type": "api_error", "code": "api_error"})) == "api_error"
    for odd in ("drop table; --", "code 42", "x" * 65, "sk-abc123", ""):
        assert in_band_code(event(odd)) is None, odd
    assert in_band_code(ModelHTTPError(529, MAIN, {"type": "error", "error": {"type": "overloaded_error"}})) is None
    assert in_band_code(httpx.ReadTimeout("timed out")) is None
    assert in_band_code(UnexpectedModelBehavior(EMPTY_STREAM_SENTENCE)) is None


# --------------------------------------------------------------------------------------------
# (2) settlement: 0 only with a recorded source and no usage; the attacks.
# --------------------------------------------------------------------------------------------


def test_an_empty_stream_settles_at_zero_only_with_a_recorded_source_and_no_usage() -> None:
    """(2), by its attacks: an empty 200 settles at 0 only on a provider that records that it bills no error
    response, and only when no usage was reported. A provider with no record (or a blank one) keeps the hold,
    and so does a response that reported ANY usage, input or output, before it ended."""
    empty = UnexpectedModelBehavior(EMPTY_STREAM_SENTENCE)
    zero = _failed_response_cost(empty, UNBILLED, CURRENCY)
    assert zero is not None and zero.amount == 0
    assert _failed_response_cost(empty, UNBILLED, CURRENCY, RequestUsage()) is not None
    assert _failed_response_cost(empty, None, CURRENCY) is None
    assert _failed_response_cost(empty, "   ", CURRENCY) is None
    assert _failed_response_cost(empty, UNBILLED, CURRENCY, RequestUsage(input_tokens=1)) is None
    assert _failed_response_cost(empty, UNBILLED, CURRENCY, RequestUsage(output_tokens=1)) is None
    # another sentence of the class is no provider error at all: its hold stays
    assert _failed_response_cost(UnexpectedModelBehavior("Exceeded maximum output retries (3)"), UNBILLED, CURRENCY) is None


@pytest.mark.postgres
def test_a_stream_that_reported_usage_and_then_ended_is_never_settled_at_zero(gateway_db: BudgetDb) -> None:
    """The attack on the other side: a stream whose `message_start` reported input tokens and then just ended (no block,
    no finish reason) is a drop (H1-03), not an empty stream. Even on a provider with a recorded source its attempt keeps
    its hold, because the relay bills the usage it reported."""
    from agentogami.testing.census import Cut

    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway("anthropic", [Cut(FOX, after_deltas=0, clean=True), Text(FOX, input_tokens=120, output_tokens=30)],
                     SqlUnitOfWorkFactory(engine), unbilled_errors_source=UNBILLED)
        return gw, await _run(gw, run_deps(run))

    gw, result = gateway_db.run(go)
    assert result.output == FOX
    first, second = _attempts(gateway_db, gw, run)
    assert _held(first) and (second["status"], second["actual"]) == ("settled", COST)


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_an_empty_stream_on_a_provider_with_a_recorded_source_releases_its_hold(gateway_db: BudgetDb, wire: Wire) -> None:
    """With the source recorded, the empty attempt settles at 0 (its `attempt.settled` written, the root row's
    hold back to 0) and the retry settles from its usage."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [EMPTY_STREAM, Text(FOX, input_tokens=120, output_tokens=30)], SqlUnitOfWorkFactory(engine),
                     unbilled_errors_source=UNBILLED)
        return gw, await _run(gw, run_deps(run))

    gw, result = gateway_db.run(go)
    assert result.output == FOX
    first, second = _attempts(gateway_db, gw, run)
    assert _released(first) and (second["status"], second["actual"]) == ("settled", COST)
    assert first["attempt_id"] in _settled_events(gateway_db, run)
    assert gateway_db.root_row(run) == {"settled": COST, "held": 0, "model_requests": 2, "tool_calls": 0}


# --------------------------------------------------------------------------------------------
# (4) the pre-first-event stall: 's window from the open on.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_keep_alives_before_the_first_event_are_cut_at_the_stale_read_window(
    gateway_db: BudgetDb, wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    """(4), 's open gap: a 200 that sends only keep-alive comments before any event restarts the read timeout
    with each one. It is cut STALE_READ_S (180 s) after the open began, as a stale read: httpx's `ReadTimeout`, the attempt
    held even with a recorded source (a read timeout says nothing of what was billed), one wait, and the retry answers. On
    the old code the open waited for the body's end at 400 s."""
    run = gateway_db.seed_run()
    caplog.set_level("WARNING", logger=LOGGER)
    clock = VirtualClock()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [keep_alives_only(clock, 400.0), Text(FOX, input_tokens=120, output_tokens=30)],
                     SqlUnitOfWorkFactory(engine), unbilled_errors_source=UNBILLED, progress_clock=clock)
        return gw, await _run(gw, run_deps(run))

    gw, result = gateway_db.run(go)
    assert clock.cuts == [STALE_READ_S]
    assert result.output == FOX
    first, second = _attempts(gateway_db, gw, run)
    assert _seen([first, second]) == [("main", MAIN), ("retry", MAIN)]
    assert _held(first) and (second["status"], second["actual"]) == ("settled", COST)
    assert len(gw.waits) == 1
    assert _gateway_lines(caplog) == [
        f"a model stream failed to open: model={MAIN} attempt={first['attempt_id']} error=ReadTimeout"
    ]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_first_event_inside_the_window_is_not_cut(gateway_db: BudgetDb, wire: Wire) -> None:
    """Keep-alives for 165 s, then a whole answer: the first event came inside the window, so the stream is read to its end,
    one request, no cut. The window bounds the wait for the FIRST event, not the stream."""
    run = gateway_db.seed_run()
    clock = VirtualClock()
    answer = _answer(wire)

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [keep_alives_only(clock, 165.0, then=answer)], SqlUnitOfWorkFactory(engine), progress_clock=clock)
        return gw, await _run(gw, run_deps(run))

    gw, result = gateway_db.run(go)
    assert clock.cuts == [] and clock.now() == 165.0
    assert result.output == FOX and len(gw.transport.requests) == 1


def _answer(wire: Wire) -> list[bytes]:
    """A whole streamed answer, FOX, in the wire's own frames."""
    import json

    def event(name: str, payload: dict[str, Any]) -> bytes:
        return f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode()

    def chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
        body = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": MAIN,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return f"data: {json.dumps(body)}\n\n".encode()

    if wire == "anthropic":
        return [
            event("message_start", {"type": "message_start", "message": {
                "id": "m", "type": "message", "role": "assistant", "model": MAIN, "content": [], "stop_reason": None,
                "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 1}}}),
            event("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": FOX}}),
            event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                    "usage": {"output_tokens": 30}}),
            event("message_stop", {"type": "message_stop"}),
        ]
    usage = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": MAIN, "choices": [],
             "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130}}
    return [chunk({"role": "assistant", "content": ""}), chunk({"content": FOX}), chunk({}, "stop"),
            f"data: {json.dumps(usage)}\n\n".encode(), b"data: [DONE]\n\n"]

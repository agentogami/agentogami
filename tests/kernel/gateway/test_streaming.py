"""T02.51: streamed model requests (gateway-budget.md sections 4, 5 row 02.51 and 6; design section 7.2
L589-603, L602, section 7.7 L739, section 7.8 L760).

The census transport answers a streamed request on both anthropic wires in the wire's own
`text/event-stream` shape (`agentogami.testing.census.models`): the scripted text cut into deltas and the
usage in the final event; `Cut` ends the body with a transport error after N deltas, and `Text(delay=...)`
is a slow stream.

The T02.51 tests run a streamed request through an agent with the model guard and `GovernedModel` on
that transport, with 02.60's real brake on a migrated schema (`postgres`), on both wires where the
case is the wire's:
- `test_stream_settles_from_final_usage`: a stream read to its end settles once from its final usage;
- `test_abandoned_stream_holds_bound`, `test_cut_stream_holds_bound` (a transport error, or a clean
  drop with no finish reason), `test_cancelled_stream_holds_bound`, and
  `test_a_finished_stream_that_reports_no_usage_keeps_the_bound` (a finish reason, but the body ends
  before the usage): the whole bound stays held, never the partial usage, never 0 (design
  section 7.7 L739);
- `test_a_finished_stream_cancelled_before_its_context_ends_is_settled`: a stream read to its end is
  settled even if the task is cancelled before the context ends, and a stop that lands during a
  settlement does not abort it (the `test_a_stop_during_the_settlement_of_...` pair);
- `test_stream_admitted_before_it_opens`, `test_stream_with_no_guarded_run_is_refused`: nothing is sent
  unadmitted;
- `test_viewer_leaving_never_stops_the_stream`: viewers subscribe to the `DeltaChannel`, the worker reads
  the stream (design section 7.2 L602, section 7.8 L760).
Three more: an error before the first event follows 02.64's unbilled-error rule, a finished stream
whose settlement fails surfaces it (I12; settled once, in a unit of work of its own), and a cut stream
whose settlement fails too is logged and does not stop the retry of the cut (P42, `test_a_cut_then_a_store_down_at_settlement_keeps_the_hold_and_the_retry_goes_on`), while a store that stays
gone surfaces as `StateUnavailable`, not as the cut (`test_a_cut_then_a_store_gone_surfaces_the_store`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from gateway_harness import (
    BOUND,
    WIRES,
    BudgetDb,
    Gateway,
    SeededRun,
    gateway,
    offline,
    run_deps,
)
from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.usage import RunUsage
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    GovernanceBypass,
    KernelStop,
    LimitReached,
    LimitReason,
    RunDeps,
    StateUnavailable,
)
from agentogami.kernel.events.deltas import Delta, DeltaChannel
from agentogami.kernel.gateway import Fatal, ModelGuard, Wire
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, run_async
from agentogami.testing.census.models import CensusTransport, Cut, Error, SentRequest, Text


def _prompt() -> list[Any]:
    return [ModelRequest(parts=[UserPromptPart("hi")])]


async def _reservations_seen(engine: AsyncEngine, run_id: str) -> list[dict[str, Any]]:
    """The run's reservations, read on a connection of their own: only what was committed."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT attempt_id, status, held, actual FROM reservations WHERE run_id = :r"), {"r": run_id}
        )
        return [dict(row._mapping) for row in rows]


def _text_of(event: Any) -> list[str]:
    """The text an event of the SDK's stream carries: a text part's start or a text delta."""
    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart) and event.part.content:
        return [event.part.content]
    if isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta) and event.delta.content_delta:
        return [event.delta.content_delta]
    return []


def _answer(response: Any) -> str:
    return "".join(part.content for part in response.parts if isinstance(part, TextPart))


# --------------------------------------------------------------------------------------------
# The census transport streams (gateway-budget.md section 6 A1's failure list): each reply, parsed by
# the SDK client `build_model` made, straight from the provider model (no admission here).
# --------------------------------------------------------------------------------------------

FOX = "the quick brown fox jumps"


async def _stream_raw(wire: Wire, reply: Any, units: SqlUnitOfWorkFactory) -> tuple[Any, list[tuple[float, str]], Any]:
    """`reply` streamed by the provider model under the gateway, read to its end or its error: the
    gateway, each text delta with the time it came, and the response so far (or the error)."""
    gw = gateway(wire, [reply], units)
    texts: list[tuple[float, str]] = []
    try:
        async with gw.model.wrapped.request_stream(_prompt(), None, ModelRequestParameters()) as streamed:
            async for event in streamed:
                texts += [(time.monotonic(), text) for text in _text_of(event)]
    except Exception as error:
        return gw, texts, error
    return gw, texts, streamed.get()


@pytest.mark.parametrize("wire", WIRES)
def test_the_census_streams_text_and_its_final_usage(wire: Wire) -> None:
    """A streamed request (`"stream": true` in its body) is answered as the wire streams: the text cut
    into deltas of `chunk_chars` characters, the usage in the final event. The SDK parses it into the
    scripted text and usage, and the response is complete."""
    reply = Text(FOX, input_tokens=120, output_tokens=30, chunk_chars=5)
    gw, texts, response = offline(lambda units: _stream_raw(wire, reply, units))
    assert [text for _at, text in texts] == ["the q", "uick ", "brown", " fox ", "jumps"]
    assert _answer(response) == FOX
    assert (response.usage.input_tokens, response.usage.output_tokens) == (120, 30)
    assert response.state == "complete"
    [request] = gw.transport.requests
    assert json.loads(request.body)["stream"] is True


@pytest.mark.parametrize("wire", WIRES)
def test_the_census_cuts_a_stream_after_n_deltas(wire: Wire) -> None:
    """`Cut(text, after_deltas)`: the first deltas arrive, then the body fails with a transport error,
    as a connection dropped mid-body does; the response so far is incomplete."""
    gw, texts, error = offline(lambda units: _stream_raw(wire, Cut(FOX, after_deltas=2, chunk_chars=5), units))
    assert isinstance(error, httpx.RemoteProtocolError)
    assert [text for _at, text in texts] == ["the q", "uick "]
    assert len(gw.transport.requests) == 1


@pytest.mark.parametrize("wire", WIRES)
def test_the_census_slows_a_stream_between_deltas(wire: Wire) -> None:
    """`Text(delay=...)`: `delay` seconds between two deltas, the first at once (the slow stream a
    cancellation lands in)."""
    gw, texts, response = offline(lambda units: _stream_raw(wire, Text("abcdefgh", chunk_chars=4, delay=0.3), units))
    [(first, _a), (second, _b)] = texts
    assert second - first >= 0.2
    assert _answer(response) == "abcdefgh"


def test_the_census_cuts_a_stream_after_its_finish_reason_before_its_usage() -> None:
    """`Cut(..., clean=True, after_finish=True)` on the openai wire: the deltas and the finish chunk
    arrive, then the body ends, with no usage chunk and no `[DONE]`. The SDK reports the response
    complete, with the finish reason and no usage."""
    cut = Cut(FOX, after_deltas=2, chunk_chars=5, clean=True, after_finish=True)
    gw, texts, response = offline(lambda units: _stream_raw("openai", cut, units))
    assert [text for _at, text in texts] == ["the q", "uick "]
    assert (response.state, response.finish_reason) == ("complete", "stop")
    assert (response.usage.input_tokens, response.usage.output_tokens) == (0, 0)
    assert len(gw.transport.requests) == 1


def test_a_cut_after_the_finish_reason_on_the_anthropic_wire_says_so() -> None:
    """The anthropic wire has no usage chunk to leave out (its usage rides on the events before and
    with the stop reason): `after_finish` there is a test's mistake, and the transport says so."""
    transport = CensusTransport("anthropic", [Cut(FOX, after_deltas=1, clean=True, after_finish=True)])
    request = httpx.Request("POST", "https://anthropic.test/api/anthropic/v1/messages", content=b'{"stream": true}')
    with pytest.raises(AssertionError, match=r"^census: Cut\(after_finish=True\) is for the openai wire"):
        run_async(transport.handle_async_request(request))


def test_a_cut_on_a_request_that_is_not_streamed_says_so() -> None:
    """`Cut` scripts a stream: a request that does not ask for one is a test's mistake, and the
    transport says so."""
    transport = CensusTransport("anthropic", [Cut(FOX, after_deltas=1)])
    request = httpx.Request("POST", "https://anthropic.test/api/anthropic/v1/messages", content=b'{"stream": false}')
    with pytest.raises(AssertionError, match=r"^census: a Cut reply scripts a stream"):
        run_async(transport.handle_async_request(request))


# --------------------------------------------------------------------------------------------
# T02.51: a streamed request through the agent, the model guard and `GovernedModel` on the census
# transport, with 02.60's real brake on a migrated schema.
# --------------------------------------------------------------------------------------------

STREAMED = Text(FOX, input_tokens=120, output_tokens=30, chunk_chars=5)
"""Five text deltas, then the final usage: 120 input and 30 output tokens."""

FINAL_COST = 120 * 2 + 30 * 5
"""What the harness's `price` makes of `STREAMED`'s final usage."""


def _held(gateway_db: BudgetDb, run: SeededRun, attempts: int = 1, *, final: bool = False) -> None:
    """The run's `attempts` reservations (one, unless the gateway retried a cut stream: P42) are all still
    held at the whole bound, nothing is settled on the root-run row, and the outbox has no `attempt.settled`.

    `final`: the gateway's settle ran and did not learn the usage (the provider's stream or response is over, so
    no settlement follows), so each attempt has `attempt.unsettled` with its bound after its `attempt.admitted`. Without
    it the settle never ran or never committed (a cancel that cut an unfinished stream, a store gone): no record."""
    reservations = gateway_db.reservations(run)
    assert [(r["status"], r["held"], r["actual"]) for r in reservations] == [("held", BOUND.amount, None)] * attempts
    assert gateway_db.root_row(run) == {
        "settled": 0, "held": BOUND.amount * attempts, "model_requests": attempts, "tool_calls": 0
    }
    events = gateway_db.events(run)
    expected = ["attempt.admitted", "attempt.unsettled"] if final else ["attempt.admitted"]
    assert [event["type"] for event in events] == expected * attempts
    unsettled = [(event["attempt_id"], event["payload"]) for event in events if event["type"] == "attempt.unsettled"]
    assert unsettled == ([(r["attempt_id"], {"bound": BOUND.amount, "currency": BOUND.currency}) for r in reservations]
                         if final else [])


def _settled(gateway_db: BudgetDb, run: SeededRun, gw: Gateway, actual: int) -> None:
    """The run's one reservation settled once at `actual`, and the census matches its one request."""
    [reservation] = gateway_db.reservations(run)
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("settled", 0, actual)
    assert gateway_db.root_row(run) == {"settled": actual, "held": 0, "model_requests": 1, "tool_calls": 0}
    assert [event["type"] for event in gateway_db.events(run)] == ["attempt.admitted", "attempt.settled"]
    assert gw.transport.check([reservation["attempt_id"]]) == []


async def _stream_node(
    gw: Gateway, run: SeededRun, on_event: Callable[[Any], bool], on_end: Callable[[], Awaitable[None]] | None = None
) -> None:
    """The run's first model request streamed through `node.stream`, the way runtime (02.32) consumes
    it: `on_event` sees each event and returns True to leave the stream there. `on_end`, if given, is
    awaited inside the `node.stream` block once the events ran out by themselves (the stream is read to
    its end, the block not yet left). The run is not taken further."""
    async with gw.agent.iter("hi", deps=run_deps(run)) as agent_run:
        node = agent_run.next_node
        while not Agent.is_model_request_node(node):
            node = await agent_run.next(node)
        async with node.stream(agent_run.ctx) as stream:
            async for event in stream:
                if on_event(event):
                    break
            else:
                if on_end is not None:
                    await on_end()


def _after_deltas(count: int) -> tuple[list[str], Callable[[Any], bool]]:
    """An `on_event` that leaves after `count` text deltas, and the texts it saw."""
    texts: list[str] = []

    def on_event(event: Any) -> bool:
        texts.extend(_text_of(event))
        return len(texts) >= count

    return texts, on_event


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_stream_settles_from_final_usage(gateway_db: BudgetDb, wire: Wire) -> None:
    """Design section 7.2 step 5: a streamed run consumed to its end settles once, after the stream's
    context ends, from the final usage the provider reported (the last event of the stream), priced by
    the cost seam; the census matches its one request to its one reservation."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [STREAMED], SqlUnitOfWorkFactory(engine))
        texts: list[str] = []
        async with gw.agent.run_stream_events("hi", deps=run_deps(run)) as events:
            async for event in events:
                texts.extend(_text_of(event))
        return gw, texts

    gw, texts = gateway_db.run(go)
    assert "".join(texts) == FOX
    _settled(gateway_db, run, gw, FINAL_COST)
    assert json.loads(gw.transport.requests[0].body)["stream"] is True


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_abandoned_stream_holds_bound(gateway_db: BudgetDb, wire: Wire) -> None:
    """The caller leaves `node.stream` after 2 deltas. The final usage never came, so what the
    provider bills is unknown: the reservation stays held at its whole bound, with no `attempt.settled`
    (never the partial usage seen so far, which on the anthropic wire already names the input tokens).
    Nothing else is sent."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [STREAMED], SqlUnitOfWorkFactory(engine))
        texts, leave_after_two = _after_deltas(2)
        await _stream_node(gw, run, leave_after_two)
        return gw, texts

    gw, texts = gateway_db.run(go)
    assert texts == ["the q", "uick "]
    assert len(gw.transport.requests) == 1
    _held(gateway_db, run, final=True)   # the context was left, its provider stream closed before the settle: over


def _stream_object(failure: Exception, *, cancelled: bool = False) -> Any:
    """A provider stream object (the SDK's `StreamedResponse`) that says "hel" and then fails with `failure`,
    cancelled or not."""
    from dataclasses import dataclass
    from datetime import datetime, timezone

    from pydantic_ai.models import StreamedResponse

    @dataclass
    class Stream(StreamedResponse):
        async def _get_event_iterator(self) -> Any:
            for event in self._parts_manager.handle_text_delta(vendor_part_id=0, content="hel"):
                yield event
            raise failure

        model_name = "unit"
        provider_name = None
        provider_url = None
        timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)

    stream = Stream(model_request_parameters=ModelRequestParameters())
    stream._cancelled = cancelled
    return stream


async def _read_to_the_end(stream: Any) -> list[Any]:
    return [event async for event in stream]


@pytest.mark.parametrize(
    ("failure", "cancelled", "ends", "cut"),
    [
        pytest.param(httpx.ReadTimeout("timed out"), False, True, True, id="read-timeout"),
        pytest.param(httpx.RemoteProtocolError("peer closed connection"), False, True, True, id="protocol-error"),
        pytest.param(httpx.ReadError("connection reset"), False, True, True, id="read-error"),
        pytest.param(httpx.ReadError("the teardown of cancel()"), True, True, False, id="cancelled-stream"),
        pytest.param(ValueError("not a transport error"), False, False, False, id="other-error"),
    ],
)
def test_a_transport_error_ends_the_reading_and_is_kept_unless_the_stream_was_cancelled(
    failure: Exception, cancelled: bool, ends: bool, cut: bool
) -> None:
    """P42 / `_ending_at_a_cut`: a transport error raised while the caller reads ends the reading as a dropped
    connection does and is kept for the gateway (the SDK emits the last part's end event first); a cancelled stream's
    transport error is the teardown of `cancel()`, re-raised to the SDK's own cancel guard, which swallows it, and is
    no cut to retry; any other error goes on to the caller as it was."""
    from pydantic_ai.messages import PartEndEvent

    from agentogami.kernel.gateway.model import _ending_at_a_cut

    stream = _stream_object(failure, cancelled=cancelled)
    kept = _ending_at_a_cut(stream)
    if not ends:
        with pytest.raises(type(failure)):
            run_async(_read_to_the_end(stream))
        assert kept.error is None
        return
    events = run_async(_read_to_the_end(stream))  # no error reached the caller
    assert (kept.error is failure) is cut
    if cut:  # the reading ended inside the SDK's chain, which emitted the last part's end
        assert isinstance(events[-1], PartEndEvent) and events[-1].part.content == "hel"
    else:  # the SDK's guard swallowed the teardown error above its part-end layer: no end event, no cut
        assert not any(isinstance(event, PartEndEvent) for event in events)


@pytest.mark.postgres
@pytest.mark.parametrize("drop", ["transport-error", "clean-drop"])
@pytest.mark.parametrize("via", ["node.stream", "the-guard-handler"])
@pytest.mark.parametrize("wire", WIRES)
def test_cut_stream_holds_bound(gateway_db: BudgetDb, wire: Wire, via: str, drop: str) -> None:
    """The transport cuts the stream after 2 deltas. The bound stays held (not settled at 0, not
    at the partial usage), and one request was sent.

    Two ways to cut. `transport-error`: the body fails with a transport error. P42 / the gateway retries
    it (the caller's reading just ends, so the caller was shown the first attempt's two deltas and no more), and
    here every attempt is cut again, three streams in all ('s attempts on one model), so the last cut's own
    error reaches the caller unchanged and each of the three attempts keeps its whole bound. `clean-drop`: the body just ends, with no closing events, no finish reason and no error
    (Hermes `DropMidStream`, `tests/fakes/fake_llm_provider.py` L307-313), so the SDK reports the
    stream as finished (`state == "complete"`); the gateway does not take it for a completion, because no
    finish reason came (Hermes `agent/chat_completion_helpers.py:_finish_chat_stream` L3415-3455: "a stream
    ending with no finish_reason is a drop, not a completion"), neither for the bill (the anthropic wire reported
    only `message_start`'s input tokens, which a settlement from the partial usage would have taken) nor for the
    answer (H1-03: it is retried like the transport's cut, and its last drop fails the run with
    `RemoteProtocolError`, where it used to complete the run with the cut text).

    Two ways to the stream. Through `node.stream` the caller reads the stream in its own task, and
    the SDK cancels the guard's task when the caller fails (pydantic_ai 1.107.1
    `_agent_graph.py:ModelRequestNode.stream` L728-736, `_cancel_task` L78-86), so the gateway sees a
    cancellation at its `yield`. `the-guard-handler` reads the
    stream inside the guard's handler, so the transport's error itself reaches the gateway."""
    run = gateway_db.seed_run()
    clean = drop == "clean-drop"

    async def go(engine: AsyncEngine) -> Any:
        cut = Cut(FOX, after_deltas=2, chunk_chars=5, clean=clean)
        gw = gateway(wire, [cut, cut, cut], SqlUnitOfWorkFactory(engine))
        texts: list[str] = []
        read = _reader(via)

        def on_event(event: Any) -> bool:
            texts.extend(_text_of(event))
            return False

        with pytest.raises(httpx.RemoteProtocolError) as caught:
            await read(gw, run, on_event)
        return gw, texts, caught.value

    gw, texts, error = gateway_db.run(go)
    assert str(error).startswith("peer closed connection")
    attempts = 3  # the transport's cut is retried (P42), and so is the clean drop (H1-03)
    assert texts == ["the q", "uick "]
    assert len(gw.transport.requests) == attempts
    _held(gateway_db, run, attempts, final=True)   # each cut stream is over when its one settle runs


@pytest.mark.postgres
@pytest.mark.parametrize("via", ["node.stream", "the-guard-handler"])
def test_a_finished_stream_that_reports_no_usage_keeps_the_bound(gateway_db: BudgetDb, via: str) -> None:
    """The openai wire's usage is a chunk of its own after the finish chunk. The body ends clean
    after the finish chunk and before the usage chunk: the SDK reports the response complete, with a
    finish reason and no usage. A response with no usage has an unknown cost, so the whole bound stays
    held, not settled at 0 (a bill of nothing for an answer that was made).

    Hermes takes a usage object as the proof that the provider finished (`agent/chat_completion_helpers.py:
    _finish_chat_stream` L3442-3445, "A usage object proves the provider finished (include_usage's final
    chunk)"), and a stream with no finish reason as a drop (L3415-3419); our rule needs both."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        cut = Cut(FOX, after_deltas=2, chunk_chars=5, clean=True, after_finish=True)
        gw = gateway("openai", [cut], SqlUnitOfWorkFactory(engine))
        texts: list[str] = []

        def on_event(event: Any) -> bool:
            texts.extend(_text_of(event))
            return False

        await _reader(via)(gw, run, on_event)
        return gw, texts

    gw, texts = gateway_db.run(go)
    assert texts == ["the q", "uick "]
    assert len(gw.transport.requests) == 1
    _held(gateway_db, run, final=True)   # the stream finished with no usage chunk: nothing more can come


async def _in_the_guard_handler(
    gw: Gateway, run: SeededRun, on_event: Callable[[Any], bool], on_end: Callable[[], Awaitable[None]] | None = None
) -> ModelResponse:
    """The guard's `wrap_model_request` with a handler that opens the stream and reads it in the
    handler's own task, as a caller of `request_stream` may: `on_event` sees each event and returns True
    to leave the stream there, and `on_end` is awaited inside the block once the events ran out by
    themselves (as `_stream_node`'s do)."""
    ctx = RunContext(deps=run_deps(run), model=gw.model, usage=RunUsage(), run_id=run.run_id)
    request_context = ModelRequestContext(
        model=gw.model, messages=_prompt(), model_settings=None, model_request_parameters=ModelRequestParameters()
    )

    async def handler(rc: ModelRequestContext) -> ModelResponse:
        async with gw.model.request_stream(rc.messages, rc.model_settings, rc.model_request_parameters) as streamed:
            async for event in streamed:
                if on_event(event):
                    break
            else:
                if on_end is not None:
                    await on_end()
        return streamed.get()

    return await ModelGuard(gw.ledger, gw.model).wrap_model_request(ctx, request_context=request_context, handler=handler)


def _reader(via: str) -> Callable[..., Awaitable[Any]]:
    """The way to the stream a test reads it by: `node.stream` (`_stream_node`) or the guard's handler
    (`_in_the_guard_handler`)."""
    return _stream_node if via == "node.stream" else _in_the_guard_handler


@pytest.mark.postgres
@pytest.mark.parametrize("via", ["node.stream", "the-guard-handler"])
@pytest.mark.parametrize("wire", WIRES)
def test_cancelled_stream_holds_bound(gateway_db: BudgetDb, wire: Wire, via: str) -> None:
    """(a cancel is the normal stop path) and design section 7.7 L739: the consuming task is
    cancelled during a slow stream, after its first delta. `CancelledError` propagates, and the
    gateway settles nothing: the bound stays held, with no `attempt.settled`. This is conformance A4's
    `test_cancel_holds_inflight_model_usage` (02.66 owns it) proven on the kernel's streamed path.

    `the-guard-handler` reads the stream in the handler's own task, with no SDK between the cancel and
    the gateway: it is the gateway's own `CancelledError` that goes on (a `request_stream` that
    swallowed it would end the handler, which would return a response and let the task finish)."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Text(FOX, input_tokens=120, output_tokens=30, chunk_chars=5, delay=5.0)],
                     SqlUnitOfWorkFactory(engine))
        first_delta = asyncio.Event()

        def on_event(event: Any) -> bool:
            if _text_of(event):
                first_delta.set()
            return False

        consuming = asyncio.ensure_future(_reader(via)(gw, run, on_event))
        await asyncio.wait_for(first_delta.wait(), timeout=10)
        consuming.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consuming, timeout=10)
        return gw

    gw = gateway_db.run(go)
    assert len(gw.transport.requests) == 1
    _held(gateway_db, run)


@pytest.mark.postgres
@pytest.mark.parametrize("via", ["node.stream", "the-guard-handler"])
@pytest.mark.parametrize("wire", WIRES)
def test_a_finished_stream_cancelled_before_its_context_ends_is_settled(
    gateway_db: BudgetDb, wire: Wire, via: str
) -> None:
    """The stream was read to its end (its finish reason and its final usage came), and
    the consuming task is cancelled inside the block, before the context ends. The attempt is finished,
    so what it cost is known: it is settled once at the final usage, and the cancellation goes on.
    (A stream cancelled before its end stays held: `test_cancelled_stream_holds_bound`.) A
    `StreamedRunResult.cancel()` after completion is another matter, and the hold stays: the SDK then
    reports the stream as `interrupted`."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [STREAMED], SqlUnitOfWorkFactory(engine))
        read_to_its_end = asyncio.Event()

        async def wait_to_be_cancelled() -> None:
            read_to_its_end.set()
            await asyncio.Event().wait()

        consuming = asyncio.ensure_future(_reader(via)(gw, run, lambda event: False, wait_to_be_cancelled))
        await asyncio.wait_for(read_to_its_end.wait(), timeout=10)
        consuming.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consuming, timeout=10)
        return gw

    gw = gateway_db.run(go)
    assert len(gw.transport.requests) == 1
    _settled(gateway_db, run, gw, FINAL_COST)


UNBILLED = "anthropic billing notes: error responses are not billed (a test's stand-in)"


async def _consume(gw: Gateway, run: SeededRun) -> None:
    async with gw.agent.run_stream_events("hi", deps=run_deps(run)) as events:
        async for _event in events:
            pass


@pytest.mark.postgres
@pytest.mark.parametrize("source", [None, UNBILLED], ids=["no-source", "recorded-source"])
@pytest.mark.parametrize("wire", WIRES)
def test_a_stream_that_never_opens_follows_the_unbilled_rule(gateway_db: BudgetDb, wire: Wire, source: str | None) -> None:
    """An error before the first event (the provider answers the streamed request with an error
    status) follows 02.64's rule for `request`, through the same helper (`_failed_response_cost`): settled at 0 when the provider's config records that its error responses are not billed,
    else the whole bound stays held. The error goes on typed (02.52): a 400 is `Fatal(bad_request)`."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(400, "bad request")], SqlUnitOfWorkFactory(engine), unbilled_errors_source=source)
        with pytest.raises(Fatal) as caught:
            await _consume(gw, run)
        return gw, caught.value

    gw, error = gateway_db.run(go)
    assert (error.kind, error.status) == ("bad_request", 400)
    assert len(gw.transport.requests) == 1
    assert json.loads(gw.transport.requests[0].body)["stream"] is True
    if source is None:
        _held(gateway_db, run, final=True)   # the provider answered with its error: the request is over, its cost unknown
    else:
        _settled(gateway_db, run, gw, 0)


@pytest.mark.postgres
def test_a_finished_stream_whose_settlement_fails_surfaces_it(gateway_db: BudgetDb) -> None:
    """I12 (fail closed), as for `request`: the stream finished, but the store is gone when it is
    settled. The error surfaces to the caller and the hold stays: the whole bound, no `attempt.settled`.
    Settled once, in a unit of work of its own, after the provider's stream context ended: two units in
    all, admission's and settlement's (as `test_governed_model.py` counts them); a settlement inside the
    provider's stream, or a second one after the first failed, would make a third."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        units = _SettlementDown(engine)
        gw = gateway("anthropic", [STREAMED], units)
        with pytest.raises(StateUnavailable) as caught:
            await _consume(gw, run)
        return gw, units, caught.value

    gw, units, error = gateway_db.run(go)
    assert error.commit_unknown is False
    assert units.units_made == 2, "admission's unit and settlement's"
    assert len(gw.transport.requests) == 1
    _held(gateway_db, run)


class _StoreWentAway:
    """A unit of work on a store that went away: entering it raises `StateUnavailable` (I12)."""

    async def __aenter__(self) -> SqlUnitOfWork:
        raise StateUnavailable(commit_unknown=False)

    async def __aexit__(self, *exc: object) -> None:
        return None  # pragma: no cover


class _SettlementDown(SqlUnitOfWorkFactory):
    """The real factory for admission, the gateway's first unit of work; the store is gone for the
    second, settlement's (as in test_governed_model.py). With `back_after`, the store is back for every unit after
    that one (the second unit alone fails: a hiccup at the settlement)."""

    def __init__(self, engine: AsyncEngine, back_after: int | None = None) -> None:
        super().__init__(engine)
        self.units_made = 0
        self._back_after = back_after

    def __call__(self, scope: Any) -> SqlUnitOfWork:
        self.units_made += 1
        if self.units_made == 1 or (self._back_after is not None and self.units_made > self._back_after):
            return super().__call__(scope)
        return _StoreWentAway()  # type: ignore[return-value]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_cut_then_a_store_down_at_settlement_keeps_the_hold_and_the_retry_goes_on(
    gateway_db: BudgetDb, wire: Wire, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """I12, and P42 / the transport cuts the stream, read inside the guard's handler, and the store
    fails the one unit of work that settles the cut attempt (`None`: nothing to write, the hold stays all the same).
    The failed settlement is logged, with the attempt and the settlement's error class, and the gateway goes on to
    retry the request: the second attempt streams to its end and settles from its usage. Five units of work in all:
    admission, the cut's settlement (failed), the run's time left for the wait, the retry's admission and its
    settlement.

    CI runs Python 3.10, which has no `BaseException.add_note` (3.11+): the cut's error class hides it
    here too, as it is hidden there, so a gateway that annotated the error with it would raise an
    `AttributeError` instead of going on."""
    run = gateway_db.seed_run()

    def no_add_note(_self: object) -> None:
        raise AttributeError("add_note")

    monkeypatch.setattr(httpx.RemoteProtocolError, "add_note", property(no_add_note), raising=False)
    caplog.set_level(logging.WARNING, logger="agentogami.kernel.gateway.model")

    async def go(engine: AsyncEngine) -> Any:
        units = _SettlementDown(engine, back_after=2)
        gw = gateway(wire, [Cut(FOX, after_deltas=2, chunk_chars=5), STREAMED], units)
        texts: list[str] = []

        def on_event(event: Any) -> bool:
            texts.extend(_text_of(event))
            return False

        response = await _in_the_guard_handler(gw, run, on_event)
        return gw, units, texts, response

    gw, units, texts, response = gateway_db.run(go)
    assert texts == ["the q", "uick "]
    assert _answer(response) == FOX  # the retry's whole response answers the SDK's `get()`
    assert units.units_made == 5
    assert len(gw.transport.requests) == 2
    cut, retry = gateway_db.reservations(run)
    assert (cut["status"], cut["held"], cut["actual"]) == ("held", BOUND.amount, None)
    assert (retry["status"], retry["held"], retry["actual"]) == ("settled", 0, FINAL_COST)
    failed = [record.getMessage() for record in caplog.records
              if record.name == "agentogami.kernel.gateway.model" and cut["attempt_id"] in record.getMessage()
              and "StateUnavailable" in record.getMessage()]
    assert len(failed) == 1, failed


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_cut_then_a_store_gone_surfaces_the_store(
    gateway_db: BudgetDb, wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    """I12 and P42 / the transport cuts the stream and the store is gone from the settlement on. The
    gateway cannot read the run's time left for the retry's wait, so no retry is made, and the caller gets the
    store's `StateUnavailable`, not the cut's error (a store that is gone is the failure to report, as for a
    finished stream whose settlement fails). Three units of work (admission, the settlement, the time left), one
    request, the hold stays (the whole bound, no `attempt.settled`), and the failed settlement is logged, naming the
    attempt and the error class, never the cut's text."""
    run = gateway_db.seed_run()
    caplog.set_level(logging.WARNING, logger="agentogami.kernel.gateway.model")

    async def go(engine: AsyncEngine) -> Any:
        units = _SettlementDown(engine)
        gw = gateway(wire, [Cut(FOX, after_deltas=2, chunk_chars=5), STREAMED], units)
        with pytest.raises(StateUnavailable) as caught:
            await _in_the_guard_handler(gw, run, lambda event: False)
        return gw, units, caught.value

    gw, units, error = gateway_db.run(go)
    assert error.commit_unknown is False
    assert units.units_made == 3, "admission's unit, the settlement tried, and the time left"
    assert len(gw.transport.requests) == 1
    _held(gateway_db, run)
    [attempt_id] = [reservation["attempt_id"] for reservation in gateway_db.reservations(run)]
    [failed] = [record for record in caplog.records
                if record.name == "agentogami.kernel.gateway.model" and "StateUnavailable" in record.getMessage()]
    assert failed.levelno == logging.WARNING
    assert attempt_id in failed.getMessage(), failed.getMessage()


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_store_down_while_settling_a_cancelled_finished_stream_keeps_the_cancel(
    gateway_db: BudgetDb, wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    """The stream finished and the task is cancelled before its context ends, but the store is
    gone when the gateway settles it. The task gets the `CancelledError`, not the store's
    `StateUnavailable`: a stop stays a stop (runtime reads it as one), and the hold stays (the whole
    bound, no `attempt.settled`). The failed settlement is logged, naming the attempt and the error
    class and never the error's text.

    Read inside the guard's handler, where the gateway's `CancelledError` is the task's own: through
    `node.stream` the SDK cancels the guard's task itself and masks the difference."""
    run = gateway_db.seed_run()
    caplog.set_level(logging.WARNING, logger="agentogami.kernel.gateway.model")

    async def go(engine: AsyncEngine) -> Any:
        units = _SettlementDown(engine)
        gw = gateway(wire, [STREAMED], units)
        read_to_its_end = asyncio.Event()

        async def wait_to_be_cancelled() -> None:
            read_to_its_end.set()
            await asyncio.Event().wait()

        consuming = asyncio.ensure_future(_in_the_guard_handler(gw, run, lambda event: False, wait_to_be_cancelled))
        await asyncio.wait_for(read_to_its_end.wait(), timeout=10)
        consuming.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consuming, timeout=10)
        return gw, units

    gw, units = gateway_db.run(go)
    assert units.units_made == 2, "admission's unit and the one settlement tried"
    assert len(gw.transport.requests) == 1
    _held(gateway_db, run)
    [attempt_id] = [reservation["attempt_id"] for reservation in gateway_db.reservations(run)]
    [failed] = [record for record in caplog.records if record.name == "agentogami.kernel.gateway.model"]
    assert failed.levelno == logging.WARNING
    message = failed.getMessage()
    assert attempt_id in message and "StateUnavailable" in message, message
    assert str(StateUnavailable(commit_unknown=False)) not in message, "the error's text is never logged"


class _SettlementHeld(SqlUnitOfWorkFactory):
    """The real factory, but the second unit of work, settlement's, waits for `release` before it
    begins, and `entered` says that it is waiting: a stop can land in it."""

    def __init__(self, engine: AsyncEngine, entered: asyncio.Event, release: asyncio.Event) -> None:
        super().__init__(engine)
        self._entered, self._release = entered, release
        self._units_made = 0

    def __call__(self, scope: Any) -> SqlUnitOfWork:
        self._units_made += 1
        unit = super().__call__(scope)
        if self._units_made == 1:
            return unit
        return _HeldUnit(unit, self._entered, self._release)  # type: ignore[return-value]


class _HeldUnit:
    def __init__(self, unit: SqlUnitOfWork, entered: asyncio.Event, release: asyncio.Event) -> None:
        self._unit, self._entered, self._release = unit, entered, release

    async def __aenter__(self) -> SqlUnitOfWork:
        self._entered.set()
        await self._release.wait()
        return await self._unit.__aenter__()

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._unit.__aexit__(*exc)


async def _settled_in_the_end(engine: AsyncEngine, run: SeededRun) -> None:
    """Waits (10 s at most) until the run's reservation is settled, read on a connection of its own,
    then lets the settlement's task unwind before the loop is closed."""
    for _ in range(200):
        if [r["status"] for r in await _reservations_seen(engine, run.run_id)] == ["settled"]:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)


@pytest.mark.postgres
def test_a_stop_during_the_settlement_of_a_finished_stream_does_not_leave_it_held(gateway_db: BudgetDb) -> None:
    """The stream finished and its context ends, but the stop lands while the settlement's unit
    of work begins. The stop goes on, and the settlement runs to its end all the same (it is shielded
    from the cancel): a finished attempt is not left held."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        entered, release = asyncio.Event(), asyncio.Event()
        gw = gateway("anthropic", [STREAMED], _SettlementHeld(engine, entered, release))
        consuming = asyncio.ensure_future(_in_the_guard_handler(gw, run, lambda event: False))
        await asyncio.wait_for(entered.wait(), timeout=10)
        consuming.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consuming, timeout=10)
        release.set()
        await _settled_in_the_end(engine, run)
        return gw

    gw = gateway_db.run(go)
    _settled(gateway_db, run, gw, FINAL_COST)


@pytest.mark.postgres
def test_a_stop_during_the_settlement_of_a_response_does_not_leave_it_held(gateway_db: BudgetDb) -> None:
    """The same for `request`: the provider answered, the stop lands while the settlement's unit of work
    begins, and the settlement still runs to its end."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        entered, release = asyncio.Event(), asyncio.Event()
        units = _SettlementHeld(engine, entered, release)
        gw = gateway("anthropic", [Text("hello", input_tokens=120, output_tokens=30)], units)
        running = asyncio.ensure_future(gw.agent.run("hi", deps=run_deps(run)))
        await asyncio.wait_for(entered.wait(), timeout=10)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, timeout=10)
        release.set()
        await _settled_in_the_end(engine, run)
        return gw

    gw = gateway_db.run(go)
    _settled(gateway_db, run, gw, FINAL_COST)


@pytest.mark.postgres
@pytest.mark.parametrize("case", ["held-at-send", "budget-refuses", "store-down"])
def test_stream_admitted_before_it_opens(gateway_db: BudgetDb, case: str) -> None:
    """Design section 7.2 steps 2-3 for a stream: the attempt record commits in its own unit before
    the streamed request leaves, with the attempt ID it carries; a refusing budget raises the kernel
    stop and nothing is sent (L596); with the store down, `StateUnavailable` and nothing is sent (I12)."""
    run = gateway_db.seed_run(spend=0) if case == "budget-refuses" else gateway_db.seed_run()

    if case == "store-down":

        async def down(units: SqlUnitOfWorkFactory) -> Any:
            gw = gateway("anthropic", [Text("never sent")], units)
            with pytest.raises(StateUnavailable) as caught:
                async with gw.agent.run_stream_events("hi", deps=run_deps(run)) as events:
                    async for _event in events:
                        pass
            return gw, caught.value

        gw, error = offline(down)
        assert error.commit_unknown is False
        assert gw.transport.requests == []
        assert gateway_db.reservations(run) == []
        return

    at_send: list[list[dict[str, Any]]] = []

    async def go(engine: AsyncEngine) -> Any:
        async def answer(request: SentRequest) -> Text:
            at_send.append(await _reservations_seen(engine, run.run_id))
            return STREAMED

        gw = gateway("anthropic", [answer], SqlUnitOfWorkFactory(engine))
        if case == "held-at-send":
            async with gw.agent.run_stream_events("hi", deps=run_deps(run)) as events:
                async for _event in events:
                    pass
            return gw, None
        with pytest.raises(KernelStop) as caught:
            async with gw.agent.run_stream_events("hi", deps=run_deps(run)) as events:
                async for _event in events:
                    pass
        return gw, caught.value

    gw, stop = gateway_db.run(go)
    if case == "budget-refuses":
        assert type(stop) is LimitReached and str(stop) == str(LimitReached(LimitReason.BUDGET))
        assert gw.transport.requests == [] and at_send == []
        assert gateway_db.reservations(run) == []
        return
    [request] = gw.transport.requests
    [[seen]] = at_send
    assert request.attempt_ids == (seen["attempt_id"],)
    assert (seen["status"], seen["held"], seen["actual"]) == ("held", BOUND.amount, None)
    assert json.loads(request.body)["stream"] is True


@pytest.mark.parametrize("how", ["called-directly", "no-model-guard"])
def test_stream_with_no_guarded_run_is_refused(how: str) -> None:
    """A stream must find its run through the model guard's handler (design section 7.2), as a request
    must: called outside a guard's handler, `request_stream` raises `GovernanceBypass` and sends
    nothing, before admission (the store is down, so admitting would raise `StateUnavailable`)."""

    async def go(units: SqlUnitOfWorkFactory) -> Gateway:
        gw = gateway("anthropic", [Text("never sent")], units)
        with pytest.raises(GovernanceBypass, match="no governed run"):
            if how == "called-directly":
                async with gw.model.request_stream(_prompt(), None, ModelRequestParameters()):
                    pass  # pragma: no cover
            else:
                async with Agent(gw.model, deps_type=RunDeps).run_stream_events("hi", deps=run_deps()) as events:
                    async for _event in events:
                        pass
        return gw

    gw = offline(go)
    assert gw.transport.requests == []


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_viewer_leaving_never_stops_the_stream(gateway_db: BudgetDb, wire: Wire) -> None:
    """Design section 7.2 L602 and section 7.8 L760: the worker consumes the stream and publishes its
    text deltas to the `DeltaChannel`; a viewer only subscribes. The viewer leaves after its first
    delta, and the worker's stream goes on to its end and settles from its final usage. (Runtime's
    wiring of the deltas is 02.32's; here the worker side is written out.)"""
    run = gateway_db.seed_run()
    # Long enough that the channel's 64-character hold-back releases deltas while the stream runs.
    answer = " ".join(f"word{number}" for number in range(40))

    async def go(engine: AsyncEngine) -> Any:
        channel = DeltaChannel()
        gw = gateway(wire, [Text(answer, input_tokens=120, output_tokens=30, chunk_chars=8, delay=0.01)],
                     SqlUnitOfWorkFactory(engine))
        subscribed = asyncio.Event()
        seen_by_viewer: list[Any] = []
        viewers_at_publish: list[int] = []

        async def viewer() -> None:
            async with channel.subscribe(run.run_id) as feed:
                subscribed.set()
                async for item in feed:
                    seen_by_viewer.append(item)
                    break  # the viewer leaves (closes the page) after its first delta

        def worker_publishes(event: Any) -> bool:
            for piece in _text_of(event):
                viewers_at_publish.append(channel.subscribers(run.run_id))
                channel.publish(run.run_id, Delta("text", event.index, piece))
            if isinstance(event, PartEndEvent):
                channel.end_part(run.run_id, "text", event.index)
            return False  # the worker never leaves early

        watching = asyncio.ensure_future(viewer())
        await asyncio.wait_for(subscribed.wait(), timeout=10)
        try:
            await _stream_node(gw, run, worker_publishes)
        finally:
            channel.end(run.run_id)
        await asyncio.wait_for(watching, timeout=10)
        return gw, seen_by_viewer, viewers_at_publish

    gw, seen_by_viewer, viewers_at_publish = gateway_db.run(go)
    [first] = seen_by_viewer
    assert isinstance(first, Delta) and answer.startswith(first.text)
    assert viewers_at_publish[0] == 1 and viewers_at_publish[-1] == 0, "the viewer left while the stream ran"
    assert len(viewers_at_publish) == len(range(0, len(answer), 8)), "every delta reached the worker"
    _settled(gateway_db, run, gw, FINAL_COST)

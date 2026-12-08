"""A stream's stall rule counts PROGRESS, not bytes.

Live, 2026-11-20 (uc01 on Sonnet, the live comparison runs on the home test stack): the upstream answered 200, sent
`message_start`, a thinking block's start, a `ping` and ten empty thinking deltas, then only `: keep-alive` comments for
304 s, until the live driver gave up. 's stale read (`STALE_READ_S`, `_stale_read_s`) is the transport's read
timeout, which every keep-alive byte restarts, so the gateway never saw the stall.

The rule now: while the caller reads an open stream, the gateway waits at most the attempt's read window ('s, the
same value the read timeout carries) for the next PROGRESS: a part's start, a non-empty text, thinking (or signature) or
tool-argument delta, or a change of the stream's usage or finish reason. SSE comments and pings never reach the SDK's
events; an empty delta is an event that is not progress. With no progress in the window the stream is cut and handled
exactly as a stale read is: httpx's `ReadTimeout`, the cut attempt held, retried or switched by 's rule, its own
error raised when no retry can be made (`test_retry_fallback.py`'s P42 cases cover the same path for a body that
times out by itself).

Every stream here is a census `Paced` body on a `VirtualClock`, which is also the gateway's progress clock: minutes of
keep-alives play in no time, and `clock.cuts` says when the gateway cut a stream.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from gateway_harness import WIRES, BudgetDb, Gateway, gateway, run_deps
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import ModelResponse, PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta, ToolCallPart
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import RunDeps
from agentogami.kernel.gateway import NoProgress, Transient, Wire
from agentogami.kernel.gateway.model import STALE_READ_S, _LoopClock
from agentogami.kernel.state import SqlUnitOfWorkFactory, run_async
from agentogami.testing.census import Paced, Text, VirtualClock

MAIN = "census-model"
FOX = "the quick brown fox jumps"
KEEP_ALIVE = b": keep-alive\n\n"
PING = b'event: ping\ndata: {"type": "ping"}\n\n'


# --------------------------------------------------------------------------------------------
# The wires' own frames.
# --------------------------------------------------------------------------------------------


def _event(name: str, payload: dict[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode()


def _chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
    body = {"id": "chatcmpl-paced", "object": "chat.completion.chunk", "created": 0, "model": MAIN,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(body)}\n\n".encode()


def _opening(wire: Wire, block: str = "text") -> list[bytes]:
    """The stream's first events: the anthropic wire's `message_start` and the start of block 0 (`text`, `thinking` or
    `tool_use`), empty; the openai wire's role chunk (and, for a tool call, the chunk that names it)."""
    if wire == "anthropic":
        start = _event("message_start", {"type": "message_start", "message": {
            "id": "msg_paced", "type": "message", "role": "assistant", "model": MAIN, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 1}}})
        content_block: dict[str, Any] = {
            "text": {"type": "text", "text": ""},
            "thinking": {"type": "thinking", "thinking": "", "signature": ""},
            "tool_use": {"type": "tool_use", "id": "toolu_paced", "name": "search", "input": {}},
        }[block]
        return [start, _event("content_block_start", {"type": "content_block_start", "index": 0,
                                                      "content_block": content_block})]
    if block == "tool_use":
        return [_chunk({"role": "assistant", "content": None, "tool_calls": [{
            "index": 0, "id": "call_paced", "type": "function", "function": {"name": "search", "arguments": ""}}]})]
    return [_chunk({"role": "assistant", "content": ""})]


def _delta(wire: Wire, kind: str, piece: str) -> bytes:
    """One delta of block 0: `text`, `thinking` or `args` (a tool call's arguments), possibly empty."""
    if wire == "anthropic":
        delta = {"text": {"type": "text_delta", "text": piece},
                 "thinking": {"type": "thinking_delta", "thinking": piece},
                 "args": {"type": "input_json_delta", "partial_json": piece}}[kind]
        return _event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta})
    return _chunk({"text": {"content": piece},
                   "thinking": {"reasoning_content": piece},
                   "args": {"tool_calls": [{"index": 0, "function": {"arguments": piece}}]}}[kind])


def _closing(wire: Wire, stop: str = "end_turn") -> list[bytes]:
    """The stream's end with a finish reason and the usage: what a finished stream sends."""
    if wire == "anthropic":
        return [
            _event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _event("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                                     "usage": {"output_tokens": 30}}),
            _event("message_stop", {"type": "message_stop"}),
        ]
    usage = {"id": "chatcmpl-paced", "object": "chat.completion.chunk", "created": 0, "model": MAIN, "choices": [],
             "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130}}
    finish = "tool_calls" if stop == "tool_use" else "stop"
    return [_chunk({}, finish), f"data: {json.dumps(usage)}\n\n".encode(), b"data: [DONE]\n\n"]


def _at_once(frames: list[bytes]) -> list[tuple[float, bytes]]:
    return [(0.0, frame) for frame in frames]


def _keep_alives(seconds: float, every: float = 15.0) -> list[tuple[float, bytes]]:
    """`: keep-alive` comments every `every` seconds for `seconds` in all: the bytes that restart a read timeout."""
    return [(every, KEEP_ALIVE) for _ in range(int(seconds // every))]


def _stalled(wire: Wire, clock: VirtualClock, block: str = "text", seconds: float = 400.0) -> Paced:
    """A stream that opened and then sent only keep-alives (and, on the anthropic wire, a ping first) for `seconds`, then
    just ended: on the old rule its keep-alives held the read timeout off and the gateway saw only the drop at the end."""
    frames = _at_once(_opening(wire, block)) + ([(0.0, PING)] if wire == "anthropic" else []) + _keep_alives(seconds)
    return Paced(tuple(frames), clock)


def _slow(wire: Wire, clock: VirtualClock, kind: str, pieces: list[str], gap: float, block: str = "text",
          stop: str = "end_turn") -> Paced:
    """A stream whose real deltas (`kind`) come `gap` seconds apart, keep-alives between them, then a finished end."""
    frames = _at_once(_opening(wire, block))
    for piece in pieces:
        frames += _keep_alives(gap - 1.0, every=15.0)
        frames.append((gap - 15.0 * int((gap - 1.0) // 15.0), _delta(wire, kind, piece)))
    if kind == "thinking" and wire == "anthropic":   # the answer, in a block of its own after the thinking
        frames += _at_once([
            _event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _event("content_block_start", {"type": "content_block_start", "index": 1,
                                           "content_block": {"type": "text", "text": ""}}),
            _event("content_block_delta", {"type": "content_block_delta", "index": 1,
                                           "delta": {"type": "text_delta", "text": FOX}}),
        ])
    elif kind == "thinking":
        frames.append((0.0, _delta(wire, "text", FOX)))
    frames += _at_once(_closing(wire, stop))
    return Paced(tuple(frames), clock)


# --------------------------------------------------------------------------------------------
# Driving a run.
# --------------------------------------------------------------------------------------------


async def _run(gw: Gateway, deps: RunDeps, prompt: str = "hi") -> tuple[list[Any], Any]:
    events: list[Any] = []
    async with gw.agent.run_stream_events(prompt, deps=deps) as stream:
        async for event in stream:
            events.append(event)
    [done] = [event for event in events if isinstance(event, AgentRunResultEvent)]
    return [event for event in events if event is not done], done.result


def _heard(events: list[Any]) -> str:
    pieces = []
    for event in events:
        if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
            pieces.append(event.part.content)
        elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
            pieces.append(event.delta.content_delta)
    return "".join(pieces)


def _attempts(db: BudgetDb, gw: Gateway, run: Any) -> list[dict[str, Any]]:
    rows = db.reservations(run)
    assert gw.transport.check(row["attempt_id"] for row in rows) == []
    by_id = {row["attempt_id"]: row for row in rows}
    return [by_id[request.attempt_ids[0]] for request in gw.transport.requests]


def _held(attempt: dict[str, Any]) -> bool:
    return attempt["status"] == "held" and attempt["actual"] is None


def _cut_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.name == "agentogami.kernel.gateway.model" and "cut after it opened" in record.getMessage()]


# --------------------------------------------------------------------------------------------
# (1) keep-alives only: cut at the window, typed as a stale read, retried.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_stream_that_sends_only_keep_alives_is_cut_at_the_stale_read_window_and_retried(
    gateway_db: BudgetDb, wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    """The live case: a stream opens and then sends only keep-alives (a ping first on the anthropic wire). It is cut
    STALE_READ_S (180 s) after the reading began, not when the body ends, and handled as a stale read: one WARNING with
    `error=ReadTimeout`, the cut attempt held, one wait of 's first backoff, and the retry, read inside the
    gateway, is the run's answer, none of its text shown to the caller. On the old rule the keep-alives held the read
    timeout off for the stream's whole 400 s and the gateway saw only the drop at its end (`RemoteProtocolError`)."""
    run = gateway_db.seed_run()
    caplog.set_level("WARNING", logger="agentogami.kernel.gateway.model")
    clock = VirtualClock()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_stalled(wire, clock), Text(FOX, input_tokens=120, output_tokens=30)],
                     SqlUnitOfWorkFactory(engine), progress_clock=clock)
        events, result = await _run(gw, run_deps(run))
        return gw, events, result

    gw, events, result = gateway_db.run(go)
    assert clock.cuts == [STALE_READ_S]
    assert result.output == FOX and _heard(events) == ""
    first, second = _attempts(gateway_db, gw, run)
    assert [(a["purpose"], a["model"]) for a in (first, second)] == [("main", MAIN), ("retry", MAIN)]
    assert _held(first) and second["status"] == "settled"
    [wait] = gw.waits
    assert 2.0 <= wait <= 3.0
    assert _cut_warnings(caplog) == [
        f"a model stream was cut after it opened (P42): model={MAIN} attempt={first['attempt_id']} error=ReadTimeout"
    ]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_keep_alive_streams_with_no_retry_left_raise_the_stale_reads_own_error(gateway_db: BudgetDb, wire: Wire) -> None:
    """The same typed error as a stale read when no retry can be made: three keep-alive streams in a row on a one-model
    chain spend 's three attempts and the run fails with httpx's `ReadTimeout` (not a `Transient`: the P25 case
    rerun reads that class, `hosts/quality_evidence.py:transport_failure`). Each cut one window after its own reading
    began; every attempt held; two waits."""
    run = gateway_db.seed_run()
    clock = VirtualClock()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_stalled(wire, clock) for _ in range(3)] + [Text("never sent")],
                     SqlUnitOfWorkFactory(engine), progress_clock=clock)
        with pytest.raises(httpx.ReadTimeout) as caught:
            await _run(gw, run_deps(run))
        return gw, caught.value

    gw, error = gateway_db.run(go)
    assert not isinstance(error, Transient)
    assert clock.cuts == [STALE_READ_S, 2 * STALE_READ_S, 3 * STALE_READ_S]
    attempts = _attempts(gateway_db, gw, run)
    assert [a["purpose"] for a in attempts] == ["main", "retry", "retry"]
    assert all(_held(a) for a in attempts)
    assert len(gw.waits) == 2


@pytest.mark.postgres
def test_the_window_is_the_stale_read_of_the_requests_size(gateway_db: BudgetDb) -> None:
    """No new window: the progress rule waits what 's read timeout waits for this request. A request estimated
    above 50 000 input tokens gets 240 s (`_stale_read_s`), so its keep-alive stream is cut at 240 s, not 180 s."""
    run = gateway_db.seed_run()
    clock = VirtualClock()
    prompt = "lorem ipsum dolor sit amet " * 9_000   # about 60 000 tokens by the gateway's estimate

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway("anthropic", [_stalled("anthropic", clock, seconds=500.0), Text(FOX)],
                     SqlUnitOfWorkFactory(engine), progress_clock=clock)
        _events, result = await _run(gw, run_deps(run), prompt)
        return result

    result = gateway_db.run(go)
    assert result.output == FOX
    assert clock.cuts == [240.0]


# --------------------------------------------------------------------------------------------
# (2) slow but real progress is not cut; (4) thinking and tool-argument deltas count.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("kind", ["text", "thinking"])
def test_slow_real_progress_is_never_cut(gateway_db: BudgetDb, wire: Wire, kind: str) -> None:
    """A stream whose real deltas (text, or thinking before the answer) come 179 s apart, keep-alives between them,
    runs to its end: three deltas, more than 537 s in all, one request, no cut. The window restarts at each progress;
    it is not a bound on the whole stream."""
    run = gateway_db.seed_run()
    clock = VirtualClock()
    pieces = ["the q", "uick ", "brown"]

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_slow(wire, clock, kind, pieces, STALE_READ_S - 1.0, block=kind)],
                     SqlUnitOfWorkFactory(engine), progress_clock=clock)
        _events, result = await _run(gw, run_deps(run))
        return gw, result

    gw, result = gateway_db.run(go)
    assert clock.cuts == [] and clock.now() >= 3 * (STALE_READ_S - 1.0)
    assert len(gw.transport.requests) == 1
    assert result.output == ("the quick brown" if kind == "text" else FOX)


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_slow_tool_argument_deltas_count_as_progress(gateway_db: BudgetDb, wire: Wire) -> None:
    """A tool call whose arguments come in pieces 179 s apart is not cut: the call reaches the run whole (the harness's
    agent has no such tool, so the SDK asks again, and the second request answers)."""
    run = gateway_db.seed_run()
    clock = VirtualClock()
    pieces = ['{"q": ', '"refund', 's"}']

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_slow(wire, clock, "args", pieces, STALE_READ_S - 1.0, block="tool_use", stop="tool_use"),
                            Text("done")],
                     SqlUnitOfWorkFactory(engine), progress_clock=clock)
        _events, result = await _run(gw, run_deps(run))
        return gw, result

    gw, result = gateway_db.run(go)
    assert clock.cuts == []
    assert len(gw.transport.requests) == 2 and result.output == "done"
    calls = [part for message in result.all_messages() if isinstance(message, ModelResponse)
             for part in message.parts if isinstance(part, ToolCallPart)]
    assert [(call.tool_name, call.args_as_dict()) for call in calls] == [("search", {"q": "refunds"})]


# --------------------------------------------------------------------------------------------
# (3) empty deltas and pings only: cut.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("kind", ["thinking", "text"])
def test_empty_deltas_and_pings_are_not_progress(gateway_db: BudgetDb, wire: Wire, kind: str) -> None:
    """The live body: a block's start, a ping, then empty deltas every 10 s (on the anthropic wire each is an SDK event,
    a delta with no content) and keep-alives. The block's start is progress; nothing after it is, so the stream is cut
    one window after the start and retried."""
    run = gateway_db.seed_run()
    clock = VirtualClock()
    frames = _at_once(_opening(wire, kind))
    if kind == "text":   # a text block whose start carries text, so the SDK starts the part: the window runs from it
        frames.append((0.0, _delta(wire, "text", "Let me")))
    frames += [(0.0, PING)] + [(10.0, _delta(wire, kind, "")) for _ in range(40)] + _keep_alives(300.0)

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Paced(tuple(frames), clock), Text(FOX)], SqlUnitOfWorkFactory(engine), progress_clock=clock)
        _events, result = await _run(gw, run_deps(run))
        return gw, result

    gw, result = gateway_db.run(go)
    assert clock.cuts == [STALE_READ_S]
    assert len(gw.transport.requests) == 2 and result.output == FOX


@pytest.mark.postgres
def test_a_usage_update_counts_as_progress(gateway_db: BudgetDb) -> None:
    """A usage update is progress: the SDK records it without an event, and the rule sees it with the next event. A
    thinking block starts at 0 s, the usage grows at 100 s (`message_delta`, no stop reason yet), an empty thinking delta
    comes at 179 s, another at 349 s, then the answer: one request, no cut. Without the usage the window would have
    ended at 180 s."""
    run = gateway_db.seed_run()
    clock = VirtualClock()
    grown = _event("message_delta", {"type": "message_delta", "delta": {"stop_reason": None, "stop_sequence": None},
                                     "usage": {"output_tokens": 5}})
    frames = _at_once(_opening("anthropic", "thinking")) + [
        (100.0, grown),
        (79.0, _delta("anthropic", "thinking", "")),
        (170.0, _delta("anthropic", "thinking", "")),
    ] + _at_once([
        _event("content_block_stop", {"type": "content_block_stop", "index": 0}),
        _event("content_block_start", {"type": "content_block_start", "index": 1,
                                       "content_block": {"type": "text", "text": ""}}),
        _event("content_block_delta", {"type": "content_block_delta", "index": 1,
                                       "delta": {"type": "text_delta", "text": FOX}}),
        *_closing("anthropic"),
    ])

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway("anthropic", [Paced(tuple(frames), clock)], SqlUnitOfWorkFactory(engine), progress_clock=clock)
        _events, result = await _run(gw, run_deps(run))
        return gw, result

    gw, result = gateway_db.run(go)
    assert clock.cuts == [] and clock.now() == 349.0
    assert len(gw.transport.requests) == 1 and result.output == FOX


# --------------------------------------------------------------------------------------------
# The production clock.
# --------------------------------------------------------------------------------------------


def test_the_loop_clock_raises_no_progress_only_when_its_window_ends() -> None:
    """`_LoopClock.within` returns the step's value when it ends in time, raises `NoProgress` when the window ends first
    (the step cancelled), and lets a cancel that is not its own go on as a cancel (a stop stays a stop)."""
    clock = _LoopClock()

    async def go() -> None:
        assert await clock.within(asyncio.sleep(0, result="event"), 5.0) == "event"
        never = asyncio.Event()
        with pytest.raises(NoProgress):
            await clock.within(never.wait(), 0.01)

        async def stopped() -> None:
            await clock.within(never.wait(), 5.0)

        task = asyncio.ensure_future(stopped())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run_async(go())

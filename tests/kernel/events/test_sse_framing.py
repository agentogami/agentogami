"""SSE framing of the cursor stream (work item 02.21; state-events.md section 4 "Rules", the SSE frame; section 9
"SSE resume"; row 3: a malformed `Last-Event-ID` replays the run from its start, never a 400).

No database: `sse_frames` is driven here by in-memory async generators. The stream behind it, on Postgres, is
`test_event_stream.py`. Each scenario runs inside one `run_async` step, bounded as a whole by `wait_for`, so a
test never hangs; inside it, an expected chunk is awaited directly. A chunk that must NOT come yet is watched
through a pending task (`asyncio.wait`), never `wait_for(anext(...))`, whose timeout would cancel the
generator's step and so close it (the pitfall `sse_frames` itself avoids).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Coroutine
from datetime import datetime, timezone
from typing import Any, TypeVar

import pytest

from agentogami.contracts import Event, EventType, NotFound
from agentogami.kernel.events.sse import KEEPALIVE_S, RETRY_MS, comment, frame, parse_cursor, sse_frames
from agentogami.testing.db import run_async

T = TypeVar("T")

HEAD = b": open\n\n" + f"retry: {RETRY_MS}\n\n".encode()
KEEPALIVE = b": keepalive\n\n"
CLOSED = b": stream closed\n\n"
TICK = 0.05  # a short keep-alive interval for the tests


def bounded(scenario: Coroutine[Any, Any, T], within: float = 10.0) -> T:
    """Run `scenario` on a fresh loop, failing (never hanging) after `within` seconds."""
    return run_async(asyncio.wait_for(scenario, within))


def event(seq: int, type_: EventType = EventType.PROGRESS_NOTICE, payload: dict[str, Any] | None = None) -> Event:
    return Event(
        schema_version=1,
        event_id=f"ev-{seq}",
        seq=seq,
        ts=datetime(2030, 1, 1, tzinfo=timezone.utc),
        type=type_,
        client_id="c1",
        session_id="s1",
        run_id="run-1",
        segment_id=None,
        root_run_id="run-1",
        parent_run_id=None,
        op_id=None,
        attempt_id=None,
        payload=payload or {},
    )


async def events_then_gate(gate: asyncio.Event, log: list[str]) -> AsyncIterator[Event]:
    """Event 1, then a wait on `gate` (an idle run), then event 2. `log` records its end."""
    try:
        yield event(1)
        await gate.wait()
        yield event(2)
    finally:
        log.append("inner closed")


def test_constants_are_hermes_keepalive_and_the_managers_retry() -> None:
    """state-events.md section 4 (the SSE frame): `retry: 1000` (the manager, after OpenClaw) and a keep-alive
    after 10 s idle (Hermes); the head the tests compare with is built from them, so they are pinned here."""
    assert (KEEPALIVE_S, RETRY_MS) == (10.0, 1000)
    assert HEAD == b": open\n\nretry: 1000\n\n"


def test_frame_is_id_event_and_the_envelope_as_one_ascii_data_line() -> None:
    """`id:` is the seq (the browser's `Last-Event-ID`), `event:` the type, and `data:` the whole envelope as
    JSON on one line: a newline in the payload is escaped, never a raw line break that would end the field,
    and non-ASCII is escaped (`ensure_ascii`, Hermes's default)."""
    framed = frame(event(3, EventType.RUN_COMPLETED, {"note": "café\nline two"}))
    assert framed == (
        b"id: 3\n"
        b"event: run.completed\n"
        b'data: {"schema_version": 1, "event_id": "ev-3", "seq": 3, "ts": "2030-01-01T00:00:00Z", '
        b'"type": "run.completed", "client_id": "c1", "session_id": "s1", "run_id": "run-1", "segment_id": null, '
        b'"root_run_id": "run-1", "parent_run_id": null, "op_id": null, "attempt_id": null, '
        b'"payload": {"note": "caf\\u00e9\\nline two"}}\n'
        b"\n"
    )
    assert Event.model_validate_json(framed.split(b"data: ", 1)[1]) == event(3, EventType.RUN_COMPLETED, {"note": "café\nline two"})


def test_frame_nul_and_non_ascii_are_escaped() -> None:
    """A NUL, a CR/LF pair and an astral character (a surrogate pair in JSON) in a payload never reach the
    wire raw: the frame is ASCII with no NUL and no CR, and has exactly the two field breaks and the blank
    line that end it, so no value can start a field or end the frame early. The `data:` line reads back."""
    payload = {"t": "a\x00b\r\nc dé\U0001f600"}
    framed = frame(event(1, payload=payload))
    assert framed.endswith(b"\n\n") and b"\x00" not in framed and b"\r" not in framed
    assert framed[:-2].count(b"\n") == 2  # after `id:` and after `event:`; `data:` is one line
    assert all(byte < 128 for byte in framed)
    assert json.loads(framed.split(b"data: ", 1)[1])["payload"] == payload


def test_comment_bytes_and_a_line_break_is_refused() -> None:
    """A comment is one line; a CR or LF in it would end the comment and start a field the client reads."""
    assert comment("keepalive") == KEEPALIVE
    assert comment("") == b": \n\n"
    for text in ("two\nlines", "two\rlines", "id: 9\r\n"):
        with pytest.raises(ValueError):
            comment(text)


def test_parse_cursor_header_first_then_query_and_malformed_is_zero() -> None:
    """Hermes's rule (`Last-Event-ID`, else the query value, which is `?after_seq` here and `?last_seq` in
    Hermes; surrounding whitespace allowed), with "from the start" as 0: a missing, malformed, negative,
    fractional or non-ASCII cursor is 0 (row 3), never an error."""
    assert parse_cursor(None) == 0
    assert parse_cursor(None, after_seq="9") == 9  # the spec's name for the query value
    assert parse_cursor("7") == 7
    assert parse_cursor(" 12\t") == 12
    assert parse_cursor("007") == 7
    for malformed in ("abc", "-5", "", "  ", "1.5", "١٢", "+5", "1_0", "5abc", "0x1f", "²"):
        assert parse_cursor(malformed) == 0, malformed
    assert parse_cursor("9" * 5000) == 0  # more digits than `int()` reads
    assert parse_cursor("4", "9") == 4  # the header wins
    assert parse_cursor(None, "9") == 9  # the query value when there is no header
    assert parse_cursor("", "9") == 9  # an empty header counts as none (Hermes: `header or query`)
    assert parse_cursor("abc", "9") == 0  # a malformed header is not replaced by the query


def test_sse_frames_opens_with_the_head_and_ends_with_stream_closed() -> None:
    """The head (`: open`, flushed before the first wait, and `retry:` once), one frame per event, and
    `: stream closed` when the inner stream ends."""

    async def two() -> AsyncIterator[Event]:
        yield event(1)
        yield event(2, EventType.RUN_COMPLETED)

    async def scenario() -> list[bytes]:
        return [chunk async for chunk in sse_frames(two(), keepalive_s=5.0)]

    assert bounded(scenario()) == [HEAD, frame(event(1)), frame(event(2, EventType.RUN_COMPLETED)), CLOSED]

    async def none_with_retry() -> list[bytes]:
        async def empty() -> AsyncIterator[Event]:
            return
            yield

        return [chunk async for chunk in sse_frames(empty(), retry_ms=1500)]

    assert bounded(none_with_retry()) == [b": open\n\nretry: 1500\n\n", CLOSED]


def test_head_is_sent_before_the_inner_stream_yields_anything() -> None:
    """Hermes flushes the head before waiting on the run (api_server_runs.py L1110-1114): a client that
    connects before the first event must still see bytes."""

    async def scenario() -> bytes:
        gate = asyncio.Event()

        async def idle() -> AsyncIterator[Event]:
            await gate.wait()  # never set: the run has no event yet
            yield event(1)

        frames = sse_frames(idle(), keepalive_s=5.0)
        head = await anext(frames)
        await frames.aclose()
        return head

    assert bounded(scenario()) == HEAD


def test_keepalive_while_the_inner_stream_waits_keeps_it_alive() -> None:
    """While the inner stream waits, `sse_frames` sends `: keepalive` every `keepalive_s`, and the inner stream
    is still alive after it: the event that comes later is framed. `wait_for(anext(...))` would cancel the
    inner generator's pending step at the first keep-alive and end the stream there."""

    async def scenario() -> tuple[list[bytes], list[str]]:
        gate, log = asyncio.Event(), []
        frames = sse_frames(events_then_gate(gate, log), keepalive_s=TICK)
        chunks = [await anext(frames), await anext(frames)]
        for _ in range(3):
            chunks.append(await anext(frames))  # three keep-alives while the inner stream waits
        assert chunks[2:] == [KEEPALIVE] * 3
        assert log == [], "the inner stream was closed by a keep-alive"
        gate.set()
        chunks += [chunk async for chunk in frames]
        return chunks, log

    chunks, log = bounded(scenario())
    tail = [chunk for chunk in chunks if chunk != KEEPALIVE]
    assert tail == [HEAD, frame(event(1)), frame(event(2)), CLOSED]
    assert log == ["inner closed"]


async def _step(frames: AsyncIterator[bytes]) -> bytes | None:
    try:
        return await anext(frames)
    except StopAsyncIteration:
        return None


def test_aclose_closes_the_inner_iterator_and_cancels_its_pending_step() -> None:
    """`aclose()` at an event frame closes the inner stream; `aclose()` at a keep-alive, while the inner stream's
    step is pending, cancels that step and closes it; cancelling the consumer while `sse_frames` waits does the
    same. Nothing is left running: the inner stream's `finally` (where the cursor stream unsubscribes) ran."""

    async def at_a_frame() -> list[str]:
        gate, log = asyncio.Event(), []
        frames = sse_frames(events_then_gate(gate, log), keepalive_s=5.0)
        assert [await anext(frames), await anext(frames)] == [HEAD, frame(event(1))]
        await frames.aclose()
        return log

    async def at_a_keepalive() -> tuple[list[str], set[asyncio.Task[Any]]]:
        before = asyncio.all_tasks()
        gate, log = asyncio.Event(), []
        frames = sse_frames(events_then_gate(gate, log), keepalive_s=TICK)
        assert [await anext(frames), await anext(frames), await anext(frames)] == [HEAD, frame(event(1)), KEEPALIVE]
        await frames.aclose()
        return log, asyncio.all_tasks() - before

    async def consumer_cancelled() -> list[str]:
        gate, log = asyncio.Event(), []
        frames = sse_frames(events_then_gate(gate, log), keepalive_s=5.0)
        got: list[bytes] = []

        async def consume() -> None:
            async for chunk in frames:
                got.append(chunk)

        consumer = asyncio.ensure_future(consume())
        while len(got) < 2:
            await asyncio.sleep(0.01)
        consumer.cancel()
        await asyncio.wait({consumer})
        assert consumer.cancelled()
        return log

    assert bounded(at_a_frame()) == ["inner closed"]
    log, left = bounded(at_a_keepalive())
    assert (log, left) == (["inner closed"], set())
    assert bounded(consumer_cancelled()) == ["inner closed"]


def test_an_inner_stream_error_propagates_without_stream_closed() -> None:
    """A failed read (`NotFound`, `StateUnavailable`) ends the frames with that error, not with the clean
    `: stream closed`: the host decides what the client sees, and the client reconnects from its cursor."""

    async def failing() -> AsyncIterator[Event]:
        yield event(1)
        raise NotFound("no run 'run-1'")

    async def scenario() -> list[bytes]:
        got: list[bytes] = []
        with pytest.raises(NotFound):
            async for chunk in sse_frames(failing(), keepalive_s=5.0):
                got.append(chunk)
        return got

    assert bounded(scenario()) == [HEAD, frame(event(1))]


def test_sse_frames_refuses_bad_settings() -> None:
    async def none() -> AsyncIterator[Event]:
        return
        yield

    async def first(**settings: Any) -> bytes | None:
        return await _step(sse_frames(none(), **settings))

    for settings in ({"keepalive_s": 0}, {"keepalive_s": -1.0}, {"keepalive_s": float("nan")}, {"retry_ms": -1}, {"retry_ms": True}, {"retry_ms": 1.5}):
        with pytest.raises((ValueError, TypeError)):
            bounded(first(**settings))

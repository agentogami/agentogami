"""SSE framing of the cursor stream (work item 02.21; design section 7.8 L756: "SSE reconnects with
`Last-Event-ID`"; state-events.md section 4 "Rules", the SSE frame, and section 9 "SSE resume"; row 3).

The HTTP route is the host's (02.43), so this module knows no web framework: it turns the cursor stream's
events into the bytes of a `text/event-stream` body.

- `frame(event)`: ``id: <seq>``, ``event: <type>``, ``data: <the envelope as JSON>``. The `id:` is what the
  browser sends back as `Last-Event-ID` when it reconnects. The payload in the envelope is already
  redacted (02.20). Deltas (02.22) are framed without `id:`, so they never move the cursor.
- `delta_frame(item)`: a `Delta` as ``event: delta`` or a `DeltaGap` as ``event: delta.gap``, with one ``data:``
  line of JSON (ASCII, so a CR, LF or NUL in the model's text is escaped) and NO ``id:`` line (state-events.md
  section 4, "Rules"; work item 02.22). An EventSource sets its last event ID only from an ``id:`` field, so
  neither frame moves the `Last-Event-ID` that a reconnect sends back. The route (02.43) merges them into the
  body by giving `sse_frames` its delta feed.
- `comment(text)`: a ``: <text>`` line, which every SSE client ignores.
- `parse_cursor(last_event_id, after_seq)`: the cursor of a reconnect, from the `Last-Event-ID` header, else
  the `?after_seq` query value (state-events.md section 4), else 0. A malformed cursor is 0, so the run
  replays from its start: never a 400 (row 3).
- `sse_frames(events, deltas=None, stop=None)`: the body. First the head, ``: open`` (flushed before any
  wait, so a client that connects before the run's first event still sees bytes) and ``retry: <ms>`` once;
  then one frame per event and, when a delta feed is given (02.43), one `delta_frame` per delta or gap, as
  each comes; ``: keepalive`` whenever neither speaks for `keepalive_s`; then ``: stream closed`` when the
  cursor stream ends, even if the delta feed is still open (the deltas are a preview of what the events
  record). A delta feed that ends leaves the cursor stream going. An error from the cursor stream
  propagates instead, with no closing comment: the client reconnects from its last `id:`. So does a set
  `stop` (the host stopping, 02.43): the body ends at once, without the closing comment, so an open
  stream never holds the host's stop and the client reconnects, to this host when it is back or to another.

`sse_frames` keeps one pending step of each source (the cursor stream, the delta feed, the stop) as a task
and waits on them with `asyncio.wait(tasks, timeout=..., return_when=FIRST_COMPLETED)`. It never uses
`asyncio.wait_for(anext(it), ...)`: that timeout would cancel the inner generator's step, which closes the
generator, so the first keep-alive would end the stream. A step that is not done stays pending across a
keep-alive or the other source's item. When a delta and an event are both done in one wait, the delta goes
first (either order is correct: a delta moves no cursor). On `aclose()` or a cancellation it
cancels the pending steps, waits for them, and closes both sources, so the cursor stream's `finally` (its
unsubscribe) has run when it returns.

Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_handle_run_events (L1064-1153):
the cursor from `Last-Event-ID` or `?last_seq` (ours is `?after_seq`), stripped (L1084-1088); the
``: open`` head written before the first wait (L1110-1114); ``: keepalive`` on a wait timeout of
`CHAT_COMPLETIONS_SSE_KEEPALIVE_SECONDS` (L1133-1137); ``: stream closed`` at the end (L1126, L1130, L1143);
the subscriber detached in `finally` (L1151). With changes: the cursor's "from the start" is 0 (seqs start
at 1; Hermes's is -1) and a
malformed or negative one is 0; the replay comes from the outbox, so there is no `replay.truncated` event
(L1115-1123); Hermes waits on a queue, whose `get()` a timeout may cancel safely, and an async generator's
step may not be cancelled, hence the pending task. The `retry:` line is not Hermes's: OpenClaw sends one
at open (openclaw@c074824a2 src/gateway/sessions-history-http.ts L458, ``retry: 1000``). opencode sends a
heartbeat comment on a fixed 15 s tick and no `id:`, so no replay (opencode@aec0b9a
packages/server/src/handlers/event.ts:EventHandler L15, L37-39).
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncIterator
from typing import Any, Optional

from agentogami.contracts import Event
from agentogami.kernel.events.deltas import Delta, DeltaGap
from agentogami.kernel.events.tool_progress import ToolCompleted, ToolFrame, ToolStarted

__all__ = [
    "CLOSED",
    "KEEPALIVE",
    "KEEPALIVE_S",
    "OPEN",
    "RETRY_MS",
    "comment",
    "delta_frame",
    "frame",
    "head",
    "parse_cursor",
    "sse_frames",
]

# Observed in openclaw@c074824a2 src/gateway/sessions-history-http.ts L458 (the only benchmark that sends a retry line); the manager, 2026-10-12
# How long a browser waits before it reconnects. The browser's own default is implementation-defined, and
# row 3's "retries once, then shows Connection lost" needs a known delay. Hermes and opencode send none.
RETRY_MS = 1000
# OBSERVED (hermes): gateway/platforms/api_server.py:CHAT_COMPLETIONS_SSE_KEEPALIVE_SECONDS (L236), "before
# remote API clients' common 20-second idle deadline". docs/REFERENCE-PARAMETERS.md L121 gives 15 s
# (onyx, deer-flow), inside its 500 ms-30 s corpus range; opencode's tick is 15 s too.
KEEPALIVE_S = 10.0

OPEN = b": open\n\n"
KEEPALIVE = b": keepalive\n\n"
CLOSED = b": stream closed\n\n"

_END = object()  # the inner stream ended


# Ported from hermes-agent@0a374d167 gateway/platforms/api_server.py:_sse_frame (L258-264).
def _sse_frame(
    data: Any, *, event: str = None, ensure_ascii: bool = True, id: Optional[int] = None  # type: ignore[assignment]
) -> bytes:
    """Encode one SSE frame (``id:``/``event:`` lines if given, then ``data: <json>\n\n``) for
    every SSE writer. ``ensure_ascii=False`` keeps raw non-ASCII on the wire."""
    prefix = (f"id: {id}\n" if id is not None else "") + (f"event: {event}\n" if event else "")
    return f"{prefix}data: {json.dumps(data, ensure_ascii=ensure_ascii)}\n\n".encode()


def frame(event: Event) -> bytes:
    """The frame of a durable event: ``id: <seq>``, ``event: <type>``, ``data: <envelope JSON>``. The JSON is
    one line (`json.dumps` escapes a newline inside a string) and ASCII (Hermes's default)."""
    return _sse_frame(event.model_dump(mode="json"), event=event.type.value, id=event.seq)


# Pattern from opencode@aec0b9a packages/server/src/handlers/event.ts:eventData (L11-18): its live events are
# framed with ``id: undefined``, so no `id:` line, and a client that reconnects replays nothing. Ours are only
# the ephemeral deltas, so the field is left out of the frame and `_sse_frame(..., id=None)` is the one writer.
def delta_frame(item: Delta | ToolFrame | DeltaGap) -> bytes:
    """A delta as ``event: delta`` and one ``data:`` line, ``{"kind", "index", "text"}`` and, for a tool
    call's arguments, ``"tool_call_id"`` and ``"tool_name"``; a gap as ``event: delta.gap`` and
    ``{"dropped": n}``. No ``id:``: a delta never moves the browser's cursor. The JSON is one line and ASCII
    (the writer's default), so nothing in the model's text can start a field or end the frame. Raises
    `TypeError` for anything else."""
    if isinstance(item, Delta):
        wire: dict[str, Any] = {"kind": item.kind, "index": item.index, "text": item.text}
        if item.kind == "tool_args":
            wire["tool_call_id"] = item.tool_call_id
            wire["tool_name"] = item.tool_name
        return _sse_frame(wire, event="delta")
    if isinstance(item, DeltaGap):
        return _sse_frame({"dropped": item.dropped}, event="delta.gap")
    # Ported from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_FIXED_EVENT_FIELDS,
    # with changes: call ID first for parallel calls; ephemeral, with no sequence or replay.
    if isinstance(item, (ToolStarted, ToolCompleted)):
        wire = {"tool_call_id": item.tool_call_id, "tool": item.tool}
        if isinstance(item, ToolCompleted):
            wire.update(duration=round(item.duration, 3), error=item.error)
        wire["preview"] = item.preview
        return _sse_frame(wire, event="tool.started" if isinstance(item, ToolStarted) else "tool.completed")
    raise TypeError(f"delta_frame takes a Delta or a DeltaGap, not {type(item).__name__}")


def comment(text: str) -> bytes:
    """``: <text>``, a line every SSE client ignores. Raises `ValueError` for a CR or LF in `text`: either
    would end the comment, and the rest would be read as a field."""
    if "\n" in text or "\r" in text:
        raise ValueError("an SSE comment is one line: no CR or LF")
    return f": {text}\n\n".encode()


def head(retry_ms: int = RETRY_MS) -> bytes:
    """What `sse_frames` sends first: ``: open`` and ``retry: <retry_ms>``."""
    if isinstance(retry_ms, bool) or not isinstance(retry_ms, int):
        raise TypeError(f"retry_ms is an int of milliseconds, not {type(retry_ms).__name__}")
    if retry_ms < 0:
        raise ValueError("retry_ms is 0 or more")
    return OPEN + f"retry: {retry_ms}\n\n".encode()


def parse_cursor(last_event_id: str | None, after_seq: str | None = None) -> int:
    """The cursor a client reconnects from: the `Last-Event-ID` header, else the `?after_seq` query value
    (an empty header counts as none), else 0. Surrounding whitespace is allowed. Anything but ASCII digits
    (a negative or fractional number, a sign, an underscore, a non-ASCII digit) is malformed and gives 0:
    the stream replays the run from its start (row 3). A cursor ahead of the run's last seq is the
    stream's to reset (`EventStream.stream`).
    Ported from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_handle_run_events (L1084-1088:
    Hermes reads ``?last_seq``), with changes: the query value is ``?after_seq``, 0, not -1, is the start, and
    only ASCII digits parse (`int()` also reads ``+5``, ``1_0`` and Arabic-Indic digits)."""
    raw = last_event_id or after_seq
    if raw is None:
        return 0
    text = str(raw).strip()
    if not (text.isascii() and text.isdigit()):
        return 0
    try:
        return int(text)
    except ValueError:  # more digits than `int()` reads (sys.get_int_max_str_digits)
        return 0


async def _next(source: AsyncIterator[Any]) -> Any:
    """The source's next item, or `_END`. A task cannot carry `StopAsyncIteration` cleanly."""
    try:
        return await anext(source)
    except StopAsyncIteration:
        return _END


async def sse_frames(
    events: AsyncIterator[Event],
    *,
    deltas: AsyncIterator[Delta | ToolFrame | DeltaGap] | None = None,
    stop: asyncio.Event | None = None,
    keepalive_s: float = KEEPALIVE_S,
    retry_ms: int = RETRY_MS,
) -> AsyncIterator[bytes]:
    """The `text/event-stream` body of `events` (the module docstring): the head, a frame per event and a
    `delta_frame` per item of `deltas`, a keep-alive comment after `keepalive_s` without either, and
    ``: stream closed`` when `events` ends. Raises what `events` raises. Ends at once, without the closing
    comment, once `stop` is set. Closing or cancelling it closes `events` and `deltas`."""
    if isinstance(keepalive_s, bool) or not isinstance(keepalive_s, (int, float)):
        raise TypeError(f"keepalive_s is a number of seconds, not {type(keepalive_s).__name__}")
    if not (math.isfinite(keepalive_s) and keepalive_s > 0):
        raise ValueError("keepalive_s is a finite number of seconds above 0")
    opening = head(retry_ms)
    pending: asyncio.Task[Any] | None = None  # the cursor stream's next event
    preview: asyncio.Task[Any] | None = None  # the delta feed's next item
    stopping: asyncio.Task[Any] | None = None  # the stop being set
    following = deltas is not None  # the delta feed has not ended
    try:
        yield opening
        if stop is not None:
            stopping = asyncio.ensure_future(stop.wait())
        while True:
            if pending is None:
                pending = asyncio.ensure_future(_next(events))
            if following and preview is None:
                preview = asyncio.ensure_future(_next(deltas))  # type: ignore[arg-type]  # `following` says it is set
            steps = {step for step in (pending, preview, stopping) if step is not None}
            done, _ = await asyncio.wait(steps, timeout=keepalive_s, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                yield KEEPALIVE  # the steps stay pending: the sources are still waiting, and alive
                continue
            if stopping in done:
                return  # the host stops: no closing comment, so the client reconnects from its last `id:`
            if preview in done:
                step, preview = preview, None
                item = step.result()
                if item is _END:
                    following = False  # no more deltas; the cursor stream goes on
                else:
                    yield delta_frame(item)
            if pending in done:
                step, pending = pending, None
                item = step.result()
                if item is _END:
                    break
                yield frame(item)
        yield CLOSED
    finally:
        left = {step for step in (pending, preview, stopping) if step is not None}
        for step in left:
            step.cancel()
        if left:
            await asyncio.wait(left)  # the cancellation of a source's step runs that source's `finally`
            for step in left:
                if not step.cancelled():
                    step.exception()  # retrieved: an error raised while it was cancelled is not logged as lost
        for source in (events, deltas):
            aclose = getattr(source, "aclose", None)
            if aclose is not None:
                await aclose()

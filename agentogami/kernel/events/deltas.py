"""Ephemeral deltas (work item 02.22; design section 7.8 L760: "Token and tool-argument deltas are not durable. In
v1 they go in-process from the worker to the SSE connection ... a viewer who misses deltas can fetch the
result"; state-events.md section 4 "Ports" (`DeltaChannel.publish(run_id, delta)` and `subscribe(run_id)`) and
"Rules" (the SSE frame), section 5 row 02.22).

A delta is a piece of the model's answer as it is produced: a `text` delta (a token, or a few) or a `tool_args`
delta (a piece of a tool call's JSON arguments). Nothing about it is stored. The worker publishes it, the
viewers that are subscribed at that moment get it, and nobody else ever does: the final answer and every tool
call are durable (events and `messages`), so a viewer who missed deltas, or reconnects, fetches the result.

- `Delta(kind, index, text, tool_call_id, tool_name)`: the record. `index` is the part's index in the model
  response (the SDK's `PartDeltaEvent.index`), `text` the `TextPartDelta.content_delta` or the
  `ToolCallPartDelta.args_delta`; a tool call's ID and name are known from its `PartStartEvent` (the delta
  carries them only sometimes). So 02.32's mapping is one line per kind.
- `DeltaGap(dropped)`: "this many deltas were dropped before the next one you get". A viewer that sees it
  fetches the result (design L760).
- `DeltaChannel`: one per process (the host's bootstrap makes it, 02.40; nothing here is a singleton).
  `publish` is a plain function: it never waits and never raises. It redacts, then puts the delta on every
  subscriber's queue. `subscribe` is an async context manager that yields an async iterator of `Delta |
  DeltaGap`. `end_part` and `end` flush what the redactor still holds.

**Redaction is at publish, once per execution segment's part stream, before the fan-out** (02.43 F1).
`begin` activates the fenced `(generation, segment_id)` after claim/load; runtime supplies that owner to
publication, part endings and finalization. A superseded producer cannot affect the active stream. One
`StreamRedactor` per (run, segment, kind, part index), so a secret split across deltas is held whole and published as
`[REDACTED]`, and the 64-character hold-back of one part never mixes with another's. The reasons: Hermes
redacts its public run stream before it fans out (`_tool_completed_preview`, L101-107, L335-346), and the
legacy `agentogami/ext/server.py` (`_RunStreamSink`, L333-364) holds one redactor per run; and with drop-oldest
queues a redactor per subscriber would be blind to the deltas its queue dropped, so a secret's tail, whose
head was dropped, would look like ordinary text and be released. The redactor runs also when nobody
subscribes, so its state stays continuous for a viewer who joins mid-run.

The delta path takes one more precaution than the legacy redactor. The secret tags (`<secret>`, ...) are
removed AFTER the secret patterns run, so a tag spliced into a key breaks the token for the patterns and then
joins it back (the 02.20 review: `StreamRedactor._scrub` alone is defeated by a spliced tag; `redact_payload`
scrubs until stable). In a stream there is a second way: the hold-back cut can fall right after the tag, and
the key's head is released with the tag removed while its tail is still held, so the viewer gets the two
halves as two pieces. So `_DeltaRedactor` removes the tags from the held text, until none is left, BEFORE the
redactor chooses its cut: the joined key is then one match and is held and replaced whole.

**Bounded, drop the oldest, tell the viewer.** Each subscriber has a queue of `SUBSCRIBER_QUEUE_LIMIT` (256)
deltas. When it is full the oldest delta is dropped and counted, and the subscriber's next item is a
`DeltaGap` with the count, ahead of the next delta. Hermes's `_RunStream.SUBSCRIBER_QUEUE_LIMIT = 256`
(api_server_runs.py L120) and opencode's `subscriberCapacity = 256` (packages/server/src/handlers/event.ts L9)
have this bound. With changes: both detach a viewer whose queue is full (Hermes pushes an overflow sentinel and
the SSE body ends, L140-145, L1139-1141; opencode fails the stream with `SubscriberOverflowError`,
packages/core/src/event.ts:allBounded). Our SSE connection also carries the durable cursor stream, which loses
nothing, so the connection is kept, the oldest deltas go, and the gap says so. Nothing is retained for a viewer
that joins late (Hermes keeps a 1,000-event backlog and a sequence; deltas are not replayed here).

**The loop.** The host has one event loop per process, and the runtime publishes from the run's task
(`node.stream`), which runs on it. `publish`, `end_part` and `end` must be called on that loop: the
subscribers' wake-ups are `asyncio.Event`s, which are not thread-safe, and the redactors are not locked. There
is no thread hop here (unlike `wake.notify`, which an outbox hook may call from any thread, because a commit
can happen on a worker's thread): the sync tool code that runs in a thread publishes no deltas. A run that
ends must call `end(run_id, owner=...)` (in a `finally`, whatever the outcome), or its redactors stay in the
channel. SSE viewers use `subscribe(..., follow=True)`: one bounded live queue across execution segments,
with no replay and no detach/reattach gap. Ordinary subscriptions still end with the segment.

Standard library plus `redact`, which is standard library only.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal, get_args

from agentogami.kernel.events.answer_signal import MARKER_OPEN, signal_hold_start, split_signal
from agentogami.kernel.events.result_insert import RESULT_OPEN, result_hold_start
from agentogami.kernel.events.redact import _MARKERS, _MAX_SCRUB_PASSES, StreamRedactor, _scrub_until_stable
from agentogami.kernel.events.tool_progress import ToolCompleted, ToolFrame, ToolStarted, redacted_frame

__all__ = ["SUBSCRIBER_QUEUE_LIMIT", "Delta", "DeltaChannel", "DeltaGap", "DeltaKind"]

_log = logging.getLogger(__name__)

DeltaKind = Literal["text", "tool_args"]
_KINDS = get_args(DeltaKind)

# OBSERVED (hermes): gateway/platforms/api_server_runs.py:_RunStream.SUBSCRIBER_QUEUE_LIMIT (L120); opencode:
# packages/server/src/handlers/event.ts:subscriberCapacity (L9), also 256. It counts deltas, not bytes: a delta
# is one chunk of the provider's stream.
SUBSCRIBER_QUEUE_LIMIT = 256


@dataclass(frozen=True, slots=True)
class Delta:
    """One piece of a streamed part. `kind` is `text` (a model's answer) or `tool_args` (a tool call's JSON
    arguments, in pieces); `index` the part's index in the model response; `text` the piece. A `tool_args`
    delta names its call (`tool_call_id`) and tool (`tool_name`); a `text` delta carries neither. Thinking
    deltas are not published in stage 2. Raises `TypeError` or `ValueError` for anything the wire cannot carry."""

    kind: DeltaKind
    index: int
    text: str
    tool_call_id: str | None = None
    tool_name: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _KINDS:
            raise ValueError(f"a delta is of kind {' or '.join(_KINDS)}, not {self.kind!r}")
        if isinstance(self.index, bool) or not isinstance(self.index, int):
            raise TypeError(f"a delta's part index is an int, not {type(self.index).__name__}")
        if self.index < 0:
            raise ValueError("a delta's part index is 0 or more")
        if not isinstance(self.text, str):
            raise TypeError(f"a delta's text is a str, not {type(self.text).__name__}")
        if self.kind == "text":
            if self.tool_call_id is not None or self.tool_name is not None:
                raise ValueError("a text delta carries no tool call ID or tool name")
        else:
            for name in ("tool_call_id", "tool_name"):
                value = getattr(self, name)
                if not isinstance(value, str) or not value:
                    raise ValueError(f"a tool_args delta names its call and tool: {name} is a non-empty str")


@dataclass(frozen=True, slots=True)
class DeltaGap:
    """`dropped` deltas were dropped (the oldest, the viewer's queue being full) before the next item. A
    viewer that sees one fetches the result (design section 7.8 L760)."""

    dropped: int

    def __post_init__(self) -> None:
        if isinstance(self.dropped, bool) or not isinstance(self.dropped, int):
            raise TypeError(f"dropped is an int, not {type(self.dropped).__name__}")
        if self.dropped < 1:
            raise ValueError("a gap is of 1 or more dropped deltas")


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def _strip_tags(text: str) -> str:
    """`text` without the secret tags, removed until none is left (a tag spliced into another leaves one
    when the first is removed), at most `_MAX_SCRUB_PASSES` passes like `_scrub_until_stable`. Text that is
    still changing after the last pass is replaced whole by ``[REDACTED]``: fail closed, over-redacting
    rather than publishing a tag chain that never settles."""
    for _ in range(_MAX_SCRUB_PASSES):
        stripped = text
        for marker in _MARKERS:
            stripped = stripped.replace(marker, "")
        if stripped == text:
            return text
        text = stripped
    return "[REDACTED]"


class _DeltaRedactor(StreamRedactor):
    """`StreamRedactor` for the delta path: the secret tags are taken out of the held text before each cut
    (the module docstring), so the patterns see a key a tag had split as one key. The rest, the hold-back,
    the cut that never falls inside a match, the scrub of what is released, is the legacy class unchanged."""

    __slots__ = ()

    def feed(self, chunk: str) -> str:
        self._pending = _strip_tags(self._pending + chunk)
        return super().feed("")


class _AnswerRedactor(_DeltaRedactor):
    """`_DeltaRedactor` for a `text` part, which also keeps the answer signal marker from every viewer (
    `answer_signal.py`), and shows exactly the answer that is stored.

    Until a marker's opening is complete, text flows as before, except a tail that could still be the start of one (and the
    whitespace before it), which waits for the next piece. Once the part holds a complete opening, nothing more of it leaves
    until the part ends: then the stored answer's own rule (`split_signal`, the same call runtime makes) decides the rest, and
    what was not released yet of it is released. Text without the reserved literal passes unchanged, as before.

    A result marker's opening (`[[result:`, `result_insert.py`) is held and freezes the part the same way; at the part's
    end only the text before the first marker is released, and the saved answer, which holds the tool's text in its place,
    completes the stream. No viewer receives a marker."""

    __slots__ = ("_released", "_frozen")

    def __init__(self) -> None:
        super().__init__()
        self._released = ""    # the text released so far, before the scrub: what the stored answer must begin with
        self._frozen = False   # a complete opening is in the part: release nothing more until its end

    def feed(self, chunk: str) -> str:
        text = _strip_tags(self._pending + chunk)
        lowered = text.lower()
        if self._frozen or MARKER_OPEN in lowered or RESULT_OPEN in lowered:
            self._frozen, self._pending = True, text
            return ""
        holds = [at for at in (signal_hold_start(text), result_hold_start(text)) if at is not None]
        at = min(holds) if holds else None
        if at is not None:
            at = len(text[:at].rstrip())   # the whitespace before a possible marker waits with it
        self._pending, undecided = (text, "") if at is None else (text[:at], text[at:])
        before = self._pending
        released = StreamRedactor.feed(self, "")
        self._released += before[:len(before) - len(self._pending)]
        self._pending += undecided
        return released

    def flush(self) -> str:
        if not self._frozen:
            return super().flush()
        stored = split_signal(self._released + self._pending)[0]
        # From a result marker's opening on, the saved answer (the tool's text in its place, runtime's run end) is what
        # completes the stream; the marker itself never leaves, and the text before it is the saved answer's own start
        cut = stored.lower().find(RESULT_OPEN)
        if cut != -1:
            stored = stored[:cut]
        # the stored answer begins with what was released (an opening only ever waited, it never left); if it ever did not,
        # nothing more is sent here and the reader's saved answer replaces the preview, as for any other mismatch
        self._pending = stored[len(self._released):] if stored.startswith(self._released) else ""
        return super().flush()


class _Part:
    """One part's stream in one run: its redactor, and the tool call that its last delta named, which the
    tail released at the part's end is published under."""

    __slots__ = ("redactor", "tool_call_id", "tool_name")

    def __init__(self, kind: DeltaKind = "tool_args") -> None:
        self.redactor = _AnswerRedactor() if kind == "text" else _DeltaRedactor()
        self.tool_call_id: str | None = None
        self.tool_name: str | None = None


# --------------------------------------------------------------------------- #
# Subscribers
# --------------------------------------------------------------------------- #


class _Subscriber:
    """One viewer's queue: at most `limit` deltas, the oldest dropped when a new one finds it full, with a
    count of what was dropped since the viewer last read. Not `asyncio.Queue`, because a reader parked on an
    empty queue is handed its first item when it wakes, and the gap marker has to come before that item."""

    __slots__ = ("limit", "items", "dropped", "closed", "wake", "follow")

    def __init__(self, limit: int, follow: bool = False) -> None:
        self.limit = limit
        self.items: deque[Delta | ToolFrame] = deque()
        self.dropped = 0
        self.closed = False
        self.wake = asyncio.Event()
        self.follow = follow

    def put(self, delta: Delta | ToolFrame) -> None:
        if len(self.items) >= self.limit:
            self.items.popleft()
            self.dropped += 1
        self.items.append(delta)
        self.wake.set()

    def close(self) -> None:
        """No more deltas will come: the iterator ends after what is queued."""
        self.closed = True
        self.wake.set()


class _Feed:
    """What a subscriber iterates: a gap first when deltas were dropped, then the queue's deltas in order,
    then the end, once the subscription is closed and the queue is empty. A cancelled `anext` loses nothing."""

    __slots__ = ("_sub",)

    def __init__(self, sub: _Subscriber) -> None:
        self._sub = sub

    def __aiter__(self) -> _Feed:
        return self

    async def __anext__(self) -> Delta | ToolFrame | DeltaGap:
        sub = self._sub
        while True:
            if sub.dropped:
                dropped, sub.dropped = sub.dropped, 0
                return DeltaGap(dropped)
            if sub.items:
                return sub.items.popleft()
            if sub.closed:
                raise StopAsyncIteration
            sub.wake.clear()  # no await between the checks above and the wait: a put cannot slip between
            await sub.wake.wait()


class _Run:
    """One run's viewers, and the active execution owner's parts/redactors."""

    __slots__ = ("parts", "subscribers", "owner")

    def __init__(self) -> None:
        self.parts: dict[tuple[DeltaKind, int], _Part] = {}
        self.subscribers: set[_Subscriber] = set()
        self.owner: tuple[int, str] | None = None

    def fan_out(self, delta: Delta | ToolFrame) -> None:
        for sub in self.subscribers:
            sub.put(delta)

    def close_ordinary(self) -> None:
        """End segment-bound feeds after their queue; run followers stay attached."""
        for sub in tuple(self.subscribers):
            if not sub.follow:
                sub.close()
                self.subscribers.discard(sub)


def _tail(kind: DeltaKind, index: int, part: _Part) -> Delta | None:
    """The part's held tail, redacted, as a delta (None if nothing is held). The part is spent."""
    text = part.redactor.flush()
    if not text:
        return None
    return Delta(kind, index, text, part.tool_call_id, part.tool_name)


# Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_RunStream (L116-157): a set of
# subscriber queues, `put_nowait` on each, never awaited, so a slow viewer cannot slow the run. With changes:
# deltas only (no backlog, no sequence number, no replay); the full queue drops its OLDEST item and counts
# it, and a gap marker tells the viewer, where Hermes detaches the viewer; the redactor runs before the
# fan-out, per run's part stream (`_tool_completed_preview` L101-107, redaction before the fan-out).
class DeltaChannel:
    """Ephemeral deltas, in this process. See the module docstring. Not thread-safe: use it on the host's
    loop."""

    def __init__(self, queue_limit: int = SUBSCRIBER_QUEUE_LIMIT) -> None:
        if isinstance(queue_limit, bool) or not isinstance(queue_limit, int):
            raise TypeError(f"queue_limit is an int, not {type(queue_limit).__name__}")
        if queue_limit < 1:
            raise ValueError("queue_limit is 1 or more")
        self._limit = queue_limit
        self._runs: dict[str, _Run] = {}

    # Pattern from hermes-agent@0a374d167 agent/turn_facade_lease.py:DurableTurnLease.release
    # (L102-111): cleanup only touches state still held by that lease. Adapted to the existing
    # generation/segment fence; subscribers follow the run, redactors belong to one execution.
    def begin(self, run_id: str, owner: tuple[int, str]) -> None:
        """Activate a fenced segment after its durable claim/load, retaining the run's viewers.

        A superseded segment's held preview is discarded, never flushed into its successor.
        An older or different segment at the same generation cannot replace the active owner.
        """
        run = self._runs.get(run_id)
        if run is None:
            run = self._runs[run_id] = _Run()
        if run.owner == owner:
            return
        if run.owner is not None and run.owner[0] >= owner[0]:
            return
        if run.owner is not None:
            run.close_ordinary()
        run.parts.clear()
        run.owner = owner

    def publish(self, run_id: str, delta: Delta | ToolFrame, *, owner: tuple[int, str] | None = None) -> None:
        """Redact `delta` and give it to every subscriber of `run_id`. Never waits, and never raises: what is
        not a `Delta`, or cannot be shown to hold no secret, is dropped and logged by its class (not its
        text). With no subscriber it only redacts, so the redactor's state stays continuous."""
        try:
            if isinstance(delta, (ToolStarted, ToolCompleted)):
                run = self._runs.get(run_id)
                if owner is not None and (run is None or run.owner != owner):
                    return
                if run is None:
                    run = self._runs[run_id] = _Run()
                if run.owner == owner:
                    run.fan_out(redacted_frame(delta))
                self._forget_if_idle(run_id, run)
                return
            if not isinstance(delta, Delta):
                raise TypeError(f"publish takes a Delta, not {type(delta).__name__}")
            # the names reach the wire too; scrubbed before any state is touched, so a refusal changes nothing
            tool_call_id = None if delta.tool_call_id is None else _scrub_until_stable(delta.tool_call_id)
            tool_name = None if delta.tool_name is None else _scrub_until_stable(delta.tool_name)
            run = self._runs.get(run_id)
            if owner is not None and (run is None or run.owner != owner):
                return
            if run is None:
                run = self._runs[run_id] = _Run()
            if run.owner != owner:
                return
            part = run.parts.get((delta.kind, delta.index))
            if part is None:
                part = run.parts[(delta.kind, delta.index)] = _Part(delta.kind)
            part.tool_call_id, part.tool_name = tool_call_id, tool_name
            text = part.redactor.feed(delta.text)
            if text:
                run.fan_out(Delta(delta.kind, delta.index, text, tool_call_id, tool_name))
        except Exception as exc:
            _log.warning("a delta of run %s was dropped: %s", run_id, type(exc).__name__)

    def end_part(
        self, run_id: str, kind: DeltaKind, index: int, *, owner: tuple[int, str] | None = None
    ) -> None:
        """A part is complete: release what its redactor holds, redacted, as a last delta of the part, and
        drop its state. The runtime calls it when the SDK reports the part ended: part indexes restart in
        every model response, so the next response's part 0 must not inherit this one's tail. Unknown parts
        are ignored. Never raises."""
        try:
            run = self._runs.get(run_id)
            if run is not None and run.owner != owner:
                return
            part = None if run is None else run.parts.pop((kind, index), None)
            if run is not None and part is not None:
                tail = _tail(kind, index, part)
                if tail is not None:
                    run.fan_out(tail)
                self._forget_if_idle(run_id, run)
        except Exception as exc:
            _log.warning("the end of a part of run %s was dropped: %s", run_id, type(exc).__name__)

    def end(self, run_id: str, *, owner: tuple[int, str] | None = None, flush: bool = True) -> None:
        """The owned segment is over: flush its redacted tails and release its producer state.

        Ordinary feeds end after queued items. Following feeds remain attached for the next segment.
        `flush=False` discards abandoned producer tails after a committed release/recovery.
        A stale owner, unknown run or repeated ending is ignored. Never raises.
        """
        try:
            run = self._runs.get(run_id)
        except Exception as exc:  # a run ID that is not hashable
            _log.warning("the end of a run was ignored: %s", type(exc).__name__)
            return
        if run is None or run.owner != owner:
            return
        if flush:
            for (kind, index), part in run.parts.items():
                try:
                    tail = _tail(kind, index, part)
                    if tail is not None:
                        run.fan_out(tail)
                except Exception as exc:
                    _log.warning("the tail of a part of run %s was dropped: %s", run_id, type(exc).__name__)
        run.parts.clear()
        run.owner = None
        run.close_ordinary()
        self._forget_if_idle(run_id, run)

    @asynccontextmanager
    async def subscribe(
        self, run_id: str, *, follow: bool = False
    ) -> AsyncIterator[AsyncIterator[Delta | ToolFrame | DeltaGap]]:
        """Follow `run_id`'s deltas from now on: ``async with channel.subscribe(run_id) as feed``, then
        ``async for item in feed`` yields `Delta` and `DeltaGap` items. The subscription is made when the
        block is entered and removed in a `finally`, whatever ends the block (a `break`, a cancellation, an
        error, `aclose` of a generator around it); the viewer's iterator then ends. The run's entry goes with
        its last viewer unless the run has active producer/redactor state. `follow=True` keeps this live
        queue across segment endings; it replays nothing. A viewer subscribing after `end` waits for the
        next segment's deltas, until its block is left."""
        run = self._runs.get(run_id)
        if run is None:
            run = self._runs[run_id] = _Run()
        sub = _Subscriber(self._limit, follow)
        run.subscribers.add(sub)
        try:
            yield _Feed(sub)
        finally:
            run.subscribers.discard(sub)
            sub.close()
            self._forget_if_idle(run_id, run)

    def _forget_if_idle(self, run_id: str, run: _Run) -> None:
        """Drop `run`'s entry once it has no viewer, producer or part with redactor state: nothing is lost, and a
        later `publish` or `subscribe` makes a new one."""
        if self._runs.get(run_id) is run and not run.subscribers and not run.parts and run.owner is None:
            del self._runs[run_id]

    def subscribers(self, run_id: str) -> int:
        """How many viewers `run_id` has in this process."""
        run = self._runs.get(run_id)
        return 0 if run is None else len(run.subscribers)

    def runs(self) -> frozenset[str]:
        """Runs with subscribers, an active execution owner, or a part whose tail is held back."""
        return frozenset(self._runs)

"""T02.22: ephemeral deltas (work item 02.22; state-events.md section 2 (the 7.8 L760 row), section 4 "Ports" and
"Rules" (the SSE frame), section 5 row 02.22, section 6 T02.22; design section 7.8 L760: token and tool-argument
deltas are not durable, they go in-process from the worker to the SSE connection, and a viewer who misses
deltas can fetch the result).

`DeltaChannel` is one per process. The worker publishes a `Delta` (a token or a piece of a tool call's
arguments); each viewer that subscribed gets it from a bounded queue of its own that drops the oldest delta
when full and tells the viewer how many it dropped (`DeltaGap`), so a viewer that stops reading, or leaves,
never slows or stops the run. A delta is redacted once, at publish, by one `StreamRedactor` per run's part
stream, before the fan-out: a secret split across deltas is held whole, and a viewer whose middle chunk was
dropped never sees half of it. On the wire a delta is `event: delta` and a gap `event: delta.gap`, both
without `id:`, so neither moves the browser's `Last-Event-ID`.

No database. Each scenario runs inside one `run_async` step, bounded as a whole by `wait_for`, so a test
never hangs. A delta that must NOT have come yet is watched through a pending task (`asyncio.wait`), never
`wait_for(anext(...))`, whose timeout would cancel the reader's step.

Text is published in chunks of 100 characters unless a test says otherwise, because the redactor holds back
the last 64 characters of a part's stream (`redact._HOLDBACK`): after the first chunk, every publish releases
exactly one chunk's worth, shifted by 64, so what a viewer reads is a slice of the published stream that the
tests state by arithmetic, not by asking the code.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, NamedTuple

import pytest
from test_sse_framing import bounded, event

from agentogami.contracts import EventType
from agentogami.kernel.events.deltas import SUBSCRIBER_QUEUE_LIMIT, Delta, DeltaChannel, DeltaGap
from agentogami.kernel.events.sse import delta_frame, frame

RUN = "run-1"
HOLD = 64  # the redactor's hold-back, redact._HOLDBACK
CHUNK = 100
# Secret-shaped test value, built in pieces so the source holds no literal key. 35 characters: "sk-ant-" (7),
# "api03-" (6) and 22 more.
KEY = "sk-ant-" + "api03-" + "A1b2C3d4E5f6G7h8I9j0K1"
FIRST_HALF, SECOND_HALF = KEY[:20], KEY[20:]

Item = Delta | DeltaGap


def chunk(i: int) -> str:
    """The i-th chunk of a plain stream: 100 characters, with no secret in it."""
    return f"{i:05d}" + "." * (CHUNK - 5)


def text_of(items: list[Item]) -> str:
    """What a viewer who concatenates the text of every delta shows; fails on a gap."""
    assert all(isinstance(item, Delta) for item in items), items
    return "".join(item.text for item in items if isinstance(item, Delta))


def watched(produce: Callable[[DeltaChannel], None], *, queue_limit: int = SUBSCRIBER_QUEUE_LIMIT) -> list[Item]:
    """Everything one subscriber reads while `produce(channel)` publishes. `produce` ends the run, which
    ends the subscriber's iterator after what is queued."""

    async def scenario() -> list[Item]:
        channel = DeltaChannel(queue_limit)
        async with channel.subscribe(RUN) as feed:
            produce(channel)
            return [item async for item in feed]

    return bounded(scenario())


def streamed(chunks: list[str], *, queue_limit: int = SUBSCRIBER_QUEUE_LIMIT) -> list[Item]:
    """The items one subscriber reads when `chunks` are published as text deltas of part 0 and the run ends."""

    def produce(channel: DeltaChannel) -> None:
        for piece in chunks:
            channel.publish(RUN, Delta("text", 0, piece))
        channel.end(RUN)

    return watched(produce, queue_limit=queue_limit)


def test_delta_followers_keep_bounded_live_subscription_across_owned_segments() -> None:
    """F1: even an immediate segment switch has no subscription gap, and late/stale producers cannot reopen it."""
    async def scenario() -> None:
        channel = DeltaChannel(queue_limit=2)
        first, next_owner = (1, "first"), (2, "next")
        async with channel.subscribe(RUN, follow=True) as feed:
            channel.begin(RUN, first)
            channel.publish(RUN, Delta("text", 0, "discarded secret prefix"), owner=first)
            channel.begin(RUN, next_owner)  # recover: old buffered preview is discarded, never flushed
            channel.begin(RUN, first)  # stale activation is ignored
            for text in ("one", "two", "three"):
                channel.publish(RUN, Delta("text", 0, text), owner=next_owner)
                channel.end_part(RUN, "text", 0, owner=next_owner)
            channel.end(RUN, owner=first)
            assert channel.subscribers(RUN) == 1
            assert await anext(feed) == DeltaGap(1)
            assert await anext(feed) == Delta("text", 0, "two")
            assert await anext(feed) == Delta("text", 0, "three")
            channel.end(RUN, owner=next_owner)
            channel.publish(RUN, Delta("text", 0, "late"), owner=next_owner)
            channel.begin(RUN, (3, "resumed"))
            channel.publish(RUN, Delta("text", 0, FIRST_HALF), owner=(3, "resumed"))
            async with channel.subscribe(RUN, follow=True) as reconnected:
                channel.publish(RUN, Delta("text", 0, SECOND_HALF), owner=(3, "resumed"))
                channel.end_part(RUN, "text", 0, owner=(3, "resumed"))
                assert await anext(feed) == Delta("text", 0, "[REDACTED]")
                assert await anext(reconnected) == Delta("text", 0, "[REDACTED]")
            channel.end(RUN, owner=(3, "resumed"))
            assert channel.subscribers(RUN) == 1
        assert channel.runs() == frozenset()
        channel.publish(RUN, Delta("text", 0, "late after disconnect"), owner=first)
        assert channel.runs() == frozenset()

    bounded(scenario())


def test_delta_replacement_ends_ordinary_feed_after_queued_items_and_gaps() -> None:
    """F4: replacement closes only ordinary feeds; first activation keeps pre-subscribed feeds."""
    async def scenario() -> None:
        channel = DeltaChannel(queue_limit=2)
        first, successor = (1, "first"), (2, "successor")
        async with channel.subscribe(RUN) as ordinary, channel.subscribe(RUN, follow=True) as following:
            channel.begin(RUN, first)
            for value in ("one", "two", "three"):
                channel.publish(RUN, Delta("text", 0, value), owner=first)
                channel.end_part(RUN, "text", 0, owner=first)
            channel.publish(RUN, Delta("text", 0, "unflushed prefix"), owner=first)
            channel.begin(RUN, successor)
            assert channel.subscribers(RUN) == 1, "ordinary feed stayed attached to the replacement owner"
            assert await anext(ordinary) == DeltaGap(1)
            assert await anext(ordinary) == Delta("text", 0, "two")
            assert await anext(ordinary) == Delta("text", 0, "three")
            with pytest.raises(StopAsyncIteration):
                await anext(ordinary)
            assert await anext(following) == DeltaGap(1)
            assert await anext(following) == Delta("text", 0, "two")
            assert await anext(following) == Delta("text", 0, "three")
            channel.publish(RUN, Delta("text", 0, "first successor delta"), owner=successor)
            channel.end_part(RUN, "text", 0, owner=successor)
            assert await anext(following) == Delta("text", 0, "first successor delta")
            channel.end(RUN, owner=successor)
        assert channel.runs() == frozenset()

    bounded(scenario())


# --------------------------------------------------------------------------- #
# A test-only EventSource decoder
# --------------------------------------------------------------------------- #


class SSEMessage(NamedTuple):
    event: str
    data: Any
    id: str | None  # the decoder's last event ID buffer when the message was dispatched


# Ported from langgraph@49cce0c libs/sdk-py/langgraph_sdk/sse.py:SSEDecoder (MIT; listed in
# THIRD_PARTY_NOTICES.md) with changes: `json` for `orjson`, a `SSEMessage` for `StreamPart`, and the
# lines come from `decode_all`. It follows the WHATWG interpretation, including the rule the test below
# depends on: "do not reset last_event_id" when a message is dispatched.
class SSEDecoder:
    def __init__(self) -> None:
        self._event = ""
        self._data = bytearray()
        self._last_event_id = ""
        self._retry: int | None = None

    @property
    def last_event_id(self) -> str | None:
        """The last event identifier that was seen."""
        return self._last_event_id or None

    def decode(self, line: bytes) -> SSEMessage | None:
        # See: https://html.spec.whatwg.org/multipage/server-sent-events.html#event-stream-interpretation
        if not line:
            if not self._event and not self._data and not self._last_event_id and self._retry is None:
                return None
            sse = SSEMessage(
                event=self._event, data=json.loads(self._data) if self._data else None, id=self.last_event_id
            )
            # As per the SSE spec, do not reset last_event_id.
            self._event = ""
            self._data = bytearray()
            self._retry = None
            return sse
        if line.startswith(b":"):
            return None
        fieldname, _, value = line.partition(b":")
        if value.startswith(b" "):
            value = value[1:]
        if fieldname == b"event":
            self._event = value.decode()
        elif fieldname == b"data":
            self._data.extend(value)
        elif fieldname == b"id":
            if b"\0" not in value:
                self._last_event_id = value.decode()
        elif fieldname == b"retry":
            try:
                self._retry = int(value)
            except (TypeError, ValueError):
                pass
        return None


def decode_all(wire: bytes) -> tuple[list[SSEMessage], str | None]:
    """The messages in `wire` (frames that each end with a blank line) and the decoder's last event ID."""
    decoder = SSEDecoder()
    messages = [m for line in wire.split(b"\n")[:-1] if (m := decoder.decode(line)) is not None]
    return messages, decoder.last_event_id


def field_names(framed: bytes) -> list[bytes]:
    """The field name of every non-blank line of one frame."""
    return [line.split(b":", 1)[0] for line in framed.split(b"\n") if line]


# --------------------------------------------------------------------------- #
# T02.22
# --------------------------------------------------------------------------- #


def test_deltas_carry_no_id_and_do_not_move_cursor() -> None:
    """state-events.md section 4, the SSE frame: deltas are `event: delta` WITHOUT `id:`, so they never move the
    browser's cursor. A durable event (`id: 3`) is followed by two deltas and a gap; an EventSource-spec
    decoder (langgraph's) reads all four, and its last event ID, which is what the browser sends back as
    `Last-Event-ID`, is still "3". The deltas alone set none."""
    deltas = [
        delta_frame(Delta("text", 0, "hel")),
        delta_frame(Delta("tool_args", 1, '{"q": "x"}', tool_call_id="call_1", tool_name="search")),
        delta_frame(DeltaGap(4)),
    ]
    for framed in deltas:
        assert field_names(framed) == [b"event", b"data"], framed

    messages, last_id = decode_all(frame(event(3)) + b"".join(deltas))
    assert last_id == "3"
    assert [m.event for m in messages] == [EventType.PROGRESS_NOTICE.value, "delta", "delta", "delta.gap"]
    assert [m.id for m in messages] == ["3", "3", "3", "3"]
    assert [m.data for m in messages[1:]] == [
        {"kind": "text", "index": 0, "text": "hel"},
        {"kind": "tool_args", "index": 1, "text": '{"q": "x"}', "tool_call_id": "call_1", "tool_name": "search"},
        {"dropped": 4},
    ]

    only_deltas, last_of_deltas = decode_all(b"".join(deltas))
    assert last_of_deltas is None and len(only_deltas) == 3


def test_slow_viewer_never_blocks_worker() -> None:
    """A viewer that never reads cannot slow the producer: `publish` is a plain function (it cannot wait for a
    full queue), ten times the bound is published in well under a second, and the viewer, when it reads at last,
    gets ONE gap that counts what was dropped, then the newest `bound` deltas in order. The oldest were
    dropped (Hermes's queue detaches the viewer instead, `api_server_runs.py` L140-145; ours keeps the
    connection, which also carries the durable stream)."""
    bound = SUBSCRIBER_QUEUE_LIMIT
    chunks = [chunk(i) for i in range(10 * bound)]
    stream = "".join(chunks)

    async def scenario() -> tuple[float, DeltaGap, list[Item], bool]:
        channel = DeltaChannel()
        assert not asyncio.iscoroutinefunction(channel.publish), "publish must not be a coroutine"
        async with channel.subscribe(RUN) as feed:  # reads nothing while the producer runs
            started = time.perf_counter()
            for piece in chunks:
                assert channel.publish(RUN, Delta("text", 0, piece)) is None
            elapsed = time.perf_counter() - started
            gap = await anext(feed)
            kept = [await anext(feed) for _ in range(bound)]
            extra = asyncio.ensure_future(anext(feed))
            done, _ = await asyncio.wait({extra}, timeout=0.05)
            quiet = not done
            extra.cancel()
            await asyncio.gather(extra, return_exceptions=True)
            return elapsed, gap, kept, quiet

    elapsed, gap, kept, quiet = bounded(scenario())
    assert elapsed < 1.0, f"{len(chunks)} publishes took {elapsed:.2f} s"
    assert gap == DeltaGap(dropped=9 * bound)
    assert quiet, "nothing but the gap and the newest `bound` deltas was queued"
    # every chunk after the first releases one chunk's worth, 64 characters late: the viewer holds the last
    # `bound` of them, which end 64 characters before the end of the published stream
    assert all(isinstance(item, Delta) for item in kept)
    assert text_of(kept) == stream[len(stream) - HOLD - CHUNK * bound : len(stream) - HOLD]


def test_viewer_disconnect_does_not_stop_run() -> None:
    """state-events.md section 2 (design 14 #9): a viewer who leaves never stops the worker. A producer
    task publishes while a viewer reads three deltas and leaves: by `break` out of the `async with`, by
    cancellation of its task, and by `aclose` of the generator that wraps the subscription (the shape of
    02.43's SSE body). In each case the producer pauses until the viewer is gone, publishes the rest
    without an error and ends the run, and the channel holds no subscriber, and no run, afterwards.
    The full-route version (a real SSE connection that drops) is 02.43's `test_sse_disconnect_leaves_run_running`."""
    count = 40

    async def producer(channel: DeltaChannel, viewer_left: asyncio.Event) -> int:
        published = 0
        for i in range(count):
            if i == count // 4:
                await viewer_left.wait()  # the viewer must be gone for the rest of the stream
            channel.publish(RUN, Delta("text", 0, chunk(i)))
            published += 1
            await asyncio.sleep(0)
        channel.end(RUN)
        return published

    async def by_break(channel: DeltaChannel) -> None:
        async with channel.subscribe(RUN) as feed:
            seen = 0
            async for _ in feed:
                seen += 1
                if seen == 3:
                    break

    async def by_cancel(channel: DeltaChannel) -> None:
        three = asyncio.Event()

        async def viewer() -> None:
            async with channel.subscribe(RUN) as feed:
                seen = 0
                async for _ in feed:
                    seen += 1
                    if seen == 3:
                        three.set()

        task = asyncio.ensure_future(viewer())
        await three.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()

    async def by_aclose(channel: DeltaChannel) -> None:
        async def body() -> AsyncIterator[Item]:
            async with channel.subscribe(RUN) as feed:
                async for item in feed:
                    yield item

        stream = body()
        for _ in range(3):
            await anext(stream)
        await stream.aclose()

    async def scenario(leave: Callable[[DeltaChannel], Awaitable[None]]) -> tuple[int, list[int]]:
        channel, left = DeltaChannel(), asyncio.Event()
        run = asyncio.ensure_future(producer(channel, left))
        await leave(channel)
        gone = channel.subscribers(RUN)
        left.set()
        published = await run
        return published, [gone, channel.subscribers(RUN), len(channel.runs())]

    for leave in (by_break, by_cancel, by_aclose):
        published, counts = bounded(scenario(leave))
        assert published == count, leave.__name__
        assert counts == [0, 0, 0], leave.__name__


def test_secret_split_across_deltas_is_redacted() -> None:
    """A secret split across two, three and as many deltas as it has characters never reaches the viewer, in
    any item or in the concatenation: it is held whole and published as `[REDACTED]` (the legacy
    `StreamRedactor` rule, G2-strm-C2, now applied at publish)."""
    tail = " - keep it safe"
    cases = {
        "two": ["the key is " + KEY[:20], KEY[20:] + tail],
        "three": ["the key is " + KEY[:10], KEY[10:25], KEY[25:] + tail],
        "one character at a time": list("the key is " + KEY + tail),
    }
    for name, chunks in cases.items():
        items = streamed(chunks)
        assert text_of(items) == "the key is [REDACTED] - keep it safe", name
        for fragment in (KEY, FIRST_HALF, SECOND_HALF, "api03", "A1b2"):
            assert not any(fragment in item.text for item in items if isinstance(item, Delta)), (name, fragment)


def test_a_secret_that_began_before_the_viewer_joined_is_still_redacted() -> None:
    """The redactor runs at publish even with no viewer, so its state is continuous: a viewer who joins
    between the two halves of a secret sees `[REDACTED]`, not the second half."""

    async def scenario() -> list[Item]:
        channel = DeltaChannel()
        channel.publish(RUN, Delta("text", 0, "the key is " + FIRST_HALF))  # nobody is watching
        assert channel.runs() == {RUN}, "the run's redactor state is kept"
        async with channel.subscribe(RUN) as feed:
            channel.publish(RUN, Delta("text", 0, SECOND_HALF + " ok"))
            channel.end(RUN)
            return [item async for item in feed]

    shown = text_of(bounded(scenario()))
    assert shown == "the key is [REDACTED] ok"  # the short stream is held back whole until the run ends
    assert SECOND_HALF not in shown


def test_a_secret_tag_spliced_into_a_secret_is_scrubbed() -> None:
    """The 02.20 review's case: the secret tags are removed after the patterns run, so a tag spliced into
    a key broke the token for the patterns and then joined it back together, raw. The delta path must not
    be defeated by it, wherever the tag falls: inside one delta, split across two deltas or typed one
    character at a time, nested in another tag, and exactly where the hold-back cuts the stream (the viewer
    would otherwise get the key's head and its tail as two harmless-looking pieces)."""
    spliced = "key: " + KEY[:12] + "<secret>" + KEY[12:] + " done"
    split_tag = "key: " + KEY[:12] + "<sec"

    at_cut = "x" * 10 + KEY[:12] + "<secret>" + KEY[12:] + " " + "y" * 40
    assert len(at_cut) - at_cut.index("<secret>") - len("<secret>") == HOLD, "the cut falls right after the tag"

    cases = {
        "one delta": ([spliced], "key: [REDACTED] done"),
        "tag split across deltas": ([split_tag, "ret>" + KEY[12:] + " done"], "key: [REDACTED] done"),
        "one character at a time": (list(spliced), "key: [REDACTED] done"),
        "closing tag": (["key: " + KEY[:12] + "</secret>" + KEY[12:]], "key: [REDACTED]"),
        "system reminder": (["key: " + KEY[:12] + "<system-reminder>" + KEY[12:]], "key: [REDACTED]"),
        "nested tags": (["a<sec<secret>ret>b"], "ab"),
        "tag at the hold-back cut": ([at_cut], "x" * 10 + "[REDACTED] " + "y" * 40),
        "tag at the cut, one character at a time": (list(at_cut), "x" * 10 + "[REDACTED] " + "y" * 40),
    }
    for name, (chunks, expected) in cases.items():
        items = streamed(chunks)
        shown = text_of(items)
        assert KEY not in shown and FIRST_HALF not in shown and "api03" not in shown, name
        assert "<secret>" not in shown and "</secret>" not in shown and "<system-reminder>" not in shown, name
        assert shown == expected, name


def test_a_tag_chain_that_never_settles_is_refused_whole() -> None:
    """Fail closed (as `redact_payload` does, after eight passes): a hostile chain of nested tags is replaced
    by `[REDACTED]`, never published half scrubbed."""
    nested = "<sec" * 50 + "<secret>" + "ret>" * 50
    shown = text_of(streamed(["before ", nested, " after"]))
    assert "<sec" not in shown and "ret>" not in shown
    assert "[REDACTED]" in shown


def test_a_subscriber_whose_middle_chunk_was_dropped_never_sees_a_fragment() -> None:
    """Why the redactor runs at publish and not once per subscriber: the viewer's queue (limit 2) drops
    the oldest deltas, here the ones that carry the key's head, and keeps the one that carries its tail.
    A redactor that sat behind the queue would never have seen the head, would take the tail for ordinary
    text and release it. The one at publish saw the whole key, so the retained deltas hold none of it."""
    chunks = [chunk(0), chunk(1), "the key is " + FIRST_HALF, SECOND_HALF + " tail", chunk(4)]
    items = streamed(chunks, queue_limit=2)
    assert isinstance(items[0], DeltaGap) and items[0].dropped >= 1
    assert len(items) <= 3
    kept = "".join(item.text for item in items if isinstance(item, Delta))
    for fragment in (KEY, FIRST_HALF, SECOND_HALF, "api03", "A1b2", "4E5f6G7h8I9j0K1"):
        assert fragment not in kept, fragment


def test_tool_args_deltas_are_redacted_too() -> None:
    """A tool call's argument stream has its own redactor per part: a key split across two deltas of the
    call's arguments is held whole. The tool's name and call ID, which also reach the wire, are scrubbed."""
    args = '{"auth": "' + KEY + '", "to": "a@b.c"}'
    cut = args.index(KEY) + 15

    def produce(channel: DeltaChannel) -> None:
        for piece in (args[:cut], args[cut:]):
            channel.publish(RUN, Delta("tool_args", 1, piece, tool_call_id="call_1", tool_name="send_mail"))
        channel.publish(RUN, Delta("tool_args", 2, "{}", tool_call_id="call_2", tool_name=KEY))
        channel.end(RUN)

    items = watched(produce)
    first, second = ([item for item in items if isinstance(item, Delta) and item.index == n] for n in (1, 2))
    assert all(item.kind == "tool_args" and (item.tool_call_id, item.tool_name) == ("call_1", "send_mail") for item in first)
    assert text_of(first) == '{"auth": "[REDACTED]", "to": "a@b.c"}'
    assert [(item.text, item.tool_call_id, item.tool_name) for item in second] == [("{}", "call_2", "[REDACTED]")]


def test_two_subscribers_each_get_every_delta() -> None:
    chunks = [chunk(i) for i in range(6)]

    async def scenario() -> tuple[list[Item], list[Item]]:
        channel = DeltaChannel()
        async with channel.subscribe(RUN) as one, channel.subscribe(RUN) as two:
            assert channel.subscribers(RUN) == 2
            for piece in chunks:
                channel.publish(RUN, Delta("text", 0, piece))
            channel.end(RUN)
            return [item async for item in one], [item async for item in two]

    one, two = bounded(scenario())
    assert one == two
    assert text_of(one) == "".join(chunks)


def test_a_subscriber_that_joins_mid_run_gets_only_later_deltas() -> None:
    chunks = [chunk(i) for i in range(10)]
    stream = "".join(chunks)

    async def scenario() -> tuple[list[Item], list[Item]]:
        channel = DeltaChannel()
        async with channel.subscribe(RUN) as early:
            for piece in chunks[:5]:
                channel.publish(RUN, Delta("text", 0, piece))
            async with channel.subscribe(RUN) as late:
                for piece in chunks[5:]:
                    channel.publish(RUN, Delta("text", 0, piece))
                channel.end(RUN)
                return [item async for item in early], [item async for item in late]

    early, late = bounded(scenario())
    assert text_of(early) == stream
    # 500 characters were published, 436 of them released, when the second viewer joined
    assert text_of(late) == stream[5 * CHUNK - HOLD :]


def test_two_runs_never_see_each_others_deltas() -> None:
    other = "run-2"
    mine = [chunk(i) for i in range(4)]
    theirs = [chunk(100 + i) for i in range(4)]

    async def scenario() -> tuple[list[Item], list[Item]]:
        channel = DeltaChannel()
        async with channel.subscribe(RUN) as feed, channel.subscribe(other) as other_feed:
            for a, b in zip(mine, theirs):
                channel.publish(RUN, Delta("text", 0, a))
                channel.publish(other, Delta("text", 0, b))
            channel.end(RUN)
            channel.end(other)
            return [item async for item in feed], [item async for item in other_feed]

    items, other_items = bounded(scenario())
    assert text_of(items) == "".join(mine)
    assert text_of(other_items) == "".join(theirs)


def test_end_flushes_the_held_tail_redacted_and_clears_the_runs_state() -> None:
    """A short stream is held back whole (the last 64 characters), so a viewer sees nothing until the run
    ends. `end` publishes the tail, redacted, ends the viewers' iterators after what is queued, and drops
    the run: the channel keeps nothing for it, and ending a run twice, or one it never saw, is harmless."""
    held = "my key " + KEY

    async def scenario() -> tuple[bool, Item, list[Item], frozenset[str], int]:
        channel = DeltaChannel()
        async with channel.subscribe(RUN) as feed:
            channel.publish(RUN, Delta("text", 0, held))
            pending = asyncio.ensure_future(anext(feed))
            done, _ = await asyncio.wait({pending}, timeout=0.05)
            before_end = bool(done)
            assert channel.runs() == {RUN}
            channel.end(RUN)
            flushed = await pending
            rest = [item async for item in feed]  # ends: the run is over
            channel.end(RUN)
            channel.end("run-never-seen")
            return before_end, flushed, rest, channel.runs(), channel.subscribers(RUN)

    before_end, flushed, rest, runs, subscribers = bounded(scenario())
    assert before_end is False
    assert flushed == Delta("text", 0, "my key [REDACTED]")
    assert rest == []
    assert (runs, subscribers) == (frozenset(), 0)


def test_end_part_releases_one_parts_tail_and_the_next_response_starts_clean() -> None:
    """Part indexes restart in every model response, so a part's tail must not wait for the run's end: the
    runtime ends a part when the SDK reports it ended. Only that part's tail is released, and a later part
    with the same index starts a clean stream (nothing of the first one is prepended to it)."""

    def produce(channel: DeltaChannel) -> None:
        channel.publish(RUN, Delta("text", 0, "first answer"))
        channel.publish(RUN, Delta("tool_args", 1, '{"a": 1}', tool_call_id="call_1", tool_name="search"))
        channel.end_part(RUN, "text", 0)
        channel.end_part(RUN, "text", 7)  # a part that never published: nothing
        channel.publish(RUN, Delta("text", 0, "second answer"))
        channel.end(RUN)

    items = watched(produce)
    assert items[0] == Delta("text", 0, "first answer")  # released by end_part, ahead of the other tails
    assert sorted((item.kind, item.index, item.text) for item in items if isinstance(item, Delta)) == [
        ("text", 0, "first answer"),
        ("text", 0, "second answer"),
        ("tool_args", 1, '{"a": 1}'),
    ]

    alone = DeltaChannel()  # no viewer: ending the only part leaves nothing worth keeping
    alone.publish(RUN, Delta("text", 0, "alone"))
    assert alone.runs() == {RUN}
    alone.end_part(RUN, "text", 0)
    assert alone.runs() == frozenset()


def test_each_overflow_is_reported_before_the_next_delta() -> None:
    """The gap marker sits where the dropped deltas were: before the oldest delta that is left. That holds
    for a viewer that reads between two overflows, and for one that is parked on an empty queue when the
    burst arrives (its wake-up must not hand it a delta ahead of the gap). Limit 2."""
    chunks = [chunk(i) for i in range(9)]
    stream = "".join(chunks)

    async def scenario() -> tuple[list[Item], list[Item]]:
        channel = DeltaChannel(2)
        async with channel.subscribe(RUN) as feed:
            for piece in chunks[:6]:
                channel.publish(RUN, Delta("text", 0, piece))
            first = [await anext(feed) for _ in range(3)]
            parked = asyncio.ensure_future(anext(feed))
            await asyncio.sleep(0)  # the viewer waits on an empty queue
            for piece in chunks[6:]:
                channel.publish(RUN, Delta("text", 0, piece))
            second = [await parked, await anext(feed), await anext(feed)]
            return first, second

    first, second = bounded(scenario())
    # six chunks are 536 released characters in six items; four were dropped, the last two (200 characters) kept
    assert first[0] == DeltaGap(4)
    assert text_of(first[1:]) == stream[336:536]
    # three more: 836 released, one item dropped, the last two kept
    assert second[0] == DeltaGap(1)
    assert text_of(second[1:]) == stream[636:836]


def test_publish_never_raises_and_drops_what_it_cannot_make_safe(caplog: pytest.LogCaptureFixture) -> None:
    """`publish` runs in the producer's own task, so it never raises: what is not a `Delta`, and a delta
    that cannot be shown to hold no secret, are dropped and logged by class, without their text."""
    nested = "<sec" * 50 + "<secret>" + "ret>" * 50

    def produce(channel: DeltaChannel) -> None:
        channel.publish(RUN, "a plain string")  # type: ignore[arg-type]
        channel.publish(RUN, Delta("tool_args", 0, "{}", tool_call_id="call_1", tool_name=nested))
        channel.publish(RUN, Delta("text", 0, "fine"))
        channel.end(RUN)

    with caplog.at_level(logging.WARNING, logger="agentogami.kernel.events.deltas"):
        items = watched(produce)
    assert text_of(items) == "fine"
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "TypeError" in logged and "ValueError" in logged
    assert "a plain string" not in logged and "<sec" not in logged


def test_leaving_unsubscribes_and_a_run_nobody_published_to_leaves_no_entry() -> None:
    """A viewer may subscribe to any run ID, so its entry must not outlive it when the run has no state. The
    feed of a viewer that left ends rather than wait for a delta that can no longer come, and a viewer that
    stays is not affected by one that leaves."""

    async def scenario() -> tuple[tuple[int, bool], list[Item], list[Item], int, frozenset[str]]:
        channel = DeltaChannel()
        async with channel.subscribe("run-made-up") as feed:
            inside = (channel.subscribers("run-made-up"), "run-made-up" in channel.runs())
        left = [item async for item in feed]  # ends at once
        async with channel.subscribe(RUN) as stays:
            async with channel.subscribe(RUN):
                pass
            channel.publish(RUN, Delta("text", 0, chunk(0)))
            channel.publish(RUN, Delta("text", 0, chunk(1)))
            got = [await anext(stays), await anext(stays)]
            remaining = channel.subscribers(RUN)
        return inside, left, got, remaining, channel.runs()

    inside, left, got, remaining, runs = bounded(scenario())
    assert inside == (1, True) and left == []
    assert text_of(got) == (chunk(0) + chunk(1))[: 2 * CHUNK - HOLD]
    assert remaining == 1
    assert runs == {RUN}, "the run published, so its redactor state stays until `end`"


def test_delta_and_gap_reject_what_the_wire_cannot_carry() -> None:
    """The records are frozen and validated where they are made, so a bad one is the producer's bug, seen at
    once, and never reaches the wire: a kind other than `text` and `tool_args`, a negative or non-int part
    index, non-text text, a tool call without its ID and name (or a text delta with one), a gap of nothing."""
    ok = Delta("tool_args", 3, "{", tool_call_id="call_1", tool_name="search")
    assert (ok.kind, ok.index, ok.text, ok.tool_call_id, ok.tool_name) == ("tool_args", 3, "{", "call_1", "search")
    with pytest.raises(AttributeError):
        ok.text = "changed"  # type: ignore[misc]
    for bad in (
        lambda: Delta("thinking", 0, "x"),  # type: ignore[arg-type]
        lambda: Delta("text", -1, "x"),
        lambda: Delta("text", True, "x"),  # type: ignore[arg-type]
        lambda: Delta("text", 0, b"x"),  # type: ignore[arg-type]
        lambda: Delta("text", 0, "x", tool_call_id="call_1"),
        lambda: Delta("tool_args", 0, "x"),
        lambda: Delta("tool_args", 0, "x", tool_call_id="call_1", tool_name=""),
        lambda: DeltaGap(0),
        lambda: DeltaGap(True),  # type: ignore[arg-type]
        lambda: DeltaChannel(0),
        lambda: DeltaChannel(True),  # type: ignore[arg-type]
    ):
        with pytest.raises((TypeError, ValueError)):
            bad()


def test_queue_limit_is_the_256_of_hermes_and_opencode() -> None:
    """Hermes: `_RunStream.SUBSCRIBER_QUEUE_LIMIT = 256` (api_server_runs.py L120); opencode:
    `subscriberCapacity = 256` (packages/server/src/handlers/event.ts L9)."""
    assert SUBSCRIBER_QUEUE_LIMIT == 256


def test_delta_fields_are_one_line_per_kind_from_the_sdks_part_events() -> None:
    """02.32 maps the SDK's streamed parts with one line per kind: the part index and `content_delta` of a text
    part; the part index, `args_delta` and the tool's ID and name (known from the part's start event) of a tool
    call. Thinking deltas are not published in stage 2. The field names are the pinned SDK's."""
    from pydantic_ai.messages import PartDeltaEvent, PartStartEvent, TextPartDelta, ToolCallPart, ToolCallPartDelta

    text = PartDeltaEvent(index=2, delta=TextPartDelta(content_delta="hi"))
    start = PartStartEvent(index=3, part=ToolCallPart("search", None, "call_9"))
    args = PartDeltaEvent(index=3, delta=ToolCallPartDelta(args_delta='{"q"'))
    assert isinstance(text.delta, TextPartDelta) and isinstance(args.delta, ToolCallPartDelta)
    assert isinstance(start.part, ToolCallPart) and isinstance(args.delta.args_delta, str)

    assert Delta("text", text.index, text.delta.content_delta) == Delta(kind="text", index=2, text="hi")
    assert Delta(
        "tool_args", args.index, args.delta.args_delta, tool_call_id=start.part.tool_call_id, tool_name=start.part.tool_name
    ) == Delta(kind="tool_args", index=3, text='{"q"', tool_call_id="call_9", tool_name="search")


def test_delta_frame_bytes() -> None:
    """`event: delta` and one `data:` line, never an `id:`; `delta.gap` for a gap. A tool-argument delta names
    its call and tool; a text delta carries neither."""
    assert delta_frame(Delta("text", 0, "hi")) == b'event: delta\ndata: {"kind": "text", "index": 0, "text": "hi"}\n\n'
    assert delta_frame(Delta("tool_args", 2, '{"a"', tool_call_id="call_1", tool_name="search")) == (
        b"event: delta\n"
        b'data: {"kind": "tool_args", "index": 2, "text": "{\\"a\\"", "tool_call_id": "call_1", "tool_name": "search"}\n'
        b"\n"
    )
    assert delta_frame(DeltaGap(3)) == b'event: delta.gap\ndata: {"dropped": 3}\n\n'
    with pytest.raises(TypeError):
        delta_frame("hi")  # type: ignore[arg-type]


def test_delta_frame_escapes_cr_lf_nul_and_non_ascii() -> None:
    """Model text is arbitrary: a CR, LF, NUL, U+2028 or astral character in a delta never reaches the wire raw. The
    frame is ASCII with no CR or NUL, has the one field break and the blank line that end it, so no text can
    start a field or end the frame early (a `data:` line of its own, or an `id:` that would move the cursor),
    and the one `data:` line reads back as sent."""
    text = "a\r\nid: 9\r\n\r\nb\x00c dé \U0001f600 event: run.completed"
    framed = delta_frame(Delta("text", 0, text))
    assert framed.endswith(b"\n\n") and b"\x00" not in framed and b"\r" not in framed
    assert framed[:-2].count(b"\n") == 1  # after `event:`; `data:` is one line
    assert all(byte < 128 for byte in framed)
    assert field_names(framed) == [b"event", b"data"]
    assert json.loads(framed.split(b"data: ", 1)[1])["text"] == text
    messages, last_id = decode_all(framed)
    assert [m.event for m in messages] == ["delta"] and messages[0].data["text"] == text and last_id is None


def test_a_tool_call_with_no_streamed_arguments_still_publishes_one_empty_arguments_delta_before_its_part_ends() -> None:
    """ review: the page and `/v1` take a `tool_args` delta as the end of a response's note. A call whose arguments are empty
    (or never streamed) published none, and a call refused before it runs (a validation error, a denial) never starts, so no
    `tool.started` followed: the note would stay. `StreamDeltas` now publishes `{}` for such a call at its part's end, once, under
    the call's ID and name, and none for a call whose arguments did stream."""
    from pydantic_ai.messages import PartDeltaEvent, PartEndEvent, PartStartEvent, TextPart, ToolCallPart, ToolCallPartDelta

    from agentogami.kernel.runtime.execution import StreamDeltas

    def produce(channel: DeltaChannel) -> None:
        stream = StreamDeltas(channel, RUN)
        empty = ToolCallPart("lookup", {}, "call_empty")
        streamed_call = ToolCallPart("search", '{"q": "x"}', "call_args")
        for event in (
            PartStartEvent(index=0, part=TextPart("A note. ")),
            PartEndEvent(index=0, part=TextPart("A note. ")),
            PartStartEvent(index=1, part=ToolCallPart("lookup", None, "call_empty")),
            PartEndEvent(index=1, part=empty),
            PartStartEvent(index=2, part=ToolCallPart("search", None, "call_args")),
            PartDeltaEvent(index=2, delta=ToolCallPartDelta(args_delta='{"q": "x"}')),
            PartEndEvent(index=2, part=streamed_call),
        ):
            stream.on(event)
        channel.end(RUN)

    items = [item for item in watched(produce) if isinstance(item, Delta) and item.kind == "tool_args"]
    assert [(item.index, item.text, item.tool_call_id, item.tool_name) for item in items] == [
        (1, "{}", "call_empty", "lookup"), (2, '{"q": "x"}', "call_args", "search")]

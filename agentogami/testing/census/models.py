"""The model census transport (work items 02.50 and 02.51; gateway-budget.md section 5 rows 02.50, 02.51
and 02.56, section 6 A1; design section 12.5 L1295 "Census", section 13.2 A1, I2).

`CensusTransport` is an httpx transport: the SDK client `build_model` makes is given an
`httpx.AsyncClient` on it, so every provider request a test sends reaches it instead of a network. It
records each HTTP request with its attempt-ID header (`agentogami.kernel.gateway.ATTEMPT_HEADER`, read
from the request object as design section 12.5 says), then answers with the next scripted reply in the
wire's own shape: a Messages API response on the `anthropic` wire, a Chat Completions response on the
`openai` wire, or a provider error.

A request whose body asks for a stream (`"stream": true`, as both SDK clients send it) is answered with
a `text/event-stream` body in the wire's own events (02.51): the scripted text cut into deltas and the
usage in the final event. On the `anthropic` wire, `message_start` (with the input tokens),
`content_block_start`, a `content_block_delta` per delta, `content_block_stop`, `message_delta` (the stop
reason and the output tokens) and `message_stop`; on the `openai` wire, Chat Completions chunks (the
role, a chunk per delta, the finish reason), then the usage chunk last, then `[DONE]`. `Text(delay=...)`
is a slow stream, and `Cut` ends the body with a transport error after N deltas (`Cut(..., clean=True)`:
with no error, a clean drop; `Cut(..., after_finish=True)`, on the `openai` wire: after the finish reason
and before the usage chunk).

02.52 adds what the retry and fallback tests need: `Error(retry_after=...)` sends a `Retry-After` header
and `Error(code=...)` an error code in the wire's body; `ToolCall` is an assistant turn that calls a tool,
streamed or not, finished (`tool_calls`) or cut at the output limit (`finish="length"`), its arguments
an object or a raw string that does not parse, optionally with text before the call (`text`) and further
parallel calls (`also`); `Cut(before_first_event=True)` is a stream that answers 200 and whose body fails
before its first event; and each `SentRequest` keeps the request's model and the timeout the SDK client
set on it (`request.extensions["timeout"]`).

02.56 round 2 adds `Text(no_content=True)`: a response with no content at all, whose SDK response has no parts
(the SDK re-asks it with an empty request, `_agent_graph.py` L1166-1172).

A later fix (review H1-01) adds `InBandError`: a stream that answers 200 and then fails with the provider's
own error event (the anthropic wire's `event: error`, the openai wire's `{"error": ...}` chunk), after N deltas or as
its first event.

(uc01 live finding 2: a stream that sends only keep-alives for minutes) adds `Paced`: a stream body of raw
event frames, each sent after a wait on a `VirtualClock`, which is also the gateway's progress clock
(`agentogami.kernel.gateway.ProgressClock`), so a test plays minutes of keep-alives, pings or empty deltas and no test
waits.

02.52b adds `Text(finish="length")`: an answer cut at the output limit with no tool call, which the gateway does
not retry (retries a cut tool call only).

The brain's fallback chain (02.52, the owner's order of 2026-11-18) adds `Error(html=...)`: an error status whose body is
an HTML page (`text/html`), as a proxy in front of the gateway answers a 502, instead of the wire's JSON error body.

`check(attempt_ids)` is the census: each recorded request matches exactly one reservation by attempt
ID, and each reservation one request. Records are matched one to one, in words; equal totals do not
count (design section 12.5). An empty list is clean.

02.56 completes A1 with the census of a run, `model_census(units, scope, run_id, transport)`, the check
the reference kernel's `model_census(run_id)` calls (02.01): a `ModelCensus` of the requests the
transport received (`http_requests`, each a `CensusRequest` with its `attempt_id`) and the run's model
attempts, its `reservations` rows of a model purpose read through state's `ReservationRepository` in a
unit of work that only reads (`attempts`, each a `CensusAttempt` with what it `reserved` and `held`).
`mismatches()` matches them one to one by attempt ID (`attempt_mismatches`):

- each HTTP request carries exactly one attempt ID;
- each attempt ID is on at most one request, and on a request only if a reservation records it;
- each admitted attempt has its request: admission commits right before the send (design section 7.2
  step 2), so a reservation with no request is an attempt that was never sent, or one whose request
  went out without its ID;
- an attempt refused before the send has neither: a refused admission writes no row (its savepoint
  rolls back) and the gateway raises before sending, so a request that went out anyway carries an ID
  no reservation records, and is reported.

A scripted reply can be `Labelled`: the transport records which request each label answered, and
`attempt_for(label)` is the attempt record of that request, as a red-board scenario names its legs
("529", "stream_cut_after_2_deltas"). `summary()` is the evidence line gateway-budget.md section 7
asks for: `HTTP requests N, reservations N, mismatches N`.

02.01 adds what A6's audit case reads (design section 4.6, I6: no read result reaches the provider before its
audit commits): `CensusTransport(..., stamp=...)` stamps each request when the transport receives it
(`SentRequest.sent_at`, the reference kernel's stamp reads the database's `clock_timestamp()`), and each
`CensusRequest` gives that time (`sent_at`) and the tool results its body carries back to the model
(`tool_results`, each a `RequestToolResult` with the ID of the call it answers).

Pattern from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:FakeLLMServer (L120-217) and
`_message_for` (L381-405), with changes: an in-process httpx transport instead of a loopback HTTP
server, both wires instead of the OpenAI wire alone, only the replies the gateway's tests need (`Text`,
`Cut`, `Error`, `ToolCall`, or an async callable that returns one), and each request's headers kept so
the census reads the attempt ID.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, TypeAlias

import httpx

from agentogami.contracts import Cost, ReservationPurpose, Scope
from agentogami.kernel.budget import MODEL_PURPOSES
from agentogami.kernel.gateway import ATTEMPT_HEADER, NoProgress
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.repositories import ReservationRepository

CensusWire = Literal["anthropic", "openai"]


@dataclass(frozen=True)
class Text:
    """A plain answer and the usage the provider reports for it (Hermes `Text`, L42-53). Streamed, it
    is cut into deltas of `chunk_chars` characters (Hermes `chunk_chars`), with `delay` seconds between
    two deltas (Hermes `delay_per_chunk`; the first delta comes at once): a slow stream, which a
    cancellation can land in (Hermes `StallMidStream`, L94-102, goes silent the same way).

    `no_content=True` is a response with no content at all, as a provider answers when it has nothing to say
    (02.56 round 2): the anthropic wire's `content: []` (a stream with no content block), the openai wire's
    message with a null `content`. The SDK's response has no parts, and it re-asks. `text` is not read (a text
    block with an empty `text` is a part: `Text("")` is that).

    `finish="length"` is an answer the provider cut at its output limit (02.52b: the anthropic wire's
    `max_tokens` stop reason, the openai wire's `length` finish reason); `"stop"`, the default, one that ended.
    P79 / P90: `finish="content_filter"` is a provider that refused the request (the anthropic wire's `refusal` stop reason,
    the openai wire's `content_filter` finish reason); with `no_content=True` the SDK raises `ContentFilterError`."""

    text: str
    input_tokens: int = 100
    output_tokens: int = 20
    chunk_chars: int = 8
    delay: float = 0.0
    no_content: bool = False
    finish: Literal["stop", "length", "content_filter"] = "stop"


@dataclass(frozen=True)
class Cut:
    """A stream cut by the transport: the first `after_deltas` deltas of `text` (in `chunk_chars`
    pieces), then the body fails with `httpx.RemoteProtocolError`, the error httpx raises for a
    connection dropped mid-body. No final usage comes: on the `anthropic` wire only `message_start`'s
    input tokens were reported, on the `openai` wire none. Pattern from Hermes `DropMidStream` (L86-91),
    with changes: a transport error by default, so the client cannot take the cut body for a finished
    one. A stream only: a request that is not streamed fails the test.

    `clean=True` is Hermes's own `DropMidStream`, a clean drop (fake_llm_provider.py L307-313: the
    deltas, then `close_connection` with no finish chunk and no error): the body just ends after the
    deltas, with no closing events, no finish reason and no transport error, so the client sees a
    stream that ended by itself. The SDK's `StreamedResponse` calls it `complete`, and only the missing
    finish reason tells it from a finished one (Hermes `_finish_chat_stream`).

    `after_finish=True` moves the cut to just after the finish reason, before the final usage (the
    `after_deltas` deltas are sent first, then the finish chunk): a provider that finished and then
    closed, or failed, before it reported its usage. On the `openai` wire only, where the usage comes in
    a chunk of its own after the finish chunk; on the `anthropic` wire the usage rides on the events
    before and with the stop reason, so there is nothing to leave out and the transport says so.

    `before_first_event=True` fails the body before it sends a single event (the answer is HTTP 200 and
    the connection drops before the first byte): the SDK's read of the first event, which it makes
    before it hands the stream over, raises httpx's own `RemoteProtocolError` (02.52). `text` and
    `after_deltas` are not read.

    `read_timeout=True` fails the body with httpx's `ReadTimeout` instead, as a stream that stalled after its deltas
    until the client's read timeout ended it (P25, live gate 11: 188 tokens, then 600 s of silence)."""

    text: str
    after_deltas: int
    input_tokens: int = 100
    chunk_chars: int = 8
    clean: bool = False
    after_finish: bool = False
    before_first_event: bool = False
    read_timeout: bool = False


@dataclass(frozen=True)
class Error:
    """An HTTP error response (Hermes `Error`, L71-77): a 4xx or a 5xx with the wire's error body.
    `retry_after` is sent as the `Retry-After` header, as Hermes's fake sends it (L283-285); `code` is
    the body's error code (the anthropic wire's `error.type`, the openai wire's `error.code`)."""

    status: int = 500
    message: str = "scripted failure"
    retry_after: str | None = None
    code: str | None = None
    html: str | None = None
    """When set, the body is this HTML page (`text/html`), not the wire's JSON error body: what a proxy in front of the
    gateway sends with a 502."""


@dataclass(frozen=True)
class InBandError:
    """A stream that answers HTTP 200 and then fails with the provider's own error event: what an Anthropic
    stream sends as `event: error` (`overloaded_error`, `api_error`: its documented mid-stream error) and what
    an OpenAI-compatible router sends as a chunk whose body is `{"error": ...}`, and what anthropic's
    passthrough turns an upstream drop into (reference-app@bc909070 backend/app/services/compat_chat_service.py
    L1375-1401). The SDK client raises it from the body (anthropic: an `APIStatusError` with the stream's status
    200; openai: a bare `APIError`), never as an HTTP error status.

    The first `after_deltas` pieces of `text` (in `chunk_chars` pieces) come first, then the error event, with no
    closing events and no usage; `before_first_event=True` sends the error event alone, as the first event
    (an upstream 4xx or 5xx before any byte). `code` is the wire's error type (the anthropic wire's `error.type`,
    the openai wire's `error.type` and `error.code`)."""

    code: str = "overloaded_error"
    message: str = "Overloaded"
    text: str = ""
    after_deltas: int = 0
    input_tokens: int = 100
    chunk_chars: int = 8
    before_first_event: bool = False


@dataclass(frozen=True)
class ToolCall:
    """An assistant turn that calls the tool `name` with `args` (Hermes `ToolCall`, L54-67): an object,
    sent as JSON, or a raw string, sent as it is (arguments cut mid-JSON). `finish="length"` is a turn the
    provider cut at its output limit inside the call (the anthropic wire's `max_tokens` stop reason, the
    openai wire's `length` finish reason); `"tool_calls"` one that finished. Streamed, the arguments come
    in `chunk_chars` pieces. The anthropic wire sends a non-streamed call's input as an object only.

    The turn can say something first, and call more than one tool (02.52): `text` is said before the
    calls (streamed, in `chunk_chars` pieces), and `also` holds the further calls of the same turn, each
    a `(name, args)` pair, so the turn has parallel calls. The turn's `finish` and usage are the turn's:
    a cut turn is cut once, after its last call."""

    name: str
    args: dict[str, Any] | str = field(default_factory=dict)
    finish: Literal["tool_calls", "length"] = "tool_calls"
    input_tokens: int = 100
    output_tokens: int = 20
    chunk_chars: int = 8
    text: str = ""
    also: tuple[tuple[str, dict[str, Any] | str], ...] = ()
    thinking: str = ""
    """On the anthropic wire, a signed `thinking` block first (its signature `census-sig-<request index>`), as a model
    with thinking on writes one before its calls; empty for none. The openai wire sends no thinking here."""


def _thinking_signature(index: int) -> str:
    """The signature of request `index`'s scripted thinking block (`ToolCall.thinking`)."""
    return f"census-sig-{index}"


@dataclass(frozen=True)
class SentRequest:
    """One HTTP request the transport saw, with its headers (names lower-cased, in order) and the
    timeout the SDK client set on it (httpx's `connect`, `read`, `write` and `pool`, in seconds).

    The headers hold the provider key (`x-api-key`, `authorization`), so they stay out of `repr`: a failing
    assertion or a traceback with locals prints this record, and the census is handed to every client's CI
    (design section 12.5). They are still compared and still read (`header`).

    `sent_at` is when the transport received the request, read by the transport's `stamp` (02.01), and
    ``None`` on a transport given no stamp."""

    method: str
    url: str
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    body: bytes
    timeout: dict[str, float | None] = field(default_factory=dict, compare=False, hash=False)
    sent_at: datetime | None = field(default=None, compare=False, hash=False)

    def header(self, name: str) -> tuple[str, ...]:
        """Every value of the header `name` (any case)."""
        wanted = name.lower()
        return tuple(value for key, value in self.headers if key == wanted)

    @property
    def attempt_ids(self) -> tuple[str, ...]:
        """The attempt IDs the request carries: exactly one on a governed request."""
        return self.header(ATTEMPT_HEADER)

    @property
    def model(self) -> str:
        """The model the request asks for (its body's `model`)."""
        return _requested_model(self.body)


@dataclass(frozen=True)
class Recorded:
    """A streamed answer's body as a real provider sent it, served as it was (HTTP 200, `text/event-stream`): a cassette of
    the event lines only, never a header or a key. For a failure no scripted reply reproduces byte for byte, such as
    anthropic's relayed upstream failure seen live in round 1 (2026-11-16): six `message_start` events with zero usage,
    then `event: error` with `upstream_error`."""

    body: bytes


class VirtualClock:
    """A virtual clock for the gateway's stream progress rule (`agentogami.kernel.gateway.ProgressClock`). Time moves
    only when a `Paced` body waits on it (`sleep`). `within(step, seconds)` awaits `step` with a deadline `seconds` from now:
    a wait inside the step that would reach the deadline moves the clock to the deadline and raises `CancelledError` there,
    where the event loop's `asyncio.timeout` cancels the reading task in production, and `within` turns it into
    `NoProgress`. Each deadline that ended a step is kept in `cuts` (the clock's time then), so a test reads when the
    gateway cut the stream."""

    def __init__(self) -> None:
        self._now = 0.0
        self._deadline: float | None = None
        self._expired = False
        self.cuts: list[float] = []

    def now(self) -> float:
        return self._now

    async def sleep(self, seconds: float) -> None:
        target = self._now + seconds
        if self._deadline is not None and target >= self._deadline:
            self._now = self._deadline
            self._expired = True
            raise asyncio.CancelledError
        self._now = target
        await asyncio.sleep(0)

    async def within(self, step: Awaitable[Any], seconds: float) -> Any:
        outer, self._deadline = self._deadline, self._now + max(seconds, 0.0)
        try:
            return await step
        except asyncio.CancelledError:
            if not self._expired:
                raise
            self._expired = False
            self.cuts.append(self._now)
            raise NoProgress from None
        finally:
            self._deadline = outer


@dataclass(frozen=True)
class Paced:
    """A stream body of raw event frames in the wire's own bytes, each `(wait, frame)`: the body waits `wait` seconds on
    `clock` (a `VirtualClock`), then sends `frame`. A frame can be anything a provider sends: an event, a
    `: keep-alive` comment, an `event: ping`, an empty delta. The body ends after its last frame; a test that wants a
    finished stream sends the closing events itself."""

    frames: tuple[tuple[float, bytes], ...]
    clock: VirtualClock = field(repr=False, compare=False)


EMPTY_STREAM = Recorded(b"")
"""A stream that answers HTTP 200 and whose body ends with no event at all. The SDK's peek at
the first event finds none and raises its own `UnexpectedModelBehavior("Streamed response ended without content or tool
calls")` from the stream's open (pydantic_ai 1.107.1 `models/anthropic.py` L984, `models/openai.py` L1192). A body of only
SSE comments, of only anthropic `ping` events or of only the openai wire's `data: [DONE]` reaches the SDK the same way: the
SDK clients drop those below pydantic_ai's events."""


def keep_alives_only(clock: VirtualClock, seconds: float, *, every: float = 15.0, then: Sequence[bytes] = ()) -> Paced:
    """A stream that answers HTTP 200 and sends only `: keep-alive` comments, one every `every` seconds of `clock` for
    `seconds` in all, BEFORE its first event, then the frames `then` at once (none: the body just ends, an empty stream). Each
    comment restarts a transport read timeout, and none is an SDK event."""
    return Paced(tuple([(every, b": keep-alive\n\n") for _ in range(int(seconds // every))] + [(0.0, frame) for frame in then]),
                 clock)


async def _paced(reply: Paced) -> AsyncIterator[bytes]:
    for wait, frame in reply.frames:
        if wait:
            await reply.clock.sleep(wait)
        yield frame


Scripted: TypeAlias = Text | Cut | Error | ToolCall | InBandError | Recorded | Paced


@dataclass(frozen=True)
class Labelled:
    """A scripted reply with a label (02.56): the transport records that `label` answered the request
    (`CensusTransport.labels`), so the census finds that request's attempt by its label
    (`ModelCensus.attempt_for`), as a red-board scenario names its legs."""

    label: str
    reply: Scripted | Callable[[SentRequest], Awaitable[Scripted]]


Reply: TypeAlias = Scripted | Labelled | Callable[[SentRequest], Awaitable[Scripted]]
"""A scripted reply, or an async callable that sees the request first and returns one, each optionally
`Labelled`."""


def attempt_mismatches(sent: Sequence[Sequence[str]], attempt_ids: Iterable[str]) -> list[str]:
    """The census's matching (design section 12.5 L1295): `sent` holds, for each request in order, the
    attempt IDs it carried; `attempt_ids` are the reservations' attempt IDs. Each request must carry
    exactly one, recorded by a reservation and by no earlier request; each reservation must have a
    request. Mismatches in words; an empty list is clean."""
    reserved = list(attempt_ids)
    known = set(reserved)
    claimed: set[str] = set()
    mismatches: list[str] = []
    for index, carried in enumerate(sent):
        if len(carried) != 1:
            mismatches.append(f"request {index} carries {len(carried)} attempt IDs, not one")
            continue
        [attempt] = carried
        if attempt not in known:
            mismatches.append(f"request {index} carries attempt {attempt}, which no reservation records")
        elif attempt in claimed:
            mismatches.append(f"request {index} repeats attempt {attempt}: a second request on one reservation")
        claimed.add(attempt)
    mismatches += [f"reservation {attempt} has no request" for attempt in reserved if attempt not in claimed]
    return mismatches


class CensusTransport(httpx.AsyncBaseTransport):
    """Serves `replies` in order on `wire` and records every request (see the module docstring).

    When the scripted replies run out, the request is recorded and the transport raises
    `AssertionError("census exhausted: ...")`. A test never sees that error as it is: the SDK client
    (`max_retries=0`) turns any exception from its transport into its `APIConnectionError("Connection
    error.")`, and pydantic_ai's model into `ModelAPIError("Connection error.")`. The gateway types that
    as a transport failure, `Transient(timeout)` (no HTTP status), and retries it as a new attempt (02.52):
    a run on a one-model chain fails with `Transient(timeout): '<model>' gave no HTTP status` after three
    exhausted requests, and the `AssertionError` sits three `__cause__` links down. An A1 or A6 author who
    sees that from a census run should look for `census exhausted:` in that chain, and at `requests`,
    whose last entries are the requests that found no reply.

    `stamp` (02.01), when given, is awaited once per request, after its body is read and before it is
    recorded or answered; what it returns is the request's `sent_at`."""

    def __init__(
        self, wire: CensusWire, replies: Iterable[Reply], *, stamp: Callable[[], Awaitable[datetime]] | None = None
    ) -> None:
        if wire not in ("anthropic", "openai"):
            raise ValueError(f"the census transport speaks the anthropic and openai wires, not {wire!r}")
        self.wire = wire
        self.requests: list[SentRequest] = []
        self.labels: dict[int, str] = {}  # request index -> the label of the `Labelled` reply that answered it
        self._replies: deque[Reply] = deque(replies)
        self._stamp = stamp

    def check(self, attempt_ids: Iterable[str]) -> list[str]:
        """Each recorded request matched to exactly one reservation by attempt ID (`attempt_mismatches`)."""
        return attempt_mismatches([request.attempt_ids for request in self.requests], attempt_ids)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        sent = SentRequest(
            method=request.method,
            url=str(request.url),
            headers=tuple((key.decode("latin-1").lower(), value.decode("latin-1")) for key, value in request.headers.raw),
            body=body,
            timeout=dict(request.extensions.get("timeout") or {}),
            sent_at=None if self._stamp is None else await self._stamp(),
        )
        self.requests.append(sent)
        if not self._replies:
            raise AssertionError(
                f"census exhausted: the transport has no scripted reply for request {len(self.requests) - 1}"
            )
        reply = self._replies.popleft()
        index = len(self.requests) - 1
        if isinstance(reply, Labelled):
            self.labels[index] = reply.label
            reply = reply.reply
        scripted = reply if isinstance(reply, (Text, Cut, Error, ToolCall, InBandError, Recorded, Paced)) else await reply(sent)
        model = _requested_model(body)
        if isinstance(scripted, Paced):
            if not _asks_for_a_stream(body):
                raise AssertionError(f"census: a Paced reply is a stream body, and request {index} is not streamed")
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_paced(scripted), request=request)
        if isinstance(scripted, Recorded):
            if not _asks_for_a_stream(body):
                raise AssertionError(f"census: a Recorded reply is a stream body, and request {index} is not streamed")
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=scripted.body, request=request)
        if isinstance(scripted, Error):
            headers = {"retry-after": scripted.retry_after} if scripted.retry_after is not None else {}
            if scripted.html is not None:
                return httpx.Response(scripted.status, text=scripted.html,
                                      headers={**headers, "content-type": "text/html; charset=utf-8"}, request=request)
            return httpx.Response(scripted.status, json=_error(self.wire, scripted), headers=headers or None, request=request)
        if isinstance(scripted, ToolCall):
            if _asks_for_a_stream(body):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=_tool_call_stream(self.wire, scripted, model, index),
                    request=request,
                )
            return httpx.Response(200, json=_tool_call_message(self.wire, scripted, model, index), request=request)
        if _asks_for_a_stream(body):
            if isinstance(scripted, Cut) and scripted.after_finish and self.wire != "openai":
                raise AssertionError(
                    f"census: Cut(after_finish=True) is for the openai wire, where the usage comes after the "
                    f"finish reason; request {index} is on the {self.wire} wire"
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_stream(self.wire, scripted, model, index),
                request=request,
            )
        if isinstance(scripted, (Cut, InBandError)):
            raise AssertionError(
                f"census: a {type(scripted).__name__} reply scripts a stream, and request {index} is not streamed"
            )
        return httpx.Response(200, json=_message(self.wire, scripted, model, index), request=request)


@dataclass(frozen=True)
class CensusRequest:
    """One HTTP request the census transport received (`sent`), and the label of the reply that answered
    it, if it was `Labelled`."""

    sent: SentRequest
    label: str | None = None

    @property
    def attempt_ids(self) -> tuple[str, ...]:
        """Every attempt ID the request carries: exactly one on a governed request."""
        return self.sent.attempt_ids

    @property
    def attempt_id(self) -> str | None:
        """The request's attempt ID; `None` when it carries none or more than one (a mismatch)."""
        ids = self.sent.attempt_ids
        return ids[0] if len(ids) == 1 else None

    @property
    def model(self) -> str:
        """The model the request asks for."""
        return self.sent.model

    @property
    def sent_at(self) -> datetime:
        """When the transport received the request (`SentRequest.sent_at`). `ValueError` when its transport was
        given no `stamp`: the census has no time to compare, and never makes one up."""
        if self.sent.sent_at is None:
            raise ValueError("the request has no sent_at: its census transport was given no stamp")
        return self.sent.sent_at

    @property
    def tool_results(self) -> tuple[RequestToolResult, ...]:
        """The tool results the request carries back to the model, in its body's order: the whole history the
        request sends, not only the newest results (`_tool_results`)."""
        return _tool_results(self.sent.body)


@dataclass(frozen=True)
class RequestToolResult:
    """A tool result a request carries back to the model (02.01): the ID of the call it answers, as the body
    names it."""

    tool_call_id: str


def _tool_results(body: bytes) -> tuple[RequestToolResult, ...]:
    """The tool results of a request body on either wire: each anthropic `tool_result` content block (its
    `tool_use_id`) and each openai `tool` message (its `tool_call_id`). A body that is not a JSON object with a
    `messages` list raises `ValueError`: the census cannot say what it carried, so it does not say "nothing"."""
    payload = json.loads(body)
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list):
        raise ValueError("the request body has no messages list, so its tool results cannot be read")
    found: list[RequestToolResult] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "tool" and isinstance(message.get("tool_call_id"), str):
            found.append(RequestToolResult(message["tool_call_id"]))
        content = message.get("content")
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                found.append(RequestToolResult(block["tool_use_id"]))
    return tuple(found)


@dataclass(frozen=True)
class CensusAttempt:
    """One model attempt as its record holds it (a `reservations` row of a model purpose): the bound
    admission `reserved`, what is `held` now, and the `actual` cost once settled (`None` while the whole
    bound is held: unknown usage)."""

    attempt_id: str
    purpose: ReservationPurpose
    model: str | None
    reserved: Cost
    held: Cost
    actual: Cost | None


@dataclass(frozen=True)
class ModelCensus:
    """A run's model census (A1; design section 12.5 L1295, section 13.2 L1364): the HTTP requests the
    transport received, in order, and the run's model attempts, in the order they were admitted."""

    http_requests: list[CensusRequest]
    attempts: list[CensusAttempt]

    def mismatches(self) -> list[str]:
        """The requests and attempts matched one to one by attempt ID (`attempt_mismatches`), in words;
        equal totals do not count. An empty list is clean."""
        return attempt_mismatches(
            [request.attempt_ids for request in self.http_requests], [attempt.attempt_id for attempt in self.attempts]
        )

    def attempt_for(self, label: str) -> CensusAttempt:
        """The attempt record of the one request the reply labelled `label` answered. `LookupError` when no
        request, or more than one, was answered by it, or when that request matches no attempt record."""
        answered = [request for request in self.http_requests if request.label == label]
        if len(answered) != 1:
            raise LookupError(f"{len(answered)} requests were answered by the reply labelled {label!r}, not one")
        [request] = answered
        found = [attempt for attempt in self.attempts if attempt.attempt_id == request.attempt_id]
        if not found:
            raise LookupError(
                f"the request answered by {label!r} carries {list(request.attempt_ids)}, which no attempt records"
            )
        return found[0]

    def summary(self) -> str:
        """The evidence line, as counts with their denominators (gateway-budget.md section 7)."""
        return (
            f"HTTP requests {len(self.http_requests)}, reservations {len(self.attempts)}, "
            f"mismatches {len(self.mismatches())}"
        )


async def model_census(
    units: SqlUnitOfWorkFactory, scope: Scope, run_id: str, transport: CensusTransport
) -> ModelCensus:
    """The census of run `run_id`: every request `transport` received, against the run's reservations of a
    model purpose (`MODEL_PURPOSES`: a paid tool's or a child's allowance holds money but sends no request),
    read through state's `ReservationRepository` in a unit of work of `scope` that only reads.

    The transport is the run's own: a request another run sent on it carries an attempt ID that no
    reservation of this run records, and is reported as such."""
    async with units(scope) as uow:
        reservations = await ReservationRepository(uow.session, uow.scope).list_for_run(run_id)
    attempts = [
        CensusAttempt(
            attempt_id=reservation.attempt_id,
            purpose=reservation.purpose,
            model=reservation.model,
            reserved=reservation.bound,
            held=reservation.held,
            actual=reservation.actual,
        )
        for reservation in reservations
        if reservation.purpose in MODEL_PURPOSES
    ]
    requests = [CensusRequest(sent, transport.labels.get(index)) for index, sent in enumerate(transport.requests)]
    return ModelCensus(requests, attempts)


def _requested_model(body: bytes) -> str:
    try:
        model = json.loads(body).get("model")
    except (ValueError, AttributeError):
        return "unknown"
    return model if isinstance(model, str) else "unknown"


def _asks_for_a_stream(body: bytes) -> bool:
    """Whether the request body asks for a stream (`"stream": true`; Hermes reads `body.get("stream")`,
    L277)."""
    try:
        return json.loads(body).get("stream") is True
    except (ValueError, AttributeError):
        return False


_DROPPED = "peer closed connection without sending complete message body (incomplete chunked read)"
"""What httpx says when the server closes the connection in the middle of a body (a `Cut`)."""


async def _stream(wire: CensusWire, reply: Text | Cut | InBandError, model: str, index: int) -> AsyncIterator[bytes]:
    """The wire's `text/event-stream` body for `reply`: the opening events, a delta per piece of the
    text, then the closing events with the final usage, or the transport error a `Cut` scripts.

    Ported from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:_handler_for.Handler._respond
    (the streamed branch, L327-353, and the `DropMidStream` branch, L307-313), with changes: an async
    body instead of socket writes (and `asyncio.sleep` for `time.sleep`), the anthropic wire's events as
    well, the usage in a chunk of its own after the finish reason on the openai wire (as the SDK asks
    with `stream_options.include_usage`), and a `Cut` that fails the body instead of closing it (unless
    `clean`, which closes it as Hermes does; `after_finish` sends the finish chunk first)."""
    if isinstance(reply, Cut) and reply.before_first_event:
        raise httpx.RemoteProtocolError(_DROPPED)  # HTTP 200 sent, and the body fails at its first read
    if isinstance(reply, InBandError) and reply.before_first_event:
        yield _in_band_error(wire, reply)  # HTTP 200 sent, and the first event is the provider's error
        return
    pieces = [] if _no_content(reply) else _pieces(reply.text, reply.chunk_chars)
    if isinstance(reply, (Cut, InBandError)):
        pieces = pieces[: reply.after_deltas]
    delay = reply.delay if isinstance(reply, Text) else 0.0
    for event in _opening(wire, reply, model, index):
        yield event
    for number, piece in enumerate(pieces):
        if number and delay:
            await asyncio.sleep(delay)
        yield _delta(wire, piece, model, index)
    if isinstance(reply, Cut):
        if reply.after_finish:
            yield _sse(_chunk({}, "stop", model, index))  # the finish reason, but not the usage chunk
        if reply.clean:
            return  # Hermes `DropMidStream`: the body just ends, no closing events and no error
        if reply.read_timeout:
            raise httpx.ReadTimeout('timed out')
        raise httpx.RemoteProtocolError(_DROPPED)
    if isinstance(reply, InBandError):
        yield _in_band_error(wire, reply)  # the error event, and the body ends: no closing events, no usage
        return
    for event in _closing(wire, reply, model, index):
        yield event


def _in_band_error(wire: CensusWire, reply: InBandError) -> bytes:
    """The wire's own error event inside a stream: the anthropic wire's `event: error`, the openai wire's chunk whose
    body is `{"error": ...}` (the SDK raises a bare `APIError` from it, with that error object as its body)."""
    if wire == "anthropic":
        return _event("error", {"type": "error", "error": {"type": reply.code, "message": reply.message}})
    return _sse({"error": {"message": reply.message, "type": reply.code, "code": reply.code}})


def _no_content(reply: Text | Cut) -> bool:
    """Whether `reply` is a response with no content (`Text(no_content=True)`)."""
    return isinstance(reply, Text) and reply.no_content


def _opening(wire: CensusWire, reply: Text | Cut | InBandError, model: str, index: int) -> list[bytes]:
    if wire == "anthropic":
        start = _event("message_start", {"type": "message_start", "message": {
            "id": f"msg_census_{index}", "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": reply.input_tokens, "output_tokens": 1},
        }})
        if _no_content(reply):
            return [start]
        return [start, _event("content_block_start", {"type": "content_block_start", "index": 0,
                                                      "content_block": {"type": "text", "text": ""}})]
    return [_sse(_chunk({"role": "assistant", "content": ""}, None, model, index))]


def _delta(wire: CensusWire, piece: str, model: str, index: int) -> bytes:
    if wire == "anthropic":
        return _event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                               "delta": {"type": "text_delta", "text": piece}})
    return _sse(_chunk({"content": piece}, None, model, index))


def _closing(wire: CensusWire, reply: Text, model: str, index: int) -> list[bytes]:
    if wire == "anthropic":
        stop = [] if reply.no_content else [_event("content_block_stop", {"type": "content_block_stop", "index": 0})]
        return [
            *stop,
            _event("message_delta", {"type": "message_delta",
                                     "delta": {"stop_reason": _anthropic_stop(reply), "stop_sequence": None},
                                     "usage": {"output_tokens": reply.output_tokens}}),
            _event("message_stop", {"type": "message_stop"}),
        ]
    usage = {
        "id": f"chatcmpl-census-{index}", "object": "chat.completion.chunk", "created": 0, "model": model,
        "choices": [],
        "usage": {
            "prompt_tokens": reply.input_tokens,
            "completion_tokens": reply.output_tokens,
            "total_tokens": reply.input_tokens + reply.output_tokens,
        },
    }
    return [_sse(_chunk({}, reply.finish, model, index)), _sse(usage), b"data: [DONE]\n\n"]


def _anthropic_stop(reply: Text) -> str:
    """The anthropic wire's stop reason for a plain answer: `max_tokens` when it was cut at the output limit."""
    return {"length": "max_tokens", "content_filter": "refusal"}.get(reply.finish, "end_turn")


def _event(name: str, payload: dict[str, Any]) -> bytes:
    """One server-sent event with its name: the anthropic client reads the event's type from it."""
    return f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode()


# Ported from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:_handler_for.Handler._sse
# (L362-364), with the bytes returned instead of written to the socket.
def _sse(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


# Ported from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:_pieces (L369-371).
def _pieces(text: str, size: int) -> list[str]:
    size = max(1, size)
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


# Ported from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:_chunk (L374-378), with the
# requested model, the request's own ID and a fixed `created` so a run is reproducible.
def _chunk(delta: dict[str, Any], finish: str | None, model: str, index: int) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-census-{index}", "object": "chat.completion.chunk", "created": 0,
        "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _message(wire: CensusWire, reply: Text, model: str, index: int) -> dict[str, Any]:
    """The wire's response body for a plain answer, with the usage the provider reports."""
    if wire == "anthropic":
        return {
            "id": f"msg_census_{index}",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [] if reply.no_content else [{"type": "text", "text": reply.text}],
            "stop_reason": _anthropic_stop(reply),
            "stop_sequence": None,
            "usage": {"input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens},
        }
    # Ported from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:_message_for (Text branch) and
    # the non-streamed body of `_respond` (L319-326), with a fixed `created` so a run is reproducible.
    return {
        "id": f"chatcmpl-census-{index}",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": None if reply.no_content else reply.text},
            "finish_reason": reply.finish,
        }],
        "usage": {
            "prompt_tokens": reply.input_tokens,
            "completion_tokens": reply.output_tokens,
            "total_tokens": reply.input_tokens + reply.output_tokens,
        },
    }


def _error(wire: CensusWire, reply: Error) -> dict[str, Any]:
    if wire == "anthropic":
        return {"type": "error", "error": {"type": reply.code or "api_error", "message": reply.message}}
    # Hermes `_respond`'s error body (L282-285), with the code when one is scripted.
    error: dict[str, Any] = {"message": reply.message, "type": "server_error"}
    if reply.code is not None:
        error["code"] = reply.code
    return {"error": error}


def _tool_call_id(index: int, number: int = 0) -> str:
    """The ID of the `number`-th call of request `index`'s turn (the first keeps the plain ID)."""
    return f"toolu_census_{index}" if number == 0 else f"toolu_census_{index}_{number}"


def _arguments(args: dict[str, Any] | str) -> str:
    return args if isinstance(args, str) else json.dumps(args)


def _calls(call: ToolCall) -> list[tuple[str, dict[str, Any] | str]]:
    """The turn's calls in order, each a `(name, args)` pair: the call itself, then `also`."""
    return [(call.name, call.args), *call.also]


def _tool_call_message(wire: CensusWire, call: ToolCall, model: str, index: int) -> dict[str, Any]:
    """The wire's response body for a tool call, finished or cut at the output limit.

    Pattern from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:_message_for (L381-405, the
    tool-call branch: `tool_calls` with a function name and JSON arguments, finish reason `tool_calls`),
    with the anthropic wire's `tool_use` block beside it (as tests/kernel/compose/compose_harness.py's
    `ToolCallCensus` writes it) and the `length` and `max_tokens` stops."""
    calls = _calls(call)
    if wire == "anthropic":
        if any(isinstance(args, str) for _name, args in calls):
            raise AssertionError(
                f"census: the anthropic wire sends a non-streamed call's input as an object; request {index} "
                "scripts a raw string (stream the request instead)"
            )
        blocks: list[dict[str, Any]] = ([{"type": "thinking", "thinking": call.thinking,
                                          "signature": _thinking_signature(index)}] if call.thinking else [])
        blocks += [{"type": "text", "text": call.text}] if call.text else []
        blocks += [
            {"type": "tool_use", "id": _tool_call_id(index, number), "name": name, "input": args}
            for number, (name, args) in enumerate(calls)
        ]
        return {
            "id": f"msg_census_{index}", "type": "message", "role": "assistant", "model": model,
            "content": blocks,
            "stop_reason": "tool_use" if call.finish == "tool_calls" else "max_tokens",
            "stop_sequence": None,
            "usage": {"input_tokens": call.input_tokens, "output_tokens": call.output_tokens},
        }
    return {
        "id": f"chatcmpl-census-{index}", "object": "chat.completion", "created": 0, "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": call.text or None, "tool_calls": [
                {"id": _tool_call_id(index, number), "type": "function",
                 "function": {"name": name, "arguments": _arguments(args)}}
                for number, (name, args) in enumerate(calls)
            ]},
            "finish_reason": call.finish,
        }],
        "usage": {
            "prompt_tokens": call.input_tokens,
            "completion_tokens": call.output_tokens,
            "total_tokens": call.input_tokens + call.output_tokens,
        },
    }


async def _tool_call_stream(wire: CensusWire, call: ToolCall, model: str, index: int) -> AsyncIterator[bytes]:
    """The wire's `text/event-stream` body for a tool call: the turn's text first when it has one, then
    each call's arguments in `chunk_chars` pieces, then the stop (finished, or cut at the output limit)
    with the final usage. On the anthropic wire, a `text` block, then a `tool_use` block per call whose
    `input_json_delta`s carry the arguments; on the openai wire, content chunks, then `tool_calls`
    chunks (the first of each call names it), then the finish chunk and the usage chunk. Same
    provenance as `_stream`."""
    calls = _calls(call)
    if wire == "anthropic":
        yield _event("message_start", {"type": "message_start", "message": {
            "id": f"msg_census_{index}", "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": call.input_tokens, "output_tokens": 1},
        }})
        block = 0
        if call.thinking:
            yield _event("content_block_start", {"type": "content_block_start", "index": block,
                                                  "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
            for piece in _pieces(call.thinking, call.chunk_chars):
                yield _event("content_block_delta", {"type": "content_block_delta", "index": block,
                                                      "delta": {"type": "thinking_delta", "thinking": piece}})
            yield _event("content_block_delta", {"type": "content_block_delta", "index": block,
                                                  "delta": {"type": "signature_delta", "signature": _thinking_signature(index)}})
            yield _event("content_block_stop", {"type": "content_block_stop", "index": block})
            block += 1
        if call.text:
            yield _event("content_block_start", {"type": "content_block_start", "index": block,
                                                  "content_block": {"type": "text", "text": ""}})
            for piece in _pieces(call.text, call.chunk_chars):
                yield _event("content_block_delta", {"type": "content_block_delta", "index": block,
                                                      "delta": {"type": "text_delta", "text": piece}})
            yield _event("content_block_stop", {"type": "content_block_stop", "index": block})
            block += 1
        for number, (name, args) in enumerate(calls):
            yield _event("content_block_start", {"type": "content_block_start", "index": block, "content_block": {
                "type": "tool_use", "id": _tool_call_id(index, number), "name": name, "input": {},
            }})
            for piece in _pieces(_arguments(args), call.chunk_chars):
                yield _event("content_block_delta", {"type": "content_block_delta", "index": block,
                                                      "delta": {"type": "input_json_delta", "partial_json": piece}})
            yield _event("content_block_stop", {"type": "content_block_stop", "index": block})
            block += 1
        yield _event("message_delta", {"type": "message_delta", "delta": {
            "stop_reason": "tool_use" if call.finish == "tool_calls" else "max_tokens", "stop_sequence": None,
        }, "usage": {"output_tokens": call.output_tokens}})
        yield _event("message_stop", {"type": "message_stop"})
        return
    if call.text:
        yield _sse(_chunk({"role": "assistant", "content": ""}, None, model, index))
        for piece in _pieces(call.text, call.chunk_chars):
            yield _sse(_chunk({"content": piece}, None, model, index))
    for number, (name, args) in enumerate(calls):
        start: dict[str, Any] = {"tool_calls": [{
            "index": number, "id": _tool_call_id(index, number), "type": "function",
            "function": {"name": name, "arguments": ""},
        }]}
        if number == 0 and not call.text:
            start = {"role": "assistant", "content": None, **start}
        yield _sse(_chunk(start, None, model, index))
        for piece in _pieces(_arguments(args), call.chunk_chars):
            yield _sse(_chunk({"tool_calls": [{"index": number, "function": {"arguments": piece}}]}, None, model, index))
    yield _sse(_chunk({}, call.finish, model, index))
    yield _sse({
        "id": f"chatcmpl-census-{index}", "object": "chat.completion.chunk", "created": 0, "model": model,
        "choices": [],
        "usage": {
            "prompt_tokens": call.input_tokens,
            "completion_tokens": call.output_tokens,
            "total_tokens": call.input_tokens + call.output_tokens,
        },
    })
    yield b"data: [DONE]\n\n"

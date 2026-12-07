"""T02.43: the SSE events route (work item 02.43; runtime-hosts.md section 4, the routes table and "Auth";
state-events.md section 4 "Rules" (the SSE frame) and section 9 "SSE resume"; design section 7.8 L751-760, section 14
#9; row 3).

The app is driven in-process by `Viewer`, an ASGI client of the test's own: `httpx.ASGITransport` reads the whole
response before it returns, so it can neither read a stream as it comes nor leave one. The scope says ASGI
`spec_version` 2.3, as uvicorn's does, so Starlette's `StreamingResponse` listens for the client's disconnect as it
does under the host. The kernel is `open_kernel`'s on a migrated schema (test_api.py's client, token table and
fixtures), the model a transport the test owns. Only the host-stop test listens, on loopback, through `serve`.

T02.43's names:

- `test_sse_query_token_only_on_events_route`: `?access_token=` opens the events route (an `EventSource` cannot set
  a header), with the SSE headers; on a JSON route it is 401 (the refusal half is 02.42b's
  `test_query_access_token_refused_on_these_routes`); an unknown one is 401 and a header comes first.
- `test_sse_disconnect_leaves_run_running` (section 14 #9): a viewer leaves while the run executes; its relay ends,
  the run goes on to `completed`, and a reconnect from its last `id:` gets the rest.

Our own:

- `test_sse_reconnect_replays_after_last_event_id`: `Last-Event-ID`, `?after_seq`, the header first, a malformed
  cursor replays from the start (row 3), and a finished run's stream ends with `: stream closed`.
- `test_sse_reconnect_rechecks_the_token`: a token taken out of the table is 401 on the next reconnect.
- `test_sse_other_tenants_run_is_404`: another tenant's run, and another subject's without the operator scope, are
  the 404 of a run that does not exist, before any byte; the operator of the tenant reads it.
- `test_sse_deltas_have_no_id_and_interleave_with_events`: one body, events with `id:`, deltas without; a reconnect
  from the last `id:` replays no delta.
- `test_sse_subscribes_to_deltas_before_reading_the_cursor`: a delta published between the replay's read and the
  live tail (a seam in the cursor stream) reaches the viewer.
- `test_sse_deltas_follow_the_run_across_its_segments`: the following subscription stays attached across each
  segment's `DeltaChannel.end`, so the next segment's deltas arrive.
- `test_sse_store_down_at_connect_is_503`: 503 before any byte; the store down mid-stream ends the body without
  `: stream closed`, with a warning and no traceback.
- `test_sse_body_stays_open_for_a_late_operation_outcome`: the body stays open while the cursor stream does (02.21's
  `test_stream_stays_open_for_late_outcome_after_cancel`, here through the route).
- `test_sse_stream_ends_on_host_stop`: `serve`'s stop ends an open stream at once, without `: stream closed`, and
  the run it shows still completes in the worker's drain.
- `test_sse_merged_body_keeps_alive_and_closes_with_the_cursor_stream`: `sse_frames` with a delta feed and a stop,
  without a database.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from pydantic_ai.messages import PartDeltaEvent, PartEndEvent, TextPart, TextPartDelta
from sqlalchemy import text
from test_api import (  # noqa: F401  # `api_db` and `no_network` are this module's fixtures too
    ALICE,
    ALICE_TOKEN,
    BOB,
    BOB_TOKEN,
    CAROL,
    CAROL_TOKEN,
    OPS,
    PLANTED,
    Api,
    api_client,
    api_db,
    bearer,
    fetch,
    no_network,
    on_the_host,
    start,
    token_values,
)
from wiring_harness import key_secrets, new_id, settings_for

from agentogami.contracts import Event, EventDraft, EventType, Principal, RunStatus, Scope, StaleGeneration
from agentogami.hosts.__main__ import serve
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import Authenticator, authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import Kernel, kernel_factory, open_kernel
from agentogami.kernel.events import wake
from agentogami.kernel.events.deltas import Delta
from agentogami.kernel.runtime.execution import StreamDeltas
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.events.sse import CLOSED, KEEPALIVE, head, sse_frames
from agentogami.kernel.events.stream import EventStream
from agentogami.testing.census.models import CensusTransport, Scripted, SentRequest, Text
from agentogami.testing.db import PgSchema, run_async
from agentogami.testing.faults import PgOutage

postgres = pytest.mark.postgres

WITHIN = 20.0  # every wait's bound: a test fails, never hangs
QUICK = 0.05  # the cursor stream's poll, where a test replaces it


# --- the viewer: an in-process SSE client ------------------------------------------------------------------


def parse(body: bytes) -> list[tuple[Any, ...]]:
    """The body's frames in order: ``("comment", text)``, ``("retry", ms)``, ``("event", id, type, data)`` for a
    frame with an `id:`, and ``("delta", type, data)`` for one without."""
    frames: list[tuple[Any, ...]] = []
    for block in body.decode("utf-8").split("\n\n"):
        if not block:
            continue
        fields: dict[str, str] = {}
        for line in block.split("\n"):
            name, _, value = line.partition(": ")  # a comment's name is ""
            fields[name] = value
        if "" in fields:
            frames.append(("comment", fields[""]))
        elif "retry" in fields:
            frames.append(("retry", fields["retry"]))
        elif "id" in fields:
            frames.append(("event", int(fields["id"]), fields.get("event"), json.loads(fields["data"])))
        else:
            frames.append(("delta", fields.get("event"), json.loads(fields["data"])))
    return frames


def events_of(frames: list[tuple[Any, ...]]) -> list[tuple[int, str]]:
    return [(frame[1], frame[2]) for frame in frames if frame[0] == "event"]


def deltas_of(frames: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    return [frame for frame in frames if frame[0] == "delta"]


class Viewer:
    """One GET of the app, in-process, read as it is sent: the status and headers once the response starts, the
    body's bytes as they come, `complete` once the app sends the body's last chunk. `leave()` disconnects, as a
    browser tab that closes: the app's next `receive` is `http.disconnect`."""

    def __init__(self, app: Any, path: str, headers: dict[str, str], params: dict[str, str] | None = None) -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.body = b""
        self.complete = False
        self._changed = asyncio.Event()
        self._leaving = asyncio.Event()
        self._asked = False
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},  # uvicorn's (h11 and httptools alike)
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": urlencode(params or {}).encode(),
            "headers": [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers.items()],
            "client": ("127.0.0.1", 50000),
            "server": ("agentogami.test", 80),
        }
        self.task = asyncio.ensure_future(app(scope, self._receive, self._send))

    async def _receive(self) -> dict[str, Any]:
        if not self._asked:
            self._asked = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self._leaving.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {name.decode("latin-1"): value.decode("latin-1") for name, value in message["headers"]}
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")
            self.complete = not message.get("more_body", False)
        self._changed.set()

    @property
    def frames(self) -> list[tuple[Any, ...]]:
        """The body's frames (`parse`); an answer that is not a stream fails the test with its status and body."""
        if self.status is not None and not (self.status == 200 and self.headers.get("content-type", "").startswith(
            "text/event-stream"
        )):
            raise AssertionError(f"not an event stream: {self.status} {self.body[:200]!r}")
        return parse(self.body)

    async def until(self, condition: Callable[[Viewer], bool], what: str, within: float = WITHIN) -> None:
        """Wait until `condition(self)` holds, as the body grows; fail after `within` seconds or if the app ended
        first."""
        deadline = time.monotonic() + within
        while not condition(self):
            if self.task.done():
                self.task.result()  # the app's own error, if any
                raise AssertionError(f"the response ended before {what}: {self.frames}")
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError(f"not {what} within {within}s: {self.frames}")
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), left)
            except asyncio.TimeoutError:
                pass

    async def ended(self) -> None:
        """The app sent the whole response and its call returned."""
        done, _ = await asyncio.wait({self.task}, timeout=WITHIN)
        if not done:
            raise AssertionError(f"the response did not end within {WITHIN}s: {self.status} {self.body[-300:]!r}")
        self.task.result()
        assert self.complete, "the app returned without the body's last chunk"

    async def answer(self) -> tuple[int | None, bytes]:
        """The status and the body of a refusal, which is sent whole; a stream that opened instead is left, and its
        status and first bytes are the answer."""
        await self.until(lambda v: v.complete or (v.status is not None and bool(v.body)), "an answer")
        if not self.complete:
            await self.leave()
        return self.status, self.body

    async def leave(self) -> None:
        self._leaving.set()
        await asyncio.wait_for(self.task, WITHIN)


def has_event(type_: str) -> Callable[[Viewer], bool]:
    return lambda viewer: any(kind == type_ for _, kind in events_of(viewer.frames))


async def until(condition: Callable[[], bool], what: str, within: float = WITHIN) -> None:
    """Poll `condition` every 5 ms; fail after `within` seconds."""
    deadline = time.monotonic() + within
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"not {what} within {within}s")
        await asyncio.sleep(0.005)


# --- the app on a kernel ------------------------------------------------------------------------------------


class Revocable:
    """The token table the app reads, which a test changes between two connects: `table` is read at each request."""

    def __init__(self, table: Authenticator) -> None:
        self.table = table

    def authenticate(self, request: Any, *, allow_query_token: bool = False) -> Principal:
        return self.table.authenticate(request, allow_query_token=allow_query_token)


@dataclass
class Watch(Api):
    """test_api.py's `Api`, and the app itself (`view` streams from it) and its token table."""

    app: Any = None
    tokens: Revocable | None = None

    def view(self, run_id: str, who: dict[str, str] | None = None, *, last_event_id: str | None = None,
             **params: str) -> Viewer:
        headers = dict(who or {})
        if last_event_id is not None:
            headers["Last-Event-ID"] = last_event_id
        return Viewer(self.app, f"/api/runs/{run_id}/events", headers, params)


@asynccontextmanager
async def watching(
    settings: HostSettings,
    root: Path,
    *,
    model: httpx.AsyncBaseTransport | None = None,
    events: Callable[[Kernel], EventStream] | None = None,
) -> AsyncIterator[Watch]:
    """test_api.py's `serving`, with the app kept for `Viewer`, a token table the test can change, and the kernel's
    cursor stream replaced by `events(kernel)` when given (a shorter poll, a seam, spec 03's `open_operations`)."""
    transport = model if model is not None else CensusTransport("anthropic", [])
    secrets = key_secrets(**token_values())
    async with httpx.AsyncClient(transport=transport) as http, bootstrap(settings, secrets=secrets) as host:
        async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
            if events is not None:
                kernel = replace(kernel, events=events(kernel))
            tokens = Revocable(await authenticator_for(kernel))
            app = create_app(kernel, tokens)  # type: ignore[arg-type]  # `Revocable` authenticates as the table does
            in_process = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=in_process, base_url="http://agentogami.test") as client:
                yield Watch(client, kernel, host, app, tokens)


async def executing(watch: Watch, run_id: str) -> asyncio.Task[Any]:
    """The run claimed and executed in a task of its own, as the worker does."""
    [lease] = await watch.kernel.runtime.claim(new_id("worker"), 1)
    assert lease.run_id == run_id
    return asyncio.get_running_loop().create_task(watch.kernel.runtime.execute(lease))


async def outbox(watch: Watch, run_id: str) -> list[tuple[int, str]]:
    rows = await fetch(watch.host, "SELECT seq, type FROM outbox_events WHERE run_id = :r ORDER BY seq", r=run_id)
    return [(row["seq"], row["type"]) for row in rows]


def gate() -> tuple[asyncio.Event, asyncio.Event, Callable[[SentRequest], Any]]:
    """A model reply that waits: `reached` is set when the run's model request arrives, and it answers once
    `release` is set."""
    reached, release = asyncio.Event(), asyncio.Event()

    async def reply(sent: SentRequest) -> Scripted:
        reached.set()
        await release.wait()
        return Text("It has 2 words.")

    return reached, release, reply


OPENED = [("comment", "open"), ("retry", "1000")]


# --- T02.43 -------------------------------------------------------------------------------------------------


@postgres
def test_sse_query_token_only_on_events_route(api_db: PgSchema, tmp_path: Path) -> None:
    """`?access_token=` is read on the events route only (runtime-hosts.md "Auth": a browser's `EventSource` cannot
    set a header): alice's token on the query string opens her run's stream, `text/event-stream` with no cache and no
    proxy buffering (reference `chat.py:_SSE_HEADERS`, Hermes `_sse_headers`), the head, then the run's event. The same
    token on the query string of the run's JSON route is 401 (the refusal half: 02.42b's
    `test_query_access_token_refused_on_these_routes`). On the events route an unknown query token is 401 before any
    byte, a header comes first (an unknown header token beside alice's query token is 401), and the query token's
    principal is scoped as a header's is (bob's on alice's run is 404)."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict[str, Any]:
        async with watching(settings, root) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            opened = watch.view(run_id, access_token=ALICE_TOKEN)
            await opened.until(has_event("run.admitted"), "alice's run's first event")
            await opened.leave()
            refused = [watch.view(run_id, who, access_token=token)
                       for who, token in [({}, PLANTED), (bearer(PLANTED), ALICE_TOKEN), ({}, BOB_TOKEN)]]
            answers = [await viewer.answer() for viewer in refused]
            json_route = await watch.client.get(f"/api/runs/{run_id}", params={"access_token": ALICE_TOKEN})
            return {"opened": opened, "refused": refused, "answers": answers, "json_route": json_route}

    seen = on_the_host(root, scenario())
    opened = seen["opened"]
    assert opened.status == 200
    assert opened.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert opened.headers["cache-control"] == "no-cache, no-transform"
    assert opened.headers["x-accel-buffering"] == "no"
    assert opened.frames[:2] == OPENED
    assert [kind for _, kind in events_of(opened.frames)] == ["run.admitted"]
    assert seen["answers"] == [
        (401, b'{"detail":"unauthorized"}'), (401, b'{"detail":"unauthorized"}'), (404, b'{"detail":"not found"}'),
    ]
    assert all(v.headers["content-type"] == "application/json" for v in seen["refused"]), "no stream byte was sent"
    assert (seen["json_route"].status_code, seen["json_route"].json()) == (401, {"detail": "unauthorized"})


@postgres
def test_sse_disconnect_leaves_run_running(api_db: PgSchema, tmp_path: Path) -> None:
    """Section 14 #9: a viewer leaves while its run executes (the model's answer held back). Its relay ends (the
    run has no delta viewer and no cursor-stream wake left), and the run does not: it is still `running` with no
    cancel asked for, and once the model answers it ends `completed`. Its events were written while no one
    watched: a reconnect from the last `id:` the viewer saw gets them, then `: stream closed`."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    reached, release, reply = gate()

    async def scenario() -> dict[str, Any]:
        async with watching(settings, root, model=CensusTransport("anthropic", [reply])) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            task = await executing(watch, run_id)
            await asyncio.wait_for(reached.wait(), WITHIN)
            viewer = watch.view(run_id, ALICE)
            await viewer.until(has_event("segment.started"), "the run's segment.started")
            watched = {"deltas": watch.kernel.deltas.subscribers(run_id), "wake": wake.subscribers(run_id)}
            await viewer.leave()
            await until(
                lambda: watch.kernel.deltas.subscribers(run_id) == 0 and wake.subscribers(run_id) == 0,
                "the relay's subscriptions released",
            )
            during = (await watch.client.get(f"/api/runs/{run_id}", headers=ALICE)).json()["status"]
            running = not task.done()
            release.set()
            await asyncio.wait({task}, timeout=WITHIN)  # not `wait_for`: a cancelled run's task is a status here
            after = (await watch.client.get(f"/api/runs/{run_id}", headers=ALICE)).json()["status"]
            last = events_of(viewer.frames)[-1][0]
            back = watch.view(run_id, ALICE, last_event_id=str(last))
            await back.ended()
            return {
                "run_id": run_id, "viewer": viewer, "watched": watched, "during": during, "running": running,
                "after": after, "last": last, "back": back, "outbox": await outbox(watch, run_id),
            }

    seen = on_the_host(root, scenario())
    assert seen["watched"] == {"deltas": 1, "wake": 1}, "the viewer was subscribed to both"
    assert seen["running"] and seen["during"] == "running", "the viewer's leaving did not end the run"
    assert seen["after"] == "completed"
    assert "run.cancel_requested" not in [kind for _, kind in seen["outbox"]]
    assert ("comment", "stream closed") not in seen["viewer"].frames
    assert events_of(seen["back"].frames) == [(seq, kind) for seq, kind in seen["outbox"] if seq > seen["last"]]
    assert "run.completed" in [kind for _, kind in events_of(seen["back"].frames)]
    assert seen["back"].frames[-1] == ("comment", "stream closed")


# --- our own ----------------------------------------------------------------------------------------------


@postgres
def test_sse_reconnect_replays_after_last_event_id(api_db: PgSchema, tmp_path: Path) -> None:
    """A finished run's stream: every event in order, each frame's `id:` its seq, then `: stream closed` and the
    body's end (no delta: deltas are never replayed). The cursor (state-events.md section 4; row 3):
    `Last-Event-ID: k` replays the events after k, `?after_seq=k` the same, the header before the query value, a
    malformed header from the start, and the last seq gives no event, only the head and the closing comment."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict[str, Any]:
        async with watching(settings, root, model=CensusTransport("anthropic", [Text("It has 2 words.")])) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            await asyncio.wait_for(await executing(watch, run_id), WITHIN)
            written = await outbox(watch, run_id)
            k, last = written[1][0], written[-1][0]
            asked = {
                "all": watch.view(run_id, ALICE),
                "header": watch.view(run_id, ALICE, last_event_id=str(k)),
                "query": watch.view(run_id, ALICE, after_seq=str(k)),
                "header_first": watch.view(run_id, ALICE, last_event_id=str(k), after_seq="0"),
                "malformed": watch.view(run_id, ALICE, last_event_id="seven"),
                "at_the_end": watch.view(run_id, ALICE, last_event_id=str(last)),
            }
            for viewer in asked.values():
                await viewer.ended()
            return {"run_id": run_id, "written": written, "k": k, "asked": asked}

    seen = on_the_host(root, scenario())
    written, k, asked = seen["written"], seen["k"], seen["asked"]
    assert written[-1][1] == "run.completed" and len(written) >= 3
    after_k = [(seq, kind) for seq, kind in written if seq > k]
    expected = {"all": written, "header": after_k, "query": after_k, "header_first": after_k, "malformed": written,
                "at_the_end": []}
    for name, viewer in asked.items():
        frames = viewer.frames
        assert viewer.status == 200, name
        assert events_of(frames) == expected[name], name
        assert frames[:2] == OPENED and frames[-1] == ("comment", "stream closed"), name
        assert deltas_of(frames) == [], name
        assert all(f[3]["seq"] == f[1] and f[3]["run_id"] == seen["run_id"] for f in frames if f[0] == "event"), name


@postgres
def test_sse_reconnect_rechecks_the_token(api_db: PgSchema, tmp_path: Path) -> None:
    """Every connect is authenticated, a reconnect included: alice watches her run and leaves; her token is taken
    out of the table; her reconnect from her last `id:` is 401 before any byte, on the header and on the query
    string alike, while bob's token, still in the table, still reaches the route (404: not his run). Nothing about
    her first connect is remembered."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict[str, Any]:
        async with watching(settings, root) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            first = watch.view(run_id, ALICE)
            await first.until(has_event("run.admitted"), "the first connect's event")
            await first.leave()
            kept = [t for t in watch.kernel.client.deploy.identity.tokens if (t.account, t.user) != ("t1", "u1")]
            assert watch.tokens is not None
            watch.tokens.table = await Authenticator.resolve(
                kept, secrets=watch.kernel.host.secrets, client_id=watch.kernel.host.settings.client_id,
                policy=watch.kernel.spec.policy,
            )
            last = str(events_of(first.frames)[-1][0])
            again = [
                watch.view(run_id, ALICE, last_event_id=last),
                watch.view(run_id, last_event_id=last, access_token=ALICE_TOKEN),
                watch.view(run_id, BOB, last_event_id=last),
            ]
            return {"first": first, "again": [await viewer.answer() for viewer in again], "kept": len(kept)}

    seen = on_the_host(root, scenario())
    assert seen["first"].status == 200 and seen["kept"] == 3
    assert seen["again"] == [
        (401, b'{"detail":"unauthorized"}'), (401, b'{"detail":"unauthorized"}'), (404, b'{"detail":"not found"}'),
    ]


@postgres
def test_sse_other_tenants_run_is_404(api_db: PgSchema, tmp_path: Path) -> None:
    """and section 14 #12 on the events route: carol (user u1 of the account t2, an operator there) asks for
    alice's run (u1 of t1), by header and by query token; bob (t1, another subject, no operator scope) asks too. Each
    is the 404 of a run that does not exist, with a JSON body and no stream byte, and no relay was started (no
    delta viewer, no wake). The operator of alice's own tenant reads the stream."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict[str, Any]:
        async with watching(settings, root) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            refused = [watch.view(run_id, CAROL), watch.view(run_id, access_token=CAROL_TOKEN), watch.view(run_id, BOB),
                       watch.view("run_none", CAROL)]
            answers = [await viewer.answer() for viewer in refused]
            relays = (watch.kernel.deltas.subscribers(run_id), wake.subscribers(run_id))
            operator = watch.view(run_id, OPS)
            await operator.until(has_event("run.admitted"), "the operator's view of the run")
            await operator.leave()
            return {"run_id": run_id, "refused": refused, "answers": answers, "relays": relays, "operator": operator}

    seen = on_the_host(root, scenario())
    assert seen["answers"] == [(404, b'{"detail":"not found"}')] * 4
    assert all(v.headers["content-type"] == "application/json" for v in seen["refused"])
    assert all(seen["run_id"].encode() not in v.body for v in seen["refused"])
    assert seen["relays"] == (0, 0), "a refused viewer never subscribed"
    assert seen["operator"].status == 200 and [k for _, k in events_of(seen["operator"].frames)] == ["run.admitted"]


@postgres
def test_sse_deltas_have_no_id_and_interleave_with_events(api_db: PgSchema, tmp_path: Path) -> None:
    """A viewer watches a run from its admission to its end. One body carries both: each durable event with its
    `id:` (its seq), each of the answer's deltas as `event: delta` with no `id:` line (state-events.md section 4), in
    the order they came, between the run's events (after `segment.started`, before `run.completed`). The deltas
    joined are the answer. A reconnect from the last `id:` before the first delta gets the events after it and no
    delta: a delta never moves the cursor and is never replayed."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    answer = "The answer has two words in it, and this sentence is long enough to stream in many deltas."
    model = CensusTransport("anthropic", [Text(answer, chunk_chars=6)])

    async def scenario() -> dict[str, Any]:
        async with watching(settings, root, model=model) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            viewer = watch.view(run_id, ALICE)
            await viewer.until(has_event("run.admitted"), "the run's admission")
            await asyncio.wait_for(await executing(watch, run_id), WITHIN)
            await viewer.ended()
            frames = viewer.frames
            first_delta = next((n for n, frame in enumerate(frames) if frame[0] == "delta"), len(frames))
            before = max(frame[1] for frame in frames[:first_delta] if frame[0] == "event")
            back = watch.view(run_id, ALICE, last_event_id=str(before))
            await back.ended()
            return {"frames": frames, "before": before, "back": back, "outbox": await outbox(watch, run_id)}

    seen = on_the_host(root, scenario())
    frames = seen["frames"]
    with_an_id = [frame[:3] for frame in frames if frame[0] == "event" and frame[2].startswith("delta")]
    assert with_an_id == [], "a delta frame has an id: line"
    assert events_of(frames) == seen["outbox"]
    deltas = deltas_of(frames)
    assert deltas and {frame[1] for frame in deltas} == {"delta"}
    assert "".join(frame[2]["text"] for frame in deltas if frame[2]["kind"] == "text") == answer
    position = {frame[2]: n for n, frame in enumerate(frames) if frame[0] == "event"}
    places = [n for n, frame in enumerate(frames) if frame[0] == "delta"]
    assert position["segment.started"] < places[0] and places[-1] < position["run.completed"], "interleaved"
    assert events_of(seen["back"].frames) == [(s, k) for s, k in seen["outbox"] if s > seen["before"]]
    assert deltas_of(seen["back"].frames) == []


class Seam(EventStream):
    """The kernel's cursor stream with a seam: right after its first read (the replay) returns, and before the
    stream yields what that read found, a delta is published on the run, so it lands between the replay and the
    live tail. It also records how many delta viewers the run had when that read began."""

    TEXT = "published between the replay and the live tail"

    def __init__(self, kernel: Kernel) -> None:
        super().__init__(kernel.host.units)
        self.channel = kernel.deltas
        self.viewers_at_first_read: int | None = None

    async def _read(self, scope: Scope, run_id: str, cursor: int, *, first: bool) -> Any:
        if first:
            self.viewers_at_first_read = self.channel.subscribers(run_id)
        read = await super()._read(scope, run_id, cursor, first=first)
        if first:
            self.channel.publish(run_id, Delta("text", 0, self.TEXT))
            self.channel.end_part(run_id, "text", 0)
        return read


@postgres
def test_sse_subscribes_to_deltas_before_reading_the_cursor(api_db: PgSchema, tmp_path: Path) -> None:
    """The body subscribes to the run's deltas before the cursor stream's first read (reference
    `chat_run_manager.py:iter_events`, "Subscribes BEFORE snapshotting"): the viewer is subscribed when that read
    begins, and a delta published between the replay and the live tail (`Seam`) reaches it. Subscribed after the
    read, the viewer would miss it: deltas are never replayed."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    seams: list[Seam] = []

    def seam(kernel: Kernel) -> Seam:
        seams.append(Seam(kernel))
        return seams[-1]

    async def scenario() -> Viewer:
        async with watching(settings, root, events=seam) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            viewer = watch.view(run_id, ALICE)
            await viewer.until(has_event("run.admitted"), "the replay")
            await viewer.until(lambda v: bool(deltas_of(v.frames)), "the seam's delta", within=2.0)
            await viewer.leave()
            return viewer

    viewer = on_the_host(root, scenario())
    [only] = seams
    assert only.viewers_at_first_read == 1
    assert [frame[2]["text"] for frame in deltas_of(viewer.frames)] == [Seam.TEXT]


@postgres
def test_sse_deltas_follow_the_run_across_its_segments(api_db: PgSchema, tmp_path: Path) -> None:
    """Each `execute` ends its segment's deltas, and a resumed run runs another segment. The body's following
    subscription stays attached while its cursor stream goes on, so a viewer gets the next segment's deltas too."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> Viewer:
        async with watching(settings, root) as watch:
            deltas = watch.kernel.deltas
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            viewer = watch.view(run_id, ALICE)
            await viewer.until(has_event("run.admitted"), "the replay")
            deltas.publish(run_id, Delta("text", 0, "the first segment"))
            deltas.end_part(run_id, "text", 0)
            await viewer.until(lambda v: len(deltas_of(v.frames)) == 1, "the first segment's delta")
            deltas.end(run_id)  # the first segment's `execute` ends
            assert deltas.subscribers(run_id) == 1, "the body stays subscribed between segments"
            deltas.publish(run_id, Delta("text", 0, "the next segment"))
            deltas.end_part(run_id, "text", 0)
            await viewer.until(lambda v: len(deltas_of(v.frames)) == 2, "the next segment's delta")
            await viewer.leave()
            await until(lambda: deltas.subscribers(run_id) == 0, "the viewer's subscription released")
            return viewer

    viewer = on_the_host(root, scenario())
    assert [frame[2]["text"] for frame in deltas_of(viewer.frames)] == ["the first segment", "the next segment"]
    assert ("comment", "stream closed") not in viewer.frames, "the run is still admitted: its stream is open"


@postgres
def test_sse_stale_execute_finalizer_preserves_active_redaction(api_db: PgSchema, tmp_path: Path) -> None:
    """F1: a real stale Runtime execution must not split the current segment's credential buffer."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> None:
        async with watching(settings, root) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            [current] = await watch.kernel.runtime.claim(new_id("worker"), 1)
            stale = replace(current, generation=current.generation - 1, segment_id="segment-stale")
            viewer = watch.view(run_id, ALICE)
            channel = watch.kernel.deltas
            owner = (current.generation, current.segment_id)
            try:
                await viewer.until(has_event("segment.started"), "the current segment")
                key = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0K1"
                channel.publish(run_id, Delta("text", 0, key[:7]), owner=owner)
                active = channel._runs[run_id]
                with pytest.raises(StaleGeneration):
                    await watch.kernel.runtime.execute(stale)
                assert channel._runs.get(run_id) is active, "stale finalizer removed the active delta feed"
                assert active.parts, "stale finalizer flushed the active credential prefix"
                part = active.parts[("text", 0)]
                for wrong in ((stale.generation, stale.segment_id), (current.generation, "wrong-segment")):
                    late = StreamDeltas(channel, run_id, owner=wrong)
                    late.on(PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="stale text")))
                    late.on(PartEndEvent(index=0, part=TextPart("stale text")))
                    channel.end(run_id, owner=wrong)
                    assert active.parts.get(("text", 0)) is part, "a late producer ended the active part"
                channel.publish(run_id, Delta("text", 0, key[7:]), owner=owner)
                channel.end_part(run_id, "text", 0, owner=owner)
                await viewer.until(lambda v: bool(deltas_of(v.frames)), "the redacted active token")
                assert "".join(f[2]["text"] for f in deltas_of(viewer.frames)) == "[REDACTED]"
                assert (await watch.client.get(f"/api/runs/{run_id}", headers=ALICE)).json()["status"] == "running"
            finally:
                await viewer.leave()
                channel.end(run_id, owner=owner)
            assert channel.subscribers(run_id) == 0 and wake.subscribers(run_id) == 0

    on_the_host(root, scenario())


@postgres
@pytest.mark.parametrize("cleanup", ["release", "expiry"])
def test_sse_never_executed_cancelled_claim_relinquishes_delta_owner(
    api_db: PgSchema, tmp_path: Path, cleanup: str
) -> None:
    """F3: legal abandoned claims release producer state; expiry recovery cannot rely on explicit release."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> None:
        async with watching(settings, root) as watch:
            for _ in range(3):
                run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
                [lease] = await watch.kernel.runtime.claim(new_id("worker"), 1)
                # The host facade routes methods, not private attribute writes.
                runtime = await watch.kernel.runtime._for_run(run_id)
                channel = watch.kernel.deltas
                owner = (lease.generation, lease.segment_id)
                viewer = watch.view(run_id, ALICE)
                try:
                    await viewer.until(has_event("segment.started"), "the claimed segment")
                    channel.publish(run_id, Delta("text", 0, "sk-ant-"), owner=owner)
                    assert (await watch.client.post(f"/api/runs/{run_id}/cancel", headers=ALICE)).status_code == 202
                    if cleanup == "release":
                        assert await watch.kernel.runtime.release(lease)
                        active = channel._runs[run_id]
                        assert active.owner is None and not active.parts, "released claim retained producer state"
                    else:
                        expired = runtime._clock() + timedelta(seconds=settings.lease_s + 1)
                        runtime._clock = lambda: expired
                    assert await watch.kernel.runtime.recover(run_id) is RunStatus.CANCELLED
                    await viewer.ended()
                    assert deltas_of(viewer.frames) == [], "abandonment must discard, never flush the credential prefix"
                finally:
                    await viewer.leave()
                assert channel.subscribers(run_id) == 0
            assert watch.kernel.deltas.runs() == frozenset(), "terminal never-executed claims retained owners"

    on_the_host(root, scenario())


@postgres
def test_sse_abandoned_owner_cleanup_waits_for_commit_and_preserves_successor(
    api_db: PgSchema, tmp_path: Path
) -> None:
    """F3: rollback changes no producer; delayed post-commit cleanup cannot discard a new segment's buffer."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    class CleanupRollback(Exception):
        pass

    async def scenario() -> None:
        async with watching(settings, root) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            # Inject faults into the actual persisted-spec runtime, not facade shadows.
            runtime = await watch.kernel.runtime._for_run(run_id)
            channel = watch.kernel.deltas
            [old] = await runtime.claim(new_id("worker"), 1)
            original_units = runtime._units
            key = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0K1"
            viewer = watch.view(run_id, ALICE)
            newer = []

            async def refuse_commit() -> None:
                raise CleanupRollback()

            @asynccontextmanager
            async def rolled_back(scope: Scope) -> AsyncIterator[Any]:
                async with original_units(scope) as uow:
                    uow.before_commit(refuse_commit)
                    yield uow

            async def claim_successor() -> None:
                runtime._units = original_units
                assert (await watch.client.post(f"/api/runs/{run_id}/resume", headers=ALICE)).status_code == 202
                [lease] = await runtime.claim(new_id("successor"), 1)
                newer.append(lease)
                channel.publish(run_id, Delta("text", 0, key[:7]), owner=(lease.generation, lease.segment_id))

            @asynccontextmanager
            async def replaced_after_commit(scope: Scope) -> AsyncIterator[Any]:
                async with original_units(scope) as uow:
                    uow.after_commit(claim_successor)
                    yield uow

            try:
                await viewer.until(has_event("segment.started"), "the original claimed segment")
                channel.publish(run_id, Delta("text", 0, key[:7]), owner=(old.generation, old.segment_id))
                active = channel._runs[run_id]
                part = active.parts[("text", 0)]
                runtime._units = rolled_back
                with pytest.raises(CleanupRollback):
                    await runtime.release(old)
                assert active.owner == (old.generation, old.segment_id) and active.parts[("text", 0)] is part
                expired = runtime._clock() + timedelta(seconds=settings.lease_s + 1)
                runtime._clock = lambda: expired
                with pytest.raises(CleanupRollback):
                    await runtime.recover(run_id)
                assert active.owner == (old.generation, old.segment_id) and active.parts[("text", 0)] is part
                runtime._units = replaced_after_commit
                assert await runtime.recover(run_id) is RunStatus.INTERRUPTED
                [current] = newer
                owner = (current.generation, current.segment_id)
                assert active.owner == owner and active.parts, "old recovery cleanup disturbed its successor"
                assert not await runtime.release(old)
                assert await runtime.recover(run_id) is None
                assert active.owner == owner and active.parts
                channel.publish(run_id, Delta("text", 0, key[7:]), owner=owner)
                channel.end_part(run_id, "text", 0, owner=owner)
                await viewer.until(lambda v: bool(deltas_of(v.frames)), "the successor's redacted token")
                assert "".join(f[2]["text"] for f in deltas_of(viewer.frames)) == "[REDACTED]"
            finally:
                runtime._units = original_units
                if newer:
                    assert await runtime.release(newer[0])
                await viewer.leave()
            assert channel.runs() == frozenset()

    on_the_host(root, scenario())


@postgres
def test_sse_repeated_disconnects_release_subscriptions_and_relay_tasks(api_db: PgSchema, tmp_path: Path) -> None:
    """The review's 30 reconnect probe: follow subscriptions and cursor wakes leave no retained tasks/state."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> None:
        async with watching(settings, root) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            before = asyncio.all_tasks()
            for _ in range(30):
                viewer = watch.view(run_id, ALICE)
                await viewer.until(has_event("run.admitted"), "the replay")
                await viewer.leave()
                await until(
                    lambda: watch.kernel.deltas.subscribers(run_id) == 0 and wake.subscribers(run_id) == 0,
                    "all subscriptions removed",
                )
            await until(lambda: not (asyncio.all_tasks() - before), "all relay tasks finished")
            assert watch.kernel.deltas.runs() == frozenset()

    on_the_host(root, scenario())


@postgres
def test_sse_store_down_at_connect_is_503(api_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The database cut (02.14's `PgOutage`): a connect is 503 before any byte, its body naming nothing of the
    database. A stream already open when the store goes down ends at its next read: the body ends without
    `: stream closed` (the client reconnects from its last `id:`), with one warning and no traceback (I12). Back, a
    connect streams again."""
    root = api_client(tmp_path)

    with PgOutage(api_db.url) as proxy:
        url = proxy.url.render_as_string(hide_password=False)
        settings = HostSettings(
            database_url=url, client_id=new_id("client"), artifacts_dir=tmp_path / "blobs", client_root=root
        )

        def polling(kernel: Kernel) -> EventStream:
            return EventStream(kernel.host.units, poll_s=QUICK)

        async def scenario() -> dict[str, Any]:
            async with watching(settings, root, events=polling) as watch:
                run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
                with proxy.outage():
                    refused = watch.view(run_id, ALICE)
                    await refused.ended()
                cut = watch.view(run_id, ALICE)
                await cut.until(has_event("run.admitted"), "the replay")
                with proxy.outage():
                    await cut.ended()
                back = watch.view(run_id, ALICE)
                await back.until(has_event("run.admitted"), "the replay once the store is back")
                await back.leave()
                return {"refused": refused, "cut": cut, "back": back, "port": proxy.port}

        with caplog.at_level(logging.DEBUG, logger="agentogami.hosts.api"):
            seen = on_the_host(root, scenario())
    refused, cut = seen["refused"], seen["cut"]
    assert (refused.status, refused.body) == (503, b'{"detail":"durable state is unavailable"}')
    assert refused.headers["content-type"] == "application/json"
    assert str(seen["port"]).encode() not in refused.body
    assert cut.status == 200 and cut.complete
    assert ("comment", "stream closed") not in cut.frames
    api_records = [r for r in caplog.records if r.name == "agentogami.hosts.api"]
    assert [r.levelno for r in api_records if "durable state is unavailable" in r.getMessage()] == [logging.WARNING]
    assert not [r for r in api_records if r.exc_info], "no traceback"
    assert seen["back"].status == 200


@postgres
def test_sse_body_stays_open_for_a_late_operation_outcome(api_db: PgSchema, tmp_path: Path) -> None:
    """The body ends when the cursor stream does, and not at the terminal event (02.21's
    `test_stream_stays_open_for_late_outcome_after_cancel`, through the route): while `open_operations` (spec 03's
    seam, a fake here) says the cancelled run still has an open operation, its body stays open after
    `run.cancelled`, with no closing comment, and a later `operation.outcome` arrives in it. Once no operation is
    open, the body ends with `: stream closed`."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    state = {"open": True, "asked": 0}

    async def open_operations(uow: Any, run_id: str) -> bool:
        state["asked"] += 1
        return bool(state["open"])

    def late(kernel: Kernel) -> EventStream:
        return EventStream(kernel.host.units, poll_s=QUICK, open_operations=open_operations)

    async def scenario() -> Viewer:
        async with watching(settings, root, events=late) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            assert (await watch.client.post(f"/api/runs/{run_id}/cancel", headers=ALICE)).status_code == 202
            viewer = watch.view(run_id, ALICE)
            await viewer.until(has_event("run.cancelled"), "the terminal event")
            asked = state["asked"]
            await until(lambda: state["asked"] >= asked + 3, "three more reads")
            assert not viewer.complete and ("comment", "stream closed") not in viewer.frames, "closed too early"
            async with watch.host.units(Scope(client_id=settings.client_id, tenant_id="t1")) as uow:
                draft = EventDraft(type=EventType.OPERATION_OUTCOME, run_id=run_id, segment_id=None, op_id=None,
                                   attempt_id=None, payload={})
                emit(uow, draft)  # type: ignore[arg-type]
            await viewer.until(has_event("operation.outcome"), "the late outcome")
            assert not viewer.complete
            state["open"] = False
            await viewer.ended()
            return viewer

    viewer = on_the_host(root, scenario())
    kinds = [kind for _, kind in events_of(viewer.frames)]
    assert kinds[-2:] == ["run.cancelled", "operation.outcome"]
    assert viewer.frames[-1] == ("comment", "stream closed")


@postgres
def test_sse_stream_ends_on_host_stop(
    api_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """`serve` stops (its `stop` is set, as a SIGTERM does) while a viewer watches a run the worker is executing (the
    model's answer held back): the stream's body ends within about a second, cleanly and without `: stream
    closed`, so the client reconnects from its last `id:`; it does not wait out the API's 3 s drain. The run does
    not end with the stream: the worker's drain waits for it, and it ends `completed`. Over loopback, with a real
    client in a thread."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root, port=0, drain_s=WITHIN)

    def post(url: str) -> httpx.Response:
        with httpx.Client(trust_env=False, timeout=WITHIN) as client:
            return client.post(url, json={"input": "how many words are in 'one two'?", "request_key": new_id("key")},
                               headers=ALICE)

    def read(url: str, record: dict[str, Any]) -> None:
        """The stream's bytes as they come, and when its body ended (or how it broke)."""
        with httpx.Client(trust_env=False, timeout=WITHIN) as client:
            with client.stream("GET", url, headers=ALICE) as response:
                record["status"] = response.status_code
                try:
                    for chunk in response.iter_raw():
                        record["chunks"].append(chunk)
                except httpx.HTTPError as error:
                    record["error"] = type(error).__name__
                record["ended"] = time.monotonic()

    async def scenario() -> dict[str, Any]:
        stop = asyncio.Event()
        reached, release, reply = gate()

        def ready() -> list[str]:
            lines = [r.getMessage() for r in caplog.records if r.name == "agentogami.hosts"]
            return [line for line in lines if "host ready" in line]

        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [reply])) as http:
            task = asyncio.get_running_loop().create_task(serve(
                settings, stop, secrets=key_secrets(**token_values()),
                kernel=kernel_factory(load_client(root, "dev"), http_client=http),
            ))
            try:
                await until(lambda: bool(ready()) or task.done(), "the host's ready line", within=30)
                assert not task.done(), f"serve ended before it was ready: {task.exception()!r}"
                match = re.search(r"API on (http://127\.0\.0\.1:\d+)$", ready()[0])
                assert match, ready()
                url = match.group(1)
                started = await asyncio.to_thread(post, f"{url}/api/sessions/{new_id('session')}/runs")
                run_id = started.json()["run_id"]
                await asyncio.wait_for(reached.wait(), WITHIN)  # the worker executes the run; its model request waits
                record: dict[str, Any] = {"chunks": []}
                reader = asyncio.ensure_future(asyncio.to_thread(read, f"{url}/api/runs/{run_id}/events", record))
                await until(lambda: b"event: segment.started" in b"".join(record["chunks"]), "the stream's replay")
                asked = time.monotonic()
                stop.set()
                await asyncio.wait_for(reader, WITHIN)
                running = not task.done()
            finally:  # a failed step still stops the host before the loop closes
                stop.set()
                release.set()
                await asyncio.wait({task}, timeout=60)
            task.result()
        engine = api_db.engine()
        try:
            async with engine.connect() as connection:
                status = (await connection.execute(
                    text("SELECT status FROM runs WHERE run_id = :r"), {"r": run_id}
                )).scalar_one()
        finally:
            await engine.dispose()
        return {"record": record, "asked": asked, "running": running, "status": status}

    with caplog.at_level(logging.INFO, logger="agentogami.hosts"):
        seen = on_the_host(root, scenario())
    record = seen["record"]
    body = b"".join(record["chunks"])
    assert record["status"] == 200 and body.startswith(head())
    assert record["ended"] - seen["asked"] < 1.5, "the stream ended at the stop, not at the API's drain"
    assert "error" not in record, f"the body ended cleanly, not cut: {record.get('error')}"
    assert CLOSED not in body, "no closing comment: the client reconnects"
    assert seen["running"], "serve was still draining the worker"
    assert seen["status"] == "completed"


def test_sse_merged_body_keeps_alive_and_closes_with_the_cursor_stream() -> None:
    """`sse_frames` with a delta feed (02.43's merge), on queues, without a database. The first body: the head; a
    delta frame (no `id:`) and an event frame, each as it comes; a keep-alive while neither speaks, after which the
    delta feed is still read; then `: stream closed` once the events end, while the delta feed is still open, and
    both sources are closed. The second: the delta feed's end leaves the events going, and a set `stop` ends the
    body at once without the closing comment, and closes its sources."""

    def event(seq: int) -> Event:
        return Event(
            schema_version=1, event_id=f"evt_{seq}", seq=seq, ts=datetime(2001, 2, 3, tzinfo=timezone.utc),
            type=EventType.PROGRESS_NOTICE, client_id="c1", session_id="s1", run_id="run_1", segment_id=None,
            root_run_id="run_1", parent_run_id=None, op_id=None, attempt_id=None, payload={},
        )

    closed: list[str] = []

    async def source(name: str, queue: asyncio.Queue[Any]) -> AsyncIterator[Any]:
        try:
            while (item := await queue.get()) is not None:
                yield item
        finally:
            closed.append(name)

    async def take(body: AsyncIterator[bytes], count: int) -> list[bytes]:
        return [await asyncio.wait_for(anext(body), WITHIN) for _ in range(count)]

    async def scenario() -> dict[str, Any]:
        events: asyncio.Queue[Any] = asyncio.Queue()
        deltas: asyncio.Queue[Any] = asyncio.Queue()
        body = sse_frames(source("events", events), deltas=source("deltas", deltas), keepalive_s=QUICK)
        got = await take(body, 1)
        deltas.put_nowait(Delta("text", 0, "hel"))
        got += await take(body, 1)
        events.put_nowait(event(1))
        got += await take(body, 2)  # the event, then a keep-alive: neither speaks
        deltas.put_nowait(Delta("text", 0, "lo"))
        got += await take(body, 1)
        events.put_nowait(None)  # the events end; the delta feed is open
        got += [chunk async for chunk in body]
        first = {"got": got, "closed": sorted(closed)}
        closed.clear()

        events, deltas, stop = asyncio.Queue(), asyncio.Queue(), asyncio.Event()
        stopped = sse_frames(source("events", events), deltas=source("deltas", deltas), stop=stop, keepalive_s=WITHIN)
        second = await take(stopped, 1)
        deltas.put_nowait(None)  # the delta feed ends
        events.put_nowait(event(1))
        second += await take(stopped, 1)  # the events go on
        stop.set()
        second += [chunk async for chunk in stopped]
        return {"first": first, "second": second, "second_closed": sorted(closed)}

    seen = run_async(scenario())
    got = seen["first"]["got"]
    assert got[0] == head()
    assert got[1] == b'event: delta\ndata: {"kind": "text", "index": 0, "text": "hel"}\n\n'
    assert got[2].startswith(b"id: 1\nevent: progress.notice\n") and got[3] == KEEPALIVE
    assert got[4] == b'event: delta\ndata: {"kind": "text", "index": 0, "text": "lo"}\n\n'
    assert got[5:] == [CLOSED]
    assert seen["first"]["closed"] == ["deltas", "events"]
    second = seen["second"]
    assert len(second) == 2 and second[0] == head() and second[1].startswith(b"id: 1\n"), "no closing comment"
    assert seen["second_closed"] == ["deltas", "events"]

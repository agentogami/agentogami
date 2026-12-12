"""T02.41, the worker and the scanner (work item 02.41; runtime-hosts.md section 4 "Transitions", "Process model"
and "Defaults", section 5 row 02.41, section 6 T02.41; design section 7.1 L555-561, section 8.5 L866-877; I9;
).

- The worker (`agentogami.hosts.worker.Worker`) claims runs for its free slots, runs `execute` for each as a task on
  the host's loop, and keeps each lease with a `LeaseKeeper`: a lost lease cancels that run's task only. Its stop
  stops claiming, drains, then releases the leases of the runs still going (`Runtime.release`: the lease runs out
  now) and cancels their tasks.
- The scanner (`agentogami.hosts.scanner.Scanner`) passes on an interval: `recover` for each expired lease, then the
  reconcile seam (a no-op until spec 03), then the deadline sweep (`interrupted` past its deadline ->
  `limit_reached(deadline)`).
- A killed host and a stopped one leave the same thing: an `interrupted` run that `resume` completes.

The runs are real ones (`tests/kernel/runtime/execute_harness.Rig`: budget, compose and runtime wired as the host
wires them, on the census transport), on runtime's fake clock. The `serve` test and the subprocess tests run the
host's own kernel instead: `hosts/wiring.py:kernel_factory` (02.42a) on a copy of `examples/assist_minimal`
(`wiring_harness`), its model the census transport and its clock runtime's stopped one, entered by
`agentogami.hosts.__main__.serve`, whose worker and scanner run on `kernel.runtime`. The subprocess's host is `serve`
under `run_host`, with a model that never answers; the kill shape is Hermes's (hermes-agent@0a374d167
tests/e2e/core/kanban/test_kanban_worker_sigkill.py: the model hangs, the worker is killed, the claim expires, the
reclaim runs, and the retry completes once).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, UserPromptPart
from wiring_harness import FAKE_KEY, KEY_VARIABLE, copy_client, key_secrets, restored_imports, settings_for
from wiring_harness import principal as client_principal

_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "kernel" / "runtime")  # the runtime harnesses' folder
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402, F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LOOK, Call, CountingBudget, Rig, SimulatedCrash, Turn  # noqa: E402
from runtime_harness import (  # noqa: E402
    DEADLINE,
    ROOT_SCOPE,
    Clock,
    Ports,
    RuntimeDb,
    make_runtime,
    migrated_runtime_db,
    new_id,
    principal,
)
from sqlalchemy import insert, select, update  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncEngine  # noqa: E402

from agentogami.contracts import (  # noqa: E402
    Conflict,
    LimitReason,
    RunStatus,
    Scope,
    StateUnavailable,
)
from agentogami.hosts.bootstrap import Host, bootstrap  # noqa: E402
from agentogami.hosts.client import load_client, put_client_on_path  # noqa: E402
from agentogami.hosts.scanner import Scanner  # noqa: E402
from agentogami.hosts.settings import HostSettings  # noqa: E402
from agentogami.hosts.wiring import Kernel, kernel_factory  # noqa: E402
from agentogami.hosts.worker import Worker  # noqa: E402
from agentogami.kernel.runtime import Runtime, RunLease  # noqa: E402
from agentogami.kernel.runtime.execution import stored_payload  # noqa: E402
from agentogami.kernel.runtime.lease import RECOVER_GRACE_S  # noqa: E402
from agentogami.kernel.runtime.lifecycle import LEASE_S  # noqa: E402
from agentogami.kernel.state import tables  # noqa: E402
from agentogami.testing.census.models import CensusTransport, SentRequest, Text  # noqa: E402
from agentogami.testing.db import PgSchema, run_async  # noqa: E402
from agentogami.testing.faults.harness import (  # noqa: E402
    CHILD_DEADLINE,
    PACKAGE_ROOT,
    kill_at_barrier,
    spawn_child,
    wait_for,
)

EXPIRED = LEASE_S + 1.0  # seconds after a claim or a renewal: the lease has run out
WAIT_S = 30.0  # a wait that never ends fails the test instead of hanging it
POLL_S = 0.02
HANG_S = 120.0  # a model that never answers (Hermes's `Hang(300)`): longer than any wait here
SAID = "Looking it up."
SDK_VERSION = version("pydantic-ai-slim")  # the SDK this release drives (`messages.sdk_version` of a stored run)
WORKER_ID = "worker-t0241"


@pytest.fixture(scope="module")
def worker_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this module, migrated to head; each test uses a client of its own."""
    yield from migrated_runtime_db(pg_schema)


# --------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------


async def until(check: Callable[[], Any], what: str, timeout: float = WAIT_S) -> None:
    """Poll `check` (a plain or an async predicate) until it is true, or fail naming `what`."""
    deadline = time.monotonic() + timeout
    while True:
        result = check()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(POLL_S)


async def row(engine: AsyncEngine, run_id: str) -> dict[str, Any]:
    async with engine.connect() as conn:
        return dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one())


async def status(engine: AsyncEngine, run_id: str) -> str:
    return str((await row(engine, run_id))["status"])


def status_is(engine: AsyncEngine, run_id: str, wanted: str) -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        return await status(engine, run_id) == wanted

    return check


def deadline_values(deadline: datetime) -> dict[str, Any]:
    """The `runs` columns that hold a run's deadline: the column and the scope's own (`Run` refuses a row whose two
    differ, and the events' flush reads the run through it)."""
    return dict(deadline=deadline, scope=ROOT_SCOPE.model_copy(update={"deadline": deadline}).model_dump(mode="json"))


def event_types(db: RuntimeDb, run_id: str) -> list[str]:
    return [event["type"] for event in db.events(run_id)]


def worker(runtime: Runtime, **overrides: Any) -> Worker:
    """A worker with short intervals: it claims every 50 ms and renews every 50 ms (the lease is 30 s on the
    fake clock, which only the test moves)."""
    values: dict[str, Any] = dict(
        worker_id=WORKER_ID, claim_limit=4, claim_every_s=0.05, renew_every_s=0.05, drain_s=5.0
    )
    values.update(overrides)
    return Worker(runtime, **values)


@asynccontextmanager
async def deployment(rig: Rig, engine: AsyncEngine, **wiring: Any) -> AsyncIterator[Runtime]:
    """The rig's deployment on `engine`, its model the rig's census."""
    async with httpx.AsyncClient(transport=rig.census) as http_client:
        yield await rig.wired(engine, http_client, **wiring)


async def start_run(runtime: Runtime, rig: Rig, input: str) -> str:
    """A run of the rig's principal in a session of its own (one nonterminal run per session, I10)."""
    return await runtime.start(rig.principal(), new_id("session"), input, new_id("key"))


class Router:
    """A census script for runs in flight at once: each request goes to the handler of the run's input, which
    its body carries."""

    def __init__(self, handlers: dict[str, Callable[[], Awaitable[Turn]]]) -> None:
        self.handlers = handlers

    async def __call__(self, sent: SentRequest) -> Turn:
        body = sent.body.decode()
        [handler] = [handler for marker, handler in self.handlers.items() if marker in body]
        return await handler()


def answer_after(gate: asyncio.Event, text: str) -> Callable[[], Awaitable[Turn]]:
    """A model that answers `text` once the test opens `gate`."""

    async def answer() -> Turn:
        await asyncio.wait_for(gate.wait(), timeout=WAIT_S)
        return Turn(text=text)

    return answer


class Hang:
    """A model that never answers (Hermes's `Hang`). It counts the requests it was asked and the ones whose task was
    cancelled while it waited."""

    def __init__(self) -> None:
        self.asked = 0
        self.cancelled = 0

    async def __call__(self) -> Turn:
        self.asked += 1
        try:
            await asyncio.sleep(HANG_S)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        raise AssertionError("the hung request was never cancelled")


def client_settings(db: RuntimeDb, tmp_path: Path) -> tuple[Path, HostSettings]:
    """A copy of `examples/assist_minimal` and the host's settings for it on `db`'s schema, with a client id of
    the test's own (`wiring_harness.settings_for`)."""
    root = copy_client(tmp_path)
    return root, settings_for(db.schema, tmp_path, root)


@asynccontextmanager
async def client_kernel(
    settings: HostSettings, root: Path, census: CensusTransport, clock: Clock
) -> AsyncIterator[Kernel]:
    """The client's kernel as a host builds it (`kernel_factory` entered inside `bootstrap`), its model `census`
    and its clock `clock`: a host of this process."""
    async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
        async with kernel_factory(load_client(root, "dev"), http_client=http, clock=clock)(host) as kernel:
            yield kernel


def on_client(root: Path, scenario: Callable[[], Awaitable[Any]]) -> Any:
    """`scenario()` on a loop of its own, with the client's folder on `sys.path` (compose imports its `tools`),
    put back after (`wiring_harness.restored_imports`)."""
    with restored_imports():
        put_client_on_path(root)
        return run_async(scenario())


def stored_kinds(db: RuntimeDb, run_id: str) -> list[str]:
    """The kinds of the run's stored messages, decoded as the SDK's (`Rig.stored`)."""
    payloads = [row["payload"] for row in db.rows("messages", "run_id = :r ORDER BY idx", {"r": run_id})]
    return [message.kind for message in ModelMessagesTypeAdapter.validate_json(json.dumps(payloads).encode())]


# --------------------------------------------------------------------------------------------
# The scanner
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_scanner_interrupts_expired_lease(worker_db: RuntimeDb) -> None:
    """A worker claims a run and dies (nothing renews its lease). The scanner's loop passes over it while the lease
    is live and leaves it `running`; once the lease runs out on runtime's clock, a pass recovers it: `interrupted` at
    generation + 1, the lease cleared, its segment ended `interrupted`, `run.interrupted` once."""
    client = new_id("client")
    clock = Clock()
    ports = Ports()

    async def go(engine: AsyncEngine) -> tuple[Any, dict[str, Any]]:
        worker_side = make_runtime(engine, Ports(), client_id=client, clock=clock)
        await worker_side.start(principal(client_id=client), new_id("session"), "hello", new_id("key"))
        [lease] = await worker_side.claim("worker-a", 1)
        scanner = Scanner(make_runtime(engine, ports, client_id=client, clock=clock), every_s=0.02)
        scanner.start()
        try:
            await asyncio.sleep(0.3)  # many passes while the lease is live
            live = await row(engine, lease.run_id)
            clock.advance(EXPIRED)
            await until(status_is(engine, lease.run_id, "interrupted"), "the scanner to interrupt the run")
        finally:
            await scanner.stop()
        return lease, live

    lease, live = worker_db.run(go)
    assert (live["status"], live["generation"], live["lease_owner"]) == ("running", lease.generation, "worker-a")
    run = worker_db.run_row(lease.run_id)
    assert (run["status"], run["generation"]) == ("interrupted", lease.generation + 1)
    assert (run["lease_owner"], run["lease_expires_at"], run["resume_requested"]) == (None, None, False)
    [segment] = worker_db.segments(lease.run_id)
    assert (segment["generation"], segment["end_reason"], segment["ended_at"]) == (
        lease.generation, "interrupted", clock.now,
    )
    types = event_types(worker_db, lease.run_id)
    assert types[-2:] == ["segment.ended", "run.interrupted"]
    assert types.count("run.interrupted") == 1
    assert ports.rejector.calls == []  # an interrupted run is not terminal: its approvals stay


@pytest.mark.postgres
def test_scanner_cancels_flagged_run_of_dead_worker(worker_db: RuntimeDb) -> None:
    """A cancel was asked for while the worker held the run (the flag 02.34's `cancel` sets), and the worker died
    before it saw it. Once the lease runs out, the scanner's pass recovers the run `cancelled`, never `interrupted`
    (design section 8.5 L875: a cancelled run stays cancelled): generation + 1, `reject_pending` in the same unit,
    `run.cancelled`; the reconcile seam is called for it; no claim takes it and it cannot be resumed."""
    client = new_id("client")
    clock = Clock()
    ports = Ports()
    reconciled: list[str] = []

    async def reconcile(run_id: str) -> tuple[str, ...]:
        reconciled.append(run_id)
        return ()

    async def go(engine: AsyncEngine) -> tuple[Any, Any, list[Any], BaseException | None]:
        worker_side = make_runtime(engine, Ports(), client_id=client, clock=clock)
        await worker_side.start(principal(client_id=client), new_id("session"), "hello", new_id("key"))
        [lease] = await worker_side.claim("worker-a", 1)
        async with engine.begin() as conn:
            await conn.execute(
                update(tables.runs).where(tables.runs.c.run_id == lease.run_id).values(cancel_requested=True)
            )
        clock.advance(EXPIRED)
        scanner = Scanner(make_runtime(engine, ports, client_id=client, clock=clock), every_s=60.0, reconcile=reconcile)
        scanned = await scanner.scan_once()
        refused: BaseException | None = None
        try:
            await worker_side.resume(lease.run_id, principal(client_id=client))
        except Conflict as error:
            refused = error
        return lease, scanned, await worker_side.claim("worker-b", 5), refused

    lease, scanned, claimed, refused = worker_db.run(go)
    assert scanned.recovered == ((lease.run_id, RunStatus.CANCELLED),)
    assert scanned.limited == ()
    run = worker_db.run_row(lease.run_id)
    assert (run["status"], run["generation"], run["lease_owner"]) == ("cancelled", lease.generation + 1, None)
    assert ports.rejector.calls == [(lease.run_id, Scope.system(client), "cancelled")]
    assert ports.emit.types() == ["segment.ended", "run.cancelled"]
    assert reconciled == [lease.run_id]
    assert claimed == []
    assert isinstance(refused, Conflict)  # an ended run is not resumed (its kind is 02.35's)


@pytest.mark.postgres
def test_deadline_sweep_limits_interrupted_run(worker_db: RuntimeDb) -> None:
    """The deadline sweep (runtime-hosts.md L58: `interrupted` -> `limit_reached(deadline)`, by the scanner). The
    run's worker died after the frontier stored a response with text; the scanner recovers it `interrupted`. While
    its deadline (`runs.deadline`, the absolute deadline `start` took from the root scope) is ahead on runtime's
    clock the sweep leaves it; at the deadline (`deadline <= now`, the instant budget's admission refuses at) the
    next pass ends it `limit_reached` with `LimitReason.DEADLINE`, its partial output as the result, the resume
    request cleared, `reject_pending` in the same unit and `run.limit_reached` (the run's generation, the segment
    `recover` ended, the reason). A later pass changes nothing. An `interrupted` run whose deadline is ahead, and a
    run in another status, are left alone; the limited run cannot be resumed."""
    rig = Rig(worker_db, [Turn(text=SAID, calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked")])
    crashed = rig.execute(budget_type=CountingBudget, crash_after_frontier=True)
    assert isinstance(crashed.error, SimulatedCrash)
    lease = crashed.lease
    ahead = worker_db.seed_run(new_id("session"), "interrupted", client_id=rig.client_id)
    worker_db.execute(
        update(tables.runs).where(tables.runs.c.run_id == ahead).values(deadline=DEADLINE + timedelta(hours=1))
    )
    # 03.08 now sweeps waiting approvals too; unresolved reconciliation remains
    # the nonterminal state with no deadline exit (design 8.2).
    blocked = worker_db.seed_run(new_id("session"), "needs_reconciliation", client_id=rig.client_id)
    ports = Ports()

    async def go(engine: AsyncEngine) -> tuple[list[Any], dict[str, Any], BaseException | None]:
        scanner = Scanner(make_runtime(engine, ports, client_id=rig.client_id, clock=rig.clock), every_s=60.0)
        passes = []
        rig.clock.advance(EXPIRED)
        passes.append(await scanner.scan_once())  # the lease ran out: recovered, the deadline ahead
        rig.clock.now = DEADLINE - timedelta(microseconds=1)
        passes.append(await scanner.scan_once())
        interrupted = await row(engine, lease.run_id)
        rig.clock.now = DEADLINE
        passes.append(await scanner.scan_once())
        passes.append(await scanner.scan_once())
        refused: BaseException | None = None
        try:
            await make_runtime(engine, Ports(), client_id=rig.client_id).resume(lease.run_id, rig.principal())
        except Conflict as error:
            refused = error
        return passes, interrupted, refused

    passes, interrupted, refused = worker_db.run(go)
    assert [(each.recovered, each.limited) for each in passes] == [
        (((lease.run_id, RunStatus.INTERRUPTED),), ()), ((), ()), ((), (lease.run_id,)), ((), ()),
    ]
    assert (interrupted["status"], interrupted["generation"]) == ("interrupted", lease.generation + 1)
    run = worker_db.run_row(lease.run_id)
    assert (run["status"], run["limit_reason"], run["result"]) == ("limit_reached", "deadline", SAID)
    assert (run["generation"], run["resume_requested"], run["lease_owner"]) == (lease.generation + 1, False, None)
    assert run["revision"] == interrupted["revision"] + 1
    [last] = worker_db.events(lease.run_id)[-1:]
    assert (last["type"], last["segment_id"], last["payload"]) == (
        "run.limit_reached", lease.segment_id,
        {"generation": lease.generation + 1, "segment_id": lease.segment_id, "limit_reason": "deadline"},
    )
    assert ports.rejector.calls[-1] == (lease.run_id, Scope.system(rig.client_id), "limit_reached")
    result = rig.result(lease.run_id)
    assert (result.status, result.limit_reason, result.output, result.partial) == (
        RunStatus.LIMIT_REACHED, LimitReason.DEADLINE, SAID, SAID
    )
    assert worker_db.run_row(ahead)["status"] == "interrupted"
    assert worker_db.run_row(blocked)["status"] == "needs_reconciliation"
    assert isinstance(refused, Conflict)  # an ended run is not resumed (its kind is 02.35's)


@pytest.mark.postgres
def test_deadline_sweep_survives_an_undecodable_run(
    worker_db: RuntimeDb, caplog: pytest.LogCaptureFixture
) -> None:
    """One bad run must not stop the deadline sweep (Hermes `run_daemon`: "Don't let any single tick kill the
    daemon"; the sweep's loop is `recover`'s per-run shape). Three overdue `interrupted` runs, in deadline order: the
    first has a stored message that cannot be decoded (after a good response with text), the second has no segment
    for the sweep to name, the third is healthy. The sweep ends the first `limit_reached(deadline)` with no partial
    output (`result` is `None`, never the good response before the bad message) and one WARNING naming the run and
    the error's class, and the third with its partial output. The second fails inside its unit, which rolls back:
    it stays `interrupted`, with no event, and one WARNING naming the run and the error's class. No log line holds
    a stored payload or a message's text, and the next pass is as the first."""
    client = new_id("client")
    clock = Clock()
    ports = Ports()
    garbled = "garbled-payload-t0241"

    request = stored_payload(ModelRequest(parts=[UserPromptPart("hello")]))
    answer = stored_payload(ModelResponse(parts=[TextPart(SAID)]))

    async def seed(engine: AsyncEngine) -> tuple[RunLease, RunLease]:
        """Two claimed runs with their messages, the first one's last message garbled and its deadline the earlier."""
        worker_side = make_runtime(engine, Ports(), client_id=client, clock=clock)
        sessions = [new_id("session") for _ in range(2)]
        for session_id in sessions:
            await worker_side.start(principal(client_id=client), session_id, "hello", new_id("key"))
        first, second = await worker_side.claim("worker-a", 2)
        async with engine.begin() as conn:
            for lease, session_id, deadline, payloads in (
                (first, sessions[0], DEADLINE - timedelta(minutes=2), [request, answer, {"kind": garbled}]),
                (second, sessions[1], DEADLINE, [request, answer]),
            ):
                await conn.execute(
                    update(tables.runs).where(tables.runs.c.run_id == lease.run_id).values(**deadline_values(deadline))
                )
                for idx, payload in enumerate(payloads):
                    await conn.execute(insert(tables.messages).values(
                        client_id=client, tenant_id="t1", run_id=lease.run_id, idx=idx,
                        session_id=session_id, segment_id=lease.segment_id, payload=payload,
                        sdk_version=SDK_VERSION,
                    ))
        return first, second

    poison_lease, healthy_lease = worker_db.run(seed)
    poison, healthy = poison_lease.run_id, healthy_lease.run_id
    no_segment = worker_db.seed_run(new_id("session"), "interrupted", client_id=client)
    worker_db.execute(update(tables.runs).where(tables.runs.c.run_id == no_segment).values(
        **deadline_values(DEADLINE - timedelta(minutes=1))
    ))
    before = worker_db.run_row(no_segment)

    async def go(engine: AsyncEngine) -> list[Any]:
        scanner = Scanner(make_runtime(engine, ports, client_id=client, clock=clock), every_s=60.0)
        clock.advance(EXPIRED)
        passes = [await scanner.scan_once()]  # the leases ran out: both recovered, the deadlines ahead
        clock.now = DEADLINE
        passes.append(await scanner.scan_once())
        passes.append(await scanner.scan_once())
        return passes

    with caplog.at_level(logging.WARNING):
        passes = worker_db.run(go)
    assert [(each.recovered, each.limited) for each in passes[1:]] == [((), (poison, healthy)), ((), ())]
    ended = {run_id: worker_db.run_row(run_id) for run_id in (poison, healthy)}
    assert [(run["status"], run["limit_reason"]) for run in ended.values()] == [("limit_reached", "deadline")] * 2
    assert (ended[poison]["result"], ended[healthy]["result"]) == (None, SAID)
    for lease in (poison_lease, healthy_lease):
        [last] = worker_db.events(lease.run_id)[-1:]
        assert (last["type"], last["segment_id"], last["payload"]) == (
            "run.limit_reached", lease.segment_id,
            {"generation": lease.generation + 1, "segment_id": lease.segment_id, "limit_reason": "deadline"},
        )
    assert worker_db.run_row(no_segment) == before  # rolled back: nothing written
    assert worker_db.events(no_segment) == []
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert sum(poison in line and "ValidationError" in line for line in warnings) == 1, warnings
    assert sum(no_segment in line and "NoResultFound" in line for line in warnings) == 2, warnings  # each pass
    assert not [line for line in warnings if garbled in line or SAID in line], warnings


@pytest.mark.postgres
def test_deadline_sweep_never_stores_the_answer_signal_marker(worker_db: RuntimeDb) -> None:
    """The sweep ends a run from its stored messages (`partial_output`), which hold the
    model's raw text. The answer signal marker is the platform's syntax and leaves every stored answer, so the partial output
    the sweep writes (read by `/api/runs/{id}` and by a parent through a child's `partial`) holds none of it."""
    marked = SAID + "\n[[answer-signal confidence=low resolved=no sentiment=neutral]]"
    rig = Rig(worker_db, [Turn(text=marked, calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked")])
    crashed = rig.execute(budget_type=CountingBudget, crash_after_frontier=True)
    assert isinstance(crashed.error, SimulatedCrash)
    lease = crashed.lease

    async def go(engine: AsyncEngine) -> None:
        scanner = Scanner(make_runtime(engine, Ports(), client_id=rig.client_id, clock=rig.clock), every_s=60.0)
        rig.clock.advance(EXPIRED)
        await scanner.scan_once()
        rig.clock.now = DEADLINE
        await scanner.scan_once()

    worker_db.run(go)
    run = worker_db.run_row(lease.run_id)
    assert (run["status"], run["result"]) == ("limit_reached", SAID)
    assert "signal" not in worker_db.events(lease.run_id)[-1]["payload"]


@pytest.mark.postgres
def test_deadline_sweep_keeps_an_earlier_stop_reason(worker_db: RuntimeDb) -> None:
    """A run whose frontier set a stop (`runs.stop_reason`, here `tool_calls`: a refused tool-call count) and
    whose worker died before it ended the run is recovered `interrupted`, the stop kept. Past its deadline the sweep
    ends it `limit_reached` with that earlier reason, never `deadline` over it (the sweep ends
    `COALESCE(stop_reason, 'deadline')`), and `run.limit_reached` names the same reason; `stop_reason` itself is left
    as it was. A run with no stop ends `deadline` (`test_deadline_sweep_survives_an_undecodable_run`)."""
    client = new_id("client")
    clock = Clock()
    who = principal(client_id=client)

    async def go(engine: AsyncEngine) -> tuple[RunLease, Any, Any, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        await runtime.start(who, new_id("session"), "hello", new_id("key"))
        [lease] = await runtime.claim("worker-a", 1)
        async with engine.begin() as conn:  # the frontier's write (02.35b), then the worker dies
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == lease.run_id).values(
                stop_reason=LimitReason.TOOL_CALLS.value
            ))
        scanner = Scanner(runtime, every_s=60.0)
        clock.advance(EXPIRED)
        recovered = await scanner.scan_once()  # the lease ran out: interrupted, the deadline ahead
        clock.now = DEADLINE
        swept = await scanner.scan_once()
        return lease, recovered, swept, await runtime.result(lease.run_id, who)

    lease, recovered, swept, result = worker_db.run(go)
    assert (recovered.recovered, swept.limited) == (((lease.run_id, RunStatus.INTERRUPTED),), (lease.run_id,))
    run = worker_db.run_row(lease.run_id)
    assert (run["status"], run["limit_reason"], run["stop_reason"]) == ("limit_reached", "tool_calls", "tool_calls")
    [last] = worker_db.events(lease.run_id)[-1:]
    assert (last["type"], last["payload"]) == (
        "run.limit_reached",
        {"generation": lease.generation + 1, "segment_id": lease.segment_id, "limit_reason": "tool_calls"},
    )
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason.TOOL_CALLS)


@pytest.mark.postgres
def test_two_scanner_loops_recover_a_run_once(worker_db: RuntimeDb) -> None:
    """Two scanners (two hosts, each with its own engine) pass over the same expired lease again and again; the run
    is recovered once: generation + 1 once, one segment ended, one `run.interrupted` (02.35's `recover` is a
    compare-and-set on the run's status and lease)."""
    client = new_id("client")
    clock = Clock()

    async def go(engine: AsyncEngine) -> Any:
        worker_side = make_runtime(engine, Ports(), client_id=client, clock=clock)
        await worker_side.start(principal(client_id=client), new_id("session"), "hello", new_id("key"))
        [lease] = await worker_side.claim("worker-a", 1)
        clock.advance(EXPIRED)
        other = worker_db.engine()
        scanners = [
            Scanner(make_runtime(each, Ports(), client_id=client, clock=clock), every_s=0.01)
            for each in (engine, other)
        ]
        try:
            for scanner in scanners:
                scanner.start()
            await until(status_is(engine, lease.run_id, "interrupted"), "a scanner to interrupt the run")
            await asyncio.sleep(0.2)  # both go on passing
        finally:
            for scanner in scanners:
                await scanner.stop()
            await other.dispose()
        return lease

    lease = worker_db.run(go)
    run = worker_db.run_row(lease.run_id)
    assert (run["status"], run["generation"]) == ("interrupted", lease.generation + 1)
    types = event_types(worker_db, lease.run_id)
    assert (types.count("run.interrupted"), types.count("segment.ended")) == (1, 1)


# --------------------------------------------------------------------------------------------
# The worker
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_worker_claims_up_to_its_limit(worker_db: RuntimeDb) -> None:
    """The claim limit is a live cap on the runs the worker holds (Hermes `_tick_spawn_budget`: running plus this
    tick's, not a per-tick budget): with a limit of 2 and three admitted runs, the two oldest are claimed and the
    third waits `admitted` through many claim passes; when one ends, its slot claims the third."""

    async def go(engine: AsyncEngine) -> tuple[dict[str, str], list[str], str]:
        gates = {name: asyncio.Event() for name in ("run-a", "run-b", "run-c")}
        rig = Rig(worker_db, [Router({name: answer_after(gate, name) for name, gate in gates.items()})] * 3)
        async with deployment(rig, engine) as runtime:
            ids = {name: await start_run(runtime, rig, name) for name in gates}
            held = worker(runtime, claim_limit=2)
            held.start()
            try:
                await until(lambda: len(held.running) == 2, "two runs claimed")
                await asyncio.sleep(0.3)  # six claim passes with no free slot
                first = sorted(held.running)
                third = await status(engine, ids["run-c"])
                gates["run-a"].set()
                await until(status_is(engine, ids["run-c"], "running"), "the freed slot to claim the third run")
                gates["run-b"].set()
                gates["run-c"].set()
                for run_id in ids.values():
                    await until(status_is(engine, run_id, "completed"), "every run to complete")
            finally:
                for gate in gates.values():
                    gate.set()
                await held.stop()
        return ids, first, third

    ids, first, third = worker_db.run(go)
    assert first == sorted([ids["run-a"], ids["run-b"]])
    assert third == "admitted"
    assert [worker_db.run_row(run_id)["result"] for run_id in ids.values()] == ["run-a", "run-b", "run-c"]


@pytest.mark.postgres
def test_lost_renewal_cancels_only_its_run(worker_db: RuntimeDb) -> None:
    """Two runs in flight; one loses its lease (it ran out on runtime's clock, so its next renewal is refused). The
    worker cancels that run's task only, writes nothing to it (it is the scanner's now: still `running`, same
    generation, and a scan recovers it), and goes on: the other run completes, and a run started afterwards is
    claimed and completed."""

    async def go(engine: AsyncEngine) -> tuple[dict[str, str], Hang, set[str], dict[str, Any], Any]:
        gate = asyncio.Event()
        hang = Hang()
        rig = Rig(worker_db, [Router({"run-keep": answer_after(gate, "kept"), "run-lose": hang,
                                      "run-later": answer_after(gate, "later")})] * 3)
        async with deployment(rig, engine) as runtime:
            ids = {name: await start_run(runtime, rig, name) for name in ("run-keep", "run-lose")}
            held = worker(runtime)
            held.start()
            try:
                await until(lambda: len(rig.census.requests) == 2 and hang.asked == 1, "both model requests in flight")
                async with engine.begin() as conn:
                    await conn.execute(update(tables.runs).where(tables.runs.c.run_id == ids["run-lose"]).values(
                        lease_expires_at=rig.clock.now
                    ))
                await until(lambda: hang.cancelled == 1, "the lost run's task to be cancelled")
                await until(lambda: ids["run-lose"] not in held.running, "the worker to let the lost run go")
                still = set(held.running)
                gate.set()
                await until(status_is(engine, ids["run-keep"], "completed"), "the other run to complete")
                ids["run-later"] = await start_run(runtime, rig, "run-later")
                await until(status_is(engine, ids["run-later"], "completed"), "a later run to be claimed and completed")
            finally:
                gate.set()
                await held.stop()
            lost = await row(engine, ids["run-lose"])
            scanned = await Scanner(runtime, every_s=60.0).scan_once()
        return ids, hang, still, lost, scanned

    ids, hang, still, lost, scanned = worker_db.run(go)
    assert still == {ids["run-keep"]}
    assert (hang.asked, hang.cancelled) == (1, 1)
    assert (lost["status"], lost["generation"], lost["lease_owner"]) == ("running", 1, WORKER_ID)
    assert scanned.recovered == ((ids["run-lose"], RunStatus.INTERRUPTED),)
    assert worker_db.run_row(ids["run-keep"])["result"] == "kept"
    assert worker_db.run_row(ids["run-later"])["result"] == "later"


@pytest.mark.postgres
def test_worker_stop_drains_then_releases_its_leases(worker_db: RuntimeDb) -> None:
    """`stop` stops claiming (a run started during the drain stays `admitted`), lets the runs in flight finish
    within the drain (one completes), then releases the lease of each run still going (its expiry is now on
    runtime's clock; the run is still `running` at its generation, held by the worker) and cancels its task. The
    scanner then recovers it at once, with no time passing on the clock: crash and stop share one path."""

    async def go(engine: AsyncEngine) -> tuple[dict[str, str], str, dict[str, Any], Hang, frozenset[str], Any]:
        gate = asyncio.Event()
        hang = Hang()
        rig = Rig(worker_db, [Router({"run-finish": answer_after(gate, "finished"), "run-stuck": hang})] * 2)
        async with deployment(rig, engine) as runtime:
            ids = {name: await start_run(runtime, rig, name) for name in ("run-finish", "run-stuck")}
            held = worker(runtime, drain_s=2.0)
            held.start()
            await until(lambda: len(rig.census.requests) == 2, "both model requests in flight")
            stopping = asyncio.ensure_future(held.stop())
            await asyncio.sleep(0.2)  # the claim loop has ended
            ids["run-late"] = await start_run(runtime, rig, "run-late")
            await asyncio.sleep(0.3)  # six claim intervals
            late = await status(engine, ids["run-late"])
            gate.set()  # the finishing run ends within the drain
            await asyncio.wait_for(stopping, timeout=WAIT_S)
            released = await row(engine, ids["run-stuck"])
            scanned = await Scanner(runtime, every_s=60.0).scan_once()
        return ids, late, released, hang, held.running, scanned

    ids, late, released, hang, running, scanned = worker_db.run(go)
    assert late == "admitted"
    assert worker_db.run_row(ids["run-finish"])["result"] == "finished"
    assert (released["status"], released["generation"], released["lease_owner"]) == ("running", 1, WORKER_ID)
    assert released["lease_expires_at"] == Clock().now  # released: it runs out now, on the fake clock
    assert (hang.asked, hang.cancelled) == (1, 1)
    assert running == frozenset()
    assert scanned.recovered == ((ids["run-stuck"], RunStatus.INTERRUPTED),)


@pytest.mark.postgres
def test_release_folds_the_active_time(worker_db: RuntimeDb) -> None:
    """`release` folds the run's active time in its one fenced write: `active_time_s` gains the time since
    `active_since`, and `active_since` becomes NULL, as `recover` and an end leave a run no task holds. On runtime's
    stopped clock: claimed, 5 s later released, the run holds 5.0 s with no `active_since` (the lease runs out now,
    the generation and the revision unchanged). The scanner's `recover` then adds nothing: its estimate runs from
    the last renewal (`lease_expires_at` - the lease), which for a released run is before the claim, so without the
    fold the 5 s would be lost. After `resume` and a new claim, 3 s more and a second release make 8.0 s: nothing
    is counted twice or lost."""
    client = new_id("client")
    clock = Clock()
    who = principal(client_id=client)

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        run_id = await runtime.start(who, new_id("session"), "hello", new_id("key"))
        [lease] = await runtime.claim("worker-a", 1)
        claimed = await row(engine, run_id)
        clock.advance(5.0)
        seen: dict[str, Any] = {"claimed": claimed, "released": await runtime.release(lease)}
        seen["after_release"] = await row(engine, run_id)
        seen["recovered"] = await runtime.recover(run_id)
        seen["after_recover"] = await row(engine, run_id)
        await runtime.resume(run_id, who)
        [again] = await runtime.claim("worker-b", 1)
        seen["reclaimed"] = await row(engine, run_id)
        clock.advance(3.0)
        seen["released_again"] = await runtime.release(again)
        seen["final"] = await row(engine, run_id)
        return seen

    seen = worker_db.run(go)
    claimed, released = seen["claimed"], seen["after_release"]
    released_at = Clock().now + timedelta(seconds=5)
    assert (claimed["active_time_s"], claimed["active_since"]) == (0.0, Clock().now)
    assert seen["released"] is True
    assert (released["active_time_s"], released["active_since"]) == (5.0, None)
    assert (released["status"], released["lease_expires_at"]) == ("running", released_at)
    assert (released["generation"], released["revision"]) == (claimed["generation"], claimed["revision"])
    assert seen["recovered"] is RunStatus.INTERRUPTED
    assert (seen["after_recover"]["active_time_s"], seen["after_recover"]["active_since"]) == (5.0, None)
    assert (seen["reclaimed"]["active_time_s"], seen["reclaimed"]["active_since"]) == (5.0, released_at)
    assert seen["released_again"] is True
    assert (seen["final"]["active_time_s"], seen["final"]["active_since"]) == (8.0, None)


@pytest.mark.parametrize("claim_every_s", [0.0, -1.0])
def test_worker_refuses_a_claim_interval_that_is_not_positive(claim_every_s: float) -> None:
    """A claim interval of zero or less would make the claim loop spin with no wait between passes, so the worker
    refuses it when it is built, as it refuses a claim limit below one (`ValueError` naming the argument)."""
    runtime: Any = object()
    with pytest.raises(ValueError, match="claim_every_s"):
        Worker(runtime, claim_every_s=claim_every_s)
    Worker(runtime, claim_every_s=0.001)  # any positive interval is accepted


class FlakyRuntime:
    """A runtime whose store fails the first time each of the loops' calls is made, and then has nothing to do."""

    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()

    def _call(self, name: str) -> list[Any]:
        self.calls[name] += 1
        if self.calls[name] == 1:
            raise StateUnavailable(commit_unknown=False)
        return []

    async def claim(self, worker_id: str, n: int) -> list[Any]:
        return self._call("claim")

    async def _claim_for_worker(self, worker_id: str, n: int) -> list[Any]:
        return await self.claim(worker_id, n)

    async def expired_leases(self) -> list[str]:
        return self._call("expired_leases")

    async def reconciliation_candidates(self) -> list[str]:
        return self._call("reconciliation_candidates")

    async def sweep_deadlines(self) -> list[str]:
        return self._call("sweep_deadlines")

    async def sweep_approvals(self) -> None:
        self._call("sweep_approvals")

    async def _sweep_child_trees(self) -> None:
        self._call("child_trees")

    async def _sweep_child_allocations(self) -> None:
        self._call("child_allocations")


def test_a_failed_pass_or_claim_does_not_stop_the_loops(caplog: pytest.LogCaptureFixture) -> None:
    """A claim or a scan that fails (the store went away) is one WARNING naming the error's class, and the loop goes
    on at its next interval (Hermes `run_daemon`: "Don't let any single tick kill the daemon")."""
    runtime: Any = FlakyRuntime()

    async def go() -> None:
        loops = [worker(runtime, claim_every_s=0.01), Scanner(runtime, every_s=0.01)]
        for loop in loops:
            loop.start()
        try:
            await until(
                lambda: min(runtime.calls[name] for name in (
                    "claim", "expired_leases", "reconciliation_candidates", "sweep_deadlines")) >= 3,
                "both loops to go on after a failure",
            )
        finally:
            for loop in loops:
                await loop.stop()

    with caplog.at_level(logging.WARNING, logger="agentogami.hosts"):
        run_async(go())
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert sum("claim failed" in line and "StateUnavailable" in line for line in warnings) == 1, warnings
    assert sum("scan failed" in line and "StateUnavailable" in line for line in warnings) >= 1, warnings


@pytest.mark.postgres
def test_serve_starts_the_scanner_then_the_worker_and_stops_them_first(
    worker_db: RuntimeDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """`serve` enters the kernel (`kernel_factory`, 02.42a) once bootstrap has built the ports, starts the scanner,
    then the worker, both on `kernel.runtime` (the one runtime the kernel built, whose `execute` holds the run's
    task, so a cancel's signal reaches it), then says it is ready; on stop it stops them in reverse order (the
    worker first: its drain and release, then the scanner, whose last pass recovers what the worker released),
    before the kernel and the ports go."""
    from agentogami.hosts import __main__ as host_main

    order: list[str] = []
    given: dict[str, Any] = {}

    class RecordingScanner(Scanner):
        def __init__(self, runtime: Runtime, **kwargs: Any) -> None:
            given["scanner"] = runtime
            super().__init__(runtime, **kwargs)

        def start(self) -> None:
            order.append("scanner.start")
            super().start()

        async def stop(self) -> None:
            order.append("scanner.stop")
            await super().stop()

    class RecordingWorker(Worker):
        def __init__(self, runtime: Runtime, **kwargs: Any) -> None:
            given["worker"] = runtime
            super().__init__(runtime, **kwargs)

        def start(self) -> None:
            order.append("worker.start")
            super().start()

        async def stop(self) -> None:
            order.append("worker.stop")
            await super().stop()

    monkeypatch.setattr(host_main, "Scanner", RecordingScanner)
    monkeypatch.setattr(host_main, "Worker", RecordingWorker)
    root, settings = client_settings(worker_db, tmp_path)

    def ready() -> bool:
        return any("host ready" in record.getMessage() for record in caplog.records)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http:
            factory = kernel_factory(load_client(root, "dev"), http_client=http, clock=Clock())

            @asynccontextmanager
            async def kernel(host: Host) -> AsyncIterator[Kernel]:
                async with factory(host) as built:
                    order.append("kernel.enter")
                    given["kernel"] = built
                    try:
                        yield built
                    finally:
                        order.append("kernel.exit")

            stop = asyncio.Event()
            task = asyncio.ensure_future(host_main.serve(settings, stop, secrets=key_secrets(), kernel=kernel))
            await until(lambda: ready() or task.done(), "the ready line")
            assert not task.done(), task
            order.append("ready")
            stop.set()
            await asyncio.wait_for(task, timeout=WAIT_S)

    with caplog.at_level(logging.INFO, logger="agentogami.hosts"):
        on_client(root, scenario)
    assert order == [
        "kernel.enter", "scanner.start", "worker.start", "ready", "worker.stop", "scanner.stop", "kernel.exit",
    ]
    runtime = given["kernel"].runtime
    assert isinstance(runtime.default, Runtime)
    assert runtime.default._spec_ref == given["kernel"].spec_ref
    assert given["worker"] is runtime, "the worker runs on kernel.runtime"
    assert given["scanner"] is runtime, "the scanner runs on kernel.runtime"
    assert not [r for r in caplog.records if "no kernel" in r.getMessage()], "a host with a kernel is not idle"


# --------------------------------------------------------------------------------------------
# A host process: SIGTERM and SIGKILL
# --------------------------------------------------------------------------------------------

# The host a subprocess test runs: what `python -m agentogami.hosts`'s `main` runs (the settings and the client's
# files from the environment, the client's folder on `sys.path`, then `serve` under `run_host` with the client's
# kernel), with two swaps in the kernel factory: a model that never answers (the census transport, the factory's
# `http_client`) and runtime's fake clock, stopped (`clock`), unless `T0241_WALL` is set: then the host is on the wall
# clock as production is, which gives its runtime the scanner's skew margin (H1-12), and notes that margin in the file
# `T0241_GRACE`. Once the run's model request is in flight it creates the barrier file. No lease runs out on its own
# in the host, so a run the host leaves `interrupted` was released by its stop.
CHILD = """
import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ["T0241_HARNESS"])

import contextlib

import httpx
from runtime_harness import Clock

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.hosts.__main__ import serve
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.loop import run_host
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import kernel_factory
from agentogami.testing.census.models import CensusTransport, Text


async def hang(sent):
    Path(os.environ["T0241_BARRIER"]).touch()
    await asyncio.sleep(float(os.environ["T0241_HANG_S"]))
    return Text("never sent")


async def host():
    settings = HostSettings.from_env()
    client = load_client(settings.client_root, settings.env)
    put_client_on_path(client.root)
    async with httpx.AsyncClient(transport=CensusTransport("anthropic", [hang])) as http_client:
        factory = kernel_factory(client, http_client=http_client, clock=None if os.environ.get("T0241_WALL") else Clock())

        @contextlib.asynccontextmanager
        async def noting(host):
            async with factory(host) as kernel:
                Path(os.environ["T0241_GRACE"]).write_text(str(kernel.runtime._scan_grace.total_seconds()))
                yield kernel

        await serve(
            settings, asyncio.Event(), secrets=EnvSecretResolver(os.environ),
            database_ref=client.deploy.state.postgres_dsn, kernel=noting,
        )


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
run_host(host())
sys.exit(0)
"""


def host_environ(settings: HostSettings, root: Path, barrier: Path, *, wall: bool = False) -> dict[str, str]:
    """The host's environment: this process's without any AGENTOGAMI_* variable, the settings' database, client and
    artifacts, the client's copy at `root` and its fake provider key, a 0.5 s drain, a claim every 0.1 s, a
    scanner that passes at start and at stop only, and the API on a free port."""
    environ = {
        key: value for key, value in os.environ.items() if not key.startswith("AGENTOGAMI_") and key != "DATABASE_URL"
    }
    inherited = environ.get("PYTHONPATH")
    assert settings.database_url is not None
    environ.update({
        "PYTHONPATH": f"{PACKAGE_ROOT}{os.pathsep}{inherited}" if inherited else str(PACKAGE_ROOT),
        "PYTHONUNBUFFERED": "1",
        "AGENTOGAMI_DATABASE_URL": settings.database_url,
        "AGENTOGAMI_CLIENT_ID": settings.client_id,
        "AGENTOGAMI_ARTIFACTS_DIR": str(settings.artifacts_dir),
        "AGENTOGAMI_CLIENT_ROOT": str(root),
        KEY_VARIABLE: FAKE_KEY,
        "AGENTOGAMI_DRAIN_S": "0.5",
        "AGENTOGAMI_CLAIM_EVERY_S": "0.1",
        "AGENTOGAMI_SCAN_EVERY_S": "3600",
        "AGENTOGAMI_PORT": "0",  # the host's API (02.42) on a port the OS picks
        "T0241_HARNESS": _RUNTIME_TESTS,
        "T0241_BARRIER": str(barrier),
        "T0241_HANG_S": str(HANG_S),
        "T0241_GRACE": str(barrier) + ".grace",
        **({"T0241_WALL": "1"} if wall else {}),
    })
    return environ


def start_one(settings: HostSettings, root: Path, clock: Clock | None = None) -> str:
    """One run of the client's principal, admitted and waiting for a worker, started through the client's kernel
    (the spec the host runs) on runtime's clock (`clock`, stopped at `NOW` unless a test gives another)."""

    async def go() -> str:
        async with client_kernel(settings, root, CensusTransport("anthropic", []), clock or Clock()) as kernel:
            return await kernel.runtime.start(
                client_principal(settings.client_id), new_id("session"), "hello", new_id("key")
            )

    return on_client(root, go)


def resume_and_finish(settings: HostSettings, root: Path, run_id: str) -> CensusTransport:
    """The run's subject resumes it, and a worker on the kernel of this process (a new host) claims it and
    completes it with a model that answers `done`. Returns that model, which saw the requests."""
    census = CensusTransport("anthropic", [Text("done")])

    async def go() -> None:
        async with client_kernel(settings, root, census, Clock()) as kernel:
            await kernel.runtime.resume(run_id, client_principal(settings.client_id))
            held = worker(kernel.runtime, worker_id="worker-b")
            held.start()
            try:
                await until(status_is(kernel.host.engine, run_id, "completed"), "the resumed run to complete")
            finally:
                await held.stop()

    on_client(root, go)
    return census


def assert_completed_once(db: RuntimeDb, run_id: str, census: CensusTransport, generation: int) -> None:
    """The resumed run completed once, at `generation`: the stored request sent again (one model request), stored
    once, one `run.completed`."""
    run = db.run_row(run_id)
    assert (run["status"], run["result"], run["generation"]) == ("completed", "done", generation)
    assert len(census.requests) == 1
    assert stored_kinds(db, run_id) == ["request", "response"]
    assert event_types(db, run_id).count("run.completed") == 1


def _stop_signal() -> int:
    # Windows: a parent can send a child only Ctrl+Break, to a new process group; the host takes SIGBREAK as its
    # stop (agentogami/hosts/loop.py:STOP_SIGNALS), as test_bootstrap.py's signal test sends it.
    return signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM


@pytest.mark.postgres
@pytest.mark.parametrize("wall", [False, True], ids=["fake-clock", "wall-clock-with-the-scan-grace"])
def test_sigterm_drains_then_interrupts(worker_db: RuntimeDb, tmp_path: Path, wall: bool) -> None:
    """A host with a run in flight gets SIGTERM (on Windows Ctrl+Break, which it takes as SIGBREAK). It stops
    claiming, drains for `AGENTOGAMI_DRAIN_S`, releases the lease of the run still going and cancels its task, and its
    scanner's last pass recovers it: the host exits 0, well inside the lease, and leaves the run `interrupted` at
    generation + 1 with its lease cleared, though the lease never ran out on the host's clock. `interrupted`, not
    `cancelled`: a task cancelled by a drain writes nothing (02.34's ending rule; only `cancel_requested` ends a run
    `cancelled`). `resume` then completes it once, in another host.

    The second case is production's wiring (H1-12): the host is on the wall clock, so its runtime waits the scanner's
    skew margin (`RECOVER_GRACE_S`, noted by the host in a file) before it takes an expired lease, and the stop's
    `release` writes the lease that far in the past: the last scan pass still leaves the run `interrupted` at once."""
    root, settings = client_settings(worker_db, tmp_path)
    run_id = start_one(settings, root, Clock(datetime.now(timezone.utc)) if wall else None)
    barrier = tmp_path / "in-flight"
    log = tmp_path / "host.log"
    with log.open("w", encoding="utf-8") as out:
        process = subprocess.Popen(
            [sys.executable, "-c", CHILD],
            env=host_environ(settings, root, barrier, wall=wall),
            cwd=str(PACKAGE_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
        )
    try:
        wait_for(barrier.exists, what="the run's model request in flight", child=process)
        held = worker_db.run_row(run_id)
        process.send_signal(_stop_signal())
        signalled = time.monotonic()
        code = process.wait(timeout=CHILD_DEADLINE)
        took = time.monotonic() - signalled
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=CHILD_DEADLINE)
    output = log.read_text(encoding="utf-8", errors="replace")
    assert code == 0, output
    assert "Traceback" not in output, output
    assert "stopping: received" in output, output
    assert took < LEASE_S, output
    assert float(Path(str(barrier) + ".grace").read_text()) == (RECOVER_GRACE_S if wall else 0.0)
    assert (held["status"], held["generation"]) == ("running", 1)
    run = worker_db.run_row(run_id)
    assert (run["status"], run["generation"], run["lease_owner"], run["lease_expires_at"]) == (
        "interrupted", 2, None, None,
    )
    assert (run["cancel_requested"], run["limit_reason"]) == (False, None)
    [segment] = worker_db.segments(run_id)
    assert (segment["worker"], segment["end_reason"]) == (held["lease_owner"], "interrupted")
    types = event_types(worker_db, run_id)
    assert types[-2:] == ["segment.ended", "run.interrupted"]
    assert "run.cancelled" not in types
    assert stored_kinds(worker_db, run_id) == ["request"]  # the checkpoint's, before the request

    finisher = resume_and_finish(settings, root, run_id)

    assert_completed_once(worker_db, run_id, finisher, generation=3)


@pytest.mark.postgres
def test_kill_leaves_resumable_interrupted_run(worker_db: RuntimeDb, tmp_path: Path) -> None:
    """A host with a run in flight is killed (SIGKILL; `TerminateProcess` on Windows: 00.8's harness), so no handler
    runs and the lease stays. The scanner leaves the run while the lease is live, and once it runs out recovers it
    `interrupted`; `resume` then completes it once, and a later pass finds nothing (Hermes's SIGKILL test: the
    reclaim comes after the claim expires, and the retry completes once)."""
    root, settings = client_settings(worker_db, tmp_path)
    run_id = start_one(settings, root)
    barrier = tmp_path / "in-flight"
    child = spawn_child(CHILD, env=host_environ(settings, root, barrier), cwd=PACKAGE_ROOT)
    kill_at_barrier(child, barrier, what="the host with the run's model request in flight")
    held = worker_db.run_row(run_id)
    clock = Clock()  # the dead host's clock: its lease ran from `NOW`

    async def scan(engine: AsyncEngine) -> list[Any]:
        scanner = Scanner(make_runtime(engine, Ports(), client_id=settings.client_id, clock=clock), every_s=60.0)
        live = await scanner.scan_once()  # the dead host's lease has not run out
        clock.advance(EXPIRED)
        return [live, await scanner.scan_once()]

    live, expired = worker_db.run(scan)
    assert (held["status"], held["generation"]) == ("running", 1)
    assert (live.recovered, expired.recovered) == ((), ((run_id, RunStatus.INTERRUPTED),))
    assert worker_db.run_row(run_id)["status"] == "interrupted"

    finisher = resume_and_finish(settings, root, run_id)

    assert_completed_once(worker_db, run_id, finisher, generation=3)
    clock.advance(EXPIRED)
    again = worker_db.run(lambda engine: Scanner(
        make_runtime(engine, Ports(), client_id=settings.client_id, clock=clock), every_s=60.0
    ).scan_once())
    assert (again.recovered, again.limited) == ((), ())


class UnknownRuntime(FlakyRuntime):
    """A runtime with one run whose operation stays of unknown outcome, found again by every pass (the full-stack run:
    a `run_code` write left `unknown` by a turn of four parallel calls; the scanner warned every 5.5 s for hours)."""

    def __init__(self) -> None:
        super().__init__()
        self.candidates = ["run_stuck"]

    def _call(self, name: str) -> list[Any]:
        self.calls[name] += 1
        return []

    async def reconciliation_candidates(self) -> list[str]:
        return list(self.candidates)

    async def prepare_reconciliation(self, run_id: str) -> object:
        return object()

    async def finish_reconciliation(self, fence: object) -> None:
        return None


def test_an_operation_that_stays_unknown_is_warned_once_not_every_pass(caplog: pytest.LogCaptureFixture, monkeypatch) -> None:
    from agentogami.hosts import scanner as scanner_module
    runtime: Any = UnknownRuntime()
    unknown = {"run_stuck": ("op_1",)}

    async def reconcile(run_id: str) -> tuple[str, ...]:
        return unknown.get(run_id, ())

    now = [1000.0]
    monkeypatch.setattr(scanner_module.time, "monotonic", lambda: now[0])
    scanner = Scanner(runtime, every_s=60.0, reconcile=reconcile)

    def warnings() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "unknown outcome" in r.getMessage()]

    async def go() -> None:
        with caplog.at_level(logging.DEBUG, logger="agentogami.hosts.scanner"):
            for _ in range(5):                 # five passes find the same operation
                await scanner.scan_once()
                now[0] += 6
            assert len(warnings()) == 1, warnings()
            unknown["run_stuck"] = ("op_1", "op_2")   # a second operation: news
            await scanner.scan_once()
            assert len(warnings()) == 2
            now[0] += scanner_module.UNKNOWN_REMINDER_S   # still there an hour later: a reminder
            await scanner.scan_once()
            assert len(warnings()) == 3
            unknown.clear()                    # resolved
            await scanner.scan_once()
            unknown["run_stuck"] = ("op_3",)   # a new one on the same run is news again
            await scanner.scan_once()
            assert len(warnings()) == 4
        assert any("still has" in r.getMessage() for r in caplog.records), "the quiet passes are logged at DEBUG"

    run_async(go())


class IncompatibleRuntime(UnknownRuntime):
    """Two runs found again by every pass: one written by a release this one cannot read (its stored contract), whose
    reconciliation is refused `IncompatibleContract` every time, and one this release reconciles."""

    def __init__(self) -> None:
        super().__init__()
        self.candidates = ["run_foreign", "run_ours"]
        self.prepared: Counter[str] = Counter()
        self.finished: list[str] = []

    async def prepare_reconciliation(self, run_id: str) -> object:
        self.prepared[run_id] += 1
        return run_id

    async def finish_reconciliation(self, fence: object) -> None:
        self.finished.append(str(fence))


def test_a_run_of_an_incompatible_contract_is_given_up_once_and_a_compatible_one_is_still_reconciled(
        caplog: pytest.LogCaptureFixture) -> None:
    """The full-stack run: a stalled run whose stored contract this release cannot read was retried on every pass, one
    WARNING `was not reconciled: IncompatibleContract` every 5 s for hours. Nothing this process does can change that
    (the stored rows and this release's code stay as they are), so the scanner gives it up once: one WARNING that names the
    run and why, in `given_up`, and no later pass reconciles or logs it. Nothing of it is written. A compatible run beside it
    is still reconciled on every pass."""
    from agentogami.contracts import IncompatibleContract
    runtime: Any = IncompatibleRuntime()
    reconciled: Counter[str] = Counter()

    async def reconcile(run_id: str) -> tuple[str, ...]:
        reconciled[run_id] += 1
        if run_id == "run_foreign":
            raise IncompatibleContract("incompatible contracts", "contracts 10.0.0")
        return ()

    scanner = Scanner(runtime, every_s=60.0, reconcile=reconcile)

    async def go() -> None:
        with caplog.at_level(logging.WARNING, logger="agentogami.hosts.scanner"):
            for _ in range(5):
                await scanner.scan_once()

    run_async(go())
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "run_foreign" in r.getMessage()]
    assert len(warnings) == 1, warnings
    assert "not reconciled" in warnings[0] and "cannot read" in warnings[0], warnings[0]
    assert set(scanner.given_up) == {"run_foreign"} and "cannot read" in scanner.given_up["run_foreign"]
    assert (reconciled["run_foreign"], runtime.prepared["run_foreign"]) == (1, 1), "tried once, then never again"
    assert reconciled["run_ours"] == 5 and runtime.finished.count("run_ours") == 5, "the compatible run is reconciled every pass"
    assert "run_foreign" not in runtime.finished, "nothing of the given-up run is finished or written"


def test_a_run_that_fails_to_reconcile_for_another_reason_is_still_tried_on_the_next_pass(caplog: pytest.LogCaptureFixture) -> None:
    """Only a stored contract this release cannot read is given up: a failure that a later pass may not meet again (the store
    went away) is one WARNING per pass, and the run is tried again."""
    runtime: Any = IncompatibleRuntime()
    tries: Counter[str] = Counter()

    async def reconcile(run_id: str) -> tuple[str, ...]:
        tries[run_id] += 1
        if run_id == "run_foreign":
            raise StateUnavailable(commit_unknown=False)
        return ()

    scanner = Scanner(runtime, every_s=60.0, reconcile=reconcile)

    async def go() -> None:
        for _ in range(3):
            await scanner.scan_once()

    run_async(go())
    assert tries["run_foreign"] == 3 and not scanner.given_up

"""T02.35, `recover` and `resume` (L1 interruption; runtime-hosts.md section 4 "Transitions", section 5 row 02.35,
section 6 T02.35 and A6, "Release compatibility" L132; design section 8.5 L874-877, section 8.6 L892-897, section
7.1 L580-582, section 12.6 L1311; I9, I11).

- `recover(run_id)`, the scanner's call: a `running` run whose lease ran out (on runtime's clock) moves to
  `interrupted`, or `cancelled` when it was flagged, at generation + 1 with its segment closed, in one
  transaction. The old worker's renewal, checkpoint and end then fail (`StaleGeneration`) and write nothing. A run
  that is not `running`, or whose lease is live, is left alone, and two scanners recover a run once. The active
  time up to the worker's last renewal is folded.
- `resume(run_id, actor)`: only the run's own subject sees the run, only an `interrupted` run resumes (an ended run
  is `not_resumable`), and only on a compatible release (the contract major, and stored messages this SDK decodes);
  it marks the run, and the next claim takes it. A claim takes only runs of its own contract major.
- The resumed run's history comes from `messages` only (I11). Every dangling call at its tail goes through the
  SDK's continuation and dispatch as a new call would (design section 8.6, the manager's ruling D2 on the 02.35
  review): a READ runs again, a write is refused by dispatch with its real result (stage 2 runs no write), and no
  result is ever invented (tests/seams/test_seam_3_frontier.py, case `resume-from-store`: a history that ends in a
  response with tool calls, and no new prompt, goes straight to the `CallToolsNode`, with no model request). The
  frontier the run already counted is not counted again. A history that ends in the final answer completes with
  it, through the SDK's own handling of a response, with no model request. A request the old worker stored and
  never got an answer to is sent again, and stored once.
- The stop a frontier set (a refused tool-call count, `tool_calls`; the no-progress stop, `no_progress`) is written
  to `runs.stop_reason` in the frontier's own unit (the 02.35 review's I-1). The resumed run's stop is seeded
  with it before anything runs: no dangling call runs, and the run ends `limit_reached(<stop_reason>)` with its
  partial output, as the run that never crashed ends: after `no_progress` with no model request, after `tool_calls`
  with its one step-limit summary request, whose text is the output (02.65).

Rewrites the legacy `tests/test_smoke.py::test_repair_for_resume_settles_dangling_tool` (L266: an invented
`INTERRUPTED_OUTPUT`, not carried, runtime-hosts.md L31) and ports
`tests/test_smoke.py::test_resume_round_trip_through_store_is_protocol_valid` (L302) and
`tests/test_review_fixes.py::TestResume` (L40-82: the resume continues from the store). The kill-and-reclaim shape
is Hermes's (hermes-agent@0a374d167 tests/e2e/core/kanban/test_kanban_worker_sigkill.py), in process here: the
worker "dies" right after a unit commits (`execute_harness.CrashAfterFrontier`), and A6 runs it as a subprocess
kill (02.01).
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import version
from typing import Any

import httpx
import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import (
    LOOK,
    PROBE_TOOLS,
    Call,
    CountingBudget,
    Outcome,
    Rig,
    SimulatedCrash,
    StreamCensus,
    Turn,
)
import compose_probe_write  # noqa: F401, I001 - on sys.path once execute_harness is imported; compose imports it by path
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart, UserPromptPart
from runtime_harness import (
    CORE_RELEASE,
    GATE_TIMEOUT_S,
    Clock,
    Ports,
    RecordingEmit,
    RecordingRejector,
    RuntimeDb,
    make_runtime,
    principal,
    wait_until_one_waits_on_a_lock,
)
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    CONTRACTS_VERSION,
    AgentAssembler,
    AssembledAgent,
    Conflict,
    ConflictKind,
    IncompatibleContract,
    Limits,
    NotFound,
    RunStatus,
    Scope,
    SpecRef,
    StaleGeneration,
)
from agentogami.kernel.budget import ProgressStop
from agentogami.kernel.runtime import RunLease, Runtime
from agentogami.kernel.runtime.lifecycle import LEASE_S
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables

pytestmark = pytest.mark.postgres

SDK_VERSION = version("pydantic-ai-slim")
EXPIRED = LEASE_S + 1.0  # seconds after a claim: its lease has run out
WRITE = "probe.write"  # compose_probe_write's WRITE_UNSAFE tool
# A stored message this SDK cannot decode: a part kind it does not know (as one a later SDK wrote might be).
UNREADABLE = {"kind": "request", "parts": [{"part_kind": "from-a-later-sdk", "content": "hello"}]}


def kinds(messages: list[ModelMessage]) -> list[str]:
    return [message.kind for message in messages]


async def snapshot_of(engine: AsyncEngine) -> dict[str, list[str]]:
    """`RuntimeDb.snapshot`, from inside a running loop: every row of every table, in a stable order."""
    seen: dict[str, list[str]] = {}
    async with engine.connect() as conn:
        for name, table in sorted(tables.metadata.tables.items()):
            rows = (await conn.execute(select(table))).mappings().all()
            seen[name] = sorted(repr(sorted(dict(row).items())) for row in rows)
    return seen


async def run_row_of(engine: AsyncEngine, run_id: str) -> dict[str, Any]:
    """`RuntimeDb.run_row`, from inside a running loop."""
    async with engine.connect() as conn:
        return dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one())


def scanner(engine: AsyncEngine, client_id: str, clock: Clock, ports: Ports | None = None) -> Runtime:
    """A runtime of the deployment's client that only recovers and resumes (the scanner's, and the API's)."""
    return make_runtime(engine, Ports() if ports is None else ports, client_id=client_id, clock=clock)


def assert_recovered(db: RuntimeDb, lease: RunLease, status: str, now: datetime) -> None:
    """`recover` moved the run `lease` held to `status` at generation + 1 in one unit: the lease and `active_since`
    cleared, no resume requested, the lease's segment ended with `status` as its reason, and `segment.ended` (the
    segment's generation) then `run.<status>` (the run's new generation), both in that segment; `run.cancelled`'s
    payload is the one of every cancel path (02.34: no run superseded it)."""
    run = db.run_row(lease.run_id)
    assert (run["status"], run["generation"]) == (status, lease.generation + 1)
    assert (run["lease_owner"], run["lease_expires_at"], run["active_since"]) == (None, None, None)
    assert run["resume_requested"] is False
    [segment] = [row for row in db.segments(lease.run_id) if row["segment_id"] == lease.segment_id]
    assert (segment["generation"], segment["ended_at"], segment["end_reason"]) == (lease.generation, now, status)
    events = db.events(lease.run_id)
    ended: dict[str, Any] = {"generation": lease.generation + 1, "segment_id": lease.segment_id}
    if status == "cancelled":
        ended["superseded_by"] = None
    assert [(event["type"], event["segment_id"], event["payload"]) for event in events[-2:]] == [
        ("segment.ended", lease.segment_id,
         {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": status}),
        (f"run.{status}", lease.segment_id, ended),
    ]


class LeaseHolder:
    """The lease `Rig.execute` claimed, kept by its `before_execute` hook."""

    def __init__(self) -> None:
        self.lease: RunLease | None = None

    async def __call__(self, lease: RunLease) -> None:
        self.lease = lease

    @property
    def run_id(self) -> str:
        assert self.lease is not None
        return self.lease.run_id


def recover_from_the_probe(rig: Rig, holder: LeaseHolder) -> Callable[[], Awaitable[None]]:
    """While the old worker runs: its lease runs out and the scanner recovers the run; the probe records what
    `recover` returned and the store right after it."""

    async def recover() -> None:
        engine = rig.probe.engine
        assert engine is not None
        rig.clock.advance(EXPIRED)
        status = await scanner(engine, rig.client_id, rig.clock).recover(holder.run_id)
        rig.probe.seen.append((status, await snapshot_of(engine)))

    return recover


def resume_and_execute(rig: Rig, run_id: str, **wiring: Any) -> Outcome:
    """The run's lease runs out, the scanner recovers it, its subject resumes it, and a new worker (`worker-b`, a
    deployment of its own on the rig's census and clock) claims and executes it."""

    async def go(engine: AsyncEngine) -> Outcome:
        api = scanner(engine, rig.client_id, rig.clock)
        rig.clock.advance(EXPIRED)
        assert await api.recover(run_id) is RunStatus.INTERRUPTED
        await api.resume(run_id, rig.principal())
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client, **wiring)
            [lease] = await runtime.claim("worker-b", 1)
            assert lease.run_id == run_id
            try:
                await runtime.execute(lease)
            except (Exception, SimulatedCrash) as error:  # the test reads it
                return Outcome(lease, error)
            return Outcome(lease, None)

    return rig.db.run(go)


def returns_of(messages: list[ModelMessage]) -> list[tuple[str, Any]]:
    """Every tool return in `messages`, as (tool call ID, content), in order."""
    return [
        (part.tool_call_id, part.content) for message in messages for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]


def tool_results(body: dict[str, Any]) -> dict[str, str]:
    """The `tool_result` blocks of an anthropic request body, as {tool_use_id: text}."""
    found: dict[str, str] = {}
    for message in body["messages"]:
        content = message["content"]
        if isinstance(content, str):
            continue
        for block in content:
            if block.get("type") == "tool_result":
                inner = block.get("content")
                found[block["tool_use_id"]] = inner if isinstance(inner, str) else "".join(
                    piece.get("text", "") for piece in inner or []
                )
    return found


def fingerprints(db: RuntimeDb, run_id: str) -> list[list[str]]:
    """The no-progress guard's history on the run's root-run row: [call key, result fingerprint] pairs."""
    [row] = db.budget_rows(run_id)
    return [list(entry) for entry in row["recent_fingerprints"]]


# --------------------------------------------------------------------------------------------
# recover: the scanner's call
# --------------------------------------------------------------------------------------------


@dataclass
class _RecoverAfterRun(AbstractCapability[Any]):
    """A client hook that, as the SDK closes the run (`after_run`), lets the scanner recover it: the old worker's end
    comes after."""

    recover: Callable[[], Awaitable[None]]

    async def after_run(self, ctx: Any, *, result: Any) -> Any:
        await self.recover()
        return result


class _WithClientHook:
    """The composer, the assembled engine carrying `hook` right after the kernel capability (where a client's
    capabilities go, `compose/engine.py:build_engine`)."""

    def __init__(self, composer: AgentAssembler, hook: AbstractCapability[Any]) -> None:
        self._composer = composer
        self._hook = hook

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        assembled = await self._composer.assemble(spec_ref)
        engine: Any = assembled.engine
        engine.root_capability.capabilities[1:1] = [self._hook]
        return assembled


def _accept_any(engine: object) -> None:
    """An `agent_check` that accepts every engine: compose's check (02.93) refuses a client hook put into an
    assembled engine, and this test is about the old worker's end, not about the hook."""


def _renewal_leg(db: RuntimeDb) -> None:
    """The old worker renews and fences after `recover`, and again once a new worker claimed the run (`running`
    again, with a live lease: only the generation tells the two apart). Each fails and writes nothing."""
    client = db.new_id("client")
    clock = Clock()
    ports = Ports()

    async def recover(engine: AsyncEngine) -> RunLease:
        worker = make_runtime(engine, Ports(), client_id=client, clock=clock)
        await worker.start(principal(client_id=client), db.new_id("session"), "hello", db.new_id("key"))
        [old] = await worker.claim("worker-a", 1)
        clock.advance(EXPIRED)
        assert await scanner(engine, client, clock, ports).recover(old.run_id) is RunStatus.INTERRUPTED
        return old

    old = db.run(recover)
    assert_recovered(db, old, "interrupted", clock.now)
    assert ports.rejector.calls == []  # an interrupted run is not terminal: its approvals stay

    async def the_old_worker_tries(engine: AsyncEngine) -> None:
        worker = make_runtime(engine, Ports(), client_id=client, clock=clock)

        async def fence_old() -> None:
            async with SqlUnitOfWorkFactory(engine)(old.scope) as uow:
                await worker.fence(uow, old.fence)

        new: RunLease | None = None
        for moment in ("after recover", "after a new claim"):
            if moment == "after a new claim":
                await scanner(engine, client, clock).resume(old.run_id, principal(client_id=client))
                [new] = await worker.claim("worker-b", 1)
                assert (new.run_id, new.generation) == (old.run_id, old.generation + 2)
            before = await snapshot_of(engine)
            with pytest.raises(StaleGeneration):
                await worker.renew(old)
            with pytest.raises(StaleGeneration, match="generation"):
                await fence_old()
            assert await snapshot_of(engine) == before, moment
        assert new is not None
        await worker.renew(new)  # the new holder's lease still renews

    db.run(the_old_worker_tries)


def _checkpoint_leg(db: RuntimeDb) -> None:
    """The run is recovered while its tool runs: the old worker's checkpoint, after the tool, fails and stores
    nothing (its frontier had committed)."""
    holder = LeaseHolder()
    rig = Rig(db, [Turn(calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked")])
    recover = recover_from_the_probe(rig, holder)

    async def look(prepared: Any) -> str:
        await recover()
        return "seen a"

    rig.probe.on_look = look
    outcome = rig.execute(before_execute=holder)

    assert isinstance(outcome.error, StaleGeneration)
    [(status, recovered)] = rig.probe.seen
    assert status is RunStatus.INTERRUPTED
    assert db.snapshot() == recovered
    assert_recovered(db, outcome.lease, "interrupted", rig.clock.now)
    assert kinds(rig.stored(outcome.lease.run_id)) == ["request", "response"]
    assert len(rig.census.requests) == 1


def _end_leg(db: RuntimeDb) -> None:
    """The run is recovered as the SDK closes it (after its final answer's frontier): the old worker's end fails
    and writes nothing: no `completed`, no result, no event."""
    holder = LeaseHolder()
    rig = Rig(db, [Turn(text="the answer")])
    hook = _RecoverAfterRun(recover_from_the_probe(rig, holder))
    outcome = rig.execute(
        before_execute=holder, assembler=lambda composer: _WithClientHook(composer, hook), agent_check=_accept_any
    )

    assert isinstance(outcome.error, StaleGeneration)
    [(status, recovered)] = rig.probe.seen
    assert status is RunStatus.INTERRUPTED
    assert db.snapshot() == recovered
    assert_recovered(db, outcome.lease, "interrupted", rig.clock.now)
    assert db.run_row(outcome.lease.run_id)["result"] is None
    assert kinds(rig.stored(outcome.lease.run_id)) == ["request", "response"]  # the frontier's


@pytest.mark.parametrize("leg", ["renewal", "checkpoint", "end"])
def test_recover_fences_old_worker(runtime_db: RuntimeDb, leg: str) -> None:
    """`recover` takes the expired lease with a new generation (I9; Hermes `release_stale_claims`' CAS): the run is
    `interrupted` at generation + 1, its lease and `active_since` cleared, its segment ended, `segment.ended` and
    `run.interrupted` emitted. After it, the old lease's renewal, checkpoint and end each raise `StaleGeneration`
    and write nothing (the store is as `recover` left it)."""
    {"renewal": _renewal_leg, "checkpoint": _checkpoint_leg, "end": _end_leg}[leg](runtime_db)


def test_recover_keeps_flagged_run_cancelled(runtime_db: RuntimeDb) -> None:
    """A run flagged for cancel whose lease ran out is recovered `cancelled`, never `interrupted` (design section 8.5
    L875: "a cancelled run stays cancelled"; runtime-hosts.md L56): generation + 1, the segment ended `cancelled`,
    `reject_pending` called in the same transaction (a terminal transition), `segment.ended` and `run.cancelled`;
    and no claim takes it again."""
    client = runtime_db.new_id("client")
    clock = Clock()
    ports = Ports()

    async def go(engine: AsyncEngine) -> tuple[RunLease, RunStatus | None, list[RunLease]]:
        worker = make_runtime(engine, Ports(), client_id=client, clock=clock)
        await worker.start(principal(client_id=client), runtime_db.new_id("session"), "hello", runtime_db.new_id("key"))
        [lease] = await worker.claim("worker-a", 1)
        async with engine.begin() as conn:
            await conn.execute(
                update(tables.runs).where(tables.runs.c.run_id == lease.run_id).values(cancel_requested=True)
            )
        clock.advance(EXPIRED)
        status = await scanner(engine, client, clock, ports).recover(lease.run_id)
        return lease, status, await worker.claim("worker-b", 5)

    lease, status, claimed = runtime_db.run(go)
    assert status is RunStatus.CANCELLED
    assert_recovered(runtime_db, lease, "cancelled", clock.now)
    assert ports.rejector.calls == [(lease.run_id, Scope.system(client), "cancelled")]
    assert [draft.type.value for draft in ports.emit.drafts] == ["segment.ended", "run.cancelled"]
    assert claimed == []


@pytest.mark.parametrize("case", ["live-lease", "admitted", "interrupted", "completed", "another-client", "no-such-run"])
def test_recover_leaves_a_live_or_finished_run_alone(runtime_db: RuntimeDb, case: str) -> None:
    """`recover` acts only on a `running` run of the scanner's client whose lease ran out. Any other run (a lease
    still live, a run not running, another client's run, no run) is left alone: no error, nothing written, no
    event, no port called."""
    client = runtime_db.new_id("client")
    clock = Clock()
    ports = Ports()
    target: str | None = None
    if case == "completed":
        target = runtime_db.seed_run(runtime_db.new_id("session"), "completed", client_id=client)
    elif case == "no-such-run":
        target = runtime_db.new_id("run")

    async def go(engine: AsyncEngine) -> tuple[RunStatus | None, dict[str, list[str]], dict[str, list[str]]]:
        owner = runtime_db.new_id("client") if case == "another-client" else client
        worker = make_runtime(engine, Ports(), client_id=owner, clock=clock)
        run_id = await worker.start(
            principal(client_id=owner), runtime_db.new_id("session"), "hello", runtime_db.new_id("key")
        )
        if case not in ("admitted", "completed", "no-such-run"):
            await worker.claim("worker-a", 1)
            clock.advance(LEASE_S - 1.0 if case == "live-lease" else EXPIRED)
            if case == "interrupted":
                assert await scanner(engine, client, clock).recover(run_id) is RunStatus.INTERRUPTED
        before = await snapshot_of(engine)
        status = await scanner(engine, client, clock, ports).recover(run_id if target is None else target)
        return status, before, await snapshot_of(engine)

    status, before, after = runtime_db.run(go)
    assert status is None
    assert after == before
    assert (ports.emit.drafts, ports.rejector.calls) == ([], [])


def test_two_scanners_recover_a_run_once(runtime_db: RuntimeDb) -> None:
    """Two scanners recover the same expired run at once (idempotent under two scanners). The first holds the run's
    row in its commit hook; the second's conditional write waits on that row, then matches nothing (READ COMMITTED
    reads the committed `interrupted` row again), so it returns `None` and writes nothing: generation + 1 once, one
    segment ended, one `run.interrupted`."""
    client = runtime_db.new_id("client")
    clock = Clock()
    tag = runtime_db.new_id("t0235")
    held = Ports()

    async def go(engine: AsyncEngine) -> tuple[RunLease, list[Any]]:
        worker = make_runtime(engine, Ports(), client_id=client, clock=clock)
        await worker.start(principal(client_id=client), runtime_db.new_id("session"), "hello", runtime_db.new_id("key"))
        [lease] = await worker.claim("worker-a", 1)
        clock.advance(EXPIRED)
        holding, release = asyncio.Event(), asyncio.Event()

        async def gate() -> None:
            holding.set()
            await asyncio.wait_for(release.wait(), timeout=GATE_TIMEOUT_S)

        held.emit = RecordingEmit(gate=gate)
        first_engine = runtime_db.engine()
        try:
            first = asyncio.ensure_future(scanner(first_engine, client, clock, held).recover(lease.run_id))
            await asyncio.wait_for(holding.wait(), timeout=GATE_TIMEOUT_S)
            second = asyncio.ensure_future(scanner(engine, client, clock).recover(lease.run_id))
            try:
                await wait_until_one_waits_on_a_lock(first_engine, tag)
            finally:
                release.set()
            return lease, list(await asyncio.wait_for(
                asyncio.gather(first, second, return_exceptions=True), timeout=GATE_TIMEOUT_S
            ))
        finally:
            await first_engine.dispose()

    lease, outcomes = runtime_db.run(go, application_name=tag)
    assert outcomes == [RunStatus.INTERRUPTED, None]
    assert_recovered(runtime_db, lease, "interrupted", clock.now)
    types = [event["type"] for event in runtime_db.events(lease.run_id)]
    assert (types.count("run.interrupted"), types.count("segment.ended")) == (1, 1)


@pytest.mark.parametrize("case", ["claimed-only", "renewed", "checkpoint-then-renewed"])
def test_recover_adds_active_time_since_last_checkpoint(runtime_db: RuntimeDb, case: str) -> None:
    """The 02.35 review's M-4: `recover` folds the active time from the run's last checkpoint (`active_since`) up to
    its worker's last proof of life, its last lease renewal (`lease_expires_at` - the lease, runtime-hosts.md section
    4 "Defaults"; the claim when it never renewed). The time after that renewal is unknown (when the worker died is
    not), so it is never counted. A worker that claimed at T and renewed at T + 20 adds 20 s; one that checkpointed
    at T + 5 (5 s folded there) and renewed at T + 20 adds the other 15 s; one that never renewed adds nothing."""
    client = runtime_db.new_id("client")
    clock = Clock()

    async def go(engine: AsyncEngine) -> tuple[float, dict[str, Any]]:
        worker = make_runtime(engine, Ports(), client_id=client, clock=clock)
        await worker.start(principal(client_id=client), runtime_db.new_id("session"), "hello", runtime_db.new_id("key"))
        [lease] = await worker.claim("worker-a", 1)
        before = float((await run_row_of(engine, lease.run_id))["active_time_s"])
        if case == "checkpoint-then-renewed":  # as `_checkpoint` writes it: the time folded, `active_since` moved
            clock.advance(5.0)
            async with engine.begin() as conn:
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == lease.run_id).values(
                    active_time_s=tables.runs.c.active_time_s + 5.0, active_since=clock.now,
                ))
            clock.advance(15.0)
            await worker.renew(lease)
        elif case == "renewed":
            clock.advance(20.0)
            await worker.renew(lease)
        clock.advance(EXPIRED)
        assert await scanner(engine, client, clock).recover(lease.run_id) is RunStatus.INTERRUPTED
        return before, await run_row_of(engine, lease.run_id)

    before, after = runtime_db.run(go)
    assert after["active_time_s"] == before + (0.0 if case == "claimed-only" else 20.0)
    assert after["active_since"] is None


# --------------------------------------------------------------------------------------------
# resume: the actor's call
# --------------------------------------------------------------------------------------------


def test_resume_marks_an_interrupted_run_for_the_claim(runtime_db: RuntimeDb) -> None:
    """`resume` of an `interrupted` run by its subject sets `resume_requested` (revision + 1) and emits
    `run.resume_requested` with the run's generation; a second `resume` changes nothing (no event); the next claim
    takes the run at generation + 1 (runtime-hosts.md L54)."""
    client = runtime_db.new_id("client")
    run_id = runtime_db.seed_run(runtime_db.new_id("session"), "interrupted", generation=2, client_id=client)
    ports = Ports()

    async def go(engine: AsyncEngine) -> tuple[dict[str, Any], bool, list[RunLease]]:
        api = scanner(engine, client, Clock(), ports)
        await api.resume(run_id, principal(client_id=client))
        marked = await run_row_of(engine, run_id)
        before = await snapshot_of(engine)
        await api.resume(run_id, principal(client_id=client))
        unchanged = await snapshot_of(engine) == before
        return marked, unchanged, await api.claim("worker-a", 5)

    marked, unchanged, claimed = runtime_db.run(go)
    assert (marked["status"], marked["resume_requested"], marked["revision"], marked["generation"]) == (
        "interrupted", True, 4, 2
    )
    assert unchanged
    [requested] = [event for event in runtime_db.events(run_id) if event["type"] == "run.resume_requested"]
    assert (requested["payload"], requested["segment_id"]) == ({"generation": 2}, None)
    assert [draft.type.value for draft in ports.emit.drafts] == ["run.resume_requested", "run.claimed", "segment.started"]
    [lease] = claimed
    assert (lease.run_id, lease.generation) == (run_id, 3)


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        ("admitted", ConflictKind.SESSION_BUSY),
        ("running", ConflictKind.SESSION_BUSY),
        ("waiting_approval", ConflictKind.RESOLVE_FIRST),
        ("needs_reconciliation", ConflictKind.RESOLVE_FIRST),
    ],
)
def test_resume_refuses_a_run_that_is_not_interrupted(runtime_db: RuntimeDb, status: str, kind: ConflictKind) -> None:
    """Resume is explicit. A run still going (`admitted`, `running`) is
    `Conflict(session_busy)` naming it and its status; one that waits on a decision (`waiting_approval`,
    `needs_reconciliation`) is `Conflict(resolve_first)` (an ended run: `test_resume_of_ended_run_is_not_resumable`).
    Nothing is written."""
    client = runtime_db.new_id("client")
    run_id = runtime_db.seed_run(runtime_db.new_id("session"), status, client_id=client)
    if status == "needs_reconciliation":
        # 03.15: this refusal now requires a genuinely unresolved operation.
        # A fully resolved run can resume; test_operator_resolution exercises it.
        from sqlalchemy import insert
        runtime_db.execute(insert(tables.operations).values(
            client_id=client, tenant_id="t1", run_id=run_id, op_id=run_id + "-unknown",
            tool_call_id="write-call", tool="probe.write", tool_version="1", effect="write_unsafe",
            args={}, resource_key=run_id + "-resource", preconditions={}, description="uncertain write",
            digest="0" * 64, status="unknown", idempotency_key=run_id + "-unknown", generation=1,
            admitted_at=Clock()(),
        ))
    before = runtime_db.snapshot()
    ports = Ports()

    async def go(engine: AsyncEngine) -> None:
        await scanner(engine, client, Clock(), ports).resume(run_id, principal(client_id=client))

    with pytest.raises(Conflict) as refused:
        runtime_db.run(go)
    assert refused.value.kind is kind
    if kind is ConflictKind.SESSION_BUSY:
        assert (refused.value.active_run_id, refused.value.status) == (run_id, RunStatus(status))
    assert runtime_db.snapshot() == before
    assert ports.emit.drafts == []


@pytest.mark.parametrize("status", ["completed", "failed", "limit_reached", "cancelled"])
def test_resume_of_ended_run_is_not_resumable(runtime_db: RuntimeDb, status: str) -> None:
    """The manager's ruling D1 on the 02.35 review: an ended run never resumes, and there is nothing to resolve first,
    so it is `Conflict(not_resumable)`, a kind of its own (pattern from hermes-agent@0a374d167
    gateway/platforms/api_server_runs.py L1199, L1229-1231, L1263-1265: one 409 code per action a run's state
    refuses). It names no run (only `session_busy` does). Nothing is written, no event, no port called."""
    client = runtime_db.new_id("client")
    run_id = runtime_db.seed_run(runtime_db.new_id("session"), status, client_id=client)
    before = runtime_db.snapshot()
    ports = Ports()

    async def go(engine: AsyncEngine) -> None:
        await scanner(engine, client, Clock(), ports).resume(run_id, principal(client_id=client))

    with pytest.raises(Conflict) as refused:
        runtime_db.run(go)
    assert refused.value.kind is ConflictKind.NOT_RESUMABLE
    assert (refused.value.active_run_id, refused.value.status) == (None, None)
    assert str(refused.value) == f"not_resumable: run {run_id!r} is {status}, not interrupted"
    assert runtime_db.snapshot() == before
    assert (ports.emit.drafts, ports.rejector.calls) == ([], [])


@pytest.mark.parametrize("who", ["another-subject", "another-tenant", "no-such-run"])
def test_resume_hides_another_subjects_run(runtime_db: RuntimeDb, who: str) -> None:
    """The actor must see the run, as for `result`: another subject's run, a run of another tenant, or no
    run is `NotFound`, and nothing is written."""
    client = runtime_db.new_id("client")
    run_id = runtime_db.seed_run(runtime_db.new_id("session"), "interrupted", client_id=client)
    actor = {
        "another-subject": principal("u2", client_id=client),
        "another-tenant": principal(client_id=client, tenant_id="t2"),
        "no-such-run": principal(client_id=client),
    }[who]
    target = runtime_db.new_id("run") if who == "no-such-run" else run_id
    before = runtime_db.snapshot()

    async def go(engine: AsyncEngine) -> None:
        await scanner(engine, client, Clock()).resume(target, actor)

    with pytest.raises(NotFound):
        runtime_db.run(go)
    assert runtime_db.snapshot() == before


@pytest.mark.parametrize("case", ["sdk-version", "contract-major"])
def test_incompatible_sdk_version_refuses_resume(runtime_db: RuntimeDb, case: str) -> None:
    """A run resumes only on a compatible release (design section 12.6 L1311; runtime-hosts.md L132): a run whose
    stored messages an SDK this release cannot read wrote (they do not decode: the check the 02.35 review's M-2 put
    in place of an exact version match; the `sdk_version` that wrote them is named), or one admitted under another
    contract major, is `IncompatibleContract`. The run stays `interrupted` with no resume requested, nothing is
    written, and no claim takes it. Stored messages are insert-only, so a run an old SDK wrote stays refused (a
    second resume is refused the same way); a run whose contract major matches again (its messages are this SDK's)
    resumes."""
    client = runtime_db.new_id("client")
    clock = Clock()

    async def go(engine: AsyncEngine) -> tuple[Any, bool, list[RunLease], Any]:
        api = scanner(engine, client, clock)
        session_id = runtime_db.new_id("session")
        run_id = await api.start(principal(client_id=client), session_id, "hello", runtime_db.new_id("key"))
        [lease] = await api.claim("worker-a", 1)
        readable = ModelMessagesTypeAdapter.dump_python([ModelRequest(parts=[UserPromptPart("hello")])], mode="json")[0]
        async with engine.begin() as conn:
            await conn.execute(insert(tables.messages).values(
                client_id=client, tenant_id="t1", run_id=run_id, idx=0, session_id=session_id,
                segment_id=lease.segment_id, payload=UNREADABLE if case == "sdk-version" else readable,
                sdk_version="0.0.1" if case == "sdk-version" else SDK_VERSION,
            ))
            if case == "contract-major":
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(contracts_version="1.0.0"))
        clock.advance(EXPIRED)
        assert await api.recover(run_id) is RunStatus.INTERRUPTED
        before = await snapshot_of(engine)
        refused: Any = None
        try:
            await api.resume(run_id, principal(client_id=client))
        except IncompatibleContract as error:
            refused = error
        unchanged = await snapshot_of(engine) == before
        none_claimed = await api.claim("worker-b", 5)
        if case == "sdk-version":
            try:
                await api.resume(run_id, principal(client_id=client))
            except IncompatibleContract as again:
                return refused, unchanged, none_claimed, again
            return refused, unchanged, none_claimed, None
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(contracts_version=CONTRACTS_VERSION))
        await api.resume(run_id, principal(client_id=client))
        return refused, unchanged, none_claimed, await api.claim("worker-b", 5)

    refused, unchanged, none_claimed, after = runtime_db.run(go)
    assert isinstance(refused, IncompatibleContract)
    if case == "sdk-version":
        assert (refused.found, refused.expected) == (
            "pydantic-ai-slim 0.0.1 messages", f"pydantic-ai-slim {SDK_VERSION} messages"
        )
        assert isinstance(after, IncompatibleContract) and str(after) == str(refused)
    else:
        assert (refused.found, refused.expected) == ("incompatible contracts", f"contracts {CONTRACTS_VERSION}")
        [lease] = after
        assert lease.generation == 3
    assert unchanged
    assert none_claimed == []


def insert_message(
    engine: AsyncEngine, client_id: str, run_id: str, session_id: str, segment_id: str, idx: int, payload: Any,
    sdk_version: str,
) -> Awaitable[None]:
    """One `messages` row, written as another release's worker would have written it (rows are insert-only)."""

    async def go() -> None:
        async with engine.begin() as conn:
            await conn.execute(insert(tables.messages).values(
                client_id=client_id, tenant_id="t1", run_id=run_id, idx=idx, session_id=session_id,
                segment_id=segment_id, payload=payload, sdk_version=sdk_version,
            ))

    return go()


@pytest.mark.parametrize("case", ["session-history", "at-claim"])
def test_resume_refuses_messages_the_sdk_cannot_decode(runtime_db: RuntimeDb, case: str) -> None:
    """The 02.35 review's M-2: the release must read what the resumed run goes on from (design section 12.6 L1311:
    "a readable message format"), all of it, never part of it and never nothing (Hermes
    gateway/session_transcript.py:SessionTranscriptMixin.load_transcript: a failed read fails closed).
    `session-history`: the session's earlier completed run holds a message this SDK cannot decode, so `resume` is
    `IncompatibleContract` naming the `sdk_version` that wrote it, and nothing is written. `at-claim`: the resume was
    accepted, and the worker that claims the run cannot decode a message of it (a worker of another SDK): `execute`
    is `IncompatibleContract` before any model request or tool, it writes nothing (the run stays `running`, for the
    scanner), and it never goes on from an empty history."""
    rig = Rig(runtime_db, [
        Turn(text="first answer"), Turn(calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked"),
    ])
    first = rig.execute("one")
    assert first.error is None
    crashed = rig.execute("two", budget_type=CountingBudget, crash_after_frontier=True)
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id
    target = first.lease if case == "session-history" else crashed.lease  # each stored idx 0 and 1

    async def go(engine: AsyncEngine) -> tuple[Any, bool, dict[str, Any]]:
        api = scanner(engine, rig.client_id, rig.clock)
        rig.clock.advance(EXPIRED)
        assert await api.recover(run_id) is RunStatus.INTERRUPTED
        if case == "at-claim":
            await api.resume(run_id, rig.principal())
        await insert_message(
            engine, rig.client_id, target.run_id, rig.session_id, target.segment_id, 2, UNREADABLE, "9.0.0"
        )
        refused: Any = None
        if case == "session-history":
            before = await snapshot_of(engine)
            try:
                await api.resume(run_id, rig.principal())
            except IncompatibleContract as error:
                refused = error
            return refused, await snapshot_of(engine) == before, await run_row_of(engine, run_id)
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            [lease] = await runtime.claim("worker-b", 1)
            before = await snapshot_of(engine)
            try:
                await runtime.execute(lease)
            except IncompatibleContract as error:
                refused = error
        return refused, await snapshot_of(engine) == before, await run_row_of(engine, run_id)

    refused, unchanged, run = runtime_db.run(go)
    assert isinstance(refused, IncompatibleContract)
    assert (refused.found, refused.expected) == ("pydantic-ai-slim 9.0.0 messages", f"pydantic-ai-slim {SDK_VERSION} messages")
    assert unchanged
    assert run["status"] == ("interrupted" if case == "session-history" else "running")
    assert run["resume_requested"] is False
    assert len(rig.census.requests) == 2  # the two runs' first segments: none after the refusal
    assert rig.probe.looked == []


def test_resume_accepts_other_sdk_version_that_decodes(runtime_db: RuntimeDb) -> None:
    """The 02.35 review's M-2: a pin bump does not strand an interrupted run. Its stored messages were written by
    another `pydantic-ai-slim` version (`0.0.1`) that this SDK decodes, so `resume` accepts it, and the claimed run
    goes on from them: the stored request is sent again and answered. Each row keeps the version that wrote it, as
    evidence."""
    rig = Rig(runtime_db, [Turn(text="done")])
    request = ModelMessagesTypeAdapter.dump_python([ModelRequest(parts=[UserPromptPart("hello")])], mode="json")[0]

    async def started(engine: AsyncEngine) -> RunLease:
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            await runtime.start(rig.principal(), rig.session_id, "hello", runtime_db.new_id("key"))
            [lease] = await runtime.claim("worker-a", 1)
        await insert_message(engine, rig.client_id, lease.run_id, rig.session_id, lease.segment_id, 0, request, "0.0.1")
        return lease

    lease = runtime_db.run(started)

    outcome = resume_and_execute(rig, lease.run_id)

    assert outcome.error is None
    run = runtime_db.run_row(lease.run_id)
    assert (run["status"], run["result"]) == ("completed", "done")
    assert len(rig.census.requests) == 1
    assert "hello" in json.dumps(rig.census.bodies()[0]["messages"])
    assert [(row["idx"], row["sdk_version"]) for row in rig.messages(lease.run_id)] == [(0, "0.0.1"), (1, SDK_VERSION)]


# --------------------------------------------------------------------------------------------
# The resumed run: history from the store, the dangling tail, the frontier
# --------------------------------------------------------------------------------------------


@pytest.mark.law("L2")
def test_resume_uses_server_history_only(runtime_db: RuntimeDb) -> None:
    """Ported from tests/test_review_fixes.py::TestResume (L40-82, "resume continues from the store") and
    tests/test_smoke.py::test_resume_round_trip_through_store_is_protocol_valid (L302): the resumed run's history is
    the session's earlier completed run and the run's own stored messages, read from `messages` (I11; design section
    7.1 L582: "never from the caller"); no runtime call takes history or a tool result from a host. The request
    after the stored call ran carries user, assistant, user, assistant, user, its input once, and no model request
    came before the stored call ran."""
    rig = Rig(runtime_db, [
        Turn(text="first answer"),
        Turn(calls=(Call(LOOK, {"key": "a"}),)),
        Turn(text="second answer"),
    ])
    first = rig.execute("one")
    assert first.error is None
    crashed = rig.execute("two", budget_type=CountingBudget, crash_after_frontier=True)
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id

    outcome = resume_and_execute(rig, run_id)

    assert outcome.error is None
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"], run["generation"]) == ("completed", "second answer", 3)
    assert len(rig.census.requests) == 3  # one per turn: none before the stored call ran
    body = rig.census.bodies()[2]
    assert [message["role"] for message in body["messages"]] == ["user", "assistant", "user", "assistant", "user"]
    sent = json.dumps(body["messages"])
    assert (sent.count('"one"'), sent.count('"first answer"'), sent.count('"two"')) == (1, 1, 1)
    assert tool_results(body) == {"toolu_1_0": "seen a"}
    rows = rig.messages(run_id)
    assert kinds(rig.stored(run_id)) == ["request", "response", "request", "response"]
    assert [row["idx"] for row in rows] == [0, 1, 2, 3]
    assert [row["segment_id"] for row in rows] == [crashed.lease.segment_id] * 2 + [outcome.lease.segment_id] * 2
    required = inspect.Parameter.empty
    positional = inspect.Parameter.POSITIONAL_OR_KEYWORD
    keyword = inspect.Parameter.KEYWORD_ONLY
    # The private worker-routing switch adds no caller history/result input and
    # cannot change ordinary claim behavior unless explicitly passed by name.
    for method, expected in (
        (Runtime.resume, [("run_id", positional, required), ("actor", positional, required)]),
        (Runtime.claim, [("worker_id", positional, required), ("n", positional, required),
                         ("_ordinary_only", keyword, False)]),
        (Runtime.execute, [("lease", positional, required)]),
    ):
        parameters = list(inspect.signature(method).parameters.values())[1:]
        assert [(parameter.name, parameter.kind, parameter.default) for parameter in parameters] == expected
    assert inspect.signature(Runtime.claim).parameters["_ordinary_only"].default is False


class CrashAtCheckpoint(CountingBudget):
    """The worker dies inside the checkpoint unit, before it commits (T02.35: a kill between a tool's return and the
    checkpoint): the step's reads ran, and their results are never stored."""

    async def record_results(self, uow: Any, fence: Any, results: Any) -> None:
        raise SimulatedCrash("the worker died before the checkpoint committed")


@pytest.mark.parametrize("crash", ["before-the-tools", "after-the-tools-ran"])
def test_dangling_read_rerun_never_invented(runtime_db: RuntimeDb, crash: str) -> None:
    """Rewrite of tests/test_smoke.py::test_repair_for_resume_settles_dangling_tool (L266), whose
    `repair_for_resume` answered a dangling call with an invented `INTERRUPTED_OUTPUT` (not carried, design section
    8.6: "Never invent tool results"). The run dies with two READ calls stored and unanswered, before the tools ran
    or after they ran and before the checkpoint committed. The resume runs both again through the SDK's continuation
    (no model request first), and the only results stored and sent are what the tools returned on that run, once
    per call; the guard has no call left pending."""
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "a"}), Call(LOOK, {"key": "b"}))), Turn(text="done")])
    budget_type = CountingBudget if crash == "before-the-tools" else CrashAtCheckpoint
    crashed = rig.execute(budget_type=budget_type, crash_after_frontier=crash == "before-the-tools")
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id
    ran_before = [("toolu_0_0", "a"), ("toolu_0_1", "b")] if crash == "after-the-tools-ran" else []
    assert sorted(rig.probe.looked) == ran_before  # a batch's calls run as tasks, in either order
    assert kinds(rig.stored(run_id)) == ["request", "response"]
    assert returns_of(rig.stored(run_id)) == []

    outcome = resume_and_execute(rig, run_id)

    assert outcome.error is None
    assert runtime_db.run_row(run_id)["status"] == "completed"
    looked = rig.probe.looked
    assert (sorted(looked[:len(ran_before)]), sorted(looked[len(ran_before):])) == (
        ran_before, [("toolu_0_0", "a"), ("toolu_0_1", "b")]
    )
    assert len(rig.census.requests) == 2
    assert tool_results(rig.census.bodies()[1]) == {"toolu_0_0": "seen a", "toolu_0_1": "seen b"}
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response", "request", "response"]
    assert returns_of(stored) == [("toolu_0_0", "seen a"), ("toolu_0_1", "seen b")]
    entries = fingerprints(runtime_db, run_id)
    assert len(entries) == 2 and all(result != "pending" for _, result in entries)


def test_resume_does_not_recount_frontier(runtime_db: RuntimeDb) -> None:
    """The frontier the dead worker committed counted its two calls (and checked them for progress) before they ran.
    The resumed segment runs them without counting or checking them again: the root-run count stays 2, the new
    worker's budget counts nothing, and the calls' index rows are the frontier's. Their results still fill the
    guard's pending entries (the check the first segment made)."""
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "a"}), Call(LOOK, {"key": "b"}))), Turn(text="done")])
    crashed = rig.execute(budget_type=CountingBudget, crash_after_frontier=True)
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id
    first = rig.budget
    assert isinstance(first, CountingBudget)
    assert (len(first.counted), first.progress_checked, rig.counted(run_id)) == (1, ["a", "b"], 2)
    assert [entry[1] for entry in fingerprints(runtime_db, run_id)] == ["pending", "pending"]

    outcome = resume_and_execute(rig, run_id, budget_type=CountingBudget)

    assert outcome.error is None
    second = rig.budget
    assert isinstance(second, CountingBudget) and second is not first
    assert (second.counted, second.progress_checked) == ([], [])
    assert rig.counted(run_id) == 2
    assert [(row["tool_call_id"], row["message_idx"]) for row in rig.tool_calls(run_id)] == [
        ("toolu_0_0", 1), ("toolu_0_1", 1)
    ]
    assert all(result != "pending" for _, result in fingerprints(runtime_db, run_id))


@pytest.mark.parametrize("tail", ["a-write", "an-unknown-tool"])
def test_resume_dangling_write_is_evaluated_as_a_new_call(runtime_db: RuntimeDb, tail: str) -> None:
    """The manager's ruling D2 on the 02.35 review (design section 8.6 L892-896, literally): every dangling call goes
    through the SDK's continuation and dispatch exactly as a new call would. A write never admitted is evaluated as a
    new call: dispatch refuses its unavailable current authority with a real result, and the tool never runs;
    a tool the agent does not have gets what a new call to it gets; the READ
    beside it runs again. No result is invented: the results the model reads are exactly those a run that never
    crashed got for the same calls. The run goes on and completes, and the calls the frontier counted are not
    counted again."""
    calls = (Call(WRITE), Call(LOOK, {"key": "a"})) if tail == "a-write" else (Call("probe.gone"), Call(LOOK, {"key": "a"}))

    def deployment() -> Rig:
        return Rig(
            runtime_db, [Turn(calls=calls), Turn(text="done")],
            allowed_tools=frozenset({LOOK, WRITE}), tools=(*PROBE_TOOLS, "compose_probe_write"),
            scopes=frozenset({"tools.read", "probe.write"}), profile="act",
        )

    uncrashed = deployment()
    assert uncrashed.execute().error is None
    expected = tool_results(uncrashed.census.bodies()[1])
    rig = deployment()
    crashed = rig.execute(budget_type=CountingBudget, crash_after_frontier=True)
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id

    outcome = resume_and_execute(rig, run_id, budget_type=CountingBudget)

    assert outcome.error is None
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"]) == ("completed", "done")
    assert len(rig.census.requests) == 2  # none before the dangling calls were answered
    sent = tool_results(rig.census.bodies()[1])
    assert sent == expected
    if tail == "a-write":
        assert sent["toolu_0_0"] == json.dumps({"error": "requester is not currently authorized"})
    else:
        assert "probe.gone" in sent["toolu_0_0"]
    assert sent["toolu_0_1"] == "seen a"
    assert "written" not in json.dumps(rig.census.bodies())  # the write's own result: it never ran
    assert rig.probe.looked == [("toolu_0_1", "a")]
    assert kinds(rig.stored(run_id)) == ["request", "response", "request", "response"]
    second = rig.budget
    assert isinstance(second, CountingBudget) and second.counted == []
    assert rig.counted(run_id) == 2


class CrashingRejector(RecordingRejector):
    """dispatch's `reject_pending`, in a worker that dies inside the end unit, before it commits."""

    async def reject_pending(self, uow: Any, run_id: str) -> None:
        raise SimulatedCrash("the worker died inside the end unit, before it committed")


def test_resume_after_crash_in_end_returns_stored_answer(runtime_db: RuntimeDb) -> None:
    """The 02.35 review's I-2 (probe P1): the worker died inside the end unit, after the frontier stored the final
    answer, so the run's stored history ends in that text response. The resume drives the stored response through
    the SDK's own handling of a response (its `CallToolsNode`, which the SDK takes itself when it has no
    instructions to send, pydantic_ai 1.107.1 `_agent_graph.py` L338-341), so its output is validated as the first
    time: the run completes with the stored answer, with no model request (no prefill, no empty request) and no new
    `messages` row."""
    rig = Rig(runtime_db, [Turn(text="the answer"), Turn(text="asked again")])
    ends = rig.rejector
    rig.rejector = CrashingRejector()
    crashed = rig.execute("the question")
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id
    assert kinds(rig.stored(run_id)) == ["request", "response"]
    assert runtime_db.run_row(run_id)["status"] == "running"
    rig.rejector = ends

    outcome = resume_and_execute(rig, run_id)

    assert outcome.error is None
    lease = outcome.lease
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"], run["generation"]) == ("completed", "the answer", 3)
    assert rig.result(run_id).output == "the answer"
    assert len(rig.census.requests) == 1  # the first segment's: none after the resume
    assert [row["idx"] for row in rig.messages(run_id)] == [0, 1]
    assert ends.calls[-1][0] == run_id
    assert [(event["type"], event["payload"]) for event in rig.events(run_id)[-2:]] == [
        ("segment.ended", {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": "completed"}),
        ("run.completed", {"generation": lease.generation, "segment_id": lease.segment_id}),
    ]


# The frontier's stop: two calls past a `tool_calls` limit of 1 (a refused count), or the 5th identical call
# with the same result (the no-progress stop), each in a response with text, the run's partial output.
ONE_CALL = Limits(model_requests=40, tool_calls=1, active_time_s=600.0, policy_denials=10, spend=5_000_000)
LOOKS = Turn(text="I will look at a and b.", calls=(Call(LOOK, {"key": "a"}), Call(LOOK, {"key": "b"})))
SAME = Turn(calls=(Call(LOOK, {"key": "same"}),))
ONCE_MORE = Turn(text="Once more.", calls=(Call(LOOK, {"key": "same"}), Call(LOOK, {"key": "other"})))
SUMMED_UP = "Maximum steps reached: a and b are not looked up yet."  # the step-limit summary's answer (02.65)


def skipped(tool: str, reason: str) -> str:
    """The result dispatch gives a call the run's stop refused (`capability._stopped`, 02.74): it never started."""
    return json.dumps(
        {"error": f"Tool execution cancelled \N{EM DASH} {tool} was skipped: the run stopped ({reason})"},
        ensure_ascii=False,
    )


class CrashAtTheProgressStop(CountingBudget):
    """The worker dies right after the frontier unit whose no-progress check stopped a call commits:
    `CrashAfterFrontier` crashes after a unit `counted` holds, and here only that frontier's unit is in it."""

    async def count_tool_calls(self, uow: Any, run_id: str, n: int) -> Any:
        decision = await super().count_tool_calls(uow, run_id, n)
        self.counted.remove(uow)
        return decision

    async def check_progress(self, uow: Any, fence: Any, call: Any, *, segment_id: str | None = None) -> Any:
        decision = await super().check_progress(uow, fence, call, segment_id=segment_id)
        if isinstance(decision, ProgressStop):
            self.counted.append(uow)
        return decision


def stopped_at_the_frontier(db: RuntimeDb, case: str) -> tuple[Rig, Outcome]:
    """A run whose frontier set the stop (`refused-count` or `no-progress`), and whose worker died right after that
    frontier committed, before dispatch answered the response's calls."""
    if case == "refused-count":
        rig = Rig(db, [LOOKS, Turn(text=SUMMED_UP)], limits=ONE_CALL)
        crashed = rig.execute(budget_type=CountingBudget, crash_after_frontier=True)
    else:
        rig = Rig(db, [SAME, SAME, SAME, SAME, ONCE_MORE, Turn(text="never asked")])
        crashed = rig.execute(budget_type=CrashAtTheProgressStop, crash_after_frontier=True)
    assert isinstance(crashed.error, SimulatedCrash)
    return rig, crashed


@pytest.mark.parametrize("case", ["refused-count", "no-progress", "frontier-rolled-back"])
def test_stop_reason_written_in_the_frontier_unit(runtime_db: RuntimeDb, case: str) -> None:
    """The stop the frontier sets is written to `runs.stop_reason` in the frontier's
    own unit, under its fence. A worker that dies right after that unit commits leaves it set on the `running` run (a
    refused count: `tool_calls`; the no-progress stop: `no_progress`), with no limit reason, since the run has not
    ended; no stopped call ran. It is the same unit as the count: a frontier unit whose commit fails leaves no stop
    and no response, and the run fails with the unit's error."""
    if case == "frontier-rolled-back":
        rig = Rig(runtime_db, [LOOKS, Turn(text="never asked")], limits=ONE_CALL)
        outcome = rig.execute(budget_type=CountingBudget, budget_kwargs={"fail": True})
        assert isinstance(outcome.error, RuntimeError)
        run = runtime_db.run_row(outcome.lease.run_id)
        assert (run["status"], run["stop_reason"]) == ("failed", None)
        assert kinds(rig.stored(outcome.lease.run_id)) == ["request"]  # the response rolled back with the stop
        return
    rig, crashed = stopped_at_the_frontier(runtime_db, case)
    run = runtime_db.run_row(crashed.lease.run_id)
    reason = "tool_calls" if case == "refused-count" else "no_progress"
    assert (run["status"], run["stop_reason"], run["limit_reason"]) == ("running", reason, None)
    assert [key for _, key in rig.probe.looked] == ([] if case == "refused-count" else ["same"] * 4)


def test_resume_after_refused_frontier_ends_limit_reached(runtime_db: RuntimeDb) -> None:
    """The 02.35 review's I-1 (probe P2), the frontier's count is refused (a `tool_calls` limit of 1, two
    calls), and the worker dies right after the frontier committed, before dispatch refused the calls. The resumed
    run's stop is seeded from `runs.stop_reason` before anything runs, so it ends as the run that never crashed ends
    (test_runtime_execute.py's refused count): dispatch refuses both dangling calls with the limit as their result,
    no tool runs and nothing is counted or checked again, the answers are checkpointed, the one model request is the
    step-limit summary (02.65, no tools, the instruction last), and the run ends `limit_reached(tool_calls)`
    with the summary as its output and its partial output. `stop_reason` stays as evidence."""
    rig, crashed = stopped_at_the_frontier(runtime_db, "refused-count")
    run_id = crashed.lease.run_id
    assert (rig.counted(run_id), rig.probe.looked) == (0, [])

    outcome = resume_and_execute(rig, run_id, budget_type=CountingBudget)

    assert outcome.error is None
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["stop_reason"]) == ("limit_reached", "tool_calls", "tool_calls")
    result = rig.result(run_id)
    assert result.output == result.partial == SUMMED_UP
    assert rig.probe.looked == []
    assert rig.counted(run_id) == 0
    assert len(rig.census.requests) == 2  # the first segment's, then the resumed run's summary
    summary = rig.census.bodies()[1]
    assert "tools" not in summary
    last = summary["messages"][-1]["content"]
    assert last[-1]["type"] == "text" and last[-1]["text"].startswith("CRITICAL - MAXIMUM STEPS REACHED")
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response", "request", "response"]
    assert returns_of(stored) == [
        ("toolu_0_0", skipped(LOOK, "tool_calls")), ("toolu_0_1", skipped(LOOK, "tool_calls")),
    ]
    second = rig.budget
    assert isinstance(second, CountingBudget) and (second.counted, second.progress_checked) == ([], [])
    lease = outcome.lease
    ended = {"segment_id": lease.segment_id, "generation": lease.generation}
    assert [(event["type"], event["payload"]) for event in rig.events(run_id)[-2:]] == [
        ("segment.ended", {**ended, "end_reason": "limit_reached"}),
        ("run.limit_reached", {**ended, "limit_reason": "tool_calls"}),
    ]


def test_resume_after_no_progress_stop_ends_limit_reached(runtime_db: RuntimeDb) -> None:
    """The worker dies right after the frontier that stopped the 5th identical call (`no_progress`)
    committed. The resumed run's stop is seeded from `runs.stop_reason`: neither dangling call runs or is counted or
    checked again, no model request is sent, and the run ends `limit_reached(no_progress)` with its partial output.

    The guard's synthetic result (`ProgressStop.result_text`) is, on the normal path, only the stopped call's answer
    in the request the last checkpoint stores and never sends; the end (status, reason, partial output, events) does
    not read it. The frontier stores nothing that rebuilds it, so after this crash both calls get dispatch's
    skipped-call result with the stop's reason (design section 7.1 L575: dispatch "returns the reason as the call's
    result"): a real result, never an invented one."""
    rig, crashed = stopped_at_the_frontier(runtime_db, "no-progress")
    run_id = crashed.lease.run_id
    assert rig.counted(run_id) == 6  # four laps, then the stopping response's two calls

    outcome = resume_and_execute(rig, run_id, budget_type=CountingBudget)

    assert outcome.error is None
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["stop_reason"]) == ("limit_reached", "no_progress", "no_progress")
    assert rig.result(run_id).partial == "Once more."
    assert [key for _, key in rig.probe.looked] == ["same"] * 4  # the 5th call and "other" never ran
    assert len(rig.census.requests) == 5
    assert rig.counted(run_id) == 6
    second = rig.budget
    assert isinstance(second, CountingBudget) and (second.counted, second.progress_checked) == ([], [])
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", *["response", "request"] * 5]
    assert returns_of(stored)[-2:] == [
        ("toolu_4_0", skipped(LOOK, "no_progress")), ("toolu_4_1", skipped(LOOK, "no_progress")),
    ]


def test_resume_resends_an_unanswered_request(runtime_db: RuntimeDb) -> None:
    """The old worker lost its lease while the model answered (the checkpoint had stored the request, with the tool's
    result in it; its frontier then fails). The resume sends that stored request again, as the SDK resumes a history
    that ends in a request (`is_resuming_without_prompt`), and stores it once: the stored history is request,
    response, request, response."""
    rig = Rig(runtime_db, [])

    async def lose_the_lease(sent: Any) -> Turn:
        rig.clock.advance(EXPIRED)
        return Turn(text="too late")

    rig.census = StreamCensus([Turn(calls=(Call(LOOK, {"key": "a"}),)), lose_the_lease, Turn(text="done")])
    lost = rig.execute()
    assert isinstance(lost.error, StaleGeneration)
    run_id = lost.lease.run_id
    assert kinds(rig.stored(run_id)) == ["request", "response", "request"]

    outcome = resume_and_execute(rig, run_id)

    assert outcome.error is None
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"]) == ("completed", "done")
    bodies = rig.census.bodies()
    assert len(bodies) == 3
    assert bodies[2]["messages"] == bodies[1]["messages"]
    assert rig.probe.looked == [("toolu_0_0", "a")]  # the tool ran once, before the lease was lost
    rows = rig.messages(run_id)
    assert kinds(rig.stored(run_id)) == ["request", "response", "request", "response"]
    assert [row["idx"] for row in rows] == [0, 1, 2, 3]
    assert [row["segment_id"] for row in rows] == [lost.lease.segment_id] * 3 + [outcome.lease.segment_id]

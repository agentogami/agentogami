"""T02.34, `cancel` and `inspect` (runtime-hosts.md section 4 "Transitions", section 5 row 02.34, section 6 T02.34 and
A4's cancel part; design section 7.7, section 7.1 L585, section 4.5; the 02.41 review's F3).

- `cancel(run_id, actor)`: only the run's own subject sees the run. One transaction locks the tree's rows
  first, then flags the run and every nonterminal run under it (its children, theirs, ...; a terminal run is left as
  it is) and emits `run.cancel_requested` for each. A run no worker holds (`admitted`, `interrupted`) ends `cancelled`
  in that same transaction, through `reject_pending`; a `running` run is ended by its worker, signalled only once the
  transaction has committed. A repeated cancel writes nothing and raises nothing; a cancel of a run that has ended
  leaves it as it is and still cancels the runs under it that have not (the 02.34 review's M4). A cancel that meets a
  claim waits for it, then flags the run the claim made `running`.
- The worker side: a held run sees the flag through the in-process signal (a cancel in the worker's own
  process cancels the run's task), at its next renewal, or at its next admission (the gateway's model admission,
  dispatch's read admission). A cut model stream settles nothing (its usage stays held); a read in flight is
  signalled and its audit still commits; nothing more is admitted; the segment ends `cancelled` with the persisted
  partial output, in one fenced unit. The run's task ends cancelled: the `CancelledError` is never swallowed.
- The 02.41 review's F3: only the durable flag, read in the end's fenced unit, ends a run `cancelled`. A task
  cancelled for any other reason (a worker shutting down, a lost renewal) writes nothing, and the scanner later
  makes the run `interrupted`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import DEFER, LOOK, Call, Rig, Script, StreamCensus, Turn
from pydantic import ValidationError
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from runtime_harness import (
    CURRENCY,
    GATE_TIMEOUT_S,
    SCOPE,
    Ports,
    RecordingEmit,
    RecordingRejector,
    RuntimeDb,
    make_runtime,
    new_id,
    principal,
    recover_by_hand,
    run_values,
    wait_until_one_waits_on_a_lock,
)
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    Cancelled,
    Cost,
    EventDraft,
    EventType,
    KernelStop,
    LimitReached,
    LimitReason,
    NotFound,
    RunStatus,
    UsageSummary,
)
from agentogami.kernel.runtime import OPERATOR_SCOPE, RunInspection, RunLease, Runtime
from agentogami.kernel.runtime.lifecycle import LEASE_S
from agentogami.kernel.state import SqlUnitOfWork, tables

pytestmark = pytest.mark.postgres


def cancelled_payload(generation: int, segment_id: str | None = None) -> dict[str, Any]:
    """The one `run.cancelled` payload of every cancel path (02.34 pins it)."""
    return {"generation": generation, "segment_id": segment_id, "superseded_by": None}


def run_events(db: RuntimeDb, run_id: str) -> list[tuple[str, str | None, dict[str, Any]]]:
    return [(event["type"], event["segment_id"], event["payload"]) for event in db.events(run_id)]


def cancel(db: RuntimeDb, ports: Ports, run_id: str, who: Any = None) -> None:
    """One `Runtime.cancel` on its own loop and engine, by `who` (the default principal unless given)."""
    actor = principal() if who is None else who
    db.run(lambda engine: make_runtime(engine, ports).cancel(run_id, actor))


def seed_tree(db: RuntimeDb, statuses: dict[str, tuple[str, str | None]]) -> dict[str, str]:
    """Runs of one tree, by name: `statuses[name]` is (status, parent's name); the root's parent is `None`. Each run
    has a session of its own (one nonterminal run per session, I10), and the root's id as `root_run_id`."""
    values = {
        name: run_values(db.new_id("session"), status, generation=0 if status == "admitted" else 2)
        for name, (status, _) in statuses.items()
    }
    [root] = [name for name, (_, parent) in statuses.items() if parent is None]
    for name, (_, parent) in statuses.items():
        values[name]["root_run_id"] = values[root]["run_id"]
        values[name]["parent_run_id"] = None if parent is None else values[parent]["run_id"]
    db.execute(insert(tables.runs).values(list(values.values())))
    return {name: str(row["run_id"]) for name, row in values.items()}


@pytest.mark.parametrize(("status", "generation"), [("admitted", 0), ("interrupted", 2)])
def test_cancel_admitted_run_without_worker(runtime_db: RuntimeDb, ports: Ports, status: str, generation: int) -> None:
    """Design section 7.7; runtime-hosts.md section 4 "Transitions" (`admitted` or `interrupted` -> `cancelled`, no
    worker holds the run): one transaction flags the run, ends it `cancelled` at its own generation (no worker to
    fence), calls `reject_pending` after the status is written (it sees the run `cancelled` inside the unit, design
    section 4.5), and emits `run.cancel_requested` then `run.cancelled`, whose payload is the one every cancel path
    writes. The result is left as it was, as `recover` and `supersede` leave it (Hermes `_handle_stop_run`, L1253-1274:
    the stop is recorded first)."""
    run_id = runtime_db.seed_run(runtime_db.new_id("session"), status, generation=generation)

    cancel(runtime_db, ports, run_id)

    run = runtime_db.run_row(run_id)
    assert (run["status"], run["cancel_requested"], run["generation"], run["revision"]) == (
        "cancelled", True, generation, 4
    )
    assert (run["result"], run["lease_owner"], run["resume_requested"]) == (None, None, False)
    assert ports.rejector.calls == [(run_id, SCOPE, "cancelled")]
    assert run_events(runtime_db, run_id) == [
        ("run.cancel_requested", None, {"generation": generation}),
        ("run.cancelled", None, cancelled_payload(generation)),
    ]
    assert ports.emit.types() == ["run.cancel_requested", "run.cancelled"]


def test_cancel_flags_whole_tree(runtime_db: RuntimeDb, ports: Ports) -> None:
    """Design section 7.7: the cancel flags the run and every nonterminal run of its tree, in one transaction. A root
    a worker holds (`running`) is flagged only (its worker ends it); an `admitted` child and an `interrupted`
    grandchild (no worker) end `cancelled` at once, each through `reject_pending`; a `completed` child is not touched
    (not flagged, no event, its row unchanged); a run of another tree is not touched either. Each flagged run has its
    own `run.cancel_requested`, at its own generation (Hermes `interrupt_control.py:interrupt`, L200-210: the
    interrupt propagates to every running child)."""
    runs = seed_tree(runtime_db, {
        "root": ("running", None), "child": ("admitted", "root"), "done": ("completed", "root"),
        "grandchild": ("interrupted", "child"),
    })
    other = runtime_db.seed_run(runtime_db.new_id("session"), "admitted", generation=0)
    untouched = {name: runtime_db.run_row(runs[name]) for name in ("done",)} | {"other": runtime_db.run_row(other)}

    cancel(runtime_db, ports, runs["root"])

    flagged = {name: runtime_db.run_row(run_id) for name, run_id in runs.items()}
    assert {name: (row["status"], row["cancel_requested"]) for name, row in flagged.items()} == {
        "root": ("running", True), "child": ("cancelled", True), "done": ("completed", False),
        "grandchild": ("cancelled", True),
    }
    assert flagged["root"]["lease_owner"] == "worker-1"  # its worker still holds it
    assert {"done": flagged["done"], "other": runtime_db.run_row(other)} == untouched
    assert sorted(ports.rejector.calls) == sorted(
        [(runs["root"], SCOPE, "running"), (runs["child"], SCOPE, "cancelled"), (runs["grandchild"], SCOPE, "cancelled")]
    )
    assert run_events(runtime_db, runs["root"]) == [("run.cancel_requested", None, {"generation": 2})]
    assert run_events(runtime_db, runs["child"]) == [
        ("run.cancel_requested", None, {"generation": 0}), ("run.cancelled", None, cancelled_payload(0)),
    ]
    assert run_events(runtime_db, runs["grandchild"]) == [
        ("run.cancel_requested", None, {"generation": 2}), ("run.cancelled", None, cancelled_payload(2)),
    ]
    assert run_events(runtime_db, runs["done"]) == run_events(runtime_db, other) == []


def test_cancel_of_a_child_leaves_its_parent(runtime_db: RuntimeDb, ports: Ports) -> None:
    """The tree a cancel flags is the run's own: the run and the runs under it, never its parent or a sibling (Hermes
    `interrupt_control.py:interrupt`, L200-210: an interrupt goes down to the children, never up)."""
    runs = seed_tree(runtime_db, {
        "root": ("running", None), "child": ("interrupted", "root"), "sibling": ("admitted", "root"),
        "grandchild": ("admitted", "child"),
    })
    before = {name: runtime_db.run_row(runs[name]) for name in ("root", "sibling")}

    cancel(runtime_db, ports, runs["child"])

    assert {name: runtime_db.run_row(runs[name]) for name in ("root", "sibling")} == before
    assert {name: runtime_db.run_row(runs[name])["status"] for name in ("child", "grandchild")} == {
        "child": "cancelled", "grandchild": "cancelled",
    }
    assert run_events(runtime_db, runs["root"]) == run_events(runtime_db, runs["sibling"]) == []


def test_cancel_is_idempotent(runtime_db: RuntimeDb, ports: Ports) -> None:
    """A cancel already asked for changes nothing and emits nothing new: a second cancel of a flagged `running` run
    (its worker has not ended it yet) and of a run the first cancel ended; and a cancel of a run that ended
    otherwise (`completed`) writes nothing and raises nothing (Hermes `_handle_stop_run`, L1260-1261: a terminal
    run answers with its status, unchanged)."""
    session = runtime_db.new_id("session")
    running = runtime_db.seed_run(session, "running")
    admitted = runtime_db.seed_run(runtime_db.new_id("session"), "admitted", generation=0)
    completed = runtime_db.seed_run(runtime_db.new_id("session"), "completed")
    for run_id in (running, admitted):
        cancel(runtime_db, ports, run_id)
    once = runtime_db.snapshot()
    drafts = len(ports.emit.drafts)

    for run_id in (running, admitted, completed):
        cancel(runtime_db, ports, run_id)

    assert runtime_db.snapshot() == once
    assert len(ports.emit.drafts) == drafts
    assert ports.rejector.calls == [(running, SCOPE, "running"), (admitted, SCOPE, "cancelled")]
    assert runtime_db.run_row(completed)["cancel_requested"] is False


@pytest.mark.parametrize("who", ["another-subject", "another-tenant", "no-such-run"])
def test_cancel_hides_another_subjects_run(runtime_db: RuntimeDb, ports: Ports, who: str) -> None:
    """Only the run's own subject sees it (as `result` and `resume`): another subject of its tenant, the same
    subject id in another tenant, and a run id that does not exist all get the same `NotFound`, and nothing is
    written (Hermes `api_server_runs.py:_load_owned_run`, L1036-1054: a run another owner holds is a 404)."""
    run_id = runtime_db.seed_run(runtime_db.new_id("session"), "admitted", generation=0)
    actor = {
        "another-subject": principal("u2"), "another-tenant": principal(tenant_id="t2"), "no-such-run": principal(),
    }[who]
    target = runtime_db.new_id("run") if who == "no-such-run" else run_id
    before = runtime_db.snapshot()

    with pytest.raises(NotFound) as caught:
        cancel(runtime_db, ports, target, actor)

    assert str(caught.value) == f"no run {target!r}"
    assert runtime_db.snapshot() == before
    assert (ports.rejector.calls, ports.emit.drafts) == ([], [])


def test_cancel_of_an_ended_run_reaches_its_live_subtree(runtime_db: RuntimeDb, ports: Ports) -> None:
    """The 02.34 review's M4 (design section 7.7: the cancel reaches "every nonterminal run under it"): a root that has
    ended (`completed`) with an `admitted` child. The cancel leaves the root as it is (no flag, no event, its row
    unchanged, no error) and still cancels the child: flagged, `cancelled` at its own generation through
    `reject_pending`, with its two events. A second cancel writes and emits nothing (Hermes
    `interrupt_control.py:interrupt`, L200-210: the interrupt goes down to every running child, whatever the parent's
    own state; `test_cancel_is_idempotent` keeps the cancel of an ended run with no live subtree a no-op)."""
    runs = seed_tree(runtime_db, {"root": ("completed", None), "child": ("admitted", "root")})
    root = runtime_db.run_row(runs["root"])

    cancel(runtime_db, ports, runs["root"])

    assert runtime_db.run_row(runs["root"]) == root
    child = runtime_db.run_row(runs["child"])
    assert (child["status"], child["cancel_requested"], child["generation"]) == ("cancelled", True, 0)
    assert ports.rejector.calls == [(runs["child"], SCOPE, "cancelled")]
    assert run_events(runtime_db, runs["root"]) == []
    assert run_events(runtime_db, runs["child"]) == [
        ("run.cancel_requested", None, {"generation": 0}), ("run.cancelled", None, cancelled_payload(0)),
    ]
    once, drafts = runtime_db.snapshot(), len(ports.emit.drafts)

    cancel(runtime_db, ports, runs["root"])

    assert runtime_db.snapshot() == once
    assert len(ports.emit.drafts) == drafts
    assert len(ports.rejector.calls) == 1


def test_cancel_waits_for_a_claim_then_flags_the_running_run(runtime_db: RuntimeDb) -> None:
    """The 02.34 review's M7: a cancel and a claim race for one `admitted` run; the claim holds the row first (paused
    in its commit hook, after it wrote the run `running` at generation 1). The cancel's tree lock (`SELECT ... FOR
    UPDATE`, `lock_order` step 1) waits on that row; once the claim commits, the cancel reads the row as the claim
    left it, so it flags the `running` run at generation 1 (its worker ends it) instead of ending it `cancelled` at
    generation 0 under the worker's feet, or failing on the generation the claim moved (I9). Pattern from
    `test_runtime_claim.py::test_supersede_racing_claim_is_cancel_first` (case "claim holds the row")."""
    client = runtime_db.new_id("client")
    owner = principal(client_id=client)
    run_id = runtime_db.seed_run(runtime_db.new_id("session"), "admitted", generation=0, client_id=client)
    tag = runtime_db.new_id("t0234")
    cancel_ports = Ports()

    async def claim_holds_the_row(engine: AsyncEngine) -> list[Any]:
        holding, release = asyncio.Event(), asyncio.Event()

        async def gate() -> None:
            holding.set()
            await asyncio.wait_for(release.wait(), timeout=GATE_TIMEOUT_S)

        claimer = runtime_db.engine()
        try:
            claiming = asyncio.ensure_future(
                make_runtime(claimer, Ports(emit=RecordingEmit(gate=gate)), client_id=client).claim("worker-a", 5)
            )
            await asyncio.wait_for(holding.wait(), timeout=GATE_TIMEOUT_S)
            cancelling = asyncio.ensure_future(
                make_runtime(engine, cancel_ports, client_id=client).cancel(run_id, owner)
            )
            try:
                await wait_until_one_waits_on_a_lock(claimer, tag)
            finally:
                release.set()
            return list(await asyncio.wait_for(
                asyncio.gather(claiming, cancelling, return_exceptions=True), timeout=GATE_TIMEOUT_S
            ))
        finally:
            await claimer.dispose()

    claimed, cancelled = runtime_db.run(claim_holds_the_row, application_name=tag)

    assert cancelled is None, cancelled
    assert [(lease.run_id, lease.generation) for lease in claimed] == [(run_id, 1)]
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["generation"], run["cancel_requested"], run["lease_owner"]) == (
        "running", 1, True, "worker-a"
    )
    segment_id = claimed[0].segment_id
    assert run_events(runtime_db, run_id) == [
        ("run.claimed", segment_id, {"generation": 1, "segment_id": segment_id, "worker_id": "worker-a"}),
        ("segment.started", segment_id, {"segment_id": segment_id, "generation": 1}),
        ("run.cancel_requested", None, {"generation": 1}),
    ]
    assert cancel_ports.rejector.calls == [(run_id, claimed[0].scope, "running")]


# --------------------------------------------------------------------------------------------
# The worker side: the held run sees the flag, and its task is cancelled
# --------------------------------------------------------------------------------------------

SAID = "order o-1 is on its way"
LOOKED = Turn(text=SAID, calls=(Call(LOOK, {"key": "o-1"}),))


class HangingCensus(StreamCensus):
    """The census, with request `hang_at` cut short: its stream sends its first three events (the message's start, a
    text block's start and one piece of text), sets `opened`, then waits until its reader is cancelled (a model that
    stalls mid-answer)."""

    def __init__(self, turns: list[Script], hang_at: int) -> None:
        super().__init__(turns)
        self.hang_at = hang_at
        self.opened = asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        if len(self.requests) - 1 != self.hang_at:
            return response
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=self._cut(response), request=request
        )

    async def _cut(self, response: httpx.Response) -> AsyncIterator[bytes]:
        events = response.stream.__aiter__()  # type: ignore[union-attr]
        for _ in range(3):
            yield await events.__anext__()
        self.opened.set()
        await asyncio.Event().wait()  # until the run's task is cancelled
        yield b""


class Blocked:
    """A `probe.look` answer that sets `looking`, then waits until its task is cancelled (a read in flight), or until
    the test sets `release`: it then answers `released`."""

    def __init__(self) -> None:
        self.looking = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, prepared: Any) -> str:
        self.looking.set()
        await self.release.wait()
        return "released"


def elsewhere(rig: Rig, engine: AsyncEngine) -> Runtime:
    """A runtime of the rig's client that holds no run (an API host's): its cancel signals no task."""
    return make_runtime(engine, Ports(), client_id=rig.client_id, clock=rig.clock)


async def executing(rig: Rig, runtime: Runtime) -> tuple[RunLease, asyncio.Task[None]]:
    """The rig's run started, claimed and executing in a task of its own on the test's loop."""
    await runtime.start(rig.principal(), rig.session_id, "hello", new_id("key"))
    [lease] = await runtime.claim("worker-a", 1)
    return lease, asyncio.get_running_loop().create_task(runtime.execute(lease))


async def finished(task: asyncio.Task[None]) -> str | BaseException | None:
    """How the run's task ended: "cancelled" when it ended cancelled, else its error, or `None`."""
    done, _ = await asyncio.wait({task}, timeout=GATE_TIMEOUT_S)
    assert done, "the run's task did not end"
    return "cancelled" if task.cancelled() else task.exception()


async def row_now(engine: AsyncEngine, run_id: str) -> dict[str, Any]:
    """The run's row as another connection sees it committed now."""
    async with engine.connect() as conn:
        return dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one())


def on_the_rig(rig: Rig, scenario: Callable[[Runtime, AsyncEngine], Awaitable[Any]]) -> Any:
    """`scenario(runtime, engine)` on the rig's wired runtime, on a loop of its own."""

    async def go(engine: AsyncEngine) -> Any:
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            return await scenario(await rig.wired(engine, http_client), engine)

    return rig.db.run(go)


def ending(rig: Rig, run_id: str) -> list[tuple[str, Any]]:
    """The run's last two events, as (type, payload): the segment's end, then the run's."""
    return [(event["type"], event["payload"]) for event in rig.events(run_id)[-2:]]


def assert_ended_cancelled(rig: Rig, lease: RunLease) -> None:
    """The segment ended `cancelled` in one fenced unit: the run `cancelled` at the lease's generation with the
    persisted partial output (the text of the latest stored response, `SAID`), its lease cleared; the segment
    closed; `segment.ended` then `run.cancelled` with the one payload of every cancel path."""
    run_id = lease.run_id
    run = rig.db.run_row(run_id)
    assert (run["status"], run["cancel_requested"], run["generation"], run["result"]) == (
        "cancelled", True, lease.generation, SAID
    )
    assert (run["lease_owner"], run["lease_expires_at"], run["active_since"]) == (None, None, None)
    [segment] = rig.db.segments(run_id)
    assert segment["end_reason"] == "cancelled"
    assert ending(rig, run_id) == [
        ("segment.ended", {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": "cancelled"}),
        ("run.cancelled", cancelled_payload(lease.generation, lease.segment_id)),
    ]
    result = rig.result(run_id)
    assert (result.status, result.output, result.partial) == (RunStatus.CANCELLED, SAID, SAID)


def test_cancel_during_model_stream(runtime_db: RuntimeDb) -> None:
    """Design section 7.7 ("in-flight model streams are cancelled, and their usage is held until it is settled");
    ("a stop sets the durable stop flag, then cancels the task"). A cancel in the worker's own process, while
    the run's second model response is streaming: the flag commits, then the run's task is cancelled. The stream
    stops, its attempt settles nothing (its reservation stays `held`, and so does the root-run row's usage: A4's
    `test_cancel_holds_inflight_model_usage`), no further request is sent, and the segment ends `cancelled` with
    the persisted partial output (the first response's text, never the cut stream's). The task ends cancelled: its
    `CancelledError` goes on (Hermes `api_server_runs.py:_execute_run`, L986-988: `_finish("cancelled"); raise`)."""
    turns: list[Script] = [LOOKED, Turn(text="this answer never finishes")]
    rig = Rig(runtime_db, turns)
    census = rig.census = HangingCensus(turns, hang_at=1)

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, Any]:
        lease, task = await executing(rig, runtime)
        await asyncio.wait_for(census.opened.wait(), timeout=GATE_TIMEOUT_S)
        await runtime.cancel(lease.run_id, rig.principal())
        return lease, await finished(task)

    lease, outcome = on_the_rig(rig, scenario)

    assert outcome == "cancelled"
    assert len(census.requests) == 2
    assert_ended_cancelled(rig, lease)
    reservations = runtime_db.rows("reservations", "run_id = :r", {"r": lease.run_id})
    assert sorted(row["status"] for row in reservations) == ["held", "settled"]
    [usage] = runtime_db.budget_rows(lease.run_id)
    assert usage["held"] > 0
    result = rig.result(lease.run_id)
    assert result.usage.held.amount == usage["held"]
    # The 02.34 review's M6: `result` and `inspect` read the usage through one reader (`inspection.root_usage`, since 02.45).
    operator = principal("ops-1", client_id=rig.client_id, scopes=frozenset({OPERATOR_SCOPE}))
    inspected = runtime_db.run(
        lambda engine: make_runtime(engine, Ports(), client_id=rig.client_id).inspect(lease.run_id, operator)
    )
    assert inspected.usage == result.usage
    assert [event["type"] for event in rig.events(lease.run_id)][-3:] == [
        "run.cancel_requested", "segment.ended", "run.cancelled",
    ]
    assert rig.deltas.ended() == [lease.run_id]


def test_cancel_during_read(runtime_db: RuntimeDb) -> None:
    """Design section 7.7 ("in-flight tool calls are signalled, and their outcomes are still committed"): a cancel
    in the worker's own process while a read runs. The read is signalled (its task is cancelled with the run's), its
    audit commits in the end's unit, no further call or model request is admitted, and the segment ends
    `cancelled` with the first response's text as the partial output."""
    rig = Rig(runtime_db, [LOOKED, Turn(text="never asked")])
    blocked = Blocked()
    rig.probe.on_look = blocked

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, Any]:
        lease, task = await executing(rig, runtime)
        await asyncio.wait_for(blocked.looking.wait(), timeout=GATE_TIMEOUT_S)
        await runtime.cancel(lease.run_id, rig.principal())
        return lease, await finished(task)

    lease, outcome = on_the_rig(rig, scenario)

    assert outcome == "cancelled"
    assert rig.probe.looked == [("toolu_0_0", "o-1")]
    assert len(rig.census.requests) == 1
    assert_ended_cancelled(rig, lease)
    audited = [event["payload"] for event in rig.events(lease.run_id) if event["type"] == "tool.audited"]
    assert [(audit["tool_call_id"], audit["outcome"]) for audit in audited] == [("toolu_0_0", "no_effect_failure")]
    assert [event["type"] for event in rig.events(lease.run_id)][-4:] == [
        "run.cancel_requested", "tool.audited", "segment.ended", "run.cancelled",
    ]


class FailsOnce(RecordingRejector):
    """dispatch's `reject_pending`, recorded, failing at its first call only (the run's own end calls it again):
    `raises` raises at the call; `at-commit` registers a `before_commit` hook that raises, so the unit fails at its
    flush, after the whole of its body ran."""

    def __init__(self, how: str) -> None:
        super().__init__()
        self.how = how
        self.failed = False

    async def reject_pending(self, uow: SqlUnitOfWork, run_id: str) -> None:
        await super().reject_pending(uow, run_id)
        if self.failed:
            return
        self.failed = True
        if self.how == "raises":
            raise RuntimeError("injected: reject_pending fails")

        async def fault() -> None:
            raise RuntimeError("injected: the unit that called reject_pending fails at its flush")

        uow.before_commit(fault)


_CANCEL_EVENTS = {"run.cancel_requested", "run.cancelled"}


@pytest.mark.parametrize("how", ["raises", "at-commit"])
def test_cancel_rolls_back_when_reject_pending_fails(runtime_db: RuntimeDb, how: str) -> None:
    """The 02.34 review's I1: `reject_pending` runs in the cancel's transaction (design section 7.1: every terminal
    transition supersedes the run's pending approvals; section 7.7), and the held run's task is signalled only once
    that transaction has committed ("a stop sets the durable stop flag, then cancels the task"). A tree of a
    `running` root this process holds (its read in flight) and an `admitted` child, whose `reject_pending` fails: at
    the call, or at the unit's flush after the whole of its body. The cancel raises, and nothing of it is there on
    either run: no flag, no status change, no `run.cancel_requested` or `run.cancelled`. The root's task was not
    cancelled: its read answers once released, and the run completes after its child (reference-app@bc909070
    backend/app/services/chat_service.py L2116-2122: the approvals expire in the transaction that supersedes them)."""
    rig = Rig(runtime_db, [LOOKED, Turn(text="done")], rejector=FailsOnce(how))
    blocked = Blocked()
    rig.probe.on_look = blocked

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, str, list[Any], list[Any], Any]:
        lease, task = await executing(rig, runtime)
        await asyncio.wait_for(blocked.looking.wait(), timeout=GATE_TIMEOUT_S)
        root = lease.run_id
        child = run_values(new_id("session"), "admitted", generation=0, client_id=rig.client_id)
        child.update(run_id=f"{root}-child", root_run_id=root, parent_run_id=root)  # locked after the root
        async with engine.begin() as conn:
            await conn.execute(insert(tables.runs).values(child))
        tree = (root, str(child["run_id"]))
        before = [await row_now(engine, run_id) for run_id in tree]
        with pytest.raises(RuntimeError, match="injected"):
            await runtime.cancel(root, rig.principal())
        after = [await row_now(engine, run_id) for run_id in tree]
        # 04.62: rollback leaves the child admitted, so successful completion
        # must wait for it. Observe that boundary before completing this synthetic
        # child; neither the failed cancel nor the parent may terminalize it.
        waiting = asyncio.Event()
        original_wait = runtime._wait_child
        async def observe_wait(deps, child_id):
            waiting.set()
            return await original_wait(deps, child_id)
        runtime._wait_child = observe_wait
        blocked.release.set()
        await asyncio.wait_for(waiting.wait(), timeout=GATE_TIMEOUT_S)
        assert not task.done()
        assert (await row_now(engine, tree[1]))["status"] == "admitted"
        async with engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == tree[1]).values(status="completed"))
        return lease, tree[1], before, after, await finished(task)

    lease, child, before, after, outcome = on_the_rig(rig, scenario)

    assert after == before
    assert outcome is None  # the task was never cancelled: the run went on
    assert rig.probe.looked == [("toolu_0_0", "o-1")]
    assert len(rig.census.requests) == 2
    run = runtime_db.run_row(lease.run_id)
    assert (run["status"], run["cancel_requested"], run["result"]) == ("completed", False, "done")
    assert runtime_db.run_row(child)["status"] == "completed"
    # 03.13 closes pending work on the running root too, before any child. A
    # rollback preserves the entire tree; ordinary completion closes it again.
    assert [call[0] for call in rig.rejector.calls] == (
        [lease.run_id, lease.run_id] if how == "raises" else [lease.run_id, child, lease.run_id])
    for run_id in (lease.run_id, child):
        assert not _CANCEL_EVENTS & {event["type"] for event in rig.events(run_id)}


@pytest.mark.parametrize("at", ["model", "read"])
def test_cancel_elsewhere_is_seen_at_the_next_admission(runtime_db: RuntimeDb, at: str) -> None:
    """Design section 7.7 ("admission checks the flag, so nothing new is admitted"): a cancel in another process
    (an API host's runtime, which holds no task to cancel) is seen by the worker at its next admission. `model`: the
    cancel lands while the read runs; the read finishes, and the gateway refuses the next model request
    (`Cancelled`), which is never sent. `read`: the cancel lands while the first response streams; dispatch refuses
    its read at admission, so the tool never runs. Either way the run stops at that step boundary and the segment
    ends `cancelled` with the partial output, and `execute` returns normally."""
    held: dict[str, Any] = {}

    async def cancel_elsewhere() -> None:
        await elsewhere(rig, held["engine"]).cancel(held["lease"].run_id, rig.principal())

    async def cancel_then_answer(sent: Any) -> Turn:
        await cancel_elsewhere()
        return LOOKED

    async def cancel_then_look(prepared: Any) -> str:
        await cancel_elsewhere()
        return "seen o-1"

    first: Script = cancel_then_answer if at == "read" else LOOKED
    rig = Rig(runtime_db, [first, Turn(text="never asked")])
    if at == "model":
        rig.probe.on_look = cancel_then_look

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, Any]:
        held["engine"] = engine
        await runtime.start(rig.principal(), rig.session_id, "hello", new_id("key"))
        [held["lease"]] = await runtime.claim("worker-a", 1)
        task = asyncio.get_running_loop().create_task(runtime.execute(held["lease"]))
        return held["lease"], await finished(task)

    lease, outcome = on_the_rig(rig, scenario)

    assert outcome is None
    assert len(rig.census.requests) == 1
    assert rig.probe.looked == ([] if at == "read" else [("toolu_0_0", "o-1")])
    assert_ended_cancelled(rig, lease)


def test_cancel_elsewhere_is_seen_at_the_next_renewal(runtime_db: RuntimeDb) -> None:
    """runtime-hosts.md section 4 (`renew` returns the run's `cancel_requested`): a cancel in another process while a
    read runs, which no admission sees while the read waits. The worker's next renewal reads the flag and cancels
    the run's task, and the segment ends `cancelled` (the lease keeper renews through the runtime that executes the
    run)."""
    rig = Rig(runtime_db, [LOOKED, Turn(text="never asked")])
    blocked = Blocked()
    rig.probe.on_look = blocked

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, bool, bool, Any]:
        lease, task = await executing(rig, runtime)
        await asyncio.wait_for(blocked.looking.wait(), timeout=GATE_TIMEOUT_S)
        await elsewhere(rig, engine).cancel(lease.run_id, rig.principal())
        await asyncio.sleep(0)
        going = not task.done()  # nothing but the renewal tells this worker of the cancel
        renewed = await runtime.renew(lease)
        return lease, going, renewed.cancel_requested, await finished(task)

    lease, going, seen, outcome = on_the_rig(rig, scenario)

    assert (going, seen, outcome) == (True, True, "cancelled")
    assert len(rig.census.requests) == 1
    assert_ended_cancelled(rig, lease)


def test_cancel_error_not_from_a_cancel_propagates(runtime_db: RuntimeDb) -> None:
    """A `CancelledError` that is not this run's cancel (the worker's host cancels the task: no cancel was asked
    for, so the durable flag is not set) is never swallowed and never ends the run: the task ends cancelled, and
    the end's fenced unit, which reads the flag, writes nothing. The run stays `running` at its generation, with
    its lease and its open segment, no ending event, and the cut stream's attempt still held."""
    turns: list[Script] = [Turn(text="this answer never finishes")]
    rig = Rig(runtime_db, turns)
    census = rig.census = HangingCensus(turns, hang_at=0)

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, Any]:
        lease, task = await executing(rig, runtime)
        await asyncio.wait_for(census.opened.wait(), timeout=GATE_TIMEOUT_S)
        task.cancel()
        return lease, await finished(task)

    lease, outcome = on_the_rig(rig, scenario)

    assert outcome == "cancelled"
    run = runtime_db.run_row(lease.run_id)
    assert (run["status"], run["cancel_requested"], run["generation"], run["lease_owner"], run["result"]) == (
        "running", False, lease.generation, lease.worker_id, None
    )
    [segment] = runtime_db.segments(lease.run_id)
    assert (segment["ended_at"], segment["end_reason"]) == (None, None)
    assert [event["type"] for event in rig.events(lease.run_id)] == [
        "run.admitted", "run.claimed", "segment.started", "attempt.admitted",
    ]
    [reservation] = runtime_db.rows("reservations", "run_id = :r", {"r": lease.run_id})
    assert reservation["status"] == "held"


def test_shutdown_cancel_leaves_run_interrupted_not_cancelled(runtime_db: RuntimeDb) -> None:
    """The 02.41 review's F3: the worker cancels a run's task when it shuts down (its `release` failed) or loses a
    renewal while the database lease is still live; no cancel was asked for. Only the durable flag, read in the
    end's fenced unit, ends a run `cancelled`, so this task's `CancelledError` writes nothing and goes on. The run
    stays `running` until its lease runs out, and the scanner then makes it `interrupted` (resumable), never
    `cancelled` (Hermes `api_server_runs.py:_finish`, L937-944: a run cut by a shutdown is `interrupted`)."""
    rig = Rig(runtime_db, [LOOKED, Turn(text="never asked")])
    blocked = Blocked()
    rig.probe.on_look = blocked

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, Any, dict[str, Any], Any]:
        lease, task = await executing(rig, runtime)
        await asyncio.wait_for(blocked.looking.wait(), timeout=GATE_TIMEOUT_S)
        task.cancel()  # the worker shuts down
        outcome = await finished(task)
        left = await row_now(engine, lease.run_id)
        rig.clock.advance(LEASE_S + 1.0)
        return lease, outcome, left, await elsewhere(rig, engine).recover(lease.run_id)

    lease, outcome, left, recovered = on_the_rig(rig, scenario)

    assert outcome == "cancelled"
    assert (left["status"], left["cancel_requested"], left["lease_owner"]) == ("running", False, lease.worker_id)
    assert recovered is RunStatus.INTERRUPTED
    run = runtime_db.run_row(lease.run_id)
    assert (run["status"], run["generation"], run["result"]) == ("interrupted", lease.generation + 1, None)
    types = [event["type"] for event in rig.events(lease.run_id)]
    assert "run.cancelled" not in types and "run.cancel_requested" not in types
    assert types[-2:] == ["segment.ended", "run.interrupted"]


class FailsAtFirstAudit(RecordingEmit):
    """events' `emit`, recorded; the first unit handed a `tool.audited` draft fails at its flush (a `before_commit`
    hook that raises, registered after the draft), so that unit rolls back after its audits were emitted."""

    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    def __call__(self, uow: SqlUnitOfWork, draft: EventDraft) -> None:
        super().__call__(uow, draft)
        if draft.type is not EventType.TOOL_AUDITED or self.failed:
            return
        self.failed = True

        async def fault() -> None:
            raise RuntimeError("injected: the unit rolls back after its audits were emitted")

        uow.before_commit(fault)


@pytest.mark.parametrize("unit", ["checkpoint", "end"])
def test_read_audit_survives_a_rolled_back_unit(runtime_db: RuntimeDb, unit: str) -> None:
    """The 02.34 review's M1 (design section 7.7: "their outcomes are still committed"): a read's audit leaves the
    run's tally only once the unit that wrote it has committed. The unit that first writes the audits rolls back (a
    failure at its flush): `checkpoint`, the unit before the second model request (one read); `end`, the end of a run
    whose second call defers (a read and a deferred call, no checkpoint after them). The run then fails (`_fail`), and
    that end's unit writes the audits still queued: exactly one `tool.audited` per call is stored (Hermes
    `session_persistence.py:_flush_messages_to_session_db_unlocked`, L499-506: the flush cursor moves only once the
    write succeeded)."""
    emit = FailsAtFirstAudit()
    if unit == "checkpoint":
        rig = Rig(runtime_db, [LOOKED, Turn(text="never asked")], emit=emit)
        calls = ["toolu_0_0"]
    else:
        looked_and_asked = Turn(text="Looking, then asking.", calls=(Call(LOOK, {"key": "a"}), Call(DEFER)))
        rig = Rig(runtime_db, [looked_and_asked], allowed_tools=frozenset({LOOK, DEFER}), emit=emit)
        calls = ["toolu_0_0", "toolu_0_1"]

    outcome = rig.execute()

    lease = outcome.lease
    assert emit.failed  # a unit did roll back with the audits in it
    assert isinstance(outcome.error, RuntimeError) and "injected" in str(outcome.error)
    assert len(rig.census.requests) == 1
    run = runtime_db.run_row(lease.run_id)
    assert run["status"] == "failed"
    assert ending(rig, lease.run_id)[-1] == (
        "run.failed", {"generation": lease.generation, "segment_id": lease.segment_id, "error": "RuntimeError"}
    )
    audited = [event["payload"] for event in rig.events(lease.run_id) if event["type"] == "tool.audited"]
    assert sorted(audit["tool_call_id"] for audit in audited) == calls


class RefusesTheCancelledEvent(RecordingEmit):
    """events' `emit`, recorded, refusing `run.cancelled` with a `RuntimeError`: the cancel's end fails."""

    def __call__(self, uow: SqlUnitOfWork, draft: EventDraft) -> None:
        if draft.type is EventType.RUN_CANCELLED:
            raise RuntimeError("injected: the cancel's end fails")
        super().__call__(uow, draft)


_NOT_WRITTEN = "its cancel was not written"


@pytest.mark.parametrize("case", ["moved-on", "end-refused"])
def test_cancel_not_written_logs_info_when_the_run_moved_on(
    runtime_db: RuntimeDb, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    """The 02.34 review's M2: a cancelled task whose end is not written logs why at the level it deserves. `moved-on`:
    the run had already moved on when its task was cancelled (here the scanner's recovery, as for a `_signal` that
    lands after the run's end committed, or 02.41's worker stop, which releases the run before it cancels the task),
    so the end's fence is `StaleGeneration`: logged at INFO, not WARNING. `end-refused`: the cancel was asked for
    (elsewhere, so nothing signalled the task) and the end fails for another reason: still a WARNING, with the error's
    class. Either way the task ends cancelled."""
    emit = RefusesTheCancelledEvent() if case == "end-refused" else RecordingEmit()
    rig = Rig(runtime_db, [LOOKED, Turn(text="never asked")], emit=emit)
    blocked = Blocked()
    rig.probe.on_look = blocked

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, Any]:
        lease, task = await executing(rig, runtime)
        await asyncio.wait_for(blocked.looking.wait(), timeout=GATE_TIMEOUT_S)
        if case == "moved-on":
            await recover_by_hand(engine, lease.run_id, lease.generation)
        else:
            await elsewhere(rig, engine).cancel(lease.run_id, rig.principal())
        task.cancel()
        return lease, await finished(task)

    with caplog.at_level(logging.INFO, logger="agentogami.kernel.runtime.lifecycle"):
        lease, outcome = on_the_rig(rig, scenario)

    assert outcome == "cancelled"
    logged = [(record.levelno, record.getMessage()) for record in caplog.records if _NOT_WRITTEN in record.getMessage()]
    if case == "moved-on":
        assert logged == [(logging.INFO, f"run {lease.run_id}: {_NOT_WRITTEN}: the run had already moved on")]
    else:
        assert logged == [(logging.WARNING, f"run {lease.run_id}: {_NOT_WRITTEN}: RuntimeError")]
        assert runtime_db.run_row(lease.run_id)["status"] == "running"  # the scanner recovers it


@pytest.mark.parametrize(
    "stop",
    [pytest.param(Cancelled(), id="Cancelled"), pytest.param(LimitReached(LimitReason.BUDGET), id="LimitReached")],
)
def test_read_body_kernel_stop_is_a_failed_read(runtime_db: RuntimeDb, stop: KernelStop) -> None:
    """The 02.34 review's M3: a read's body is client code, and a `KernelStop` it raises is a failed read like any
    other (dispatch's `_PASS_THROUGH` no longer lists `KernelStop`; Hermes `tools/registry.py:ToolRegistry.dispatch`,
    L893-915). A body's `Cancelled` does not end the run `cancelled` with no durable flag (the 02.41 review's F3), and
    a body's `LimitReached` does not end it `limit_reached`: the model gets the error, and the run completes. No flag,
    no limit reason and no cancel event; the read is audited as a failure."""
    rig = Rig(runtime_db, [LOOKED, Turn(text="done")])

    async def raises(prepared: Any) -> str:
        raise stop

    rig.probe.on_look = raises

    outcome = rig.execute()

    run_id = outcome.lease.run_id
    assert outcome.error is None
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"], run["cancel_requested"], run["limit_reason"]) == (
        "completed", "done", False, None
    )
    returned = [
        part.content for message in rig.stored(run_id) if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, ToolReturnPart)
    ]
    assert returned == [json.dumps({"error": f"{type(stop).__name__}: {stop}"}, ensure_ascii=False)]
    audited = [event["payload"] for event in rig.events(run_id) if event["type"] == "tool.audited"]
    assert [(audit["tool_call_id"], audit["outcome"]) for audit in audited] == [("toolu_0_0", "no_effect_failure")]
    types = {event["type"] for event in rig.events(run_id)}
    assert not types & (_CANCEL_EVENTS | {"run.limit_reached"})


# --------------------------------------------------------------------------------------------
# inspect: the operator's view of a run
# --------------------------------------------------------------------------------------------


def test_inspect_requires_scope(runtime_db: RuntimeDb) -> None:
    """runtime-hosts.md L71 (`GET /api/runs/{run_id}/inspect`: `RunInspection`, operator scope) and design section
    7.1 L585 (`inspect` shows the run, its segments, usage and events; operations and approvals are spec 03's). An
    operator of the run's tenant sees the run's row (another subject's run), its segments by generation, its
    root-run usage (settled and held) and its events by seq, as one frozen record that refuses a field it does not
    have. The run's own subject without the scope, an operator of another tenant or client, and a run id that does
    not exist all get the same `NotFound`, never a hint that the run exists (as `result`)."""
    client = new_id("client")
    owner = principal(client_id=client)
    operator = principal("ops-1", client_id=client, scopes=frozenset({OPERATOR_SCOPE}))
    missing = new_id("run")

    async def scenario(engine: AsyncEngine) -> tuple[RunLease, RunInspection, dict[str, str]]:
        runtime = make_runtime(engine, Ports(), client_id=client)
        run_id = await runtime.start(owner, new_id("session"), "hello", new_id("key"))
        [lease] = await runtime.claim("worker-a", 1)
        seen = await runtime.inspect(run_id, operator)
        refused: dict[str, str] = {}
        for name, who, target in [
            ("owner-without-the-scope", owner, run_id),
            ("operator-of-another-tenant", principal("ops-1", client_id=client, tenant_id="t2", scopes=operator.scopes), run_id),
            ("operator-of-another-client", principal("ops-1", client_id=new_id("client"), scopes=operator.scopes), run_id),
            ("no-such-run", operator, missing),
        ]:
            try:
                await runtime.inspect(target, who)
            except NotFound as error:
                refused[name] = str(error)
        return lease, seen, refused

    lease, seen, refused = runtime_db.run(scenario)

    run_id = lease.run_id
    assert (seen.run.run_id, seen.run.status, seen.run.generation, seen.run.principal) == (
        run_id, RunStatus.RUNNING, lease.generation, owner
    )
    assert [(segment.segment_id, segment.generation, segment.ended_at) for segment in seen.segments] == [
        (lease.segment_id, lease.generation, None)
    ]
    assert seen.usage == UsageSummary(settled=Cost(amount=0, currency=CURRENCY), held=Cost(amount=0, currency=CURRENCY))
    assert seen.operations == seen.attempts == seen.approvals == ()  # accepted 03.15 inspect fields
    assert [(event.seq, event.type.value) for event in seen.events] == [
        (1, "run.admitted"), (2, "run.claimed"), (3, "segment.started"),
    ]
    assert refused == {
        "owner-without-the-scope": f"no run {run_id!r}", "operator-of-another-tenant": f"no run {run_id!r}",
        "operator-of-another-client": f"no run {run_id!r}", "no-such-run": f"no run {missing!r}",
    }
    with pytest.raises(ValidationError):
        seen.events = ()  # type: ignore[misc]
    with pytest.raises(ValidationError):
        RunInspection.model_validate({**dict(seen), "unreviewed_private_field": ()})

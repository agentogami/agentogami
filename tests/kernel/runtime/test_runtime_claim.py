"""T02.31, the claim (runtime-hosts.md section 4 "Transitions", row 1, and section 6 T02.31; design section 7.1
"Claim" L555, section 8.2 L829; I9).

A worker's `claim(worker_id, n)` takes up to `n` runs of its client that are `admitted`, or `interrupted` with
a resume requested, and not flagged for cancel, oldest first, `FOR UPDATE SKIP LOCKED`. Each claimed run goes
`running` by a conditional write on the generation it read: generation + 1, the lease from runtime's clock,
`active_since`; a new `run_segments` row at the new generation; `run.claimed` and `segment.started`, in one
unit of work. Two workers never claim one run twice, and neither waits on the other's rows; a start that
supersedes the run and a claim meet at the run's row lock, and exactly one of them wins (F4).

Each test uses a client of its own, because a claim takes any of its client's runs in the shared schema.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from runtime_harness import (
    GATE_TIMEOUT_S,
    NOW,
    Ports,
    RecordingEmit,
    RuntimeDb,
    StubRootScope,
    make_runtime,
    principal,
    run_values,
    wait_until_one_waits_on_a_lock,
)
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import Conflict, ConflictKind, RunFence, Scope
from agentogami.kernel.runtime import RunLease
from agentogami.kernel.state import tables

pytestmark = pytest.mark.postgres

LEASE_S = 30.0  # runtime-hosts.md section 4 "Defaults": the lease is 30 s
ROUNDS = 10
RENDEZVOUS_S = 5.0  # how long a claim that holds rows waits for the other worker before it counts as a wait


def claim(db: RuntimeDb, worker_id: str, n: int, *, client_id: str, ports: Ports | None = None) -> list[RunLease]:
    """One `Runtime.claim` on its own loop and engine, for the deployment of `client_id`."""
    ports = Ports() if ports is None else ports
    return db.run(lambda engine: make_runtime(engine, ports, client_id=client_id).claim(worker_id, n))


def test_claim_increments_generation_and_opens_segment(runtime_db: RuntimeDb) -> None:
    """T02.31 (design section 7.1 "Claim"): an `admitted` run, claimed, is `running` at generation 1, with the
    worker's lease from runtime's clock and `active_since` set, and one open segment at generation 1 for the
    worker (its SDK run id is 02.32's). `run.claimed` and `segment.started` follow `run.admitted` in the
    outbox, each naming the new segment, and neither carries the input or the principal."""
    client = runtime_db.new_id("client")
    who = principal(client_id=client)
    run_id = runtime_db.start(who, runtime_db.new_id("session"), "the secret plan", "k-1")
    ports = Ports()

    [lease] = claim(runtime_db, "worker-a", 5, client_id=client, ports=ports)

    [segment] = runtime_db.segments(run_id)
    assert lease == RunLease(
        run_id=run_id, client_id=client, tenant_id="t1", generation=1, segment_id=segment["segment_id"],
        worker_id="worker-a", lease_expires_at=NOW + timedelta(seconds=LEASE_S), cancel_requested=False,
    )
    assert lease.fence == RunFence(run_id=run_id, generation=1)
    assert lease.scope == Scope(client_id=client, tenant_id="t1")
    row = runtime_db.run_row(run_id)
    assert {key: row[key] for key in (
        "status", "generation", "lease_owner", "lease_expires_at", "active_since", "resume_requested", "revision",
    )} == {
        "status": "running", "generation": 1, "lease_owner": "worker-a",
        "lease_expires_at": NOW + timedelta(seconds=LEASE_S), "active_since": NOW, "resume_requested": False,
        "revision": 1,
    }
    assert {key: segment[key] for key in (
        "client_id", "tenant_id", "run_id", "generation", "worker", "sdk_run_id", "started_at", "ended_at", "end_reason",
    )} == {
        "client_id": client, "tenant_id": "t1", "run_id": run_id, "generation": 1, "worker": "worker-a",
        "sdk_run_id": None, "started_at": NOW, "ended_at": None, "end_reason": None,
    }
    events = runtime_db.events(run_id)
    assert [(event["seq"], event["type"], event["segment_id"]) for event in events] == [
        (1, "run.admitted", None),
        (2, "run.claimed", segment["segment_id"]),
        (3, "segment.started", segment["segment_id"]),
    ]
    assert events[1]["payload"] == {"generation": 1, "segment_id": segment["segment_id"], "worker_id": "worker-a"}
    assert events[2]["payload"] == {"segment_id": segment["segment_id"], "generation": 1}
    assert ports.emit.types() == ["run.claimed", "segment.started"]
    for event in events[1:]:
        assert "the secret plan" not in str(event) and who.subject_id not in str(event["payload"])


def test_claim_takes_the_oldest_runs_first_up_to_n(runtime_db: RuntimeDb) -> None:
    """`claim(worker, n)` takes at most `n` runs, oldest first (`created_at`, then `run_id`), and a later claim
    takes the rest."""
    client = runtime_db.new_id("client")
    values = [run_values(runtime_db.new_id("session"), "admitted", generation=0, client_id=client) for _ in range(3)]
    for age, row in zip((1, 3, 2), values):
        row["created_at"] = NOW - timedelta(minutes=age)
    runtime_db.execute(insert(tables.runs).values(values))
    oldest_first = [values[1]["run_id"], values[2]["run_id"], values[0]["run_id"]]

    first = claim(runtime_db, "worker-a", 2, client_id=client)
    rest = claim(runtime_db, "worker-b", 5, client_id=client)

    assert [lease.run_id for lease in first] == oldest_first[:2]
    assert [lease.run_id for lease in rest] == oldest_first[2:]
    assert claim(runtime_db, "worker-c", 5, client_id=client) == []


def test_claim_skips_runs_no_worker_may_take(runtime_db: RuntimeDb) -> None:
    """Only an `admitted` run, or an `interrupted` run with a resume requested, that is not flagged for cancel, is
    claimable. A flagged run (admitted or resumable), an `interrupted` run with no resume requested, a `running`
    run (another worker holds it), the spec-03 holds and every terminal run are skipped and left as they are,
    and a claim never takes another client's run (a worker serves its deployment's client), not even when
    that run is the oldest runnable row of all and the claim asks for one run: the client filter is in the
    selection, so the claim returns its own client's run and does not spend its `n` on a row it cannot take."""
    client = runtime_db.new_id("client")
    skipped: dict[str, dict[str, Any]] = {
        "flagged admitted": dict(status="admitted", generation=0, cancel_requested=True),
        "flagged resumable": dict(status="interrupted", resume_requested=True, cancel_requested=True),
        "interrupted, no resume": dict(status="interrupted"),
        "running": dict(status="running"),
        "waiting_approval": dict(status="waiting_approval"),
        "needs_reconciliation": dict(status="needs_reconciliation"),
        **{status: dict(status=status) for status in ("completed", "failed", "limit_reached", "cancelled")},
    }
    ids = {name: runtime_db.seed_run(runtime_db.new_id("session"), client_id=client, **values) for name, values in skipped.items()}
    # Another client's run that is older than every runnable run of this client: without the client filter in
    # the selection, `LIMIT 1` would pick it, and the claim's own client check would then leave it, and `[]`.
    other = [
        run_values(runtime_db.new_id("session"), "admitted", generation=0, client_id=runtime_db.new_id("other")),
        run_values(runtime_db.new_id("session"), "admitted", generation=0, client_id=client),
    ]
    other[0]["created_at"], other[1]["created_at"] = NOW - timedelta(days=2), NOW
    runtime_db.execute(insert(tables.runs).values(other))
    foreign, claimable = str(other[0]["run_id"]), str(other[1]["run_id"])
    before = {name: runtime_db.run_row(run_id) for name, run_id in ids.items()}
    foreign_before = runtime_db.run_row(foreign)

    leases = claim(runtime_db, "worker-a", 1, client_id=client)
    rest = claim(runtime_db, "worker-b", 100, client_id=client)  # every other run this client could take

    assert [lease.run_id for lease in leases] == [claimable]
    assert rest == []
    assert {name: runtime_db.run_row(run_id) for name, run_id in ids.items()} == before
    assert runtime_db.run_row(foreign) == foreign_before
    assert all(runtime_db.segments(run_id) == [] for run_id in [*ids.values(), foreign])


def test_claim_skips_run_of_another_contract_major(runtime_db: RuntimeDb) -> None:
    """The 02.35 review's M-1, as RF-03 narrowed it: a worker claims only runs whose contract stamp is a known major of
    this release's stored format (the rule `resume` applies; design section 12.6 L1311; `compatibility.py`), so a
    worker never drives a run it may not read. A run with a stamp of another stored format (here 1.0.0, before any
    known format, and the next major, which this build cannot know), admitted or resumed, is skipped and left as it is, with
    no segment; a run of the same major on another minor and patch is claimed. Package labels stay unchanged."""
    client = runtime_db.new_id("client")
    rows = {
        "another major, admitted": run_values(runtime_db.new_id("session"), "admitted", generation=0, client_id=client),
        "another major, resumed": run_values(
            runtime_db.new_id("session"), "interrupted", client_id=client, resume_requested=True
        ),
        "the same major": run_values(runtime_db.new_id("session"), "admitted", generation=0, client_id=client),
    }
    from agentogami.contracts import CONTRACTS_VERSION

    for row, release in zip(rows.values(), ("1.0.0", f"{int(CONTRACTS_VERSION.split('.')[0]) + 1}.4.2",
                                            CONTRACTS_VERSION.split(".")[0] + ".9.1")):
        row["contracts_version"] = release
    runtime_db.execute(insert(tables.runs).values(list(rows.values())))
    skipped = {name: str(row["run_id"]) for name, row in rows.items() if name != "the same major"}
    before = {name: runtime_db.run_row(run_id) for name, run_id in skipped.items()}

    leases = claim(runtime_db, "worker-a", 5, client_id=client)

    assert [lease.run_id for lease in leases] == [rows["the same major"]["run_id"]]
    assert {name: runtime_db.run_row(run_id) for name, run_id in skipped.items()} == before
    assert all(runtime_db.segments(run_id) == [] for run_id in skipped.values())


def test_claim_resumes_an_interrupted_run_with_resume_requested(runtime_db: RuntimeDb) -> None:
    """An `interrupted` run whose resume was requested (02.35) is claimed as an admitted one is: `running` at
    generation + 1 with the resume request cleared, and a new segment at that generation."""
    client = runtime_db.new_id("client")
    run_id = runtime_db.seed_run(
        runtime_db.new_id("session"), "interrupted", generation=2, client_id=client, resume_requested=True
    )

    [lease] = claim(runtime_db, "worker-a", 1, client_id=client)

    assert (lease.run_id, lease.generation) == (run_id, 3)
    row = runtime_db.run_row(run_id)
    assert (row["status"], row["generation"], row["resume_requested"], row["lease_owner"]) == ("running", 3, False, "worker-a")
    [segment] = runtime_db.segments(run_id)
    assert (segment["segment_id"], segment["generation"], segment["worker"]) == (lease.segment_id, 3, "worker-a")
    assert [event["payload"] for event in runtime_db.events(run_id)] == [
        {"generation": 3, "segment_id": lease.segment_id, "worker_id": "worker-a"},
        {"segment_id": lease.segment_id, "generation": 3},
    ]


def test_two_workers_claim_once(runtime_db: RuntimeDb) -> None:
    """T02.31: two workers, each on its own engine and connection, claim at the same time over 6 admitted runs,
    each asking for more than all of them, for 10 rounds. Each claim that took rows waits, holding them, until
    the other worker has claimed too (a rendezvous in the unit's commit hook), so the two claims overlap every
    round. Every run is claimed exactly once, at generation 1, with one segment, and neither claim waited on the
    other's locks (`SKIP LOCKED`: a wait would hold the rendezvous past its bound)."""
    for round_ in range(ROUNDS):
        client = runtime_db.new_id("client")
        values = [run_values(runtime_db.new_id("session"), "admitted", generation=0, client_id=client) for _ in range(6)]
        runtime_db.execute(insert(tables.runs).values(values))
        run_ids = {str(row["run_id"]) for row in values}

        claimed, waited = runtime_db.run(lambda engine: _race_two_claims(runtime_db, engine, client))

        by_run = [lease.run_id for leases in claimed.values() for lease in leases]
        assert sorted(by_run) == sorted(run_ids), round_  # each run exactly once
        for worker, leases in claimed.items():
            for lease in leases:
                row = runtime_db.run_row(lease.run_id)
                assert (lease.generation, row["generation"], row["lease_owner"]) == (1, 1, worker), round_
        assert all(len(runtime_db.segments(run_id)) == 1 for run_id in run_ids), round_
        assert waited == [], round_


async def _race_two_claims(db: RuntimeDb, engine: AsyncEngine, client: str) -> tuple[dict[str, list[RunLease]], list[str]]:
    """Two workers' claims at once, on two engines; what each claimed, and the workers whose rendezvous ran out."""
    arrived: set[str] = set()
    both = asyncio.Event()
    waited: list[str] = []

    def arrive(worker: str) -> None:
        arrived.add(worker)
        if len(arrived) == 2:
            both.set()

    def gate_of(worker: str) -> Callable[[], Awaitable[None]]:
        async def gate() -> None:
            arrive(worker)
            try:
                await asyncio.wait_for(both.wait(), timeout=RENDEZVOUS_S)
            except asyncio.TimeoutError:
                waited.append(worker)

        return gate

    async def claim_as(worker: str, runtime_engine: AsyncEngine) -> list[RunLease]:
        ports = Ports(emit=RecordingEmit(gate=gate_of(worker)))
        try:
            return await make_runtime(runtime_engine, ports, client_id=client).claim(worker, 100)
        finally:
            arrive(worker)  # a claim that took nothing never reached its gate

    second = db.engine()
    try:
        a, b = await asyncio.wait_for(
            asyncio.gather(claim_as("worker-a", engine), claim_as("worker-b", second)), timeout=GATE_TIMEOUT_S
        )
    finally:
        await second.dispose()
    return {"worker-a": a, "worker-b": b}, waited


@pytest.mark.parametrize("first", ["claim holds the row", "start holds the row"])
def test_supersede_racing_claim_is_cancel_first(runtime_db: RuntimeDb, first: str) -> None:
    """F4 (02.30's review): a start with `supersede` and a claim race for one `interrupted` run whose resume was
    requested; a lock the test holds open orders them, both ways, and exactly one wins.

    - The claim holds the row first (paused in its commit hook): the start waits on the session's run (its
      `FOR UPDATE`), then finds it `running` and is `Conflict(cancel_first)`, having written nothing: no
      request key, no run, no event, no port called.
    - The start holds the row first (paused in the root scope call, after it cancelled the run): the claim
      skips the row (`SKIP LOCKED`) instead of waiting, and claims nothing. After the start commits, the old
      run is `cancelled` and has no segment, the new run is `admitted`, and the next claim takes only the new
      run."""
    client = runtime_db.new_id("client")
    owner = principal(runtime_db.new_id("owner"), client_id=client)
    session_id = runtime_db.new_id("session")
    old = runtime_db.seed_run(
        session_id, "interrupted", subject_id=owner.subject_id, generation=2, client_id=client, resume_requested=True
    )
    tag = runtime_db.new_id("t0231")
    start_ports = Ports()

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
            starting = asyncio.ensure_future(
                make_runtime(engine, start_ports, client_id=client).start(owner, session_id, "new", "k-new", supersede=True)
            )
            try:
                await wait_until_one_waits_on_a_lock(claimer, tag)
            finally:
                release.set()
            return list(await asyncio.wait_for(
                asyncio.gather(claiming, starting, return_exceptions=True), timeout=GATE_TIMEOUT_S
            ))
        finally:
            await claimer.dispose()

    async def start_holds_the_row(engine: AsyncEngine) -> list[Any]:
        holding, release = asyncio.Event(), asyncio.Event()

        async def gate() -> None:
            holding.set()
            await asyncio.wait_for(release.wait(), timeout=GATE_TIMEOUT_S)

        start_ports.root_scope = StubRootScope(gate=gate)
        claimer = runtime_db.engine()
        try:
            starting = asyncio.ensure_future(
                make_runtime(engine, start_ports, client_id=client).start(owner, session_id, "new", "k-new", supersede=True)
            )
            await asyncio.wait_for(holding.wait(), timeout=GATE_TIMEOUT_S)
            try:
                claimed = await asyncio.wait_for(
                    make_runtime(claimer, Ports(), client_id=client).claim("worker-a", 5), timeout=RENDEZVOUS_S
                )
            finally:
                release.set()
            return [claimed, await asyncio.wait_for(starting, timeout=GATE_TIMEOUT_S)]
        finally:
            await claimer.dispose()

    if first == "claim holds the row":
        claimed, refused = runtime_db.run(claim_holds_the_row, application_name=tag)
        assert isinstance(refused, Conflict) and refused.kind is ConflictKind.CANCEL_FIRST, refused
        assert [lease.run_id for lease in claimed] == [old]
        [row] = runtime_db.runs_in(session_id)
        assert (row["run_id"], row["status"], row["generation"]) == (old, "running", 3)
        assert runtime_db.requests(owner.subject_id) == []
        assert [event["type"] for event in runtime_db.events(old)] == ["run.claimed", "segment.started"]
        assert (start_ports.emit.drafts, start_ports.rejector.calls, start_ports.root_scope.calls) == ([], [], [])
    else:
        claimed, new = runtime_db.run(start_holds_the_row, application_name=tag)
        assert claimed == []
        rows = {row["run_id"]: row for row in runtime_db.runs_in(session_id)}
        assert (rows[old]["status"], rows[old]["generation"]) == ("cancelled", 2)
        assert rows[new]["status"] == "admitted"
        assert runtime_db.segments(old) == []
        assert [lease.run_id for lease in claim(runtime_db, "worker-b", 5, client_id=client)] == [new]
        assert runtime_db.segments(old) == []

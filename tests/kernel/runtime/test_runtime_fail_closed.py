"""02.14, fail closed on the database side (design I12, section 8; state-events.md section 4 "Rules" L63-L64,
section 5 row 02.14, section 6 T02.14, A4 part 1 and P5), proved end to end through the runtime on the `pg_outage` proxy
(agentogami/testing/faults/pg_outage.py), which sits between the test's engine and the shared test database and drops
only its own connections.

- A start with the store down is `StateUnavailable(commit_unknown=False)` and stores nothing, its request key included.
- A COMMIT whose connection drops is `StateUnavailable(commit_unknown=True)` (the unit of work, 02.10): the worker's
  segment stops at once, with no retry of the unit, no fallback store and no further write (no `failed` end either:
  the write could not be made), and no model request. The run stays `running` with its lease; the scanner's
  `recover` marks it `interrupted` once the lease runs out (02.35).
- P5, the kernel form:
  the input commits in `start`'s own transaction; a process killed before its first frontier is recovered and
  resumed; and a resumed segment whose checkpoint commit fails never ends `completed`. Through all of it the input
  is stored once.

reference's `AgentStatePersistenceError` ("Fail-closed error raised when durable run/tool state cannot be written",
reference-app@bc909070 backend/app/services/agent_runner.py L109-L110, raised from every write of agent state and never
caught into a fallback, L1178, L1370, L1759) is the contract's `StateUnavailable(commit_unknown)`, which also says
whether the write may have landed. The kill is the crash harness's (`spawn_child`, `kill_at_barrier`).
"""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from threading import Thread
from typing import Any, BinaryIO

import httpx
import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LOOK, Call, Rig, Turn
from runtime_harness import Ports, RuntimeDb, make_runtime, new_id, principal
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import RunStatus, StateUnavailable
from agentogami.kernel.runtime import RunLease
from agentogami.kernel.runtime.lifecycle import LEASE_S
from agentogami.testing.faults import PgOutage, kill_at_barrier, spawn_child
from agentogami.testing.faults.harness import CHILD_DEADLINE, KILLED

pytestmark = pytest.mark.postgres

EXPIRED = LEASE_S + 1.0  # seconds after a claim: its lease has run out
HARNESS_DIR = Path(__file__).resolve().parent
INPUT = "hello"

# The worker of the P5 test: a process that claims the run the parent started and executes it. The first model
# request is where it parks (the barrier): by then the checkpoint has committed the input, and no frontier has.
CHILD = r"""
import os, sys
sys.path.insert(0, os.environ["HARNESS_DIR"])
import httpx
import runtime_probe_tools  # noqa: F401
from sqlalchemy.engine import make_url
from execute_harness import LOOK, Call, Rig, Turn
from runtime_harness import RuntimeDb
from agentogami.testing.db import PgSchema
from agentogami.testing.faults import park
p5_phase("imports-complete")

async def awaiting_the_model(sent):
    p5_phase("first-model-request")
    park(os.environ["BARRIER"])
    return Turn(text="never sent: the process is killed here")

schema = PgSchema(name=os.environ["SCHEMA"], url=make_url(os.environ["DB_URL"]))
rig = Rig(RuntimeDb(schema), [awaiting_the_model], client_id=os.environ["CLIENT"], session_id=os.environ["SESSION"])

async def go(engine):
    p5_phase("engine-created")
    async with httpx.AsyncClient(transport=rig.census) as http_client:
        p5_phase("wiring")
        runtime = await rig.wired(engine, http_client)
        p5_phase("claiming")
        [lease] = await runtime.claim("worker-a", 1)
        p5_phase("executing")
        await runtime.execute(lease)

p5_phase("database-run")
rig.db.run(go)
"""

P5_DIAGNOSTIC_LIMIT = 16 * 1024
P5_DIAGNOSTIC_BOOTSTRAP = r'''
import faulthandler, json, os, time
p5_stacks = open(os.path.join(os.environ["P5_DIAGNOSTICS"], "stacks.log"), "wb", buffering=0)
faulthandler.enable(file=p5_stacks)
faulthandler.dump_traceback_later(10, file=p5_stacks)  # One dump, before the unchanged 60s barrier deadline.
def p5_phase(phase):
    with open(os.path.join(os.environ["P5_DIAGNOSTICS"], "phases.jsonl"), "a", encoding="utf-8") as phases:
        phases.write(json.dumps({"phase": phase, "time": time.monotonic(), "pid": os.getpid()}) + "\n")
p5_phase("python-entry")
'''


def p5_kill_worker(
    script: str, *, env: dict[str, str], barrier: Path, diagnostics: Path | None = None,
    deadline: float = CHILD_DEADLINE,
) -> None:
    """Retain only this P5 child's evidence; the Hermes-derived live kill and deadline remain authoritative."""
    # Outside pytest's rotating basetemp: a later gate must not remove the evidence of an earlier failure.
    diagnostics = diagnostics or Path(tempfile.mkdtemp(prefix="agentogami-p5-"))
    started = time.monotonic()
    child = spawn_child(P5_DIAGNOSTIC_BOOTSTRAP + script, env={**env, "P5_DIAGNOSTICS": str(diagnostics)})
    captures: list[tuple[str, Thread, bytearray]] = []

    def drain(stream: BinaryIO, tail: bytearray) -> None:
        with stream:
            while chunk := stream.read(4096):
                tail.extend(chunk)
                del tail[:-P5_DIAGNOSTIC_LIMIT]

    # Drain continuously so even a verbose failed import cannot fill a pipe and hide its real failure.
    # Transfer pipe ownership from communicate to these readers; join their EOF below, including the
    # Windows venv launcher's interpreter child, before any durability assertion can run.
    for name in ("stdout", "stderr"):
        stream = getattr(child, name)
        assert stream is not None
        setattr(child, name, None)
        tail = bytearray()
        reader = Thread(target=drain, args=(stream, tail), daemon=True)
        captures.append((name, reader, tail))
        reader.start()
    failure: str | None = None
    try:
        kill_at_barrier(child, barrier, what="the worker in its first model request, before any frontier", deadline=deadline)
    except Exception as error:
        failure = str(error)[-2000:]
        raise AssertionError(f"{error}\nP5 diagnostics retained at {diagnostics}") from error
    finally:
        end = time.monotonic() + CHILD_DEADLINE
        for name, reader, tail in captures:
            reader.join(timeout=max(0.0, end - time.monotonic()))
            (diagnostics / f"{name}.log").write_bytes(tail)
        # faulthandler itself limits frames/threads; retain at most 16 KiB per artifact after reap.
        for name in ("phases.jsonl", "stacks.log"):
            path = diagnostics / name
            if path.exists():
                with path.open("rb") as source:
                    source.seek(max(0, path.stat().st_size - P5_DIAGNOSTIC_LIMIT))
                    retained = source.read(P5_DIAGNOSTIC_LIMIT)
                path.write_bytes(retained)
            else:
                path.touch()  # Python may have failed before even the diagnostic bootstrap ran.
        (diagnostics / "parent.json").write_text(json.dumps({
            "started": started, "finished": time.monotonic(), "pid": child.pid, "returncode": child.returncode,
            "deadline": deadline, "readers_at_eof": all(not reader.is_alive() for _, reader, _ in captures),
            "failure": failure, "barrier_seen": barrier.exists(),
        }), encoding="utf-8")
        assert all(not reader.is_alive() for _, reader, _ in captures), f"P5 pipes did not close; diagnostics: {diagnostics}"


@pytest.mark.parametrize("early_exit", [True, False], ids=["early-exit", "timeout"])
def test_p5_failed_child_retains_bounded_diagnostics(tmp_path: Path, early_exit: bool) -> None:
    """A failed worker leaves evidence after hard reaping, even when its output exceeds a pipe's capacity."""
    diagnostics = tmp_path / "diagnostics"
    diagnostics.mkdir()
    script = r'''
import os, time
os.write(1, b"x" * 65536 + b"stdout-tail\n")
os.write(2, b"y" * 65536 + b"stderr-tail\n")
p5_phase("negative-ready")
faulthandler.dump_traceback(file=p5_stacks)
if os.environ["EARLY_EXIT"] == "1":
    raise SystemExit(7)
time.sleep(60)
'''
    with pytest.raises(AssertionError) as caught:
        p5_kill_worker(
            script, env={"EARLY_EXIT": "1" if early_exit else "0"}, barrier=tmp_path / "never",
            diagnostics=diagnostics, deadline=2.0,
        )
    assert ("child exited early (rc=7)" if early_exit else "deadline (2.0s)") in str(caught.value)
    assert str(diagnostics) in str(caught.value)
    for name, tail in [("stdout.log", b"stdout-tail\n"), ("stderr.log", b"stderr-tail\n")]:
        captured = (diagnostics / name).read_bytes()
        assert len(captured) == P5_DIAGNOSTIC_LIMIT and captured.endswith(tail)
    phases = [json.loads(line)["phase"] for line in (diagnostics / "phases.jsonl").read_text().splitlines()]
    assert phases == ["python-entry", "negative-ready"]
    assert b"<module>" in (diagnostics / "stacks.log").read_bytes()
    parent = json.loads((diagnostics / "parent.json").read_text())
    assert parent["returncode"] == (7 if early_exit else KILLED)
    assert parent["readers_at_eof"] is True and parent["barrier_seen"] is False
    assert parent["deadline"] == 2.0 and parent["failure"] in str(caught.value)
    assert all(path.stat().st_size <= P5_DIAGNOSTIC_LIMIT for path in diagnostics.iterdir())


def through(db: RuntimeDb, proxy: PgOutage) -> RuntimeDb:
    """The same schema, reached through `proxy`: an engine made from it is the worker's, and the only one the
    proxy carries."""
    return RuntimeDb(replace(db.schema, url=proxy.url))


def event_types(db: RuntimeDb, run_id: str) -> list[str]:
    return [event["type"] for event in db.events(run_id)]


def prompts(db: RuntimeDb, run_id: str) -> list[str]:
    """Every user prompt the run has stored, in `idx` order."""
    rows = db.rows("messages", "run_id = :r ORDER BY idx", {"r": run_id})
    return [
        part["content"] for row in rows if row["payload"]["kind"] == "request"
        for part in row["payload"]["parts"] if part["part_kind"] == "user-prompt"
    ]


def recover(db: RuntimeDb, rig: Rig, run_id: str) -> RunStatus | None:
    """The lease has run out and the scanner (a runtime of the rig's client, on the rig's clock) recovers the run."""
    rig.clock.advance(EXPIRED)
    return db.run(lambda engine: make_runtime(engine, Ports(), client_id=rig.client_id, clock=rig.clock).recover(run_id))


def resume(db: RuntimeDb, rig: Rig, run_id: str) -> None:
    db.run(lambda engine: make_runtime(engine, Ports(), client_id=rig.client_id, clock=rig.clock).resume(
        run_id, rig.principal()
    ))


def start(rig: Rig, request_key: str) -> str:
    """`start` on the rig's own deployment (its registered spec, so a worker can assemble the run), through `rig.db`."""

    async def go(engine: AsyncEngine) -> str:
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            return await runtime.start(rig.principal(), rig.session_id, INPUT, request_key)

    return rig.db.run(go)


def work(rig: Rig, worker_id: str, run_id: str, before_execute: Callable[[], None] | None = None) -> StateUnavailable | None:
    """A worker of the rig's deployment (a new engine on `rig.db`) claims the run and executes it. The error is
    returned if it is `StateUnavailable`; any other error is the test's failure. `before_execute` runs between the
    claim and the execute (arm the proxy)."""

    async def go(engine: AsyncEngine) -> StateUnavailable | None:
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            [lease] = await runtime.claim(worker_id, 1)
            assert lease.run_id == run_id
            if before_execute is not None:
                before_execute()
            try:
                await runtime.execute(lease)
            except StateUnavailable as error:
                return error
            return None

    return rig.db.run(go)


# --------------------------------------------------------------------------------------------
# A start with the store down
# --------------------------------------------------------------------------------------------


def test_db_down_refuses_start_with_state_unavailable(runtime_db: RuntimeDb) -> None:
    """With the proxy cut, `start` raises `StateUnavailable(commit_unknown=False)`: the store was never reached, so
    nothing committed. Once the proxy is restored nothing is stored (no run, no request key), and the same request key
    starts a run as if it had never been used."""
    who = principal(subject_id=new_id("u"))
    session_id, key = new_id("session"), new_id("key")
    with PgOutage(runtime_db.schema.url) as proxy:
        outage = through(runtime_db, proxy)

        with proxy.outage(), pytest.raises(StateUnavailable) as caught:
            outage.start(who, session_id, INPUT, key)

        assert caught.value.commit_unknown is False
        assert (runtime_db.runs_in(session_id), runtime_db.requests(who.subject_id)) == ([], [])
        run_id = outage.start(who, session_id, INPUT, key)  # restored: the key was never burned
    assert [row["run_id"] for row in runtime_db.runs_in(session_id)] == [run_id]


# --------------------------------------------------------------------------------------------
# A commit whose outcome is unknown stops the worker (T02.14)
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("landed", [False, True], ids=["the-commit-never-arrived", "the-commit-landed"])
def test_commit_unknown_stops_worker_and_is_not_retried(runtime_db: RuntimeDb, landed: bool) -> None:
    """The proxy drops the connection during the checkpoint's COMMIT (the first unit that stores the run's messages),
    either before the COMMIT reaches the server or after the server has answered it. The segment ends with
    `StateUnavailable(commit_unknown=True)`: the proxy saw that COMMIT once and none after it (the unit is not sent
    again, and nothing else is written, not even a `failed` end), no model request was sent, and no event says the
    run ended. The run stays `running` with its lease, and the scanner's `recover` marks it `interrupted`."""
    with PgOutage(runtime_db.schema.url) as proxy:
        rig = Rig(through(runtime_db, proxy), [Turn(text="never sent")])

        async def arm(lease: RunLease) -> None:
            proxy.cut_during_commit("INSERT INTO messages", landed=landed)

        outcome = rig.execute(INPUT, before_execute=arm)

        error, run_id = outcome.error, outcome.lease.run_id
        assert isinstance(error, StateUnavailable) and error.commit_unknown is True
        assert proxy.cuts == [proxy.commits]  # the cut COMMIT was the last one the worker sent
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["lease_owner"], run["generation"]) == ("running", "worker-a", 1)
    assert run["result"] is None
    assert event_types(runtime_db, run_id) == ["run.admitted", "run.claimed", "segment.started"]
    assert [row["ended_at"] for row in runtime_db.segments(run_id)] == [None]
    assert prompts(runtime_db, run_id) == ([INPUT] if landed else [])  # what the unknown outcome was
    assert rig.census.requests == []  # no admission without the store

    assert recover(runtime_db, rig, run_id) is RunStatus.INTERRUPTED
    assert runtime_db.run_row(run_id)["status"] == "interrupted"


# --------------------------------------------------------------------------------------------
# P5: the input is never lost
# --------------------------------------------------------------------------------------------


def test_p5_input_committed_with_run_and_never_lost(runtime_db: RuntimeDb, tmp_path: Path) -> None:
    """The kernel form of P5 (state-events.md section 6): the input commits in `start`'s own transaction, a worker killed
    before its first frontier is recovered and resumed, and a checkpoint commit that fails never ends in `completed`.

    1. `start`'s COMMIT lands and its answer is lost: `StateUnavailable(commit_unknown=True)`, no run id. The run is
       there with its input (it committed with the run, not after it), and the same request key gets that run back:
       one run, not two.
    2. A worker process claims the run and is killed in its first model request, after the checkpoint committed the
       input and before any frontier. The run is `running`, and the input is stored once.
    3. The lease runs out, the scanner recovers the run and it is resumed. The new worker's first checkpoint commit
       is lost: `StateUnavailable(commit_unknown=True)`, no model request, no event says the run ended.
    4. Recovered and resumed again, a worker completes it: the run is `completed`, and the history holds the input once,
       stored once and sent once."""
    request_key = new_id("key")
    with PgOutage(runtime_db.schema.url) as proxy:
        rig = Rig(through(runtime_db, proxy), [Turn(text="the answer")])

        proxy.cut_during_commit("INSERT INTO runs ", landed=True)
        with pytest.raises(StateUnavailable) as lost:
            start(rig, request_key)
        assert lost.value.commit_unknown is True
        [admitted] = runtime_db.runs_in(rig.session_id)
        run_id = admitted["run_id"]
        assert admitted["input"] == INPUT and admitted["status"] == "admitted"
        assert prompts(runtime_db, run_id) == []  # the messages are the first checkpoint's
        assert start(rig, request_key) == run_id  # the key gets its run back
        assert len(runtime_db.runs_in(rig.session_id)) == 1

        barrier = tmp_path / "before-the-first-frontier"
        p5_kill_worker(CHILD, barrier=barrier, env={
            "HARNESS_DIR": str(HARNESS_DIR), "BARRIER": str(barrier), "CLIENT": rig.client_id,
            "SESSION": rig.session_id, "SCHEMA": runtime_db.schema.name,
            "DB_URL": runtime_db.schema.url.render_as_string(hide_password=False),
        })
        killed = runtime_db.run_row(run_id)
        assert (killed["status"], killed["lease_owner"], killed["generation"]) == ("running", "worker-a", 1)
        assert prompts(runtime_db, run_id) == [INPUT]
        assert "run.completed" not in event_types(runtime_db, run_id)

        assert recover(runtime_db, rig, run_id) is RunStatus.INTERRUPTED
        resume(runtime_db, rig, run_id)

        error = work(rig, "worker-b", run_id, lambda: proxy.cut_during_commit("UPDATE run_segments SET sdk_run_id"))
        assert error is not None and error.commit_unknown is True
        assert proxy.cuts[-1] == proxy.commits
        assert rig.census.requests == []
        stopped = runtime_db.run_row(run_id)
        assert (stopped["status"], stopped["lease_owner"], stopped["generation"]) == ("running", "worker-b", 3)
        assert "run.completed" not in event_types(runtime_db, run_id)

        assert recover(runtime_db, rig, run_id) is RunStatus.INTERRUPTED
        resume(runtime_db, rig, run_id)
        assert work(rig, "worker-b", run_id) is None

    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"], run["generation"]) == ("completed", "the answer", 5)
    assert prompts(runtime_db, run_id) == [INPUT]  # stored once
    [sent] = rig.census.bodies()
    assert json.dumps(sent["messages"]).count(INPUT) == 1  # and sent once
    assert event_types(runtime_db, run_id).count("run.completed") == 1



# --------------------------------------------------------------------------------------------
# The database goes away while a read runs (A4 part 1)
# --------------------------------------------------------------------------------------------


def test_db_cut_while_a_read_runs_stops_the_worker_and_resume_completes(runtime_db: RuntimeDb) -> None:
    """A4 part 1, on the runtime (state-events.md section 6: "`pg_outage` cuts the connection ... while a read is
    running"; the red-board case runs the same story on the reference kernel, 02.01). The proxy is cut inside the first
    read. The read finishes, and the worker stops at its next write: `StateUnavailable(commit_unknown=False)`, no further
    tool call, no model request after it, no `failed` end. Once the proxy is back the scanner marks the run
    `interrupted`, resume completes it, and the read the dead segment had started runs again, as a new call."""
    with PgOutage(runtime_db.schema.url) as proxy:
        rig = Rig(
            through(runtime_db, proxy),
            [Turn(calls=(Call(LOOK, {"key": "o-1"}),)), Turn(calls=(Call(LOOK, {"key": "o-2"}),)), Turn(text="both seen")],
        )

        async def cut_inside_the_read(prepared: Any) -> str:
            proxy.cut()
            rig.probe.on_look = None  # only this read: the resumed one runs with the database back
            return "seen o-1"

        rig.probe.on_look = cut_inside_the_read
        outcome = rig.execute(INPUT)

        error, run_id = outcome.error, outcome.lease.run_id
        assert isinstance(error, StateUnavailable) and error.commit_unknown is False
        assert rig.probe.looked == [("toolu_0_0", "o-1")]  # no further tool call ran
        assert len(rig.census.requests) == 1  # nor a model request
        proxy.restore()
        run = runtime_db.run_row(run_id)
        assert (run["status"], run["lease_owner"]) == ("running", "worker-a")
        assert "run.failed" not in event_types(runtime_db, run_id)

        assert recover(runtime_db, rig, run_id) is RunStatus.INTERRUPTED
        resume(runtime_db, rig, run_id)
        assert work(rig, "worker-b", run_id) is None

    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"]) == ("completed", "both seen")
    assert rig.probe.looked == [("toolu_0_0", "o-1"), ("toolu_0_0", "o-1"), ("toolu_1_0", "o-2")]
    assert len(rig.census.requests) == 3

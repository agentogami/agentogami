"""T02.32, `Runtime.execute` on `agent.iter()` (runtime-hosts.md section 4 "Worker side", section 5 rows 02.32 and
02.33, section 6 T02.32, A5 and A6; design section 7.1 "Execute" L557-561 and "Stopping rule", section 4.6 L365,
section 8.6; I6 for reads).

The fenced worker drives a claimed run on the SDK's own loop with the real `Composer`, the real budget and the
census transport (`execute_harness.StreamCensus`). The two fenced units:

- the frontier: each model response is stored, its tool calls indexed and counted (and checked for progress),
  in one unit committed BEFORE any of its tools runs (Hermes `run_tool_round` L124-147: the tool-call turn is
  persisted before any side effect, and a failed write runs no tool). A tool that looks at the store when it
  runs finds its own call there (Hermes's flush-time capture: the probe records, the test asserts after);
- the checkpoint: the tool returns, the folded active time, the denial count, the progress results and the read
  audits, in one unit committed BEFORE the next model request (the census looks at the store when the request
  reaches it).

Plus the run-start kernel check (G12), a stale worker's frontier and checkpoint (A5), a crash right after the
frontier (A6), the stop signal set by a refused count and by the no-progress stop, NUL stripped from stored
text, deltas, the denial seed, a duplicate tool-call ID, the completion and the session's history.
"""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import (
    BLOCKED,
    LIMITS,
    LOOK,
    RETRY,
    Call,
    CountingBudget,
    Outcome,
    Rig,
    SimulatedCrash,
    StreamCensus,
    Turn,
    committed,
)
from pydantic_ai import Agent, ModelMessagesTypeAdapter
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import FunctionToolset
from runtime_harness import NOW, RuntimeDb, new_id, principal, recover_by_hand, run_values
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    AgentAssembler,
    AssembledAgent,
    GovernanceBypass,
    OutcomeKind,
    PreparedAction,
    ReadAudit,
    RunDeps,
    SpecRef,
    StaleGeneration,
)
from agentogami.kernel.compose import composer as composer_module
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry
from agentogami.kernel.events.deltas import Delta
from agentogami.kernel.events.tool_progress import ToolCompleted, ToolStarted
from agentogami.kernel.runtime import RunLease, RunStop, lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.testing.census.models import SentRequest

pytestmark = pytest.mark.postgres


def kinds(messages: list[ModelMessage]) -> list[str]:
    return [message.kind for message in messages]


def strings(value: Any) -> list[str]:
    """Every string in a JSON value, its keys included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key, item in value.items() for text in (*strings(key), *strings(item))]
    if isinstance(value, list):
        return [text for item in value for text in strings(item)]
    return []


class LeaseHolder:
    """The lease `Rig.execute` claimed, kept by its `before_execute` hook for the census and the probe."""

    def __init__(self) -> None:
        self.lease: RunLease | None = None

    async def __call__(self, lease: RunLease) -> None:
        self.lease = lease

    @property
    def run_id(self) -> str:
        assert self.lease is not None
        return self.lease.run_id


def then(turn: Turn, before: Callable[[], Awaitable[None]]) -> Callable[[SentRequest], Awaitable[Turn]]:
    """A census script that runs `before` when the request reaches it, then answers `turn`."""

    async def script(sent: SentRequest) -> Turn:
        await before()
        return turn

    return script


# --------------------------------------------------------------------------------------------
# The frontier: the response and its counted calls commit before any of its tools runs
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("calls", [1, 3], ids=["one-call", "parallel-batch-of-three"])
def test_response_persisted_before_its_tools_run(runtime_db: RuntimeDb, calls: int) -> None:
    """When a READ tool runs, its own `message_tool_calls` row and the response that holds its call are already
    committed, with the response's calls counted on the root-run row: one call, and a parallel batch of three
    (each tool of the batch finds every call of the batch)."""
    holder = LeaseHolder()
    batch = tuple(Call(LOOK, {"key": f"k{n}"}) for n in range(calls))
    rig = Rig(runtime_db, [Turn(calls=batch), Turn(text="done")])

    async def look(prepared: PreparedAction) -> str:
        assert rig.probe.engine is not None
        run_id, call_id = prepared.call_key
        engine = rig.probe.engine
        own = await committed(engine, "SELECT * FROM message_tool_calls WHERE run_id = :r AND tool_call_id = :c",
                              {"r": run_id, "c": call_id})
        batch_rows = await committed(engine, "SELECT * FROM message_tool_calls WHERE run_id = :r", {"r": run_id})
        response = [] if not own else await committed(
            engine, "SELECT payload FROM messages WHERE run_id = :r AND idx = :i", {"r": run_id, "i": own[0]["message_idx"]}
        )
        counted = await committed(engine, "SELECT tool_calls FROM budget_scopes WHERE key = :r", {"r": run_id})
        rig.probe.seen.append({
            "call_id": call_id, "own_row": len(own), "batch_rows": len(batch_rows),
            "response": response[0]["payload"] if response else None, "counted": counted[0]["tool_calls"],
        })
        return f"seen {prepared.args['key']}"

    rig.probe.on_look = look
    outcome = rig.execute(before_execute=holder)

    assert outcome.error is None
    assert len(rig.probe.seen) == calls
    for seen in rig.probe.seen:
        assert seen["own_row"] == 1, seen
        assert seen["batch_rows"] == calls, seen
        assert seen["response"] is not None and seen["response"]["kind"] == "response", seen
        ids = [part.get("tool_call_id") for part in seen["response"]["parts"] if part["part_kind"] == "tool-call"]
        assert seen["call_id"] in ids and len(ids) == calls, seen
        assert seen["counted"] == calls, seen
    stored = rig.stored(holder.run_id)
    assert kinds(stored) == ["request", "response", "request", "response"]


def test_tool_calls_counted_in_frontier_transaction(runtime_db: RuntimeDb) -> None:
    """The root-run row's tool-call count rises with the response's calls in the frontier's commit: a tool sees
    the count and the call rows together. A fault after the count (the unit's flush raises) leaves neither the
    response nor the count, and no tool runs: the error ends `execute` (Hermes L139-147)."""
    holder = LeaseHolder()
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "a"}), Call(LOOK, {"key": "b"}))), Turn(text="done")])

    async def look(prepared: PreparedAction) -> str:
        assert rig.probe.engine is not None
        run_id = prepared.call_key[0]
        rows = await committed(rig.probe.engine, "SELECT * FROM message_tool_calls WHERE run_id = :r", {"r": run_id})
        counted = await committed(rig.probe.engine, "SELECT tool_calls FROM budget_scopes WHERE key = :r", {"r": run_id})
        rig.probe.seen.append((len(rows), counted[0]["tool_calls"]))
        return "seen"

    rig.probe.on_look = look
    assert rig.execute(before_execute=holder).error is None
    assert rig.probe.seen == [(2, 2), (2, 2)]
    assert rig.counted(holder.run_id) == 2

    faulty = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked")])
    outcome = faulty.execute(budget_type=CountingBudget, budget_kwargs={"fail": True})

    assert isinstance(outcome.error, RuntimeError) and "injected" in str(outcome.error)
    assert faulty.probe.looked == []
    assert kinds(faulty.stored(outcome.lease.run_id)) == ["request"]  # the first checkpoint's, nothing after
    assert faulty.tool_calls(outcome.lease.run_id) == []
    assert faulty.counted(outcome.lease.run_id) == 0
    assert len(faulty.census.requests) == 1


def test_duplicate_tool_call_id_is_renamed_before_the_frontier(runtime_db: RuntimeDb) -> None:
    """Decision 4 was a stand-in until 02.54 normalized the IDs: two calls of one run with one ID broke
    `pk_message_tool_calls`, so the frontier failed, stored nothing and no tool ran. The gateway now renames the
    later call (`toolu_same_d2`, Hermes's suffix) before the SDK sees the response, so the frontier stores and
    counts both, both tools run, and each result pairs with its own call
    (tests/kernel/gateway/test_tool_call_ids.py has the unit and cross-segment cases)."""
    rig = Rig(runtime_db, [
        Turn(calls=(Call(LOOK, {"key": "a"}, id="toolu_same"), Call(LOOK, {"key": "b"}, id="toolu_same"))),
        Turn(text="done"),
    ])
    outcome = rig.execute()

    assert outcome.error is None
    run_id = outcome.lease.run_id
    assert [row["tool_call_id"] for row in rig.tool_calls(run_id)] == ["toolu_same", "toolu_same_d2"]
    assert sorted(rig.probe.looked) == [("toolu_same", "a"), ("toolu_same_d2", "b")]
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response", "request", "response"]
    assert {part.tool_call_id: part.content for part in stored[2].parts if isinstance(part, ToolReturnPart)} == {
        "toolu_same": "seen a", "toolu_same_d2": "seen b",
    }
    assert rig.counted(run_id) == 2


def test_a_streamed_tool_call_cut_at_its_output_limit_runs_once_from_its_retry(runtime_db: RuntimeDb) -> None:
    """02.52b, on runtime's own path (every request streamed): the first response is cut at its output
    limit (`max_tokens`) inside a call, and the gateway sends it again, a stream with the doubled limit (the
    role's 1000 to 2000, under the model's `max_output` of 4096; the 02.52b review's I-1), whose answer is whole.
    The tool runs once, with the retry's call, and the run completes. The census matches three streamed requests
    to three attempts (`main`, the `retry`, then `main` after the tool), all settled; the stored messages hold the
    retry's response only, never the cut one, and the frontier indexed and counted the retry's call alone. A
    viewer saw the cut call's argument deltas (with the provider's ID, `toolu_0_0`) and nothing of the retry,
    whose stream the gateway read to its end itself (a carry for 02.43)."""
    rig = Rig(runtime_db, [
        Turn(calls=(Call(LOOK, {"key": "a"}),), stop="max_tokens", output_tokens=1000),
        Turn(calls=(Call(LOOK, {"key": "a"}),)),
        Turn(text="done"),
    ])
    outcome = rig.execute()

    assert outcome.error is None
    run_id = outcome.lease.run_id
    assert runtime_db.run_row(run_id)["status"] == "completed"
    assert rig.probe.looked == [("toolu_1_0", "a")]
    bodies = rig.census.bodies()
    assert [(body.get("stream") is True, body["max_tokens"]) for body in bodies] == [
        (True, 1000), (True, 2000), (True, 1000)
    ]
    reservations = runtime_db.rows("reservations", "run_id = :r ORDER BY created_at", {"r": run_id})
    assert rig.census.check(row["attempt_id"] for row in reservations) == []
    by_id = {row["attempt_id"]: row for row in reservations}
    sent = [by_id[request.attempt_ids[0]] for request in rig.census.requests]
    assert [(row["purpose"], row["status"]) for row in sent] == [("main", "settled"), ("retry", "settled"), ("main", "settled")]
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response", "request", "response"]
    responses = [message for message in stored if isinstance(message, ModelResponse)]
    assert [response.finish_reason for response in responses] == ["tool_call", "stop"]
    assert [call.tool_call_id for call in responses[0].tool_calls] == ["toolu_1_0"]
    assert [row["tool_call_id"] for row in rig.tool_calls(run_id)] == ["toolu_1_0"]
    assert rig.counted(run_id) == 1
    viewed = {call[2].tool_call_id for call in rig.deltas.calls
              if call[0] == "publish" and isinstance(call[2], Delta) and call[2].kind == "tool_args"}
    assert viewed == {"toolu_0_0"}


def test_a_stream_that_stalls_after_a_delta_is_retried_and_the_run_completes(runtime_db: RuntimeDb) -> None:
    """P42 / on runtime's own path (every request streamed through `node.stream`, deltas published): the first
    response stalls after two text deltas until the client's read timeout ends it (`httpx.ReadTimeout`, P25), and the
    gateway sends the request again, a stream it reads itself. The run completes with the retry's answer. A viewer
    saw the cut stream's two deltas and nothing of the retry (runtime publishes deltas only; the saved result
    replaces the preview). The stored history holds one response, the retry's, never the cut text. The census matches
    two streamed requests to two attempts: the cut one `main`, still held, and the `retry`, settled."""
    rig = Rig(runtime_db, [
        Turn(text="a partial answer that stalled", chunk_chars=8, stalls_after=2),
        Turn(text="the whole answer"),
    ])
    outcome = rig.execute()

    assert outcome.error is None
    run_id = outcome.lease.run_id
    row = runtime_db.run_row(run_id)
    assert (row["status"], row["result"]) == ("completed", "the whole answer")
    published = "".join(call[2].text for call in rig.deltas.calls
                        if call[0] == "publish" and isinstance(call[2], Delta) and call[2].kind == "text")
    assert published == "a partial answer"  # the cut stream's two deltas of 8 characters, nothing of the retry
    assert [body.get("stream") is True for body in rig.census.bodies()] == [True, True]
    reservations = runtime_db.rows("reservations", "run_id = :r ORDER BY created_at", {"r": run_id})
    assert rig.census.check(row["attempt_id"] for row in reservations) == []
    by_id = {row["attempt_id"]: row for row in reservations}
    sent = [by_id[request.attempt_ids[0]] for request in rig.census.requests]
    assert [(row["purpose"], row["status"]) for row in sent] == [("main", "held"), ("retry", "settled")]
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response"]
    [response] = [message for message in stored if isinstance(message, ModelResponse)]
    assert [part.content for part in response.parts if isinstance(part, TextPart)] == ["the whole answer"]


def test_crash_after_frontier_leaves_calls_unanswered(runtime_db: RuntimeDb) -> None:
    """A6's frontier leg, in process: the store fails right after the frontier commits. No tool ran, and the
    stored history ends in the response with its calls counted and unanswered (02.35 recovers it)."""
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "a"}), Call(LOOK, {"key": "b"})))])
    outcome = rig.execute(budget_type=CountingBudget, crash_after_frontier=True)

    assert isinstance(outcome.error, SimulatedCrash)
    assert rig.probe.looked == []
    stored = rig.stored(outcome.lease.run_id)
    assert kinds(stored) == ["request", "response"]
    response = stored[-1]
    assert isinstance(response, ModelResponse)
    assert [call.tool_call_id for call in response.tool_calls] == ["toolu_0_0", "toolu_0_1"]
    assert not any(isinstance(part, ToolReturnPart) for message in stored for part in message.parts)
    assert [row["tool_call_id"] for row in rig.tool_calls(outcome.lease.run_id)] == ["toolu_0_0", "toolu_0_1"]
    assert rig.counted(outcome.lease.run_id) == 2
    assert len(rig.census.requests) == 1


# --------------------------------------------------------------------------------------------
# The checkpoint: the step commits before the next model request
# --------------------------------------------------------------------------------------------


def test_checkpoint_commits_before_next_model_request(runtime_db: RuntimeDb) -> None:
    """When the second model request reaches the provider, the tool returns, the read's `tool.audited` event,
    the folded active time and the denial count are already committed (design section 7.1 L560)."""
    holder = LeaseHolder()
    rig = Rig(runtime_db, [])

    async def look(prepared: PreparedAction) -> str:
        rig.clock.advance(2.0)  # the tool takes 2 s of the run's active time
        return "seen a"

    async def observe() -> None:
        assert rig.probe.engine is not None
        run_id, engine = holder.run_id, rig.probe.engine
        rig.probe.seen.append({
            "messages": await committed(engine, "SELECT idx, payload FROM messages WHERE run_id = :r ORDER BY idx", {"r": run_id}),
            "run": (await committed(engine, "SELECT * FROM runs WHERE run_id = :r", {"r": run_id}))[0],
            "audited": await committed(
                engine, "SELECT * FROM outbox_events WHERE run_id = :r AND type = 'tool.audited' ORDER BY seq", {"r": run_id}
            ),
        })

    rig.probe.on_look = look
    rig.census = StreamCensus([
        Turn(calls=(Call(LOOK, {"key": "a"}, id="toolu_look"), Call(BLOCKED, {}, id="toolu_blocked"))),
        then(Turn(text="done"), observe),
    ])
    outcome = rig.execute(before_execute=holder)

    assert outcome.error is None
    [seen] = rig.probe.seen
    payloads = [row["payload"] for row in seen["messages"]]
    stored = list(ModelMessagesTypeAdapter.validate_json(json.dumps(payloads).encode()))
    assert kinds(stored) == ["request", "response", "request"]
    returns = {part.tool_call_id: part for part in stored[-1].parts if isinstance(part, ToolReturnPart)}
    assert set(returns) == {"toolu_look", "toolu_blocked"}
    assert returns["toolu_look"].content == "seen a"
    run = seen["run"]
    assert run["active_time_s"] == 2.0
    assert run["active_since"] == NOW + timedelta(seconds=2)
    assert run["policy_denials"] == 1  # probe.blocked is outside the run's scope
    [audited] = seen["audited"]
    audit = ReadAudit.model_validate(audited["payload"])
    assert (audit.run_id, audit.tool_call_id, audit.tool, audit.outcome) == (
        holder.run_id, "toolu_look", LOOK, OutcomeKind.SUCCESS
    )
    assert audited["segment_id"] == outcome.lease.segment_id


def test_denial_count_seeded_from_the_run_row(runtime_db: RuntimeDb) -> None:
    """The run's tally starts at `runs.policy_denials` (a resumed run keeps its count): two earlier denials and
    one in this segment are three."""
    rig = Rig(runtime_db, [Turn(calls=(Call(BLOCKED, {}),)), Turn(text="done")])

    async def seed(lease: RunLease) -> None:
        assert rig.probe.engine is not None
        runs = tables.runs
        async with rig.probe.engine.begin() as conn:
            await conn.execute(update(runs).where(runs.c.run_id == lease.run_id).values(policy_denials=2))

    outcome = rig.execute(before_execute=seed)

    assert outcome.error is None
    assert rig.probe.looked == []  # denied, never ran
    assert runtime_db.run_row(outcome.lease.run_id)["policy_denials"] == 3


def test_stored_messages_strip_nul(runtime_db: RuntimeDb) -> None:
    """NUL is stripped from stored text (as `redact_payload` strips it; Postgres JSONB refuses it): the tool's
    result, the final answer and the run's result."""
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "x\x00y"}),)), Turn(text="done\x00 now")])
    outcome = rig.execute()

    assert outcome.error is None
    rows = rig.messages(outcome.lease.run_id)
    assert len(rows) == 4
    for row in rows:
        assert not [text for text in strings(row["payload"]) if "\x00" in text], row["idx"]
    stored = rig.stored(outcome.lease.run_id)
    [returned] = [part for part in stored[2].parts if isinstance(part, ToolReturnPart)]
    assert returned.content == "seen xy"
    assert [part.content for part in stored[3].parts if isinstance(part, TextPart)] == ["done now"]
    assert runtime_db.run_row(outcome.lease.run_id)["result"] == "done now"


# --------------------------------------------------------------------------------------------
# The stop signal
# --------------------------------------------------------------------------------------------


class RecordingStop(RunStop):
    made: list[RunStop] = []

    def __init__(self) -> None:
        super().__init__()
        RecordingStop.made.append(self)


@pytest.fixture
def stops(monkeypatch: pytest.MonkeyPatch) -> list[RunStop]:
    """Each `RunStop` `execute` makes, kept for the test to read its reason."""
    RecordingStop.made = []
    monkeypatch.setattr(lifecycle, "RunStop", RecordingStop)
    return RecordingStop.made


def test_run_stop_keeps_the_first_reason() -> None:
    stop = RunStop()
    assert not stop.is_set() and stop.reason() is None
    stop.set("tool_calls")
    stop.set("no_progress")
    assert stop.is_set() and stop.reason() == "tool_calls"


def skipped(tool: str, reason: str) -> str:
    """The result dispatch gives a call the run's stop refused (`capability._stopped`, 02.74): it never started."""
    return json.dumps(
        {"error": f"Tool execution cancelled \N{EM DASH} {tool} was skipped: the run stopped ({reason})"},
        ensure_ascii=False,
    )


def test_refused_count_sets_the_stop_and_sends_only_the_summary(runtime_db: RuntimeDb, stops: list[RunStop]) -> None:
    """A response whose calls would pass `max_tool_calls` is stored, its count refused (nothing counted), and
    the stop set with `tool_calls`; it never raises inside the unit, and the one further model request is the
    step-limit summary, with no tools (02.65, T02.65 covers it; the segment's end is 02.33's). Its tools
    never run: dispatch answers each call with its skipped-call text (02.74), and the checkpoint stores those
    answers in the summary's request."""
    limits = LIMITS.model_copy(update={"tool_calls": 2})
    batch = tuple(Call(LOOK, {"key": f"k{n}"}) for n in range(3))
    rig = Rig(runtime_db, [Turn(calls=batch), Turn(text="Stopped: k0 to k2 are left.")], limits=limits)
    outcome = rig.execute(budget_type=CountingBudget)

    assert outcome.error is None
    [stop] = stops
    assert stop.reason() == "tool_calls"
    assert len(rig.census.requests) == 2
    assert "tools" not in rig.census.bodies()[1]  # the summary
    stored = rig.stored(outcome.lease.run_id)
    assert kinds(stored) == ["request", "response", "request", "response"]
    assert rig.probe.looked == []  # none of the response's three tools ran
    returns = [part for part in stored[2].parts if isinstance(part, ToolReturnPart)]
    assert [part.content for part in returns] == [skipped(LOOK, "tool_calls")] * 3
    assert len(rig.tool_calls(outcome.lease.run_id)) == 3
    assert rig.counted(outcome.lease.run_id) == 0
    assert isinstance(rig.budget, CountingBudget) and rig.budget.progress_checked == []


def test_progress_stop_sets_the_stop_and_sends_no_request(runtime_db: RuntimeDb, stops: list[RunStop]) -> None:
    """The same call with the same result, a 5th time, is a `ProgressStop`: the stop is set with
    `no_progress`, `check_progress` is not called again for the run (the other call of that response), and no
    further model request is sent. Results are recorded raw (decision 3). The 5th call, and the other one of its
    response, never run: the call the guard stopped gets Hermes's synthetic result (`ProgressStop.result_text`),
    the other one dispatch's skipped-call text."""
    same = Turn(calls=(Call(LOOK, {"key": "same"}),))
    last = Turn(calls=(Call(LOOK, {"key": "same"}), Call(LOOK, {"key": "other"})))
    rig = Rig(runtime_db, [same, same, same, same, last, Turn(text="never asked")])
    outcome = rig.execute(budget_type=CountingBudget)

    assert outcome.error is None
    [stop] = stops
    assert stop.reason() == "no_progress"
    assert len(rig.census.requests) == 5
    assert isinstance(rig.budget, CountingBudget)
    assert rig.budget.progress_checked == ["same"] * 5  # never "other": no check after the first stop
    assert [key for _, key in rig.probe.looked] == ["same"] * 4  # the 5th repeated call and "other" never ran
    stored = rig.stored(outcome.lease.run_id)
    returns = [part for part in stored[-1].parts if isinstance(part, ToolReturnPart)]
    assert [part.content for part in returns] == [skipped(LOOK, "no_progress")]
    assert rig.result(outcome.lease.run_id).status.value == "waiting_approval"
    assert len(rig.result(outcome.lease.run_id).pending_approvals) == 1


@pytest.mark.parametrize("scenario", ["refused-count", "progress-stop", "stop-set-by-a-running-tool"])
def test_stop_still_checkpoints_the_steps_results(runtime_db: RuntimeDb, stops: list[RunStop], scenario: str) -> None:
    """The step the stop was set in is checkpointed before `execute` returns (design section 7.1 L560, I13): the
    stored history ends with the request that answers every call of the last response (the pairs), the read
    audits and the denials of the step are committed, and the step's active time is folded; no further model
    request is sent. Hermes stores a round's tool results, the skipped ones included, before it reads the
    interrupt flag (`_append_skipped_tool_results`, `_flush_session_db_after_tool_progress`).

    A refused count and a no-progress stop are set in the frontier, so every tool of the response is skipped
    and the step queues no audit. A stop set while the tools run (a refused paid read in a parallel call, a
    cancel) leaves the calls that already ran with their audit, and the denial a policy refusal counted. After a
    refused count, the one request sent is the step-limit summary (02.65), and the stored history ends in
    its answer."""
    limits = LIMITS.model_copy(update={"tool_calls": 2}) if scenario == "refused-count" else LIMITS
    rig = Rig(runtime_db, [], limits=limits)

    async def tick() -> None:
        rig.clock.advance(1.0)  # each model request takes 1 s of the run's active time

    want: dict[str, Any]
    if scenario == "refused-count":  # three calls pass max_tool_calls 2: refused in the frontier
        batch = tuple(Call(LOOK, {"key": f"k{n}"}) for n in range(3))
        rig.census = StreamCensus([then(Turn(calls=batch), tick), Turn(text="Stopped: k0 to k2 are left.")])
        want = {"reason": "tool_calls", "requests": 1, "audits": 0, "denials": 0, "active_time_s": 1.0}
    elif scenario == "progress-stop":  # the 5th identical call: stopped in the frontier, after 4 audited laps
        same = then(Turn(calls=(Call(LOOK, {"key": "same"}),)), tick)
        last = then(Turn(calls=(Call(LOOK, {"key": "same"}), Call(LOOK, {"key": "other"}))), tick)
        rig.census = StreamCensus([same, same, same, same, last, Turn(text="never asked")])
        want = {"reason": "no_progress", "requests": 5, "audits": 4, "denials": 0, "active_time_s": 5.0}
    else:

        async def look(prepared: PreparedAction) -> str:
            rig.clock.advance(2.0)  # the tool takes 2 s of the run's active time
            stops[0].set("cancelled")  # as dispatch's refusal of a paid read in a parallel call would (02.74)
            return "seen a"

        rig.probe.on_look = look
        # The blocked call is first: its task runs to its denial before the look's task starts, so the denial
        # is counted before the look sets the stop (a call that starts after the stop is skipped and counts none).
        rig.census = StreamCensus([
            Turn(calls=(Call(BLOCKED, {}, id="toolu_blocked"), Call(LOOK, {"key": "a"}, id="toolu_look"))),
            Turn(text="never asked"),
        ])
        want = {"reason": "cancelled", "requests": 1, "audits": 1, "denials": 1, "active_time_s": 2.0}
    outcome = rig.execute(budget_type=CountingBudget)

    assert outcome.error is None
    run_id = outcome.lease.run_id
    [stop] = stops
    assert stop.reason() == want["reason"]
    summary = scenario == "refused-count"  # the one request after a refused count is the step-limit summary (02.65)
    assert len(rig.census.requests) == want["requests"] + summary  # no request after the stop but the summary
    stored = rig.stored(run_id)
    steps = stored[:-1] if summary else stored
    assert kinds(steps) == ["request", *["response", "request"] * want["requests"]]
    assert kinds(stored)[-1] == ("response" if summary else "request")
    response, answers = steps[-2], steps[-1]
    assert isinstance(response, ModelResponse) and isinstance(answers, ModelRequest)
    answered = sorted(part.tool_call_id for part in answers.parts if isinstance(part, ToolReturnPart))
    pending = {"toolu_4_0"} if scenario == "progress-stop" else set()
    assert answered == sorted(call.tool_call_id for call in response.tool_calls if call.tool_call_id not in pending)
    if pending:
        assert rig.result(run_id).status.value == "waiting_approval"
        assert len(rig.result(run_id).pending_approvals) == 1
    run = runtime_db.run_row(run_id)
    assert (run["policy_denials"], run["active_time_s"]) == (want["denials"], want["active_time_s"])
    audited = [event for event in rig.events(run_id) if event["type"] == "tool.audited"]
    assert len(audited) == want["audits"]


def test_retry_prompts_count_as_the_calls_result_for_no_progress(
    runtime_db: RuntimeDb, stops: list[RunStop], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool that raises `ModelRetry` is answered by the SDK with a `RetryPromptPart`, not a `ToolReturnPart`: its
    text (`model_response()`, what the model reads) is the call's result for the guard too, so one call retried
    five times is stopped at the 5th lap like one that returned the same text five times. The tool's
    retries are raised to 10 here: the SDK's default of 1 ends a run whose tool fails twice in a row."""
    monkeypatch.setattr(composer_module, "FunctionToolset", functools.partial(FunctionToolset, max_retries=10))
    same = Turn(calls=(Call(RETRY, {"key": "same"}),))
    rig = Rig(
        runtime_db, [same, same, same, same, same, Turn(text="never asked")], allowed_tools=frozenset({LOOK, RETRY})
    )
    outcome = rig.execute(budget_type=CountingBudget)

    assert outcome.error is None
    [stop] = stops
    assert stop.reason() == "no_progress"
    assert len(rig.census.requests) == 5
    assert isinstance(rig.budget, CountingBudget) and rig.budget.progress_checked == ["same"] * 5
    assert [key for _, key in rig.probe.looked] == ["same"] * 4  # the 5th lap never ran
    stored = rig.stored(outcome.lease.run_id)
    retries = [part for message in stored for part in message.parts if isinstance(part, RetryPromptPart)]
    assert len(retries) == 4 and len({part.model_response() for part in retries}) == 1


# --------------------------------------------------------------------------------------------
# The end: completion, history, deltas
# --------------------------------------------------------------------------------------------


def test_final_text_completes(runtime_db: RuntimeDb) -> None:
    """Ported from tests/test_smoke.py::test_run_terminates_done_with_final_text: a final text ends the run
    `completed` in one fenced unit: the result, the active time folded, the lease cleared, the segment ended,
    and `segment.ended` and `run.completed` with exactly their pinned fields."""
    rig = Rig(runtime_db, [Turn(text="The answer is 42.")])
    outcome = rig.execute()

    assert outcome.error is None
    lease = outcome.lease
    run = runtime_db.run_row(lease.run_id)
    assert run["status"] == "completed"
    assert run["result"] == "The answer is 42."
    assert run["active_since"] is None and run["active_time_s"] == 0.0
    assert run["lease_owner"] is None and run["lease_expires_at"] is None
    assert run["generation"] == lease.generation
    [segment] = runtime_db.segments(lease.run_id)
    assert segment["ended_at"] == NOW and segment["end_reason"] == "completed"
    assert segment["sdk_run_id"]
    events = rig.events(lease.run_id)
    assert [event["type"] for event in events][-2:] == ["segment.ended", "run.completed"]
    assert events[-2]["payload"] == {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": "completed"}
    assert events[-1]["payload"] == {"generation": lease.generation, "segment_id": lease.segment_id}
    stored = rig.stored(lease.run_id)
    assert kinds(stored) == ["request", "response"]
    assert [part.content for part in stored[0].parts if isinstance(part, UserPromptPart)] == ["hello"]
    assert [part.content for part in stored[1].parts if isinstance(part, TextPart)] == ["The answer is 42."]
    assert [row["idx"] for row in rig.messages(lease.run_id)] == [0, 1]
    assert {row["segment_id"] for row in rig.messages(lease.run_id)} == {lease.segment_id}
    assert rig.deltas.ended() == [lease.run_id]


@pytest.mark.law("L2")
def test_history_carries_in_session(runtime_db: RuntimeDb) -> None:
    """Ported from tests/test_smoke.py::test_history_carries_across_turns: the second run of a session sends the
    first's messages before its own prompt (user, assistant, user). Only completed runs carry (decision 2): the messages
    of a `failed` run of the session, which may end in unanswered calls, are left out; only its input comes back, in the
    next run's own first request (tests/kernel/runtime/test_failed_turn_words.py)."""
    rig = Rig(runtime_db, [Turn(text="first"), Turn(text="second")])
    first = rig.execute("one")
    assert first.error is None

    ghost = run_values(rig.session_id, "failed", client_id=rig.client_id)
    runtime_db.execute(insert(tables.runs).values(ghost))
    for idx, message in enumerate([
        ModelRequest(parts=[UserPromptPart("ghost question")]), ModelResponse(parts=[TextPart("ghost answer")]),
    ]):
        runtime_db.execute(insert(tables.messages).values(
            client_id=rig.client_id, tenant_id="t1", run_id=ghost["run_id"], idx=idx, session_id=rig.session_id,
            segment_id="seg-ghost", payload=ModelMessagesTypeAdapter.dump_python([message], mode="json")[0],
            sdk_version="1.107.1",
        ))

    second = rig.execute("two")
    assert second.error is None

    body = rig.census.bodies()[1]
    assert [message["role"] for message in body["messages"]] == ["user", "assistant", "user"]
    sent = json.dumps(body["messages"])
    assert "one" in sent and "first" in sent and "two" in sent
    assert "ghost" not in sent
    assert "the earlier request" in sent  # The failed run's input, never its messages
    assert kinds(rig.stored(second.lease.run_id)) == ["request", "response"]  # its own messages only


def test_deltas_reach_a_subscriber_and_parts_end(runtime_db: RuntimeDb) -> None:
    """Text and tool-argument deltas reach a viewer subscribed to the run; `end_part` follows each part's end
    (part indexes restart per response); thinking is not published; `end` comes last."""
    reader: dict[str, Any] = {}
    rig = Rig(runtime_db, [
        Turn(thinking="let me think", text="Hello there", calls=(Call(LOOK, {"key": "a"}, id="toolu_d"),)),
        Turn(text="done"),
    ])

    async def subscribe(lease: RunLease) -> None:
        subscribed = asyncio.Event()

        async def read() -> list[Any]:
            async with rig.deltas.subscribe(lease.run_id) as feed:
                subscribed.set()
                return [item async for item in feed]

        reader["task"] = asyncio.get_running_loop().create_task(read())
        await asyncio.wait_for(subscribed.wait(), timeout=10)

    async def go(engine: AsyncEngine) -> tuple[Outcome, list[Any]]:
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            outcome = await rig.start_and_execute(runtime, before_execute=subscribe)
            items = await asyncio.wait_for(reader["task"], timeout=10)
        return outcome, items

    outcome, items = runtime_db.run(go)

    assert outcome.error is None
    run_id = outcome.lease.run_id
    calls = rig.deltas.calls
    assert calls[-1] == ("end", run_id)
    published = [(call[2].kind, call[2].index, call[2].text, call[2].tool_call_id, call[2].tool_name)
                 for call in calls if call[0] == "publish" and isinstance(call[2], Delta)]
    assert all(run == run_id for _, run, *_ in calls)
    first_text = "".join(text for kind, index, text, *_ in published if (kind, index) == ("text", 1))
    assert first_text == "Hello there"
    args = [(text, call_id, name) for kind, index, text, call_id, name in published if (kind, index) == ("tool_args", 2)]
    assert "".join(text for text, _, _ in args) == json.dumps({"key": "a"})
    assert {(call_id, name) for _, call_id, name in args} == {("toolu_d", LOOK)}
    assert "".join(text for kind, index, text, *_ in published if (kind, index) == ("text", 0)) == "done"
    assert not any("think" in text for _, _, text, *_ in published)
    ends = [(call[2], call[3]) for call in calls if call[0] == "end_part"]
    assert ends == [("text", 1), ("tool_args", 2), ("text", 0)]
    for kind, index in ends:
        last_piece = max(n for n, call in enumerate(calls) if call[0] == "publish"
                         and isinstance(call[2], Delta) and (call[2].kind, call[2].index) == (kind, index))
        assert calls.index(("end_part", run_id, kind, index)) > last_piece
    joined: dict[tuple[str, int], str] = {}
    for item in items:
        if isinstance(item, Delta):
            joined[(item.kind, item.index)] = joined.get((item.kind, item.index), "") + item.text
    assert joined == {("text", 1): "Hello there", ("tool_args", 2): json.dumps({"key": "a"}), ("text", 0): "done"}
    live = [item for item in items if not isinstance(item, Delta)]
    assert [type(item) for item in live] == [ToolStarted, ToolCompleted]
    assert [item.tool_call_id for item in live] == ["toolu_d", "toolu_d"]


def test_deltas_end_when_execute_fails(runtime_db: RuntimeDb) -> None:
    """`deltas.end(run_id)` runs in a `finally`: a run whose model request fails ends its deltas too, or the
    channel would keep the run's redactors and its viewers would wait for ever."""
    rig = Rig(runtime_db, [])  # the census has no turn: the first request fails
    outcome = rig.execute()

    assert outcome.error is not None
    assert rig.deltas.ended() == [outcome.lease.run_id]
    assert rig.deltas.runs() == frozenset()


# --------------------------------------------------------------------------------------------
# The run-start kernel check (G12) and the fence (A5)
# --------------------------------------------------------------------------------------------


class _Swapped:
    """The composer, with the assembled engine's kernel capability swapped for another after assembly."""

    def __init__(self, composer: AgentAssembler) -> None:
        self._composer = composer

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        assembled = await self._composer.assemble(spec_ref)
        engine: Any = assembled.engine
        engine.root_capability.capabilities[0] = KernelToolCapability(ToolRegistry())
        return assembled


class _HandBuilt:
    """The composer's assembled agent, its engine replaced by a hand-built `Agent` compose never saw."""

    asked: list[str] = []

    def __init__(self, composer: AgentAssembler) -> None:
        self._composer = composer

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        assembled = await self._composer.assemble(spec_ref)

        def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            _HandBuilt.asked.append("asked")  # pragma: no cover - refused before any request
            return ModelResponse(parts=[TextPart("ungoverned")])  # pragma: no cover

        engine = Agent(FunctionModel(answer), deps_type=RunDeps)
        return assembled.model_copy(update={"engine": engine})


class _ForRunSwapped:
    """The composer, the assembled engine's kernel capability answering `for_run` with another capability: the
    run would use what `for_run` returned (the 02.90 review: a capability's `for_run` can return anything).
    Compose's check refuses such an engine too (`Composer.check` refuses a `for_run` of the kernel's), so the
    test gives runtime a permissive `agent_check`: the refusal it sees is runtime's own `_check_run_capability`,
    once `iter` resolved the run's capabilities."""

    def __init__(self, composer: AgentAssembler) -> None:
        self._composer = composer

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        assembled = await self._composer.assemble(spec_ref)
        engine: Any = assembled.engine
        other = KernelToolCapability(ToolRegistry())

        async def for_run(ctx: Any) -> Any:
            return other

        object.__setattr__(engine.root_capability.capabilities[0], "for_run", for_run)
        return assembled


def _permissive(engine: object) -> None:
    """An `agent_check` that accepts every engine: whatever refuses the run is then runtime's own."""


@pytest.mark.parametrize(
    ("assembler", "wiring"),
    [(_HandBuilt, {}), (_Swapped, {}), (_ForRunSwapped, {"agent_check": _permissive})],
    ids=["hand-built-agent", "kernel-swapped-after-assembly", "kernel-replaced-by-for-run"],
)
def test_run_refuses_agent_without_kernel_capability_first(
    runtime_db: RuntimeDb, assembler: Any, wiring: dict[str, Any]
) -> None:
    """G12, by identity, at run start (decision 1): an `Agent` compose did not build, and one whose kernel
    capability was swapped after assembly, are refused (`GovernanceBypass`: a run start that skips the governed
    path) before any model request; so is an engine whose kernel capability's `for_run` hands the run another
    capability, by runtime's own check of the run's capabilities once `iter` resolved them (its `agent_check` is
    permissive here, so compose's check does not refuse it first). Nothing is stored, and the deltas end."""
    _HandBuilt.asked = []
    rig = Rig(runtime_db, [Turn(text="never asked")])
    outcome = rig.execute(assembler=assembler, **wiring)

    assert isinstance(outcome.error, GovernanceBypass)
    assert rig.census.requests == [] and _HandBuilt.asked == []
    assert rig.messages(outcome.lease.run_id) == []
    assert rig.deltas.ended() == [outcome.lease.run_id]


@pytest.mark.parametrize("leg", ["frontier-final-text", "frontier-tool-calls", "checkpoint"])
def test_stale_worker_cannot_write_frontier_or_checkpoint(runtime_db: RuntimeDb, leg: str) -> None:
    """A5's runtime legs: once the run moved to a new generation (02.35's recover, by hand), the old worker's
    frontier (a final text, or tool calls) and its checkpoint raise `StaleGeneration` and write nothing: no
    message, call row, count or audit after the move, and no tool runs after a refused frontier."""
    holder = LeaseHolder()
    rig = Rig(runtime_db, [])

    async def move_on() -> None:
        assert rig.probe.engine is not None and holder.lease is not None
        await recover_by_hand(rig.probe.engine, holder.run_id, holder.lease.generation)

    if leg == "checkpoint":

        async def look(prepared: PreparedAction) -> str:
            await move_on()
            return "seen"

        rig.probe.on_look = look
        rig.census = StreamCensus([Turn(calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked")])
    else:
        turn = Turn(text="too late") if leg == "frontier-final-text" else Turn(calls=(Call(LOOK, {"key": "a"}),))
        rig.census = StreamCensus([then(turn, move_on)])
    outcome = rig.execute(before_execute=holder)

    assert isinstance(outcome.error, StaleGeneration)
    run_id = outcome.lease.run_id
    assert len(rig.census.requests) == 1
    if leg == "checkpoint":
        # the frontier committed before the move; the checkpoint after it wrote nothing
        assert kinds(rig.stored(run_id)) == ["request", "response"]
        assert len(rig.tool_calls(run_id)) == 1 and rig.counted(run_id) == 1
        assert len(rig.probe.looked) == 1
    else:
        assert kinds(rig.stored(run_id)) == ["request"]
        assert rig.tool_calls(run_id) == [] and rig.counted(run_id) == 0
        assert rig.probe.looked == []
    types = [event["type"] for event in rig.events(run_id)]
    assert "tool.audited" not in types and "run.completed" not in types and "segment.ended" not in types
    run = runtime_db.run_row(run_id)
    assert run["status"] == "interrupted" and run["generation"] == outcome.lease.generation + 1
    assert run["policy_denials"] == 0 and run["active_time_s"] == 0.0 and run["result"] is None
    [segment] = runtime_db.segments(run_id)
    assert segment["ended_at"] is None and segment["end_reason"] is None


def test_bootstrap_hands_budget_runtimes_fence_at_call_time(runtime_db: RuntimeDb) -> None:
    """The construction cycle (budget needs runtime's fence, runtime needs compose, compose needs budget) is
    broken by bootstrap's closure: budget's `fence` looks runtime's up when budget calls it (`Rig.wired`, the
    order 02.42 follows). Budget's fenced calls are runtime's fence: they pass for the holder and raise
    `StaleGeneration` once the run moved on."""
    rig = Rig(runtime_db, [])

    async def go(engine: AsyncEngine) -> BaseException | None:
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            await runtime.start(principal(client_id=rig.client_id), rig.session_id, "hello", new_id("key"))
            [lease] = await runtime.claim("worker-a", 1)
            assert rig.budget is not None
            async with SqlUnitOfWorkFactory(engine)(lease.scope) as uow:
                await rig.budget.reset_progress(uow, lease.fence)
            await recover_by_hand(engine, lease.run_id, lease.generation)
            try:
                async with SqlUnitOfWorkFactory(engine)(lease.scope) as uow:
                    await rig.budget.reset_progress(uow, lease.fence)
            except StaleGeneration as error:
                return error
            return None

    error = runtime_db.run(go)
    assert isinstance(error, StaleGeneration)
    assert "generation" in str(error)

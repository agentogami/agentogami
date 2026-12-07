"""T02.54: tool-call ID normalization (gateway-budget.md section 5 row 02.54 and section 6 T02.54; design
section 7.2 L598 step 4 "Normalize", section 7.3 L650, section 8.1).

Replay keys depend on the IDs: dispatch and the frontier key everything by `(run_id, tool_call_id)`, and
`message_tool_calls` has that primary key. So the gateway makes the IDs of a response unique within the
logical run before the SDK sees it: a missing ID (empty, or the SDK's own random stand-in) becomes
Hermes's deterministic one, and an ID the run already used (in this response, an earlier step, or an
earlier segment: the run's index) gets Hermes's deterministic `<id>_d<n>` suffix. Never `uuid4`: the IDs
feed prompt-cache prefixes.

Levels, one behaviour each:
- the pure function (`normalize_call_ids`), no database: a duplicate within one response, a duplicate of
  an earlier step's ID, a missing ID, a good ID left byte-identical;
- `GovernedModel` on a scripted model, on a migrated schema (`postgres`): the response of `request` and
  the final response of `request_stream` carry the renamed IDs, read from the run's index, and a response
  with no tool call reads nothing;
- a run through `Runtime.execute` (T02.54's `test_ids_unique_across_segments`): a model that answers
  `call_0` every step and once omits the ID, across two segments of one run.
"""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator, Iterator, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from gateway_harness import BudgetDb, SeededRun, bound, price, run_deps
from budget_harness import RecordingEmit, make_budget

# The runtime tests' harness, for the run across two segments (pytest puts a test folder on `sys.path` only
# while it collects that folder; `gateway_harness` does the same for the budget folder).
_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402, F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LOOK, Call, Rig, Turn  # noqa: E402
from pydantic_ai import Agent  # noqa: E402
from runtime_harness import RuntimeDb, migrated_runtime_db, new_id, principal, recover_by_hand  # noqa: E402
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    PartStartEvent,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from sqlalchemy import event, insert
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import PreparedAction, RunDeps, StaleGeneration
from agentogami.kernel.dispatch.ledger import TokenLedger
from agentogami.kernel.gateway import GovernedModel, ModelGuard
from agentogami.kernel.gateway.call_ids import candidate_ids, deterministic_call_id, normalize_call_ids
from agentogami.kernel.runtime import RunLease
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.testing.db import PgSchema
from agentogami.testing.fakes.model import RequestRecorder

SDK_STAND_IN = "pyd_ai_" + "0123456789abcdef" * 2  # the SDK's `generate_tool_call_id`: `pyd_ai_` + uuid4().hex


class _Provider(RequestRecorder, FunctionModel):
    """A scripted `FunctionModel` that says why a streamed answer stopped, as a real provider's stream does: the gateway
    takes a stream that ends with no finish reason for a drop and retries it (H1-03), and the SDK's own fakes leave the
    finish reason `None`. (`RequestRecorder` sets `stop` on a stream that reached its end; it also records the requests.)"""

    def __init__(self, respond: Any, stream: Any) -> None:
        super().__init__(respond, stream_function=stream, model_name="scripted")
        self.requests = []


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this test module (the runtime tests' fixture, `tests/kernel/runtime/conftest.py`)."""
    yield from migrated_runtime_db(pg_schema)


def call(name: str, args: str, tool_call_id: str) -> ToolCallPart:
    return ToolCallPart(name, args, tool_call_id=tool_call_id)


def ids_of(calls: Sequence[ToolCallPart], used: Sequence[str] = ()) -> list[str]:
    return normalize_call_ids(calls, set(used))


# --------------------------------------------------------------------------------------------
# The pure function
# --------------------------------------------------------------------------------------------


def test_deterministic_call_id_is_hermes_byte_for_byte() -> None:
    """Hermes's golden values (hermes-agent@0a374d167 tests/agent/test_message_sanitization_policy.py
    L34-38: "any change here invalidates users' prompt caches"), and the index tells two calls apart."""
    assert deterministic_call_id("terminal", '{"command":"ls"}', 0) == "call_40ccaef54d02"
    assert deterministic_call_id("terminal", '{"command":"ls"}', 1) == "call_567cb168d22d"
    assert deterministic_call_id("", "", 0) == "call_feda901d71ea"
    assert deterministic_call_id("t", "{}", 0) != deterministic_call_id("t", "{}", 1)
    assert deterministic_call_id("t", "bad \ud800 arg", 0).startswith("call_")  # a lone surrogate does not raise


def test_duplicate_within_one_response_gets_a_suffix() -> None:
    """Hermes's case: some providers reuse one ID across a batch. The first call keeps it; each later one
    gets `<id>_d<n>`, n from 2 (hermes-agent@0a374d167 tests/agent/test_agent_guardrails.py
    `test_three_way_collision`)."""
    calls = [call("f", "{}", "x"), call("g", "{}", "x"), call("h", "{}", "x")]
    assert ids_of(calls) == ["x", "x_d2", "x_d3"]


def test_suffix_skips_the_ids_already_taken() -> None:
    """The counter advances past a suffixed ID that is taken: by the batch itself (Hermes's
    `test_suffix_collision_advances_counter`), or by the run's index."""
    assert ids_of([call("a", "{}", "z"), call("b", "{}", "z_d2"), call("c", "{}", "z")]) == ["z", "z_d2", "z_d3"]
    assert ids_of([call("a", "{}", "z")], used=["z", "z_d2", "z_d3"]) == ["z_d4"]


def test_duplicate_of_an_earlier_step_gets_a_suffix() -> None:
    """A model that answers `call_0` every step: the ID the run's index already holds is taken, so the new
    call is renamed (the batch's own IDs are then taken too)."""
    assert ids_of([call("f", "{}", "call_0")], used=["call_0"]) == ["call_0_d2"]
    assert ids_of([call("f", "{}", "call_0"), call("g", "{}", "call_0")], used=["call_0", "other"]) == [
        "call_0_d2",
        "call_0_d3",
    ]
    assert ids_of([call("f", "{}", "call_1")], used=["call_0"]) == ["call_1"]  # another ID is not a duplicate


@pytest.mark.parametrize(
    "missing",
    ["", "   ", SDK_STAND_IN, "a\x00b"],
    ids=["empty", "blank", "sdk-stand-in", "nul"],
)
def test_missing_id_is_replaced_deterministically(missing: str) -> None:
    """A missing ID is the deterministic one of the call (its tool, its arguments, its position in the
    response), the same on every run of the same call: never a random one. The SDK's own stand-in for an
    ID the provider left out is random (`pyd_ai_` + uuid4), so it counts as missing; so does an ID with a
    NUL, which `message_tool_calls` cannot store (runtime strips it)."""
    first = ids_of([call("search", '{"q":"a"}', missing)])
    again = ids_of([call("search", '{"q":"a"}', missing)])
    assert first == again == [deterministic_call_id("search", '{"q":"a"}', 0)]
    assert first[0].startswith("call_") and SDK_STAND_IN not in first[0]
    # The position in the response tells two identical calls apart; the stand-in's own randomness does not matter.
    twin = ids_of([call("search", '{"q":"a"}', missing), call("search", '{"q":"a"}', "pyd_ai_" + "f" * 32)])
    assert twin == [deterministic_call_id("search", '{"q":"a"}', 0), deterministic_call_id("search", '{"q":"a"}', 1)]


def test_missing_id_that_the_run_used_is_suffixed_too() -> None:
    """The same call at the same position in a later step gives the same deterministic ID, which the run
    already used: it is renamed like any duplicate, so the index stays unique."""
    taken = deterministic_call_id("search", "{}", 0)
    assert ids_of([call("search", "{}", "")], used=[taken]) == [f"{taken}_d2"]


def test_good_ids_stay_byte_identical() -> None:
    """A call whose ID is fine keeps it, byte for byte: no strip, no case change, no composite split."""
    odd = ["toolu_01A09q90qw90lq917835lq9", "call_0", "x", "a|b", " keep ", "ID-ünï", "call_" + "9" * 200]
    assert ids_of([call("f", "{}", each) for each in odd]) == odd
    assert ids_of([call("f", "{}", each) for each in odd], used=["unrelated"]) == odd
    assert ids_of([]) == []


def test_candidate_ids_are_the_ids_before_the_run_is_asked() -> None:
    """What the index read is keyed by: the call's own ID, or the deterministic one for a missing ID."""
    calls = [call("f", "{}", "keep"), call("g", '{"a":1}', ""), call("h", "{}", "keep")]
    assert candidate_ids(calls) == ["keep", deterministic_call_id("g", '{"a":1}', 1), "keep"]


# --------------------------------------------------------------------------------------------
# The gateway: both paths rename a response's IDs from the run's index (design section 7.2 step 4)
# --------------------------------------------------------------------------------------------


def seed_index(db: BudgetDb, run: SeededRun, ids: Sequence[str]) -> None:
    """The run's index as an earlier step or segment left it: one `message_tool_calls` row per ID."""
    db.execute(insert(tables.message_tool_calls), [
        dict(client_id="c1", tenant_id=run.tenant_id, run_id=run.run_id, tool_call_id=each, message_idx=n,
             tool_name="f")
        for n, each in enumerate(ids)
    ])


def tool_returns(messages: list[ModelMessage]) -> dict[str, str]:
    """Each tool result of the history by the call it answers: the call's ID -> the result."""
    return {
        part.tool_call_id: str(part.content)
        for message in messages if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, ToolReturnPart)
    }


def called(messages: list[ModelMessage]) -> list[ToolCallPart]:
    return [call for message in messages if isinstance(message, ModelResponse) for call in message.tool_calls]


class Scripted:
    """A governed model on a scripted `FunctionModel`, and an agent whose tool `f(n)` answers `ran <n>`. The
    first model response calls `f` three times: `call_0` twice and one call that omits its ID; the second
    says `done`. `index_reads` counts the statements that read `message_tool_calls`."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.index_reads = 0

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def count(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
            if statement.lstrip().upper().startswith("SELECT") and "message_tool_calls" in statement:
                self.index_reads += 1

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if tool_returns(messages):
                return ModelResponse(parts=[TextPart("done")])
            return ModelResponse(parts=[
                ToolCallPart("f", {"n": 1}, tool_call_id="call_0"),
                ToolCallPart("f", {"n": 2}, tool_call_id="call_0"),
                ToolCallPart("f", {"n": 3}, tool_call_id=""),
            ])

        async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
            if tool_returns(messages):
                yield "done"
                return
            yield {0: DeltaToolCall("f", '{"n": 1}', tool_call_id="call_0")}
            yield {1: DeltaToolCall("f", '{"n": 2}', tool_call_id="call_0")}
            yield {2: DeltaToolCall("f", '{"n": 3}')}  # no ID: the SDK fills in its own random stand-in

        self.model = GovernedModel(
            _Provider(respond, stream),
            role="brain", budget=make_budget(RecordingEmit()), units=SqlUnitOfWorkFactory(engine),
            bound=bound, cost=price,
        )
        self.agent: Agent[RunDeps, str] = Agent(
            self.model, deps_type=RunDeps, capabilities=[ModelGuard(TokenLedger(), self.model)],
        )

        @self.agent.tool_plain
        def f(n: int) -> str:
            return f"ran {n}"


@pytest.mark.postgres
def test_request_path_renames_ids_from_the_runs_index(gateway_db: BudgetDb) -> None:
    """A non-streamed response reaches the SDK with the IDs the run's index leaves free: `call_0` and its
    first suffix are taken (an earlier step and segment), so the two `call_0` calls become `call_0_d3` and
    `call_0_d4`, and the call with no ID gets the deterministic one. The SDK's tool results pair with the
    renamed calls. One read of the index for the response with tool calls, none for the final text."""
    run = gateway_db.seed_run()
    seed_index(gateway_db, run, ["call_0", "call_0_d2"])

    async def go(engine: AsyncEngine) -> tuple[Scripted, list[ModelMessage]]:
        scripted = Scripted(engine)
        result = await scripted.agent.run("hi", deps=run_deps(run))
        return scripted, result.all_messages()

    scripted, history = gateway_db.run(go)
    # The arguments are the call's JSON as the SDK writes it (`args_as_json_str`: compact for a dict).
    expected = ["call_0_d3", "call_0_d4", deterministic_call_id("f", '{"n":3}', 2)]
    assert [call.tool_call_id for call in called(history)] == expected
    assert tool_returns(history) == dict(zip(expected, ["ran 1", "ran 2", "ran 3"], strict=True))
    assert scripted.index_reads == 1


@pytest.mark.postgres
def test_stream_path_renames_ids_from_the_runs_index(gateway_db: BudgetDb) -> None:
    """The final response of a streamed request (what the SDK stores and dispatch reads) carries the renamed
    IDs too, as runtime drives it (`node.stream`, then `next`). The part events emitted while streaming
    carried the provider's IDs: only the final response is rewritten, so a viewer's delta may show `call_0`
    where the durable history says `call_0_d3`."""
    run = gateway_db.seed_run()
    seed_index(gateway_db, run, ["call_0", "call_0_d2"])

    async def go(engine: AsyncEngine) -> tuple[Scripted, list[ModelMessage], list[str]]:
        scripted = Scripted(engine)
        in_events: list[str] = []
        async with scripted.agent.iter("hi", deps=run_deps(run)) as agent_run:
            node = agent_run.next_node
            while not Agent.is_end_node(node):
                if Agent.is_model_request_node(node):
                    async with node.stream(agent_run.ctx) as stream:
                        async for each in stream:
                            if isinstance(each, PartStartEvent) and isinstance(each.part, ToolCallPart):
                                in_events.append(each.part.tool_call_id)
                node = await agent_run.next(node)
            return scripted, list(agent_run.all_messages()), in_events

    scripted, history, in_events = gateway_db.run(go)
    expected = ["call_0_d3", "call_0_d4", deterministic_call_id("f", '{"n": 3}', 2)]
    assert [call.tool_call_id for call in called(history)] == expected
    assert tool_returns(history) == dict(zip(expected, ["ran 1", "ran 2", "ran 3"], strict=True))
    assert in_events[:2] == ["call_0", "call_0"] and in_events[2].startswith("pyd_ai_")
    assert scripted.index_reads == 1


@pytest.mark.postgres
@pytest.mark.parametrize("streamed", [False, True], ids=["request", "stream"])
def test_ids_of_a_sessions_earlier_run_are_not_reused(gateway_db: BudgetDb, streamed: bool) -> None:
    """A new run of a session replays the earlier runs' calls in its history, and those are not in this run's
    index: a provider refuses a request whose replayed `tool_use` IDs repeat. So a call reusing an ID the
    history holds is suffixed too, on both paths, with an empty index."""
    run = gateway_db.seed_run()
    earlier: list[ModelMessage] = [
        ModelRequest.user_text_prompt("before"),
        ModelResponse(parts=[ToolCallPart("f", {"n": 0}, tool_call_id="call_0")]),
        ModelRequest(parts=[ToolReturnPart("f", "ran 0", tool_call_id="call_0")]),
        ModelResponse(parts=[TextPart("earlier run done")]),
    ]

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(tool_returns(messages)) > 1:
            return ModelResponse(parts=[TextPart("done")])
        return ModelResponse(parts=[ToolCallPart("f", {"n": 1}, tool_call_id="call_0")])

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
        if len(tool_returns(messages)) > 1:
            yield "done"
            return
        yield {0: DeltaToolCall("f", '{"n": 1}', tool_call_id="call_0")}

    async def go(engine: AsyncEngine) -> list[ModelMessage]:
        model = GovernedModel(
            _Provider(respond, stream),
            role="brain", budget=make_budget(RecordingEmit()), units=SqlUnitOfWorkFactory(engine),
            bound=bound, cost=price,
        )
        agent: Agent[RunDeps, str] = Agent(model, deps_type=RunDeps, capabilities=[ModelGuard(TokenLedger(), model)])

        @agent.tool_plain
        def f(n: int) -> str:
            return f"ran {n}"

        if not streamed:
            return (await agent.run("again", deps=run_deps(run), message_history=earlier)).all_messages()
        async with agent.iter("again", deps=run_deps(run), message_history=earlier) as agent_run:
            node = agent_run.next_node
            while not Agent.is_end_node(node):
                if Agent.is_model_request_node(node):
                    async with node.stream(agent_run.ctx) as events:
                        async for _ in events:
                            pass
                node = await agent_run.next(node)
            return list(agent_run.all_messages())

    history = gateway_db.run(go)
    assert [call.tool_call_id for call in called(history)] == ["call_0", "call_0_d2"]
    assert tool_returns(history) == {"call_0": "ran 0", "call_0_d2": "ran 1"}


# --------------------------------------------------------------------------------------------
# A run through `Runtime.execute`, across two segments
# --------------------------------------------------------------------------------------------


def wire_ids(body: dict[str, Any]) -> tuple[list[str], list[str]]:
    """What one request put on the anthropic wire: the IDs of the `tool_use` blocks it replays, and the IDs
    its `tool_result` blocks answer."""
    blocks = [
        block for message in body["messages"] if isinstance(message["content"], list) for block in message["content"]
    ]
    return (
        [block["id"] for block in blocks if block["type"] == "tool_use"],
        [block["tool_use_id"] for block in blocks if block["type"] == "tool_result"],
    )


@pytest.mark.postgres
def test_ids_unique_across_segments(runtime_db: RuntimeDb) -> None:
    """The failure injected: a model that answers `call_0` at every step and, in each segment, leaves the ID
    out of one call (the same call, at the same place of its response). Segment 1 ends after its second
    frontier (the run moves on while a tool runs, as the scanner's `recover` moves it); a worker claims the run
    again, segment 2 goes on from the stored messages (02.35: the second step's dangling reads run again),
    and its model answers `call_0` and the missing ID again.

    Before 02.54 the second step's `call_0` broke `pk_message_tool_calls` in the frontier and no tool ran.
    Now every stored `message_tool_calls` row is distinct (the index spans the run, not the segment), the
    omitted ID is Hermes's deterministic one and, the second time, its `_d2`, no frontier fails, and each tool
    result pairs with its renamed call, in the history and on the wire."""
    omitted = Call(LOOK, {"key": "c"}, id="")
    rig = Rig(runtime_db, [
        Turn(calls=(Call(LOOK, {"key": "a"}, id="call_0"),)),
        Turn(calls=(Call(LOOK, {"key": "b"}, id="call_0"), omitted)),  # the run moves on while "c" looks
        Turn(calls=(Call(LOOK, {"key": "d"}, id="call_0"), omitted)),  # segment 2 starts here
        Turn(calls=(Call(LOOK, {"key": "e"}, id="call_0"),)),
        Turn(text="done"),
    ])
    leases: list[RunLease] = []

    async def look(prepared: PreparedAction) -> str:
        assert rig.probe.engine is not None
        if prepared.args["key"] == "c" and len(leases) == 1:  # segment 1's "c"
            await recover_by_hand(rig.probe.engine, leases[0].run_id, leases[0].generation)
        return f"seen {prepared.args['key']}"

    rig.probe.on_look = look

    async def go(engine: AsyncEngine) -> list[BaseException | None]:
        ended: list[BaseException | None] = []
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            await runtime.start(principal(client_id=rig.client_id), rig.session_id, "hello", new_id("key"))
            for worker in ("worker-a", "worker-b"):
                claimed = await runtime.claim(worker, 1)
                if not claimed:  # segment 1 failed, so nothing moved the run on for a second worker
                    break
                [lease] = claimed
                leases.append(lease)
                try:
                    await runtime.execute(lease)
                except Exception as error:  # the test reads it
                    ended.append(error)
                else:
                    ended.append(None)
        return ended

    ended = runtime_db.run(go)

    # Segment 1 ends because the run moved on, segment 2 completes: no frontier failed on a primary key.
    assert [None if error is None else type(error).__name__ for error in ended] == ["StaleGeneration", None], ended
    assert isinstance(ended[0], StaleGeneration)
    run_id = leases[0].run_id
    assert leases[1].run_id == run_id and leases[1].generation == leases[0].generation + 2
    assert runtime_db.run_row(run_id)["status"] == "completed"

    # The calls as the omitted ID gets them: deterministic from the tool, the arguments and the position (1).
    omitted_id = deterministic_call_id(LOOK, json.dumps({"key": "c"}), 1)
    expected = [
        ["call_0"],
        ["call_0_d2", omitted_id],
        ["call_0_d3", f"{omitted_id}_d2"],
        ["call_0_d4"],
    ]
    stored = rig.stored(run_id)
    responses = [message for message in stored if isinstance(message, ModelResponse) and message.tool_calls]
    assert [[call.tool_call_id for call in message.tool_calls] for message in responses] == expected

    # Every row of the run's index is distinct, and it is the set of the IDs the stored responses carry.
    indexed = [row["tool_call_id"] for row in rig.tool_calls(run_id)]
    assert len(indexed) == len(set(indexed)) == 6
    assert sorted(indexed) == sorted(each for ids in expected for each in ids)

    # Each result the run stored answers the renamed call: segment 1 stored the first step's; segment 1 ended
    # before the second step's checkpoint, so segment 2 ran those reads again (02.35) and stored their results
    # with its own.
    assert tool_returns(stored) == {
        "call_0": "seen a", "call_0_d2": "seen b", omitted_id: "seen c", "call_0_d3": "seen d",
        f"{omitted_id}_d2": "seen c", "call_0_d4": "seen e",
    }
    # On the wire, every request that replays calls carries results for the IDs of those calls only.
    replayed = [wire_ids(body) for body in rig.census.bodies()]
    assert [answered for _used, answered in replayed if answered] == [
        ["call_0"],  # segment 1, step 2
        ["call_0", "call_0_d2", omitted_id],  # segment 2, step 3: the stored history and the reads it ran again
        ["call_0", "call_0_d2", omitted_id, "call_0_d3", f"{omitted_id}_d2"],
        ["call_0", "call_0_d2", omitted_id, "call_0_d3", f"{omitted_id}_d2", "call_0_d4"],
    ]
    for used, answered in replayed:
        assert set(answered) <= set(used) and len(used) == len(set(used))

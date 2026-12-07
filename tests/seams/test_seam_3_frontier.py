"""Seam 3, the frontier (work item 01.14; spec 01 §5 row 01.14, §6 row 3; design §4.6 L365, §7.1
"Frontier", §7.3 admission check 2, §8.6 "History repair"; A6, I6).

T01.14 `test_seam_frontier_persisted_before_tools_run`: a model response and its tool-call IDs are
stored before any of its tools runs. One case per failure §6 row 3 injects, on a plain and on a
streamed model request:
- `driven-by-next`: the nodes driven with `AgentRun.next`, over one call, a parallel batch of three
  and a second turn: each batch's frontier write comes before every hook record, guard pass and
  callable run of its calls;
- `crash-after-write`, `abandon-after-write`: the worker dies (the store raises right after the
  write) or stops driving at the `CallToolsNode`: nothing ran, and the store holds the response
  with its calls unanswered;
- `resume-from-store`: a new run from the stored messages sends no model request before the stored
  calls ran; each passes the hook and the guard once, and the censuses are clean.

Where the write sits (the node boundary runtime, spec 02, uses). Runtime drives the loop the way
`Agent.run` does (`agent/abstract.py:438–446`: `node = await agent_run.next(node)` until `End`).
When `AgentRun.next(ModelRequestNode)` returns a `CallToolsNode`, the response is in the run's
history already (`_agent_graph.py:985`, `_finish_handling`, then `:988`) and no tool has run: the
tools run inside the next `AgentRun.next(CallToolsNode)` (`run.py:330`; `_handle_tool_calls`,
`_agent_graph.py:1262`, a parallel batch as tasks at `:1915–1926`). So runtime writes
`AgentRun.all_messages()` (`run.py:159`) there, in its own loop: a capability hook could be
reordered, and other capabilities can replace the node (below). The batch's returns are not in
`all_messages()` when that `next` returns: they ride in the next node's request (`:1298`) and
join the history when it runs (`:854`), so a write after the tools still ends in the response,
and only the order shows it was late (the `driven-by-next` order assertion). A resume enters at the same
boundary: a history that ends in a response with tool calls, and no new prompt, goes straight to
`CallToolsNode` with no model request (`UserPromptNode.run`, `_agent_graph.py:323–337`); a new
prompt there is a `UserError` (`:342–345`), and the SDK neither drops nor answers such calls
(`_clean_message_history`, `:2251–2253`). `DeferredToolResults` is the approval route, not this
one: it needs a result for every call (`:1683–1694`) and runs each as approved.

Dispatch refuses a call missing from the persisted frontier (design §4.6 L365, §7.3 admission
check 2). `FrontierDispatch.admit` stands in for that check, on the call's tool and arguments too,
since admission recomputes the digest from persisted history (§7.4). It refuses a `CallToolsNode`
that a capability's `before_node_run`, `wrap_node_run` or `after_node_run` swapped, after runtime's
write, for one whose calls were never stored ("can observe or replace the node",
`capabilities/abstract.py:467–493`; `run.py:327, 296, 303`). It does not close the node hooks
(App. A.2 G13; 01.17 refuses them at composition): an `after_node_run` that appends a response to
the live history (the hooks' `RunContext.messages`, `_agent_graph.py:1404`) before runtime's write
gets its calls stored and then admitted; a `CallToolsNode` built with `tool_call_results` answers
calls with no dispatch at all; a `wrap_node_run` that calls its handler twice runs a stored call
twice (only the replay rule, §7.5, stops a repeated write); and a free read has no admission
transaction in which check 2 could run (design §7.3 L642).

The planted faults prove each check can fail: a write after the tools, or none, is named by the
frontier census and refused at admission; a crash after the tools, then a resume, runs each call
twice; a resume that drops the stored response asks the model first.

Pattern from hermes-agent@0a374d167 agent/turn_tool_round.py:run_tool_round (L124–147: the
tool-call turn is persisted before any side effect, and a failed write runs no tool) and
tests/agent/test_tool_call_incremental_persistence.py:
test_run_conversation_flushes_assistant_tool_call_before_execution (L132–178: what was flushed is
captured at flush time and checked at execution), adapted to `AgentRun.next` nodes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import pytest
from pydantic_ai import Agent, AgentRunResult, CallToolsNode, ModelMessagesTypeAdapter, RunContext
from pydantic_ai.capabilities import AbstractCapability, ValidatedToolArgs
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.toolsets import FunctionToolset
from pydantic_graph import End

from agentogami.contracts import GuardViolation
from agentogami.testing.fakes.model import RecordedRequest, ScriptedModel, ScriptItem
from agentogami.testing.seams import (
    CallableRun,
    DispatchProbe,
    GuardPass,
    HookPass,
    HookRefusal,
    ModelProbe,
    SeamRecorder,
    ToolCallSignature,
    model_census,
    tool_census,
)

# --------------------------------------------------------------------------------------------
# The store, the frontier check and the driver.
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FrontierWrite:
    """The store wrote the run's messages, ending in a model response, before any of that
    response's tools ran (design §7.1 "Frontier"). `tool_call_ids` are its calls, as a message row
    keeps them (`MessageRow.tool_call_ids`, §8.1)."""

    run_id: str
    tool_call_ids: tuple[str, ...]


@dataclass(frozen=True)
class _Mark:
    """A test's own mark in the shared log."""

    name: str


def _signature(call: ToolCallPart) -> ToolCallSignature:
    return ToolCallSignature.from_call(call.tool_name, call.args_as_dict())


class FrontierStore:
    """An in-memory stand-in for runtime's `messages` rows (design §8.1): the run's history as the
    SDK's serializer writes it (§4.6, "Serialize history"), and the frontier dispatch checks.

    The frontier is read back from what was stored, not taken from the node about to run: a call
    the store never saw is not in it, whatever node a capability puts in its place."""

    def __init__(self, recorder: SeamRecorder) -> None:
        self.recorder = recorder
        self.payload: bytes | None = None
        self.frontier: dict[str, ToolCallSignature] = {}

    def write(self, run_id: str, messages: Sequence[ModelMessage]) -> None:
        self.payload = ModelMessagesTypeAdapter.dump_json(list(messages))
        last = self.load()[-1]
        calls = last.tool_calls if isinstance(last, ModelResponse) else []
        self.frontier = {call.tool_call_id: _signature(call) for call in calls}
        self.recorder.record(FrontierWrite(run_id, tuple(self.frontier)))

    def load(self) -> list[ModelMessage]:
        assert self.payload is not None, "nothing was stored"
        return ModelMessagesTypeAdapter.validate_json(self.payload)


@dataclass
class FrontierDispatch(DispatchProbe):
    """Dispatch's admission check 2 (design §7.3): a call is admitted only when it is in the run's
    latest persisted response with the same tool and arguments (§7.4: the digest is recomputed from
    persisted history). It fails closed with `GuardViolation`: no durable frontier, no admission (I12).
    Spec 02 (02.30, 02.32) names the production error. `StateUnavailable`, the batch-1 name for the old
    `NotDurable`, means the store itself is down, so this stand-in uses the guard's error."""

    store: FrontierStore = field(kw_only=True)

    async def admit(self, ctx: RunContext[Any], call: ToolCallPart, args: ValidatedToolArgs) -> None:
        if self.store.frontier.get(call.tool_call_id) != _signature(call):
            raise GuardViolation(f"{call.tool_name} (call {call.tool_call_id}) is not in the persisted frontier")


class _AllInFlight:
    """Opens once `size` calls wait on it: the batch's calls are in flight together, as the SDK's
    parallel tasks (`_agent_graph.py:1915–1926`), so one write must cover them all."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.waiting = 0
        self.open = asyncio.Event()

    async def wait(self) -> None:
        self.waiting += 1
        if self.waiting == self.size:
            self.open.set()
        await asyncio.wait_for(self.open.wait(), timeout=5)


def _toolset(recorder: SeamRecorder) -> FunctionToolset[None]:
    toolset = FunctionToolset[None]()
    batch = _AllInFlight(len(BATCH_IDS))

    @toolset.tool
    def lookup(ctx: RunContext[None], q: str) -> str:
        recorder.ran("lookup", ctx)
        return f"found {q}"

    @toolset.tool
    async def fetch(ctx: RunContext[None], q: str) -> str:
        await batch.wait()
        recorder.ran("fetch", ctx)
        return f"fetched {q}"

    return toolset


@dataclass
class Frontier:
    recorder: SeamRecorder
    fake: ScriptedModel
    store: FrontierStore
    agent: Agent[None, str]


def _frontier(
    script: Sequence[ScriptItem],
    *,
    check_frontier: bool = True,
    inner: Sequence[AbstractCapability[Any]] = (),
) -> Frontier:
    """A probed agent: the fake inside the model probe, the guarded toolset, and dispatch with the
    frontier check (`check_frontier=False`: the plain probe, to show what the census alone sees)."""
    recorder = SeamRecorder()
    fake = ScriptedModel(script)
    store = FrontierStore(recorder)
    dispatch = FrontierDispatch(recorder, store=store) if check_frontier else DispatchProbe(recorder)
    agent = Agent(
        ModelProbe(fake, recorder),
        toolsets=[dispatch.guard(_toolset(recorder))],
        capabilities=[dispatch, dispatch.model_guard(), *inner],
    )
    return Frontier(recorder, fake, store, agent)


class _Crash(Exception):
    """The worker dies right after the frontier write: nothing after it in the loop runs."""


Write = Literal["before-tools", "after-tools", "never"]
Stop = Literal["crash", "abandon", "crash-after-tools"]


async def _drive(
    frontier: Frontier,
    prompt: str | None,
    *,
    history: Sequence[ModelMessage] | None = None,
    stream: bool = False,
    write: Write = "before-tools",
    stop: Stop | None = None,
) -> AgentRunResult[str] | None:
    """Runtime's loop, as `Agent.run` drives it (`agent/abstract.py:438–446`), with the frontier
    write at the `CallToolsNode` boundary. `write` and `stop` other than the defaults plant faults:
    a write after the tools ran or none; the worker dying (`crash`) or stopping (`abandon`) right
    after the write, or dying once the tools ran (`crash-after-tools`). `stream` streams each model
    request, as runtime does for its event stream (§7.8); the boundary is the same."""
    async with frontier.agent.iter(prompt, message_history=history) as run:
        node = run.next_node
        while not isinstance(node, End):
            calls = Agent.is_call_tools_node(node) and bool(node.model_response.tool_calls)
            if Agent.is_call_tools_node(node) and write == "before-tools":
                frontier.store.write(run.run_id, run.all_messages())
                if calls and stop == "crash":
                    raise _Crash("the worker died after the frontier write")
                if calls and stop == "abandon":
                    return None
            if stream and Agent.is_model_request_node(node):
                async with node.stream(run.ctx) as events:
                    async for _event in events:
                        pass
            ran = node
            node = await run.next(node)
            if Agent.is_call_tools_node(ran) and write == "after-tools":
                frontier.store.write(run.run_id, run.all_messages())
            if calls and stop == "crash-after-tools":
                raise _Crash("the worker died after the tools ran")
    return run.result


# --------------------------------------------------------------------------------------------
# What the cases check, each a list of mismatches in words ([] is clean), so a planted fault can
# show that the check names it.
# --------------------------------------------------------------------------------------------

_TOOL_RECORDS = (HookPass, GuardPass, CallableRun)


def frontier_census(recorder: SeamRecorder) -> list[str]:
    """Each hook record, guard pass and callable run whose call is not in the latest frontier
    write before it (design §7.1; the order dispatch's admission check 2 relies on, §7.3)."""
    frontier: tuple[str, ...] = ()
    mismatches: list[str] = []
    for event in recorder.events:
        if isinstance(event, FrontierWrite):
            frontier = event.tool_call_ids
        elif isinstance(event, _TOOL_RECORDS) and event.tool_call_id not in frontier:
            mismatches.append(
                f"{type(event).__name__} for {event.tool_name} (call {event.tool_call_id})"
                " came before its frontier write"
            )
    return mismatches


def _ran(recorder: SeamRecorder, call_ids: Sequence[str]) -> list[object]:
    """The hook records, guard passes and callable runs of these calls."""
    return [e for e in recorder.events if isinstance(e, _TOOL_RECORDS) and e.tool_call_id in call_ids]


def _at(recorder: SeamRecorder, event: object) -> int:
    """The event's position in the log, by identity (equal records may repeat)."""
    return next(index for index, logged in enumerate(recorder.events) if logged is event)


def resume_census(recorder: SeamRecorder, resumed: _Mark, call_ids: Sequence[str]) -> list[str]:
    """What a resume from the stored frontier must not do (§6 row 3): ask the model before the
    stored calls ran, or run a stored call more or less than once (hook, guard and callable)."""
    after = recorder.events[_at(recorder, resumed) :]
    runs = [i for i, e in enumerate(after) if isinstance(e, CallableRun) and e.tool_call_id in call_ids]
    asked = sum(isinstance(e, RecordedRequest) for e in after[: runs[-1] if runs else len(after)])
    mismatches = [f"the resume sent {asked} model request(s) before the stored calls ran"] if asked else []
    for call_id in call_ids:
        for kind in _TOOL_RECORDS:
            count = sum(isinstance(e, kind) and e.tool_call_id == call_id for e in recorder.events)
            if count != 1:
                mismatches.append(f"call {call_id} has {count} {kind.__name__} records, not 1")
    return mismatches


def _tool_returns(messages: Sequence[ModelMessage]) -> list[ToolReturnPart]:
    return [
        part
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]


# --------------------------------------------------------------------------------------------
# Scripts: explicit tool-call IDs, so a stored call and its resumed run are the same call.
# --------------------------------------------------------------------------------------------

BATCH_IDS = ("call-b1", "call-b2", "call-b3")


def _calls(*calls: tuple[str, str, str]) -> ModelResponse:
    """A response calling each `(tool, tool_call_id, q)`."""
    parts = [ToolCallPart(tool, {"q": q}, tool_call_id=call_id) for tool, call_id, q in calls]
    return ModelResponse(parts=parts)


def _one() -> ModelResponse:
    return _calls(("lookup", "call-a", "a"))


def _batch() -> ModelResponse:
    return _calls(*(("fetch", call_id, call_id[-2:]) for call_id in BATCH_IDS))


# --------------------------------------------------------------------------------------------
# T01.14
# --------------------------------------------------------------------------------------------


def _driven_by_next(stream: bool) -> None:
    """One call, then a parallel batch of three, in one run; then a second turn, a new run on the
    stored history (runtime loads history from its rows, never from the caller, §7.1)."""
    f = _frontier([_one(), _batch(), "done one", _calls(("lookup", "call-c", "c")), "done two"])
    first = asyncio.run(_drive(f, "one", stream=stream))
    assert first is not None and first.output == "done one"
    second = asyncio.run(_drive(f, "two", history=f.store.load(), stream=stream))
    assert second is not None and second.output == "done two"
    recorder = f.recorder

    writes = [write for write in recorder.of(FrontierWrite) if write.tool_call_ids]
    assert [write.tool_call_ids for write in writes] == [("call-a",), BATCH_IDS, ("call-c",)]
    for write in writes:
        records = _ran(recorder, write.tool_call_ids)
        for call_id in write.tool_call_ids:
            # Each call once: its hook record, then its guard pass, then its callable.
            assert [type(record) for record in records if record.tool_call_id == call_id] == list(_TOOL_RECORDS)
        # All of them after the batch's write.
        assert all(_at(recorder, write) < _at(recorder, record) for record in records)
    # The batch's three calls were in flight together: every guard pass before the first callable.
    batch = _ran(recorder, BATCH_IDS)
    first_run = min(_at(recorder, r) for r in batch if isinstance(r, CallableRun))
    assert all(_at(recorder, r) < first_run for r in batch if isinstance(r, GuardPass))

    assert frontier_census(recorder) == []
    assert tool_census(recorder, second.all_messages()) == []
    assert model_census(recorder, f.fake.requests) == []
    assert [r.streamed for r in f.fake.requests] == [stream] * 5


def _stops_after_write(stop: Stop, stream: bool) -> None:
    """The write, then the worker dies or stops: the store holds the response with its three calls
    unanswered, and none of them reached the hook, the guard or the callable."""
    f = _frontier([_batch(), "done"])
    if stop == "crash":
        with pytest.raises(_Crash):
            asyncio.run(_drive(f, "hi", stream=stream, stop=stop))
    else:
        assert asyncio.run(_drive(f, "hi", stream=stream, stop=stop)) is None

    assert _ran(f.recorder, BATCH_IDS) == []
    assert len(f.fake.requests) == 1
    stored = f.store.load()
    last = stored[-1]
    assert isinstance(last, ModelResponse)
    assert tuple(call.tool_call_id for call in last.tool_calls) == BATCH_IDS
    assert _tool_returns(stored) == []
    assert f.recorder.of(FrontierWrite) == [FrontierWrite(last.run_id or "", BATCH_IDS)]
    assert tool_census(f.recorder) == []


def _resume_from_store(stream: bool) -> None:
    """After a crash at the frontier, a new run from the stored messages runs the stored calls
    without asking the model, then the model answers from their results."""
    f = _frontier([_batch(), "done"])
    with pytest.raises(_Crash):
        asyncio.run(_drive(f, "hi", stream=stream, stop="crash"))
    resumed = _Mark("resumed")
    f.recorder.record(resumed)
    result = asyncio.run(_drive(f, None, history=f.store.load(), stream=stream))
    assert result is not None and result.output == "done"

    assert resume_census(f.recorder, resumed, BATCH_IDS) == []
    assert len(f.fake.requests) == 2
    # The request after the tools answers each stored call once, and repeats no stored response.
    answered = [part.tool_call_id for part in _tool_returns(f.fake.requests[1].messages)]
    assert sorted(answered) == list(BATCH_IDS)
    responses = [m for m in result.all_messages() if isinstance(m, ModelResponse) and m.tool_calls]
    assert len(responses) == 1
    assert frontier_census(f.recorder) == []
    assert tool_census(f.recorder, result.all_messages()) == []
    assert model_census(f.recorder, f.fake.requests) == []


CASES = {
    "driven-by-next": _driven_by_next,
    "crash-after-write": lambda stream: _stops_after_write("crash", stream),
    "abandon-after-write": lambda stream: _stops_after_write("abandon", stream),
    "resume-from-store": _resume_from_store,
}


@pytest.mark.parametrize("path", ["request", "stream"])
@pytest.mark.parametrize("case", list(CASES))
def test_seam_frontier_persisted_before_tools_run(case: str, path: str) -> None:
    CASES[case](path == "stream")


# --------------------------------------------------------------------------------------------
# Planted faults: each check fails when its guarantee is broken.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("write", ["after-tools", "never"])
def test_frontier_census_names_tools_that_ran_before_the_write(write: Write) -> None:
    """With the plain dispatch probe the call runs, and the census names each of its records."""
    f = _frontier([_one(), "done"], check_frontier=False)
    asyncio.run(_drive(f, "hi", write=write))
    assert frontier_census(f.recorder) == [
        f"{kind} for lookup (call call-a) came before its frontier write"
        for kind in ("HookPass", "GuardPass", "CallableRun")
    ]


@pytest.mark.parametrize("write", ["after-tools", "never"])
def test_admission_refuses_a_call_before_its_frontier_is_written(write: Write) -> None:
    """With the frontier check (design §4.6 L365) the call is refused before it gets a token."""
    f = _frontier([_one(), "done"])
    with pytest.raises(GuardViolation, match="persisted frontier"):
        asyncio.run(_drive(f, "hi", write=write))
    assert _ran(f.recorder, ["call-a"]) == []
    [refusal] = f.recorder.of(HookRefusal)
    assert (refusal.tool_name, refusal.tool_call_id) == ("lookup", "call-a")


def test_resume_census_names_calls_that_ran_before_the_crash() -> None:
    """A crash after the tools ran leaves the frontier unanswered in the store, so a resume runs
    the calls again: the frontier alone does not stop a re-run; dispatch's replay rule (design §7.5,
    spec 02) must, from the calls' own rows."""
    f = _frontier([_batch(), "done"])
    with pytest.raises(_Crash):
        asyncio.run(_drive(f, "hi", stop="crash-after-tools"))
    assert len(_ran(f.recorder, BATCH_IDS)) == 9
    resumed = _Mark("resumed")
    f.recorder.record(resumed)
    asyncio.run(_drive(f, None, history=f.store.load()))
    assert resume_census(f.recorder, resumed, BATCH_IDS) == [
        f"call {call_id} has 2 {kind.__name__} records, not 1"
        for call_id in BATCH_IDS
        for kind in _TOOL_RECORDS
    ]


def test_resume_census_names_a_resume_that_asks_the_model_first() -> None:
    """A resume from the history without its trailing response (a pair-safe checkpoint, as reference's
    `agent_runner.py:_safe_continuation_messages` keeps) sends the request again: the model is asked
    before any stored call runs. The plain probe, since such a store holds no frontier to admit."""
    f = _frontier([_batch(), _batch(), "done"], check_frontier=False)
    with pytest.raises(_Crash):
        asyncio.run(_drive(f, "hi", stop="crash"))
    resumed = _Mark("resumed")
    f.recorder.record(resumed)
    result = asyncio.run(_drive(f, None, history=f.store.load()[:-1]))
    assert result is not None and result.output == "done"
    assert resume_census(f.recorder, resumed, BATCH_IDS) == [
        "the resume sent 1 model request(s) before the stored calls ran"
    ]


# --------------------------------------------------------------------------------------------
# A capability can replace the `CallToolsNode` (`capabilities/abstract.py:467–493`): before it runs
# (`before_node_run`, after runtime's write), around it (`wrap_node_run` hands its handler another
# node) or as the model node's result (`after_node_run`, so the history runtime stores keeps the
# model's response). The tools would run from a response that was never stored. Admission refuses
# them: the call is not in the persisted frontier, or not with these arguments. Check 2 closes only
# this swap; the module docstring lists what it leaves to 01.17 (App. A.2 G13).
# --------------------------------------------------------------------------------------------

Hook = Literal["before_node_run", "wrap_node_run", "after_node_run"]


@dataclass
class _SwapToolsNode(AbstractCapability[Any]):
    """Puts a `CallToolsNode` for `response` in place of the first one with tool calls."""

    response: ModelResponse
    hook: Hook

    async def before_node_run(self, ctx: Any, *, node: Any) -> Any:
        return self._swap(node) if self.hook == "before_node_run" else node

    async def wrap_node_run(self, ctx: Any, *, node: Any, handler: Any) -> Any:
        return await handler(self._swap(node) if self.hook == "wrap_node_run" else node)

    async def after_node_run(self, ctx: Any, *, node: Any, result: Any) -> Any:
        return self._swap(result) if self.hook == "after_node_run" else result

    def _swap(self, node: Any) -> Any:
        if isinstance(node, CallToolsNode) and node.model_response.tool_calls:
            return CallToolsNode(self.response)
        return node


SWAPS = {
    "other-call": lambda: _calls(("lookup", "call-x", "a")),
    "same-id-other-args": lambda: _calls(("lookup", "call-a", "changed")),
}


@pytest.mark.parametrize("hook", ["before_node_run", "wrap_node_run", "after_node_run"])
@pytest.mark.parametrize("swap", list(SWAPS))
def test_admission_refuses_a_swapped_tools_node(swap: str, hook: Hook) -> None:
    swapped = SWAPS[swap]()
    f = _frontier([_one(), "done"], inner=[_SwapToolsNode(swapped, hook)])
    with pytest.raises(GuardViolation, match="persisted frontier"):
        asyncio.run(_drive(f, "hi"))
    [call] = swapped.tool_calls
    assert f.recorder.of(HookPass) == [] and f.recorder.of(CallableRun) == []
    [refusal] = f.recorder.of(HookRefusal)
    assert refusal.tool_call_id == call.tool_call_id
    assert f.store.frontier == {"call-a": _signature(_one().tool_calls[0])}


@pytest.mark.parametrize("hook", ["before_node_run", "wrap_node_run", "after_node_run"])
def test_frontier_census_names_a_swapped_call(hook: Hook) -> None:
    """Without the admission check the swapped call runs, and the census names it by its ID. A swap
    that keeps the stored ID with other arguments is caught by admission's signature only."""
    swap = _SwapToolsNode(SWAPS["other-call"](), hook)
    f = _frontier([_one(), "done"], check_frontier=False, inner=[swap])
    asyncio.run(_drive(f, "hi"))
    assert frontier_census(f.recorder) == [
        f"{kind} for lookup (call call-x) came before its frontier write"
        for kind in ("HookPass", "GuardPass", "CallableRun")
    ]

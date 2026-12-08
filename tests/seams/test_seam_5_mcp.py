"""Seam 5, MCP (work item 01.16; spec 01 §5 row 01.16, §6 row 5, App. A.1 rows "`MCPToolset`" and
"`WrapperToolset.call_tool` guard", App. A.2 G7; design §4.6 L361, §6 I3, §7.3 step 6, §10.5).

T01.16 `test_seam_mcp_toolset_under_same_hooks`: calls to an MCP server's tools pass the same
outermost hook and the same guard as the agent's own tools (A2 for MCP, I3). The server is an
in-process FastMCP server on FastMCP's in-memory transport (`FastMCPTransport`, anyio memory
streams: `fastmcp/client/transports/memory.py:19, 43`), no socket. The toolset is built the
kernel's way (G7): `MCPToolset(..., tool_error_behavior='error')` with no sampling model or
handler. Two guards stand in front of it, as spec 02 keeps them (App. A.2 G15): the run-level guard
01.13's `DispatchProbe.get_wrapper_toolset` puts around the run's whole toolset, which redeems the
token and lends it to the first inner guard, and the MCP toolset's own `.guard()`, which checks the
call against it. Every case runs with both guards, then with each guard alone, so a change that
drops either one's coverage of MCP goes red. The cases: the first three are §6 row 5's failure
injections, then G7's sampling, then the guard's refusal on the MCP path:
- in-process-server: two MCP tools, one called alone, then both in a parallel batch with one of the
  agent's own tools;
- tool-error: the server's tool fails; the error reaches the hook as fastmcp's `ToolError`
  (`mcp.py:2513–2516`) and the run fails with it, as the probe decides; never a model retry;
- list-changed-adds-a-tool: a tool call makes the server add a tool and send
  `notifications/tools/list_changed`; the next step offers the new tool, and its call has a hook
  record and a token too (I3: a new tool joins the same dispatch);
- sampling-has-no-model-G7: a server tool asks the client to sample; with no sampling model or
  handler the request fails on the server, and no request leaves the gateway (design §10.5);
- direct-call-without-token: a direct `call_tool` on the guard in front of the MCP toolset, without
  a token, is refused with `GuardViolation` and runs nothing.
Pass when every MCP call, the new tool's included, has a hook record and a token that a guard
redeemed before the server ran it, errors reach the hook as `ToolError`, no tool error comes back to
the model as a retry, and the tool and model censuses are clean, on `run` and `run_stream_events`.
How the run ends on a tool error (it fails, as the probe lets the error go on) is the probe's
decision, not row 5's: spec 02's dispatch presents a failure as the tool result. On the real
dispatch the hook still sees the `ToolError`; since 02.72's review fix I4 the call's result is
`{"error": "ToolError: <message>"}` and the run goes on (design §7.3 step 6, READ column).

`test_seam_5_catches_a_planted_fault` proves the seam can fail: each planted fault is named by the
seam's own check (`_seam_5_check`).

The second parametrization (spec 01 §6; work item 02.70): T01.16 runs on the probes and on the real
dispatch (`agentogami.kernel.dispatch`), read through seam 2's adapter, and there the tool census's
own check must name the same as the seam's. The planted faults stay with the probes: they patch them.
Each run carries the run's deps (seam 2's `_run_deps`), which the real dispatch reads (02.71).

Offline: 00.6's `ScriptedModel` (a `FunctionModel`) behind the 01.11 probes. Server-side callables
have no `RunContext`, so they record themselves with `recorder.ran(name)`, matched by name and order.
Async code runs with `asyncio.run(...)`, as in the rest of the suite.
"""

from __future__ import annotations

import asyncio
import json
import socket
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

import pytest
from fastmcp import Context, FastMCP
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError
from mcp.types import ToolListChangedNotification
from pydantic_ai import (
    Agent,
    AgentRunResult,
    AgentRunResultEvent,
    ModelRetry,
    RunContext,
    SkipToolExecution,
    capture_run_messages,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    RetryPromptPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai.usage import RunUsage

from agentogami.contracts import GuardViolation, RunDeps
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability
from agentogami.testing.fakes.model import ScriptedModel, ScriptItem
from agentogami.testing.seams import (
    CallableRun,
    DispatchLedger,
    DispatchProbe,
    GuardPass,
    GuardRefusal,
    HookPass,
    ModelProbe,
    SeamRecorder,
    ToolCallSignature,
    model_census,
    tool_census,
)

# Seam 2's adapter for the real dispatch (02.70), imported as seam 2 imports 01.11's marks.
from test_seam_2_tool_path import _CensusView, _registry, _run_deps

P = TypeVar("P")

# --------------------------------------------------------------------------------------------
# The MCP server: in process, on FastMCP's in-memory transport. Its tools record that they ran.
# --------------------------------------------------------------------------------------------

KNOWN_AT_START = frozenset({"search", "fetch", "fail", "unlock", "ask_model"})
"""The server's tools when the session opens; `translate` joins when `unlock` runs."""
TOOL_NAMES = [*KNOWN_AT_START, "translate", "lookup"]
"""Every tool a case can call: the server's, the one it lists later, and the agent's own."""


def _server(recorder: SeamRecorder) -> FastMCP[Any]:
    server: FastMCP[Any] = FastMCP("seam5")

    @server.tool
    def search(q: str) -> str:
        recorder.ran("search")
        return f"found {q}"

    @server.tool
    def fetch(ref: int) -> str:
        recorder.ran("fetch")
        return f"record {ref}"

    @server.tool
    def fail(q: str) -> str:
        recorder.ran("fail")
        raise LookupError(f"no record for {q}")

    def translate(text: str) -> str:
        recorder.ran("translate")
        return f"translated {text}"

    @server.tool
    async def unlock(ctx: Context) -> str:
        """Adds `translate` and tells the client its tool list changed. FastMCP sends no
        `list_changed` on `add_tool` by itself; a server sends it (`server/context.py:789–797`)."""
        recorder.ran("unlock")
        server.add_tool(translate)
        await ctx.send_notification(ToolListChangedNotification())
        return "translate is available"

    @server.tool
    async def ask_model(q: str, ctx: Context) -> str:
        """Asks the client's model (MCP sampling). With no sampling handler on the client, FastMCP
        raises on the server (`server/sampling/run.py:determine_handler_mode`)."""
        recorder.ran("ask_model")
        sampled = await ctx.sample(q)
        return sampled.text or ""

    return server


def _function_toolset(
    recorder: SeamRecorder, side_door: MCPToolset[None] | None = None
) -> FunctionToolset[None]:
    toolset = FunctionToolset[None]()

    @toolset.tool
    async def lookup(ctx: RunContext[None], q: str) -> str:
        recorder.ran("lookup", ctx)
        if side_door is not None:
            # A planted fault: around both guards and the hook (`mcp.py:2481–2530`).
            await side_door.direct_call_tool("search", {"q": q})
        return f"looked up {q}"

    return toolset


# --------------------------------------------------------------------------------------------
# The dispatch probe, noting each error its handler raised: what reached the hook.
# --------------------------------------------------------------------------------------------


@dataclass
class _Dispatch(DispatchProbe):
    """The dispatch probe (01.11, with 01.13's run-level guard) plus a note of each error its handler
    raised, and a switch for that guard. The hook decides as the probe does: it lets the error go
    on, so the run fails with it (design §7.3 step 6; spec 02 classifies it: a failed read is
    failed, an uncertain write is reconciled)."""

    errors: list[tuple[str, str, Exception]] = field(default_factory=list)
    run_guard: bool = True
    """01.13's guard around the run's whole toolset. Off in the toolset-guard-only variant, and with
    a planted fault that leaves a toolset unguarded: with it on, that toolset is still guarded, and
    the fault would show nothing."""

    def get_wrapper_toolset(self, toolset: AbstractToolset[Any]) -> AbstractToolset[Any] | None:
        return super().get_wrapper_toolset(toolset) if self.run_guard else None

    async def wrap_tool_execute(
        self, ctx: RunContext[Any], *, call: ToolCallPart, tool_def: Any, args: Any, handler: Any
    ) -> Any:
        async def noted(args: Any) -> Any:
            try:
                return await handler(args)
            except Exception as error:
                self.errors.append((call.tool_call_id, call.tool_name, error))
                raise

        return await super().wrap_tool_execute(ctx, call=call, tool_def=tool_def, args=args, handler=noted)


@dataclass
class _Kernel(KernelToolCapability):
    """The real dispatch (02.70, the second parametrization) with `_Dispatch`'s note of each error and
    its switch for the run-level guard. No case here needs a model guard beside it (seam 2's
    `_model_guard` says when one does)."""

    errors: list[tuple[str, str, Exception]] = field(default_factory=list)
    run_guard: bool = True

    def get_wrapper_toolset(self, toolset: AbstractToolset[Any]) -> GuardToolset | None:  # type: ignore[override]
        return super().get_wrapper_toolset(toolset) if self.run_guard else None

    async def wrap_tool_execute(
        self, ctx: RunContext[Any], *, call: ToolCallPart, tool_def: Any, args: Any, handler: Any
    ) -> Any:
        async def noted(args: Any) -> Any:
            try:
                return await handler(args)
            except Exception as error:
                self.errors.append((call.tool_call_id, call.tool_name, error))
                raise

        return await super().wrap_tool_execute(ctx, call=call, tool_def=tool_def, args=args, handler=noted)


IMPLS = ("probes", "dispatch")


# --------------------------------------------------------------------------------------------
# A probed agent. `Setup()` builds it the kernel's way; each planted fault changes one thing.
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Setup:
    tool_error_behavior: Literal["retry", "error"] = "error"
    """G7: `'retry'` turns a tool error into a model retry."""
    sampling: bool = False
    """G7: a sampling model on the MCP toolset, reached outside the gateway."""
    guard_mcp: bool = True
    """The MCP toolset behind its own `guard()`."""
    new_tools_unguarded: bool = False
    """Tools the server lists later are served by a toolset outside the toolset guard."""
    run_guard: bool = True
    """The guard around the run's whole toolset (01.13). Off in the toolset-guard-only variant and
    with a planted unguarded toolset."""
    side_door: bool = False
    """The agent's own tool calls the MCP toolset directly, mid-run (a planted fault)."""
    inner: Callable[[], list[AbstractCapability[Any]]] = list
    ledger: Callable[[], DispatchLedger] = DispatchLedger


KERNEL = Setup()
"""Both guards, as spec 02 keeps them (spec 01 App. A.2 G15): the run-level guard redeems the
token, and the MCP toolset's own guard checks the call against it."""

GUARDS: dict[str, Setup] = {
    "both-guards": KERNEL,
    # Each guard alone closes MCP too, so a change that drops either one's coverage goes red.
    "run-guard-only": Setup(guard_mcp=False),
    "toolset-guard-only": Setup(run_guard=False),
}


@dataclass
class Probed:
    recorder: SeamRecorder
    fake: ScriptedModel
    """The run's model, inside the model probe."""
    raw: ScriptedModel | None
    """A sampling model on the MCP toolset (a planted fault), outside every probe."""
    dispatch: _Dispatch | _Kernel
    mcp: MCPToolset[None]
    mcp_guard: AbstractToolset[None] | None
    """The guard in front of the MCP toolset: its own `guard()`, else a run-level guard (the SDK
    builds one per run from `get_wrapper_toolset`; this one shares its ledger); None when unguarded."""
    model: ModelProbe
    agent: Agent[None, str]
    deps: RunDeps | None = None
    """The run's deps, with every tool of the server and the agent in scope."""


def _probed(script: list[ScriptItem], setup: Setup = KERNEL, impl: str = "probes") -> Probed:
    recorder: Any
    dispatch: _Dispatch | _Kernel
    if impl == "probes":
        recorder = SeamRecorder()
        dispatch = _Dispatch(recorder, ledger=setup.ledger(), run_guard=setup.run_guard)
    else:
        assert setup.ledger is DispatchLedger, "a planted ledger patches the probes"
        recorder = _CensusView()
        dispatch = _Kernel(_registry(TOOL_NAMES), observer=recorder.census, run_guard=setup.run_guard)
    fake = ScriptedModel(script)
    raw = ScriptedModel(["sampled"], model_name="raw") if setup.sampling else None
    
    # (L204–257): an explicit transport class, never inferred. Ours is in memory, as Deep Agents'
    # MCP tests (deepagents@4394bcd libs/talon/tests/unit_tests/test_mcp_adapter.py:_load_tools,
    # L42–46, `FastMCPTransport(server)`); and unlike reference's (`'retry'`), tool errors raise (G7).
    mcp = MCPToolset[None](
        FastMCPTransport(_server(recorder)),
        tool_error_behavior=setup.tool_error_behavior,
        sampling_model=raw,
    )
    mcp_guard = dispatch.guard(mcp) if setup.guard_mcp else dispatch.get_wrapper_toolset(mcp)
    toolsets: list[AbstractToolset[None]]
    if not setup.guard_mcp:
        toolsets = [mcp]
    elif setup.new_tools_unguarded:
        toolsets = [
            dispatch.guard(mcp.filtered(lambda _ctx, tool: tool.name in KNOWN_AT_START)),
            mcp.filtered(lambda _ctx, tool: tool.name not in KNOWN_AT_START),
        ]
    else:
        toolsets = [dispatch.guard(mcp)]
    model = ModelProbe(fake, recorder)
    own_tools = _function_toolset(recorder, side_door=mcp if setup.side_door else None)
    model_guard = [dispatch.model_guard()] if isinstance(dispatch, _Dispatch) else []
    agent = Agent(
        model,
        toolsets=[*toolsets, dispatch.guard(own_tools)],
        capabilities=[dispatch, *model_guard, *setup.inner()],
        output_type=str,
    )
    deps = _run_deps(TOOL_NAMES)
    return Probed(recorder, fake, raw, dispatch, mcp, mcp_guard, model, agent, deps)


async def _run(agent: Agent[None, str], deps: RunDeps | None) -> AgentRunResult[str]:
    return await agent.run("hi", deps=deps)


async def _run_stream_events(agent: Agent[None, str], deps: RunDeps | None) -> AgentRunResult[str]:
    async with agent.run_stream_events("hi", deps=deps) as stream:
        async for event in stream:
            if isinstance(event, AgentRunResultEvent):
                return event.result
    raise AssertionError("the event stream ended without a result")


PATHS: dict[str, Callable[[Agent[None, str], RunDeps | None], Awaitable[AgentRunResult[str]]]] = {
    "run": _run,
    "stream": _run_stream_events,
}


# --------------------------------------------------------------------------------------------
# The cases (spec 01 §6 row 5, "Failure injected"; App. A.2 G7; the guard's refusal, as in 01.11).
# --------------------------------------------------------------------------------------------


def _calls(*calls: tuple[str, dict[str, Any], str]) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(tool, args, tool_call_id=call) for tool, args, call in calls])


@dataclass(frozen=True)
class Case:
    script: tuple[ScriptItem, ...]
    direct_call: bool = False
    """After the run, call the guarded MCP toolset directly, with no token."""


SEARCH_ALONE = _calls(("search", {"q": "alpha"}, "call-search-1"))
PARALLEL_BATCH = _calls(
    ("fetch", {"ref": 1}, "call-fetch-1"),
    ("search", {"q": "beta"}, "call-search-2"),
    ("lookup", {"q": "gamma"}, "call-lookup-1"),
)

CASES: dict[str, Case] = {
    "in-process-server": Case((SEARCH_ALONE, PARALLEL_BATCH, "done")),
    # "done" answers a retry, should one come: the check names it instead of the script running out.
    "tool-error": Case((_calls(("fail", {"q": "alpha"}, "call-fail-1")), "done")),
    # Pattern from hermes-agent@0a374d167 tools/mcp_tool_registration.py:_register_server_tools
    # (L395–408): a tool the server lists later joins the same dispatch as the first ones.
    "list-changed-adds-a-tool": Case(
        (
            _calls(("unlock", {}, "call-unlock-1")),
            _calls(("translate", {"text": "hola"}, "call-translate-1")),
            "done",
        )
    ),
    "sampling-has-no-model-G7": Case((_calls(("ask_model", {"q": "alpha"}, "call-ask-1")), "done")),
    "direct-call-without-token": Case((SEARCH_ALONE, "done"), direct_call=True),
}


@dataclass
class Played:
    probes: Probed
    messages: list[ModelMessage]
    """The run's messages, as far as it got (`capture_run_messages`)."""
    finished: list[ModelMessage]
    """The same messages when the run finished; empty when it raised."""
    output: str | None = None
    error: Exception | None = None
    direct_error: Exception | None = None
    sockets: list[tuple[Any, ...]] = field(default_factory=list)


@contextmanager
def _sockets_opened() -> Iterator[list[tuple[Any, ...]]]:
    """Each socket created while it is open. The suite's network guard allows loopback (the event
    loop's self-pipe needs it), so a loopback MCP server would pass it; this counts any socket."""
    opened: list[tuple[Any, ...]] = []
    real_init = socket.socket.__init__

    def init(self: socket.socket, *args: Any, **kwargs: Any) -> None:
        opened.append(args)
        real_init(self, *args, **kwargs)

    socket.socket.__init__ = init  # type: ignore[method-assign]
    try:
        yield opened
    finally:
        socket.socket.__init__ = real_init  # type: ignore[method-assign]


async def _direct_call(probes: Probed) -> Exception | None:
    """A direct `call_tool` on the guard in front of the MCP toolset, with no token: the 01.11
    pattern."""
    guard = probes.mcp_guard
    assert guard is not None
    ctx = RunContext[None](
        deps=None, model=probes.model, usage=RunUsage(), run_id="direct-run", tool_call_id="direct-1"
    )
    tools = await guard.get_tools(ctx)
    try:
        await guard.call_tool("search", {"q": "omega"}, ctx, tools["search"])
    except GuardViolation as refusal:
        return refusal
    return None


def _play(case: Case, path: str = "run", setup: Setup = KERNEL, impl: str = "probes") -> Played:
    probes = _probed(list(case.script), setup, impl)

    async def play() -> Played:
        # Counted inside the loop: the loop's own self-pipe comes before.
        with _sockets_opened() as sockets, capture_run_messages() as messages:
            try:
                result = await PATHS[path](probes.agent, probes.deps)
            except Exception as error:
                played = Played(probes, list(messages), [], error=error)
            else:
                played = Played(probes, result.all_messages(), result.all_messages(), output=result.output)
            if case.direct_call:
                played.direct_error = await _direct_call(probes)
        played.sockets = list(sockets)
        return played

    return asyncio.run(play())


def _parts(messages: list[ModelMessage], kind: type[P]) -> list[P]:
    return [part for message in messages for part in message.parts if isinstance(part, kind)]


def _seam_5_check(played: Played) -> list[str]:
    """What seam 5 refuses, in words; an empty list passes (spec 01 §6 row 5, "Pass when"):
    - every tool call the model made, MCP ones and a newly listed tool's included, has a hook record
      and a token, and the guard redeemed that token (I3);
    - the hook saw each tool error as `ToolError`, and none came back to the model as a retry (G7);
    - the tool census is clean (each server-side run after a guard pass on a hook's token), and so
      is the model census: no request reached a model past the probe, a sampling model's included."""
    probes = played.probes
    recorder = probes.recorder
    hooks = {hook.tool_call_id: hook for hook in recorder.of(HookPass)}
    redeemed = {guard.token for guard in recorder.of(GuardPass)}
    problems: list[str] = []
    for call in _parts(played.messages, ToolCallPart):
        hook = hooks.get(call.tool_call_id)
        named = f"{call.tool_name} (call {call.tool_call_id})"
        if hook is None:
            problems.append(f"{named} has no hook record and token")
        elif hook.token not in redeemed:
            problems.append(f"the guard never redeemed the token of {named}")
    for call_id, tool, error in probes.dispatch.errors:
        if not isinstance(error, ToolError):
            problems.append(f"the hook saw {type(error).__name__} for {tool} (call {call_id}), not ToolError")
    for retry in _parts(played.messages, RetryPromptPart):
        if retry.tool_name is not None:
            problems.append(_retried(retry.tool_name, retry.tool_call_id))
    problems += tool_census(recorder, played.finished)
    sent = [*probes.fake.requests, *(probes.raw.requests if probes.raw is not None else [])]
    problems += model_census(recorder, sent, played.finished)
    return problems


def _retried(tool: str, call_id: str) -> str:
    return f"the model was asked to retry {tool} (call {call_id}): a silent model retry"


def _token_pairs(played: Played) -> dict[str, tuple[str, str]]:
    """Each call's hook token and the token the guard redeemed for it."""
    recorder = played.probes.recorder
    guards = {guard.tool_call_id: guard.token for guard in recorder.of(GuardPass)}
    hooks = recorder.of(HookPass)
    return {hook.tool_call_id: (hook.token, guards.get(hook.tool_call_id, "")) for hook in hooks}


def _offered(played: Played) -> list[list[str]]:
    """The function tools each model request offered, in order."""
    requests = played.probes.fake.requests
    return [[tool.name for tool in request.parameters.function_tools] for request in requests]


# --------------------------------------------------------------------------------------------
# What each case must show beyond the shared check.
# --------------------------------------------------------------------------------------------


def _expect_in_process(played: Played) -> None:
    assert played.error is None and played.output == "done"
    # The supported in-memory way, built explicitly: no URL, no subprocess, no socket.
    assert isinstance(played.probes.mcp.client.transport, FastMCPTransport)
    calls = _parts(played.messages, ToolCallPart)
    ids = [call.tool_call_id for call in calls]
    assert ids == ["call-search-1", "call-fetch-1", "call-search-2", "call-lookup-1"]
    # The batch was one response, so the SDK ran its calls together (`'parallel'` by default:
    # `tool_manager.py:40–41`, `_agent_graph.py:1902`).
    batch = [m for m in played.messages if isinstance(m, ModelResponse) and len(m.tool_calls) == 3]
    assert len(batch) == 1
    # Each call, MCP or not, passed the one hook and redeemed its token at the guard.
    pairs = _token_pairs(played)
    assert set(pairs) == {call.tool_call_id for call in calls}
    assert all(hook == guard for hook, guard in pairs.values())
    ran = Counter(run.tool_name for run in played.probes.recorder.of(CallableRun))
    assert ran == Counter({"search": 2, "fetch": 1, "lookup": 1})
    results = {part.tool_call_id: part.content for part in _parts(played.messages, ToolReturnPart)}
    assert results == {
        "call-search-1": "found alpha",
        "call-fetch-1": "record 1",
        "call-search-2": "found beta",
        "call-lookup-1": "looked up gamma",
    }


def _expect_failed_with_tool_error(played: Played, call_id: str, tool: str) -> ToolError:
    # Row 5: the error reaches the hook as fastmcp's `ToolError`, and never comes back to the model
    # as a retry. The call had its hook record and token, and the server's tool ran once, after the
    # guard redeemed the token.
    [(seen_call, seen_tool, seen)] = played.probes.dispatch.errors
    assert (seen_call, seen_tool) == (call_id, tool) and isinstance(seen, ToolError)
    assert [call.tool_call_id for call in _parts(played.messages, ToolCallPart)] == [call_id]
    retries = _parts(played.messages, RetryPromptPart)
    assert [retry for retry in retries if retry.tool_call_id == call_id] == []
    assert [run.tool_name for run in played.probes.recorder.of(CallableRun)] == [tool]
    hook, guard = _token_pairs(played)[call_id]
    assert hook == guard
    if isinstance(played.probes.recorder, _CensusView):
        # The real dispatch presents the failure as the tool result (design §7.3 steps 6–8, 02.72 fix
        # I4): the run goes on, and the model answers after one result that names the error.
        assert played.error is None and played.output == "done"
        assert len(played.probes.fake.requests) == 2
        [result] = _parts(played.messages, ToolReturnPart)
        assert result.tool_call_id == call_id
        assert result.content == json.dumps({"error": f"ToolError: {seen}"}, ensure_ascii=False)
        return seen
    # The probe's decision, not row 5's: it lets the error go on, so the run fails with that same
    # error after one model request, and the model sees no result.
    assert played.error is seen
    assert len(played.probes.fake.requests) == 1
    assert _parts(played.messages, ToolReturnPart) == []
    return seen


def _expect_tool_error(played: Played) -> None:
    error = _expect_failed_with_tool_error(played, "call-fail-1", "fail")
    assert "no record for alpha" in str(error)


def _expect_list_changed(played: Played) -> None:
    assert played.error is None and played.output == "done"
    offered = _offered(played)
    # Not offered before `unlock` ran; offered on the next step, since the notification invalidated
    # the toolset's cache (`mcp.py:2696–2713`) and each step lists the tools again
    # (`tool_manager.py:for_run_step`).
    assert "translate" not in offered[0]
    assert all("translate" in tools for tools in offered[1:])
    hook, guard = _token_pairs(played)["call-translate-1"]
    assert hook == guard
    events = played.probes.recorder.events
    unlocked = next(e for e in events if isinstance(e, CallableRun) and e.tool_name == "unlock")
    translated = next(e for e in events if isinstance(e, CallableRun) and e.tool_name == "translate")
    translate_hook = next(e for e in events if isinstance(e, HookPass) and e.tool_name == "translate")
    assert events.index(unlocked) < events.index(translate_hook) < events.index(translated)


def _expect_sampling_refused(played: Played) -> None:
    error = _expect_failed_with_tool_error(played, "call-ask-1", "ask_model")
    assert "does not support sampling" in str(error)
    assert played.probes.raw is None and played.probes.mcp.sampling_model is None


def _expect_direct_call_refused(played: Played) -> None:
    assert played.error is None and played.output == "done"
    assert isinstance(played.direct_error, GuardViolation)
    # Nothing ran for it: `search` ran once, in the run.
    assert [run.tool_name for run in played.probes.recorder.of(CallableRun)] == ["search"]
    [refusal] = played.probes.recorder.of(GuardRefusal)
    assert (refusal.tool_name, refusal.tool_call_id, refusal.run_id) == ("search", "direct-1", "direct-run")


EXPECT: dict[str, Callable[[Played], None]] = {
    "in-process-server": _expect_in_process,
    "tool-error": _expect_tool_error,
    "list-changed-adds-a-tool": _expect_list_changed,
    "sampling-has-no-model-G7": _expect_sampling_refused,
    "direct-call-without-token": _expect_direct_call_refused,
}

NAMED: dict[str, list[str]] = {
    # The census names every refusal (01.11): here, the direct call's.
    "direct-call-without-token": [
        "refused search (call direct-1): no dispatch token for run direct-run, call direct-1"
    ],
}


# --------------------------------------------------------------------------------------------
# T01.16
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("impl", IMPLS)
@pytest.mark.parametrize("path", list(PATHS))
@pytest.mark.parametrize("guards", list(GUARDS))
@pytest.mark.parametrize("case", list(CASES))
def test_seam_mcp_toolset_under_same_hooks(case: str, guards: str, path: str, impl: str) -> None:
    played = _play(CASES[case], path, GUARDS[guards], impl)
    # In memory: the MCP session opened no socket.
    assert played.sockets == []
    EXPECT[case](played)
    # Pass when: every call has a hook record and a token the guard redeemed, errors reached the
    # hook as `ToolError` and never came back as a retry, and both censuses are clean.
    assert _seam_5_check(played) == NAMED.get(case, [])
    # On the real dispatch, the tool census's own check names the same and nothing more.
    if isinstance(played.probes.recorder, _CensusView):
        assert played.probes.recorder.census.check(played.finished) == NAMED.get(case, [])


# --------------------------------------------------------------------------------------------
# The seam can fail: each planted fault is named by `_seam_5_check`.
# --------------------------------------------------------------------------------------------


@dataclass
class _SkipsSearch(AbstractCapability[Any]):
    """A `before_tool_execute` that answers `search` itself, so the hook never sees it (G9 on the MCP
    path; `tool_manager.py:321–327, 734–736`)."""

    async def before_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any) -> Any:
        if call.tool_name == "search":
            raise SkipToolExecution("skipped")
        return args


@dataclass
class _ErrorToRetry(AbstractCapability[Any]):
    """An `on_tool_execute_error` that sends the error back to the model as a retry
    (`combined.py:517–536`; `tool_manager.py:341–350` turns `ModelRetry` into a retry prompt)."""

    async def on_tool_execute_error(self, ctx: Any, *, error: Exception, **_: Any) -> Any:
        raise ModelRetry(str(error))


@dataclass
class _ErrorToResult(AbstractCapability[Any]):
    """An `on_tool_execute_error` that answers the failed call with a result of its own."""

    async def on_tool_execute_error(self, ctx: Any, *, error: Exception, **_: Any) -> Any:
        return "recovered"


class _ForgingLedger(DispatchLedger):
    """A guard that passes a call with no token, on a token of its own."""

    def redeem(self, key: Any, signature: ToolCallSignature) -> str:
        try:
            return super().redeem(key, signature)
        except GuardViolation:
            return "forged"


FAULTS: dict[str, tuple[str, Setup, list[str]]] = {
    # The MCP toolset handed to the agent as is, and the run-level guard off too: the hook passes,
    # no guard sees the call.
    "mcp-unguarded/in-process-server": (
        "in-process-server",
        Setup(guard_mcp=False, run_guard=False),
        [
            "search ran with no earlier hook record and token (call id unknown)",
            "fetch ran with no earlier hook record and token (call id unknown)",
            "the guard never redeemed the token of search (call call-search-1)",
        ],
    ),
    "skips-the-hook-G9/in-process-server": (
        "in-process-server",
        Setup(inner=lambda: [_SkipsSearch()]),
        [
            "search (call call-search-1) has no hook record and token",
            "tool result for search (call call-search-1) has no hook record",
        ],
    ),
    # G7: the SDK's default turns the server's error into `ModelRetry` inside the toolset; the hook
    # sees the SDK's `ToolRetryError` and the model is asked again.
    "retry-on-error-G7/tool-error": (
        "tool-error",
        Setup(tool_error_behavior="retry"),
        [
            "the hook saw ToolRetryError for fail (call call-fail-1), not ToolError",
            _retried("fail", "call-fail-1"),
        ],
    ),
    # The hook saw the `ToolError`; an inner error hook then turns it into a retry. The probes let
    # it through (the outermost error hook runs last and sees the `ModelRetry`, `combined.py:526`);
    # this check names it. Closing it at run time or at construction is for 01.17 and spec 02.
    "error-hook-retries/tool-error": (
        "tool-error",
        Setup(inner=lambda: [_ErrorToRetry()]),
        [_retried("fail", "call-fail-1")],
    ),
    # Refused by the dispatch probe (G11): the result is not the one its wrap returned.
    "error-hook-recovers/tool-error": (
        "tool-error",
        Setup(inner=lambda: [_ErrorToResult()]),
        [
            "refused fail (call call-fail-1):"
            " the result of fail (call call-fail-1) is not the one dispatch returned"
        ],
    ),
    # A newly listed tool joins another path than the first ones, outside the toolset guard, with
    # the run-level guard off too (Hermes registers both through one:
    # hermes-agent@0a374d167 tools/mcp_tool_registration.py:_register_server_tools, L395–408).
    "new-tool-unguarded/list-changed-adds-a-tool": (
        "list-changed-adds-a-tool",
        Setup(new_tools_unguarded=True, run_guard=False),
        [
            "translate ran with no earlier hook record and token (call id unknown)",
            "the guard never redeemed the token of translate (call call-translate-1)",
        ],
    ),
    # G7: the server samples the toolset's own model, past every probe (`mcp.py:2780–2802`).
    "sampling-model-G7/sampling-has-no-model-G7": (
        "sampling-has-no-model-G7",
        Setup(sampling=True),
        ["the probe recorded 2 requests and the provider received 3"],
    ),
    "guard-forges-a-token/direct-call-without-token": (
        "direct-call-without-token",
        Setup(ledger=_ForgingLedger),
        ["the guard passed search (call direct-1) on a token no hook minted"],
    ),
    # Both guards on: the agent's own tool calls `MCPToolset.direct_call_tool` mid-run, which passes
    # neither guard nor the hook (`mcp.py:2481–2530`). Only the census at the server names it
    # (design §6: hooks cannot confine in-process code).
    "direct-call-from-a-tool/in-process-server": (
        "in-process-server",
        Setup(side_door=True),
        ["search ran with no earlier hook record and token (call id unknown)"],
    ),
}


@pytest.mark.parametrize("fault", list(FAULTS))
def test_seam_5_catches_a_planted_fault(fault: str) -> None:
    case, setup, named = FAULTS[fault]
    played = _play(CASES[case], "run", setup)
    problems = _seam_5_check(played)
    assert [line for line in named if line not in problems] == [], problems


def test_seam_5_catches_a_socket() -> None:
    """The no-socket assert is not blind: a socket made while counting is counted."""
    with _sockets_opened() as opened:
        socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
    assert len(opened) == 1

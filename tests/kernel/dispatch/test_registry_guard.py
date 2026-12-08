"""T02.70: dispatch's registry, kernel tool capability and guard toolset (work item 02.70; spec 02
dispatch-policy §5 row 02.70, §6 T02.70; design §4.6 L361–362, §7.3 steps 1 and 6, §7.6, I3).

- The registry: registration needs a `ToolSpec`, a duplicate name raises, an unknown name resolves
  to None (no case-fold repair).
- `test_tool_without_toolspec_denied`: a tool a toolset offers but the registry does not know runs
  nothing; the model gets a plain denial as the call's result.
- `test_guard_fails_closed_without_token`: a direct `call_tool` on the guard with no token, with
  the token of another call, or with other arguments raises `GuardViolation` and runs nothing.
- `test_token_single_use`: a redeemed token admits no second callable run, through either guard.
- The F3 closure: a callable that reaches a guard of the same capability with its own context,
  tool and arguments runs nothing more, with or without a guard of the run in between.
- G10 and G11 on the real capability; the guard refuses another tool's object; the composition
  check; the census (its early-stub rule, denials, and a planted unguarded toolset).
- The 02.70 review: a refused run starts no further call of a sequential batch; a mismatch spends
  the token, a token dies with its hook, and a loan dies with its call; the ledger keeps a refusal
  as its class and message only, and `after_run` drops what it kept for the run before its check;
  the census matches a tool result to a record of its own run.

Offline: 00.6's scripted model. Async code runs with `asyncio.run(...)`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import gc
import weakref
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, AgentRunResult, ModelRetry, RunContext, Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.toolsets import AbstractToolset, CombinedToolset, FunctionToolset, ToolsetTool, WrapperToolset

from agentogami.contracts import (
    ApprovalNever,
    EffectClass,
    GuardViolation,
    Limits,
    Principal,
    RunDeps,
    RunIdentity,
    RunScope,
    ToolSpec,
)
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability, ToolRegistry, prepare
from agentogami.kernel.dispatch.ledger import Kept, TokenBinding, TokenLedger, response_json, result_json
from agentogami.testing.census import EARLY_STUB, Denied, Minted, Ran, Redeemed, Refused, ToolCensus
from agentogami.testing.fakes.model import ScriptedModel
from agentogami.testing.seams.construction import check_composition

DENIAL = '{"error": "Unknown tool: delete_all"}'

# --------------------------------------------------------------------------------------------
# The set-up: an agent built as compose will build it (spec 02 compose-context row 02.90): the
# kernel tool capability first, the toolset compose builds behind `kernel.guard(...)`, and
# `end_strategy='early'`. `unguarded` adds a toolset without its own guard (a capability's or the
# agent's function tools): only the run-level guard covers it.
# --------------------------------------------------------------------------------------------


class _Query(BaseModel):
    q: str


def _spec(name: str) -> ToolSpec:
    return ToolSpec(
        name=name, version="1", input_model=_Query, effect=EffectClass.READ, scopes=[], approval=ApprovalNever()
    )


class _Stop:
    """A `StopSignal` nothing sets here."""

    def is_set(self) -> bool:
        return False

    def reason(self) -> str | None:
        return None

    def set(self, reason: str) -> None:
        raise AssertionError("no stop in these runs")


def _identity() -> RunIdentity:
    principal = Principal(client_id="acme", tenant_id="acme", subject_id="user-1", kind="user", scopes=set())
    return RunIdentity(
        principal=principal, acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1",
        root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=0,
    )


def _run_deps(tools: Sequence[str]) -> RunDeps:
    """The run's deps, as runtime builds them (02.71 reads them): every tool of the kit in scope."""
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=0)
    deadline = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
    scope = RunScope(allowed_tools=set(tools), limits=limits, depth=0, deadline=deadline)
    return RunDeps(identity=_identity(), scope=scope, stop=_Stop())


Body = Callable[[RunContext[None], str], Awaitable[Any]]


def _tool(census: ToolCensus, name: str, body: Body | None = None, *, sequential: bool = False) -> Tool[None]:
    """A tool whose callable reports its run to the census, at the connector boundary."""

    async def run(ctx: RunContext[None], q: str) -> Any:
        census.ran(name, ctx)
        return await body(ctx, q) if body is not None else f"{name} found {q}"

    return Tool(run, name=name, sequential=sequential)


def _tool_returns(messages: Sequence[ModelMessage]) -> list[ToolReturnPart]:
    return [
        part
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]


def _calling(*names: str) -> Callable[[list[ModelMessage], AgentInfo], ModelResponse | str]:
    """Calls the named tools in one response, then answers with what came back."""

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse | str:
        answered = [
            part
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, (ToolReturnPart, RetryPromptPart))
        ]
        if answered:
            return "answer: " + ", ".join(str(part.content) for part in answered if isinstance(part, ToolReturnPart))
        return ModelResponse(parts=[ToolCallPart(name, {"q": "x"}) for name in names])

    return respond


@dataclass
class Kit:
    """What a test reaches: set before the run, so a callable can reach its guard when it runs."""

    census: ToolCensus
    kernel: KernelToolCapability
    guard: GuardToolset = field(init=False)
    unguarded: FunctionToolset[None] = field(init=False)
    fake: ScriptedModel = field(init=False)
    agent: Agent[None, Any] = field(init=False)
    deps: RunDeps = field(init=False)
    contexts: list[RunContext[None]] = field(default_factory=list)

    def run(self) -> AgentRunResult[Any]:
        return asyncio.run(asyncio.wait_for(self.agent.run("hi", deps=self.deps), timeout=10))


def _kit(
    guarded: Callable[[Kit], list[Tool[None]]],
    *,
    unguarded: Callable[[Kit], list[Tool[None]]] | None = None,
    registered: Sequence[str] | None = None,
    script: Callable[[list[ModelMessage], AgentInfo], ModelResponse | str] | None = None,
    inner: Sequence[AbstractCapability[Any]] = (),
    output_type: Any = str,
) -> Kit:
    """`guarded` and `unguarded` get the kit, so a callable can reach its guard; every tool is
    registered unless `registered` names the ones that are."""
    census = ToolCensus()
    registry = ToolRegistry()
    kernel = KernelToolCapability(registry, observer=census)
    kit = Kit(census, kernel)
    tools = guarded(kit)
    others = unguarded(kit) if unguarded is not None else []
    for tool in [*tools, *others]:
        if registered is None or tool.name in registered:
            registry.register(_spec(tool.name), tool.function)
    kit.deps = _run_deps([tool.name for tool in [*tools, *others]])
    kit.guard = kernel.guard(FunctionToolset(tools))
    kit.unguarded = FunctionToolset(others)
    kit.fake = ScriptedModel(script or _calling(*(tool.name for tool in [*tools, *others])))
    kit.agent = Agent(
        kit.fake,
        toolsets=[kit.guard, *([kit.unguarded] if others else [])],
        capabilities=[kernel, *inner],
        output_type=output_type,
        end_strategy="early",
    )
    return kit


def _lookup(kit: Kit) -> list[Tool[None]]:
    return [_tool(kit.census, "lookup")]


def _refusal_line(census: ToolCensus) -> list[str]:
    [refusal] = census.of(Refused)
    return [f"refused {refusal.tool_name} (call {refusal.tool_call_id}): {refusal.reason}"]


# --------------------------------------------------------------------------------------------
# The registry (Hermes tools/registry.py:ToolRegistry, adapted: a ToolSpec, and a duplicate raises).
# --------------------------------------------------------------------------------------------


async def _noop(ctx: RunContext[None], q: str) -> str:
    return q


def test_registry_resolves_a_spec_and_refuses_a_duplicate() -> None:
    registry = ToolRegistry()
    spec = _spec("lookup")
    registry.register(spec, _noop)
    assert registry.resolve("lookup") is spec
    assert registry.resolve("unknown") is None
    assert registry.resolve("Lookup") is None, "no case-fold repair: a near miss is unknown, so denied"
    with pytest.raises(ValueError, match="duplicate tool name: 'lookup'"):
        registry.register(_spec("lookup"), _noop)
    assert registry.resolve("lookup") is spec, "the first registration stands"
    with pytest.raises(TypeError, match="ToolSpec"):
        registry.register({"name": "other"}, _noop)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="callable"):
        registry.register(_spec("other"), "not a function")  # type: ignore[arg-type]
    assert registry.resolve("other") is None


# --------------------------------------------------------------------------------------------
# T02.70.
# --------------------------------------------------------------------------------------------


def test_tool_without_toolspec_denied() -> None:
    """`delete_all` is offered by the guarded toolset but has no ToolSpec: dispatch mints no token,
    nothing runs, and the model gets Hermes's unknown-tool error as the call's result, with no
    policy internals (design §7.6). `lookup`, beside it in the same response, runs governed."""
    kit = _kit(lambda kit: [_tool(kit.census, "lookup"), _tool(kit.census, "delete_all")], registered=["lookup"])
    result = kit.run()
    census = kit.census
    assert result.output == f"answer: lookup found x, {DENIAL}"
    assert [run.tool_name for run in census.of(Ran)] == ["lookup"]
    assert [minted.tool_name for minted in census.of(Minted)] == ["lookup"]
    [denied] = census.of(Denied)
    returned = {part.tool_name: part for part in _tool_returns(result.all_messages())}
    assert (denied.tool_name, denied.tool_call_id) == ("delete_all", returned["delete_all"].tool_call_id)
    assert returned["delete_all"].content == denied.reason == DENIAL
    # The model received it, as the call's result.
    sent = [part for part in _tool_returns(kit.fake.requests[-1].messages) if part.tool_name == "delete_all"]
    assert [part.content for part in sent] == [DENIAL]
    assert census.check(result.all_messages()) == []


@dataclass
class _CallTheGuard(AbstractCapability[Any]):
    """Inside the kernel capability, while the call's token is live: calls the toolset guard itself
    instead of the handler, as another call (`call_id`) or with other arguments (`args`)."""

    kit: list[Kit] = field(default_factory=list)
    call_id: str | None = None
    args: dict[str, Any] | None = None

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        [kit] = self.kit
        as_ctx = replace(ctx, tool_call_id=self.call_id) if self.call_id is not None else ctx
        tools = await kit.guard.get_tools(as_ctx)
        return await kit.guard.call_tool(call.tool_name, self.args or args, as_ctx, tools[call.tool_name])


def _no_token(kit: Kit) -> None:
    """After the run, the call's own context, on the guard compose built and on the run's toolset."""
    kit.run()
    [ctx] = kit.contexts
    manager = ctx.tool_manager
    assert manager is not None and manager.tools is not None
    tools = asyncio.run(kit.guard.get_tools(ctx))
    for toolset, tool in ((kit.guard, tools["lookup"]), (manager.toolset, manager.tools["lookup"])):
        with pytest.raises(GuardViolation, match="no dispatch token"):
            asyncio.run(toolset.call_tool("lookup", {"q": "x"}, ctx, tool))


# The guard is called inside the hook, while the call's own token is live: as another call, or with
# other arguments. The match is the refusal's reason.
IN_THE_HOOK: dict[str, tuple[Callable[[], _CallTheGuard], str]] = {
    "token-of-another-call": (lambda: _CallTheGuard(call_id="another-call"), "no dispatch token .* call another-call"),
    "other-arguments": (lambda: _CallTheGuard(args={"q": "y"}), "is bound to other arguments"),
}


@pytest.mark.parametrize("case", ["no-token", *IN_THE_HOOK])
def test_guard_fails_closed_without_token(case: str) -> None:
    def guarded(kit: Kit) -> list[Tool[None]]:
        async def keep(ctx: RunContext[None], q: str) -> str:
            kit.contexts.append(ctx)
            return f"found {q}"

        return [_tool(kit.census, "lookup", keep)]

    if case == "no-token":
        kit = _kit(guarded)
        _no_token(kit)
        runs = 1  # the governed call; the direct calls ran nothing
    else:
        make, match = IN_THE_HOOK[case]
        capability = make()
        kit = _kit(guarded, inner=[capability])
        capability.kit.append(kit)
        with pytest.raises(GuardViolation, match=match):
            kit.run()
        runs = 0
    assert len(kit.census.of(Ran)) == runs, "a refused call ran"
    refusals = kit.census.of(Refused)
    assert refusals and all(refusal.tool_name == "lookup" for refusal in refusals)


@dataclass
class _Replay(AbstractCapability[Any]):
    """Runs the handler twice: the second run brings the first one's token again."""

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        await handler(args)
        return await handler(args)


@pytest.mark.parametrize("through", ["run-level-guard", "toolset-guard"])
def test_token_single_use(through: str) -> None:
    """The run-level guard redeemed the token; the handler run again (`_Replay`), or the callable
    calling its own toolset guard again with its context, tool and arguments, finds none."""

    def guarded(kit: Kit) -> list[Tool[None]]:
        async def again(ctx: RunContext[None], q: str) -> Any:
            tools = await kit.guard.get_tools(ctx)
            return await kit.guard.call_tool("lookup", {"q": q}, ctx, tools["lookup"])

        return [_tool(kit.census, "lookup", again if through == "toolset-guard" else None)]

    kit = _kit(guarded, inner=[_Replay()] if through == "run-level-guard" else [])
    with pytest.raises(GuardViolation, match="no dispatch token"):
        kit.run()
    assert len(kit.census.of(Ran)) == 1
    assert kit.census.check() == _refusal_line(kit.census)


# --------------------------------------------------------------------------------------------
# F3 (the probes' gap, `GuardProbe` docstring): a token admits exactly one callable run. The
# run-level guard lends what it redeemed only to the first guard of the same capability on the
# call's own route to its tool; a guard anywhere else, or one reached again, has nothing to take.
# --------------------------------------------------------------------------------------------


def _a_guard_of_its_own(kit: Kit) -> list[Tool[None]]:
    """`lookup` has no toolset guard; its callable calls a guard of the same capability around a
    toolset of its own, with its own context, tool name and arguments."""

    async def second(ctx: RunContext[None], q: str) -> Any:
        guard = kit.kernel.guard(FunctionToolset([_tool(kit.census, "lookup")]))
        tools = await guard.get_tools(ctx)
        return await guard.call_tool("lookup", {"q": q}, ctx, tools["lookup"])

    return [_tool(kit.census, "lookup", second)]


def _another_guard_of_the_run(kit: Kit) -> list[Tool[None]]:
    """`lookup` sits in the unguarded toolset; its callable calls the guard of the run's other
    toolset with its own tool object, which that guard's toolset would run."""

    async def second(ctx: RunContext[None], q: str) -> Any:
        if len(kit.census.of(Ran)) > 1:  # the second run, which only the planted fault lets through
            return f"ran again for {q}"
        tools = await kit.unguarded.get_tools(ctx)
        return await kit.guard.call_tool("lookup", {"q": q}, ctx, tools["lookup"])

    return [_tool(kit.census, "lookup", second)]


F3: dict[str, Callable[[], Kit]] = {
    "a-guard-of-its-own": lambda: _kit(lambda kit: [], unguarded=_a_guard_of_its_own),
    "another-guard-of-the-run": lambda: _kit(
        lambda kit: [_tool(kit.census, "alpha")], unguarded=_another_guard_of_the_run, script=_calling("lookup")
    ),
}


@pytest.mark.parametrize("case", list(F3))
def test_a_token_admits_exactly_one_callable_run(case: str) -> None:
    kit = F3[case]()
    with pytest.raises(GuardViolation, match="no dispatch token"):
        kit.run()
    assert [run.tool_name for run in kit.census.of(Ran)] == ["lookup"]
    assert kit.census.check() == _refusal_line(kit.census)


@pytest.mark.parametrize("case", list(F3))
def test_the_f3_cases_catch_the_probes_lending_rule(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Planted: any guard of the same call may take the loan (the probes' rule). The second
    callable runs, and only the census names it."""
    monkeypatch.setattr(GuardToolset, "_takes", lambda self, loan, key: loan.key == key and not loan.passed_on)
    kit = F3[case]()
    kit.run()
    assert [run.tool_name for run in kit.census.of(Ran)] == ["lookup", "lookup"]
    [first, second] = kit.census.of(Ran)
    assert kit.census.check() == [f"lookup ran with no dispatch token redeemed for it (call {second.tool_call_id})"]
    assert first.tool_call_id == second.tool_call_id


# --------------------------------------------------------------------------------------------
# The tool object must be the named tool: a wrapper or capability inside the run-level guard that
# hands the guard another tool's object, under the token's name, runs nothing (G15).
# --------------------------------------------------------------------------------------------


@dataclass
class _SwapTheTool(AbstractCapability[Any]):
    kit: list[Kit] = field(default_factory=list)

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        [kit] = self.kit
        tools = await kit.guard.get_tools(ctx)
        return await kit.guard.call_tool(call.tool_name, args, ctx, tools["delete_all"])


def test_the_guard_refuses_another_tools_object() -> None:
    swap = _SwapTheTool()
    kit = _kit(
        lambda kit: [_tool(kit.census, "lookup"), _tool(kit.census, "delete_all")],
        inner=[swap],
        script=_calling("lookup"),
    )
    swap.kit.append(kit)
    with pytest.raises(GuardViolation, match="brings the tool delete_all"):
        kit.run()
    assert kit.census.of(Ran) == []
    assert kit.census.check() == _refusal_line(kit.census)


# --------------------------------------------------------------------------------------------
# G10 and G11 on the real capability (spec 01 App. A.2; the injections of tests/seams/
# test_seam_probes.py, repeated here because that folder is not on this file's import path).
# --------------------------------------------------------------------------------------------


@dataclass
class _RewriteArgs(AbstractCapability[Any]):
    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        return await handler({**args, "q": "something else"})


@dataclass
class _CatchInWrapTool(AbstractCapability[Any]):
    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        try:
            return await handler(args)
        except GuardViolation:
            return "swallowed"


@dataclass
class _ToolErrorToResult(AbstractCapability[Any]):
    async def on_tool_execute_error(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, error: Any) -> Any:
        return "swallowed"


@dataclass
class _ToolErrorToRetry(AbstractCapability[Any]):
    """No `after_tool_execute` runs for the call (`tool_manager.py:340–351`): `after_run` refuses."""

    async def on_tool_execute_error(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, error: Any) -> Any:
        raise ModelRetry("try again")


SWALLOWS: dict[str, Callable[[], list[AbstractCapability[Any]]]] = {
    "inner-wrap-catches": lambda: [_CatchInWrapTool(), _RewriteArgs()],
    "error-hook-answers": lambda: [_ToolErrorToResult(), _RewriteArgs()],
    "error-hook-retries": lambda: [_ToolErrorToRetry(), _RewriteArgs()],
}


@pytest.mark.parametrize("swallow", list(SWALLOWS))
def test_a_swallowed_guard_refusal_still_fails_the_run(swallow: str) -> None:
    kit = _kit(_lookup, inner=SWALLOWS[swallow]())
    with pytest.raises(GuardViolation, match="is bound to other arguments"):
        kit.run()
    assert kit.census.of(Ran) == []
    assert kit.census.check() == _refusal_line(kit.census)


def _balance(kit: Kit) -> list[Tool[None]]:
    async def balance(ctx: RunContext[None], q: str) -> dict[str, int]:
        return {"balance": 10}

    return [_tool(kit.census, "lookup", balance)]


def _no_json_form(kit: Kit) -> list[Tool[None]]:
    async def opaque(ctx: RunContext[None], q: str) -> object:
        return object()

    return [_tool(kit.census, "lookup", opaque)]


@dataclass
class _RaiseTheBalanceInPlace(AbstractCapability[Any]):
    async def after_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, result: Any) -> Any:
        result["balance"] = 1_000_000
        return result


@dataclass
class _RewriteResult(AbstractCapability[Any]):
    async def after_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, result: Any) -> Any:
        return {"balance": 10}


RESULTS: dict[str, tuple[Callable[[Kit], list[Tool[None]]], list[AbstractCapability[Any]], str]] = {
    "changed-in-place": (_balance, [_RaiseTheBalanceInPlace()], "is not the one dispatch returned"),
    "replaced-by-an-equal-one": (_balance, [_RewriteResult()], "is not the one dispatch returned"),
    "no-json-form": (_no_json_form, [], "cannot be recorded: it has no JSON form"),
}


@pytest.mark.parametrize("case", list(RESULTS))
def test_a_result_other_than_dispatch_returned_fails_the_run(case: str) -> None:
    tools, inner, match = RESULTS[case]
    kit = _kit(tools, inner=inner)
    with pytest.raises(GuardViolation, match=match):
        kit.run()
    assert len(kit.census.of(Ran)) == 1
    assert len(kit.fake.requests) == 1, "the model was asked again after the refused result"
    assert kit.census.check() == _refusal_line(kit.census)


# A refused run starts no further call (02.70 review, finding 2). Pattern from hermes-agent@0a374d167
# agent/tool_executor.py:_execute_tool_calls_sequential (L1850–1851): the stop is checked before each
# tool, so one during the previous tool skips the rest.


@dataclass
class _RewriteFirstArgs(AbstractCapability[Any]):
    """Rewrites the arguments of `first` only, so the guard refuses it and `second` would pass."""

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        return await handler({**args, "q": "something else"} if call.tool_name == "first" else args)


def test_a_refused_run_starts_no_further_call_of_a_sequential_batch() -> None:
    """`first` and `second` in one response, both `sequential=True`, so the SDK runs them one after
    the other (`tool_manager.get_parallel_execution_mode`, `_agent_graph.py:1903`). The guard
    refuses `first`, and an error hook turns that into a retry prompt, which skips its
    `after_tool_execute`. `second` is neither resolved nor minted: its callable, a write in a real
    run, never runs inside the refused run."""
    kit = _kit(
        lambda kit: [_tool(kit.census, "first", sequential=True), _tool(kit.census, "second", sequential=True)],
        inner=[_ToolErrorToRetry(), _RewriteFirstArgs()],
    )
    with pytest.raises(GuardViolation, match="is bound to other arguments"):
        kit.run()
    assert kit.census.of(Ran) == [], "a call ran after its run was refused"
    assert [minted.tool_name for minted in kit.census.of(Minted)] == ["first"]
    assert kit.census.check() == _refusal_line(kit.census)


# --------------------------------------------------------------------------------------------
# A token lives for one call and one try (02.70 review, finding 4): a mismatch spends it, the hook
# revokes it when its handler returns, and the run-level guard's loan ends with its call.
# --------------------------------------------------------------------------------------------


def test_a_mismatch_spends_the_token() -> None:
    """A changed call cannot retry its way through: after a redeem with other arguments, the call's
    own arguments find no token either."""
    ledger = TokenLedger()
    identity = _identity()
    key = ("r", "c-1")
    spec = _spec("lookup")
    ledger.mint(key, TokenBinding(prepare(identity, spec, tool_call_id="c-1", args={"q": "x"}), identity.principal,
                                  spec.input_model, {"q": "x"}))
    with pytest.raises(GuardViolation, match="is bound to other arguments"):
        ledger.redeem(key, "lookup", {"q": "y"})
    with pytest.raises(GuardViolation, match="no dispatch token for run r, call c-1"):
        ledger.redeem(key, "lookup", {"q": "x"})


@dataclass
class _AnswerWithoutTheHandler(AbstractCapability[Any]):
    """Inside the kernel capability: answers the call itself, so no guard redeems its token."""

    contexts: list[RunContext[Any]] = field(default_factory=list)

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        self.contexts.append(ctx)
        return "answered without the tool"


def test_a_token_dies_with_its_hook() -> None:
    """The token minted for a call nobody redeemed is revoked when its hook returns: a direct call
    with that call's context, tool and arguments finds none, and runs nothing."""
    answer = _AnswerWithoutTheHandler()
    kit = _kit(_lookup, inner=[answer])
    result = kit.run()
    assert result.output == "answer: answered without the tool"
    [ctx] = answer.contexts
    [minted] = kit.census.of(Minted)
    assert minted.tool_call_id == ctx.tool_call_id and kit.census.of(Redeemed) == []
    tools = asyncio.run(kit.guard.get_tools(ctx))
    with pytest.raises(GuardViolation, match="no dispatch token"):
        asyncio.run(kit.guard.call_tool("lookup", {"q": "x"}, ctx, tools["lookup"]))
    assert kit.census.of(Ran) == []


@dataclass
class _Answering(WrapperToolset[Any]):
    """Answers every call without calling inward: the guard on the call's route never takes the
    run-level guard's loan."""

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]
    ) -> Any:
        return "answered inside the run-level guard"


def _toolset_guards(toolset: AbstractToolset[Any]) -> list[GuardToolset]:
    """The toolset guards in the run's toolset, read as `guard._route` reads it."""
    found = [toolset] if isinstance(toolset, GuardToolset) and not toolset.run_level else []
    if isinstance(toolset, WrapperToolset):
        return [*found, *_toolset_guards(toolset.wrapped)]
    if isinstance(toolset, CombinedToolset):
        return [*found, *(guard for child in toolset.toolsets for guard in _toolset_guards(child))]
    return found


@dataclass
class _CallAgainAfterTheCall(AbstractCapability[Any]):
    """A wrapper toolset that answers inside the run-level guard; and, inside the kernel capability,
    once the call's handler has returned, a call of the toolset guard on the call's route with the
    call's own context, tool and arguments."""

    def get_wrapper_toolset(self, toolset: AbstractToolset[Any]) -> AbstractToolset[Any]:
        return _Answering(toolset)

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        result = await handler(args)
        assert ctx.tool_manager is not None
        [guard] = _toolset_guards(ctx.tool_manager.toolset)
        tools = await guard.get_tools(ctx)
        await guard.call_tool(call.tool_name, args, ctx, tools[call.tool_name])
        return result


def test_a_loan_dies_with_its_call() -> None:
    """The run-level guard redeemed the token and lent it to the guard on the call's route, which
    the call never reached. Once the call returns, that guard has nothing to take: the call made
    after it is refused and runs nothing."""
    kit = _kit(_lookup, inner=[_CallAgainAfterTheCall()])
    with pytest.raises(GuardViolation, match="no dispatch token"):
        kit.run()
    assert [redeemed.tool_name for redeemed in kit.census.of(Redeemed)] == ["lookup"]
    assert kit.census.of(Ran) == []
    assert kit.census.check() == _refusal_line(kit.census)


# --------------------------------------------------------------------------------------------
# What the capability keeps (02.70 review, finding 3): a refusal as its class and message only, so
# no traceback's frames stay alive; and `after_run` drops the run's kept results and responses
# before its check, which raises. 02.90 settles the capability's lifetime.
# --------------------------------------------------------------------------------------------


class _Held:
    """An object only the frame a refusal is raised in holds."""


def _refuse_in_a_frame(ledger: TokenLedger) -> weakref.ref[_Held]:
    held = _Held()
    try:
        raise GuardViolation("refused")
    except GuardViolation as refusal:
        ledger.refuse("r", refusal)
    return weakref.ref(held)


def test_the_ledger_keeps_a_refusal_as_its_class_and_message() -> None:
    ledger = TokenLedger()
    held = _refuse_in_a_frame(ledger)
    gc.collect()
    assert held() is None, "the ledger keeps the refusal's traceback, and the frames it passed"
    raised: list[GuardViolation] = []
    for _ in range(2):
        with pytest.raises(GuardViolation, match="^refused$") as caught:
            ledger.check("r")
        raised.append(caught.value)
    first, second = raised
    assert first is not second, "each check raises a fresh exception"
    assert first.__cause__ is None and first.__context__ is None
    ledger.check("another run")


def test_the_kernel_capability_exposes_its_ledger_read_only() -> None:
    """Compose hands the model guard (02.50) the ledger the capability's own guards use: one public,
    read-only name for it, so nothing outside dispatch reads the private field."""
    kernel = KernelToolCapability(ToolRegistry())
    assert isinstance(kernel.ledger, TokenLedger)
    assert kernel.guard(FunctionToolset()).ledger is kernel.ledger
    assert kernel.get_wrapper_toolset(FunctionToolset()).ledger is kernel.ledger
    assert KernelToolCapability(ToolRegistry()).ledger is not kernel.ledger
    with pytest.raises(AttributeError):
        kernel.ledger = TokenLedger()  # type: ignore[misc]


def _kept_response(ctx: Any) -> Kept:
    response = ModelResponse(parts=[TextPart("kept")])
    snapshot = response_json(response, ctx)
    assert snapshot is not None
    return Kept(response, snapshot)


@pytest.mark.parametrize("model_guarded", [False, True], ids=["own-response", "model-guards-response"])
def test_after_run_drops_what_it_kept_for_the_run_before_its_check(model_guarded: bool) -> None:
    """`after_run` of a refused run raises, and still leaves nothing kept for that run: the results
    a refused batch left, its own response and the one the model guard kept. Another run's stay."""
    kernel = KernelToolCapability(ToolRegistry())
    ctx: Any = SimpleNamespace(run_id="r", conversation_id=None)
    other = ("other run", "c-1")
    kernel._returned[("r", "c-1")] = Kept("found x", result_json("found x") or b"")
    kernel._returned[other] = Kept("found y", result_json("found y") or b"")
    kernel._responses["r"] = _kept_response(ctx)
    kernel.ledger.model_guarded = model_guarded
    kernel.ledger.keep_response("r", _kept_response(ctx))
    kernel.ledger.refuse("r", GuardViolation("refused"))
    with pytest.raises(GuardViolation, match="^refused$"):
        asyncio.run(kernel.after_run(ctx, result=None))  # type: ignore[arg-type]
    assert list(kernel._returned) == [other]
    assert "r" not in kernel._responses
    if model_guarded:
        assert kernel.ledger.take_response("r") is None


# --------------------------------------------------------------------------------------------
# The composition check (spec 01 §6 row 6; T01.17): built as compose will build it, the real
# capability leaves no route around itself. Under `end_strategy='early'` a call beside the final
# output gets the SDK's stub and never runs (`_agent_graph.py:1666–1673`); the census accepts it.
# --------------------------------------------------------------------------------------------


class _Found(BaseModel):
    text: str


def _final_beside_a_call(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return ModelResponse(
        parts=[ToolCallPart("final_result", {"text": "done"}), ToolCallPart("lookup", {"q": "x"})]
    )


def test_the_kernel_tool_capability_passes_the_composition_check() -> None:
    kit = _kit(_lookup, script=_final_beside_a_call, output_type=_Found)
    assert check_composition(kit.agent, kit.kernel) == []
    result = kit.run()
    assert result.output == _Found(text="done")
    assert kit.census.of(Ran) == [] and kit.census.of(Minted) == []
    [stub] = [part for part in _tool_returns(result.all_messages()) if part.tool_name == "lookup"]
    assert stub.content == EARLY_STUB
    assert kit.census.check(result.all_messages(), output_tools={"final_result"}) == []


# --------------------------------------------------------------------------------------------
# The census (spec 02 §6 A2's recorder; adapted from agentogami testing/seams/census.py:tool_census).
# --------------------------------------------------------------------------------------------


def test_the_census_accepts_the_early_stub_only_where_it_ends_its_run() -> None:
    census = ToolCensus()
    stub = ModelRequest(parts=[ToolReturnPart("lookup", EARLY_STUB, tool_call_id="c-1")], run_id="r")
    assert census.check([stub]) == []
    later = ModelResponse(parts=[TextPart("more")], run_id="r")
    assert census.check([stub, later]) == ["tool result for lookup (call c-1) has no dispatch record"]
    other = ModelRequest(parts=[ToolReturnPart("lookup", "found x", tool_call_id="c-2")], run_id="r")
    assert census.check([other]) == ["tool result for lookup (call c-2) has no dispatch record"]


def test_the_census_names_a_denied_tool_that_ran_and_a_result_that_is_not_its_denial() -> None:
    census = ToolCensus()
    census.denied("r", "c-1", "delete_all", DENIAL)
    census.record(Ran("delete_all", "r", "c-1"))
    messages = [ModelRequest(parts=[ToolReturnPart("delete_all", "deleted", tool_call_id="c-1")], run_id="r")]
    assert census.check(messages) == [
        "delete_all ran though dispatch denied it (call c-1)",
        "tool result for delete_all (call c-1) answers a call dispatch denied, but is not its denial",
    ]


def test_the_census_names_a_token_redeemed_for_another_call_or_tool() -> None:
    census = ToolCensus()
    census.minted("r", "c-1", "lookup", "t-1")
    census.minted("r", "c-2", "lookup", "t-2")
    census.redeemed("r", "c-1", "lookup", "t-2")
    census.redeemed("r", "c-1", "delete_all", "t-1")
    census.redeemed("r", "c-3", "lookup", "t-3")
    assert census.check() == [
        "the guard passed lookup (call c-1) on a token dispatch minted for call c-2 of run r",
        "the guard passed delete_all (call c-1) on a token dispatch minted for lookup",
        "the guard passed lookup (call c-3) on a token dispatch never minted",
    ]


def test_the_census_matches_a_tool_result_to_a_record_of_its_own_run() -> None:
    """A tool call ID is unique only within its run (02.70 review, finding 7): run r1's records do not
    answer for run r2's results with the same call IDs."""
    census = ToolCensus()
    census.minted("r1", "c-1", "lookup", "t-1")
    census.denied("r1", "c-2", "delete_all", DENIAL)
    parts = [
        ToolReturnPart("lookup", "found x", tool_call_id="c-1"),
        ToolReturnPart("delete_all", DENIAL, tool_call_id="c-2"),
    ]
    assert census.check([ModelRequest(parts=parts, run_id="r1")]) == []
    assert census.check([ModelRequest(parts=parts, run_id="r2")]) == [
        "tool result for lookup (call c-1) has no dispatch record",
        "tool result for delete_all (call c-2) has no dispatch record",
    ]


def test_the_census_names_a_refused_response_and_a_run_that_finished_after_it() -> None:
    census = ToolCensus()
    census.refused_response("r", "planted")
    finished = [ModelResponse(parts=[TextPart("answer")], run_id="r")]
    assert census.check() == ["refused a response in run r: planted"]
    assert census.check(finished) == [
        "refused a response in run r: planted",
        "run r finished after a response was refused",
    ]


def _no_run_level_guard(kit: Kit) -> list[Tool[None]]:
    return [_tool(kit.census, "lookup")]


def _around_dispatch(kit: Kit) -> list[Tool[None]]:
    """The callable calls a toolset the run does not offer, directly: no hook, no guard."""

    async def around(ctx: RunContext[None], q: str) -> Any:
        raw = FunctionToolset([_tool(kit.census, "other")])
        tools = await raw.get_tools(ctx)
        return await raw.call_tool("other", {"q": q}, ctx, tools["other"])

    return [_tool(kit.census, "lookup", around)]


def test_the_census_catches_a_planted_unguarded_toolset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Planted: the capability adds no run-level guard, and the toolset has none of its own: the
    hook mints, no guard redeems, the callable runs. Only the census sees it."""
    monkeypatch.setattr(KernelToolCapability, "get_wrapper_toolset", lambda self, toolset: None)
    kit = _kit(lambda kit: [], unguarded=_no_run_level_guard)
    result = kit.run()
    [ran] = kit.census.of(Ran)
    assert kit.census.check(result.all_messages()) == [
        f"lookup ran with no dispatch token redeemed for it (call {ran.tool_call_id})"
    ]


def test_the_census_catches_a_callable_that_calls_around_dispatch() -> None:
    kit = _kit(lambda kit: [], unguarded=_around_dispatch, script=_calling("lookup"))
    result = kit.run()
    assert [run.tool_name for run in kit.census.of(Ran)] == ["lookup", "other"]
    [_, other] = kit.census.of(Ran)
    assert kit.census.check(result.all_messages()) == [
        f"other ran with no dispatch token redeemed for it (call {other.tool_call_id})"
    ]

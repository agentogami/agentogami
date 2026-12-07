"""02.72: dispatch's native tool form, `@tool(ToolSpec(...))` on `async def f(action, ctx) -> ToolOutcome`
(work item 02.72; spec 02 dispatch-policy §5 row 02.72; design §5 L387–401, §7.3 step 6, §12.2
L1227–1258: "The tool receives an `AuthorizedAction`, never raw model arguments").

- `test_a_native_tool_runs_with_its_authorized_action_and_context`: run through dispatch, the body gets
  the call's `AuthorizedAction` (its `prepared.args` are the canonical args) and a `ToolContext` whose
  `deps` are the run's deps; the `ToolOutcome` it returns reaches the model as its `model_result`.
- `test_a_native_tool_refuses_without_an_authorized_action`: called with no authorized action, or
  with one for another tool or another call, the wrapper raises `GuardViolation` (spec 01 L44: "a tool
  call without a dispatch token") and the body never runs.
- `test_the_sdk_sees_only_the_input_models_schema`: the SDK's tool definition, and the tools the
  model is offered, carry `input_model`'s JSON schema, never `action` or `ctx`.
- `test_a_native_body_cannot_reach_the_runs_deps_tally_or_stop`: nothing the body is given (the action,
  the `ToolContext`) leads to the run's `RunDeps`, its tally or its stop signal; `ToolContext.deps` is
  `None` until compose (02.90) gives client deps their own slot.
- `test_a_model_argument_named_ctx_does_not_crash_a_native_tool`: the SDK passes the model's args as
  keywords, so a model argument named `ctx` must not collide with the wrapper's own `ctx`.
- `test_a_native_tool_body_must_be_async`: a sync body, or a spec that is not a `ToolSpec`, is refused
  when it is declared (as Hermes's `register` refuses a bad schema, not at call time).

Offline: 00.6's scripted model. Async code runs with `asyncio.run(...)`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import gc
import types
from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict
from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from pydantic_ai.toolsets import FunctionToolset

from agentogami.contracts import (
    ApprovalNever,
    AuthorizedAction,
    EffectClass,
    GuardViolation,
    Limits,
    OutcomeKind,
    PreparedAction,
    Principal,
    RunDeps,
    RunIdentity,
    RunScope,
    RunTally,
    ToolBinding,
    ToolContext,
    ToolOutcome,
    ToolSpec,
)
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry, prepare, sdk_tool, tool
from agentogami.kernel.dispatch.capability import _authorized
from agentogami.testing.census import Minted, ToolCensus
from agentogami.testing.fakes.model import ScriptedModel

DEADLINE = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)


class _Stop:
    """A `StopSignal` that nothing sets here (02.74 sets it)."""

    def is_set(self) -> bool:
        return False

    def reason(self) -> str | None:
        return None

    def set(self, reason: str) -> None:
        raise AssertionError("nothing sets the stop signal here")


def _identity() -> RunIdentity:
    principal = Principal(client_id="acme", tenant_id="acme", subject_id="user-1", kind="user", scopes={"crm.read"})
    return RunIdentity(
        principal=principal, acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1",
        root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=7,
    )


def _deps(*tools: str) -> RunDeps:
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=0)
    scope = RunScope(allowed_tools=set(tools), limits=limits, depth=0, deadline=DEADLINE)
    return RunDeps(identity=_identity(), scope=scope, stop=_Stop())


class Lookup(BaseModel):
    """What the model sends: a query and how many results."""

    q: str
    limit: int = 5


SPEC = ToolSpec(
    name="crm.lookup", version="1", input_model=Lookup, effect=EffectClass.READ, scopes=["crm.read"],
    approval=ApprovalNever(),
)

Seen = list[tuple[AuthorizedAction, Any]]


def _binding(seen: Seen, spec: ToolSpec = SPEC) -> ToolBinding:
    @tool(spec)
    async def lookup(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
        """Looks a customer up in the CRM."""
        seen.append((action, ctx))
        args = Lookup.model_validate(action.prepared.args)
        return ToolOutcome.success(model_result=f"found {args.q} ({args.limit})", receipt=None)

    return lookup


def _call(args: dict[str, Any], call_id: str = "call-1") -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart("crm.lookup", args, tool_call_id=call_id)])


def _returns(messages: Sequence[ModelMessage]) -> list[ToolReturnPart]:
    return [part for m in messages if isinstance(m, ModelRequest) for part in m.parts if isinstance(part, ToolReturnPart)]


def _agent(binding: ToolBinding, script: Sequence[Any]) -> tuple[Agent[Any, Any], ScriptedModel, ToolCensus]:
    """The agent as compose (02.90) will build it: the kernel capability first, its guard on the toolset,
    and the native tool registered with its spec."""
    census, registry = ToolCensus(), ToolRegistry()
    kernel = KernelToolCapability(registry, observer=census)
    made = sdk_tool(binding)
    registry.register(binding.spec, made.function)
    fake = ScriptedModel(list(script))
    agent = Agent(fake, toolsets=[kernel.guard(FunctionToolset([made]))], capabilities=[kernel], end_strategy="early")
    return agent, fake, census


def test_a_native_tool_runs_with_its_authorized_action_and_context() -> None:
    seen: Seen = []
    deps = _deps("crm.lookup")
    agent, _, census = _agent(_binding(seen), [_call({"q": "zürich", "limit": 3}), "done"])
    result = asyncio.run(asyncio.wait_for(agent.run("hi", deps=deps), timeout=10))

    [(action, ctx)] = seen
    assert isinstance(action, AuthorizedAction)
    assert (action.prepared.tool, action.prepared.tool_version, action.prepared.effect) == ("crm.lookup", "1", EffectClass.READ)
    assert dict(action.prepared.args) == {"q": "zürich", "limit": 3}
    with pytest.raises(TypeError):  # what dispatch prepared is read-only: the body cannot rewrite its own call
        action.prepared.args["q"] = "other"  # type: ignore[index]
    assert action.prepared.call_key == ("run-1", "call-1") and action.idempotency_key == action.prepared.op_id
    [minted] = census.of(Minted)
    assert minted.digest == action.prepared.digest
    # The context: nothing of the SDK (design §5 L394), and none of the run's deps, which hold its tally
    # and stop signal (the client's own deps get a slot in compose, 02.90; until then `None`).
    assert isinstance(ctx, ToolContext) and not isinstance(ctx, RunContext)
    assert ctx.deps is None
    # The outcome passes through: dispatch presents its `model_result` (02.71) and audits a success.
    assert [part.content for part in _returns(result.all_messages())] == ["found zürich (3)"]
    [audit] = deps.tally.drain_audits()
    assert (audit.tool, audit.outcome) == ("crm.lookup", OutcomeKind.SUCCESS)


def test_a_native_tool_refuses_without_an_authorized_action() -> None:
    seen: Seen = []
    binding = _binding(seen)
    made = sdk_tool(binding)

    class _Ctx:
        """The fields of a `RunContext` the wrapper reads."""

        deps = _deps("crm.lookup")
        tool_call_id = "call-1"

    def direct(action: AuthorizedAction | None, call_id: str = "call-1") -> None:
        ctx = _Ctx()
        ctx.tool_call_id = call_id

        async def run() -> Any:
            if action is None:
                return await made.function(ctx, q="x")
            with _authorized(action):
                return await made.function(ctx, q="x")

        asyncio.run(run())

    # No authorized action: a direct call, outside dispatch.
    with pytest.raises(GuardViolation):
        direct(None)

    def action_for(spec: ToolSpec, call_id: str) -> AuthorizedAction:
        prepared: PreparedAction = prepare(_identity(), spec, tool_call_id=call_id, args={"q": "x"})
        return AuthorizedAction(
            prepared=prepared, approval_id=None, reservation_id=None, idempotency_key=prepared.op_id, generation=7
        )

    # An authorized action for another tool, another version of this one, or another call of this run
    # (a nested call inherits the ContextVar of the call around it): refused.
    other_tool = SPEC.model_copy(update={"name": "crm.delete"})
    other_version = SPEC.model_copy(update={"version": "2"})
    for action, call_id in ((action_for(other_tool, "call-1"), "call-1"),
                            (action_for(other_version, "call-1"), "call-1"),
                            (action_for(SPEC, "call-1"), "call-2")):
        with pytest.raises(GuardViolation):
            direct(action, call_id)
    assert seen == [], "the body never ran"

    # The same call's own action runs the body: the refusals above are not a broken wrapper.
    direct(action_for(SPEC, "call-1"))
    assert len(seen) == 1


def test_the_sdk_sees_only_the_input_models_schema() -> None:
    binding = _binding([])
    made = sdk_tool(binding)
    definition = made.tool_def
    assert definition.name == "crm.lookup"
    assert definition.parameters_json_schema == Lookup.model_json_schema()
    assert set(definition.parameters_json_schema["properties"]) == {"q", "limit"}
    assert definition.description == "Looks a customer up in the CRM."
    # What the model is offered, through a run.
    agent, fake, _ = _agent(binding, ["done"])
    asyncio.run(asyncio.wait_for(agent.run("hi", deps=_deps("crm.lookup")), timeout=10))
    [offered] = fake.requests[0].parameters.function_tools
    assert offered.name == "crm.lookup" and offered.parameters_json_schema == Lookup.model_json_schema()
    assert not {"action", "ctx"} & set(offered.parameters_json_schema.get("properties", {}))


def _reachable(*roots: Any) -> list[Any]:
    """Every object reachable from `roots` through instance data: the referents of instances, not the
    classes, modules and functions they belong to (those lead to the whole process)."""
    skip = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.CodeType)
    seen: dict[int, Any] = {}
    stack = list(roots)
    while stack:
        obj = stack.pop()
        if id(obj) in seen or isinstance(obj, skip):
            continue
        seen[id(obj)] = obj
        stack.extend(gc.get_referents(obj))
    return list(seen.values())


def test_a_native_body_cannot_reach_the_runs_deps_tally_or_stop() -> None:
    """I1: the run's `RunDeps` carry the mutable `RunTally` (denial count, queued audits) and the stop
    signal. A client's tool body is client code: it gets neither, through the `AuthorizedAction` or the
    `ToolContext` (a probe body that cleared the audits, reset the denial count and set the stop signal
    through `ctx.deps` is how this was found)."""
    deps = _deps("crm.lookup")
    # The walk finds what it is looking for: from the deps, it reaches the tally and the stop signal.
    assert {id(deps.tally), id(deps.stop)} <= {id(o) for o in _reachable(deps)}

    reached: list[Any] = []

    @tool(SPEC)
    async def probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
        reached.extend(_reachable(action, ctx))
        assert ctx.deps is None
        return ToolOutcome.success(model_result="probed")

    agent, _, _ = _agent(probe, [_call({"q": "x"}), "done"])
    result = asyncio.run(asyncio.wait_for(agent.run("hi", deps=deps), timeout=10))
    assert [part.content for part in _returns(result.all_messages())] == ["probed"]
    assert reached, "the body ran and walked what it was given"
    assert not [o for o in reached if o is deps or o is deps.tally or o is deps.stop or o is deps.scope]
    assert not [o for o in reached if isinstance(o, (RunDeps, RunTally))]
    assert deps.tally.denials == 0 and not deps.stop.is_set()


class StrictLookup(Lookup):
    """A tool whose `input_model` refuses a key it does not declare."""

    model_config = ConfigDict(extra="forbid")


@pytest.mark.parametrize("model", [Lookup, StrictLookup], ids=["extra-ignored", "extra-refused"])
def test_a_model_argument_named_ctx_does_not_crash_a_native_tool(model: type[Lookup]) -> None:
    """I2: the SDK calls the wrapper as `call(run_ctx, **args)`, so an argument the model names `ctx`
    collided with the wrapper's own `ctx` parameter and raised `TypeError` out of the run. The wrapper's
    `ctx` is positional-only now: the model's `ctx` is an argument like any other, which `input_model`
    ignores or refuses as the SDK's retry."""
    seen: Seen = []
    spec = SPEC.model_copy(update={"input_model": model})
    agent, _, _ = _agent(_binding(seen, spec), [_call({"q": "x", "ctx": 1}), "done"])
    result = asyncio.run(asyncio.wait_for(agent.run("hi", deps=_deps("crm.lookup")), timeout=10))
    assert result.output == "done"
    if model is Lookup:
        assert [part.content for part in _returns(result.all_messages())] == ["found x (5)"]
        [(action, _)] = seen
        assert action.prepared.args["q"] == "x"
    else:
        [retry] = [p for m in result.all_messages() if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, RetryPromptPart)]
        assert "ctx" in retry.model_response() and seen == []


def test_a_native_tool_body_must_be_async() -> None:
    def sync_body(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
        raise AssertionError("never called")

    with pytest.raises(TypeError, match="async"):
        tool(SPEC)(sync_body)
    with pytest.raises(TypeError, match="ToolSpec"):
        tool({"name": "crm.lookup"})  # type: ignore[arg-type]
    binding = _binding([])
    assert isinstance(binding, ToolBinding) and binding.spec == SPEC

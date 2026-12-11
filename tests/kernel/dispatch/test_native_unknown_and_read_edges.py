"""05.74: what T02.72's legacy-adapter tests proved of dispatch itself, on native tools (the adapter and its test file,
`test_legacy_adapter.py`, were retired with the legacy tool layer).

- `test_unknown_native_tools_are_denied_in_stage_2`: every `unknown` tool (it may change something, so it asks on every
  call: ) is denied through the real dispatch path with policy's `APPROVAL_NOT_ADMITTED`, which is not counted,
  and nothing runs; a principal without the tool's scope is denied as any call outside its scopes, and counted.
- `test_a_history_consumer_reads_a_deep_detached_tuple_not_model_authority`: the history a native consumer is handed is a
  tuple of deep copies; the consumer's edits and a model argument naming it change nothing in the run.
- `test_unshrinkable_refusals_publish_no_note_authority`: a batch whose results cannot be fitted ends the run with
  `LimitReached` and leaves no history scope behind.
- `test_run_local_history_isolation_and_cancellation_cleanup`: two runs of one agent with the same call id each see only
  their own history; a cancelled call leaves no scope behind and the agent runs again.

Retired with the adapter as legacy-only mechanisms (no native producer exists): the same-response acknowledgment bridge
(`accepted_result`, `MAX_BATCH_BYTES`, the `_agentogami_history_ack` metadata), the `ToolResult` normalisation, the sync
`BaseTool.call` thread and the `read_only` flag mapping. Their generic dispatch halves have twins in `test_read_path.py`
(errors as results, kernel errors and stops, secrets in results and in refused arguments), `test_native_tool.py` (a body
refuses without its authorized action; a model argument named `ctx`) and `test_uncertain_classes.py`.

Offline: 00.6's scripted model. Async code runs with `asyncio.run(...)`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, capture_run_messages
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.toolsets import FunctionToolset

from agentogami.api import ALWAYS, NEVER, EffectClass, ToolOutcome, ToolSpec, tool
from agentogami.contracts import (
    LimitReached,
    Limits,
    Principal,
    RunDeps,
    RunIdentity,
    RunScope,
)
from brain import records
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry, sdk_tool
from agentogami.kernel.dispatch.history import _ACTIVE
from agentogami.kernel.policy import APPROVAL_NOT_ADMITTED
from agentogami.testing import brain_history_tools
from agentogami.testing.census import Minted, ToolCensus
from agentogami.testing.fakes.model import ScriptedModel

DEADLINE = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
NOT_ADMITTED = json.dumps({"error": APPROVAL_NOT_ADMITTED.reason})
NOT_ALLOWED = '{"error": "This account is not allowed to use this tool. Ask the account owner or the operator for access if it is needed."}'


class _Stop:
    """A `StopSignal` that nothing sets here."""

    def is_set(self) -> bool:
        return False

    def reason(self) -> str | None:
        return None

    def set(self, reason: str) -> None:
        raise AssertionError("nothing sets the stop signal here")


def _deps(*tools: str, scopes: frozenset[str] = frozenset({"tools.read", "tools.write"})) -> RunDeps:
    principal = Principal(client_id="acme", tenant_id="acme", subject_id="user-1", kind="user", scopes=scopes)
    identity = RunIdentity(
        principal=principal, acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1",
        root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=7,
    )
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=0)
    return RunDeps(identity=identity, scope=RunScope(allowed_tools=set(tools), limits=limits, depth=0, deadline=DEADLINE),
                   stop=_Stop())


class _NoArgs(BaseModel):
    pass


class _Text(BaseModel):
    text: str


class _Note(BaseModel):
    statements: str


def _agent(bindings: Sequence[Any], script: Any, *, window: int | None = None) -> tuple[Agent[Any, Any], ScriptedModel, ToolCensus]:
    census, registry = ToolCensus(), ToolRegistry()
    kernel = KernelToolCapability(registry, observer=census, **({} if window is None else {"window": window}))
    tools = [sdk_tool(binding) for binding in bindings]
    for binding, made in zip(bindings, tools):
        registry.register(binding.spec, made.function)
    model = ScriptedModel(script)
    return Agent(model, toolsets=[kernel.guard(FunctionToolset(tools))], capabilities=[kernel],
                 end_strategy="early"), model, census


def _run(bindings: Sequence[Any], script: Sequence[Any], deps: RunDeps) -> tuple[list[ModelMessage], ToolCensus]:
    agent, _, census = _agent(bindings, list(script))
    return asyncio.run(asyncio.wait_for(agent.run("hi", deps=deps), timeout=10)).all_messages(), census


def _call(name: str, args: dict[str, Any], call_id: str = "call-1") -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(name, args, tool_call_id=call_id)])


def _returns(messages: Sequence[ModelMessage]) -> list[Any]:
    return [part.content for m in messages if isinstance(m, ModelRequest) for part in m.parts
            if isinstance(part, ToolReturnPart)]


def _unknown(name: str, ran: list[str]) -> Any:
    async def run(action, ctx):
        ran.append(name)
        return ToolOutcome.success(model_result="done")

    run.__doc__ = f"{name}: nobody classified it."
    return tool(ToolSpec(name=name, version="1", input_model=_NoArgs, effect=EffectClass.UNKNOWN,
                         scopes=frozenset({"tools.write"}), approval=ALWAYS,
                         resolve_resource=lambda args, context: "census:unclassified"))(run)


def test_unknown_native_tools_are_denied_in_stage_2() -> None:
    ran: list[str] = []
    bindings = [_unknown(name, ran) for name in ("write_note", "delete_note", "send_mail")]
    # In scope, and the principal holds `tools.write`: the only thing that stops the call is stage 2 admitting no Ask
    # (spec 02 section 10). Not counted.
    for binding in bindings:
        name = binding.spec.name
        deps = _deps("write_note", "delete_note", "send_mail")
        messages, census = _run(bindings, [_call(name, {}), "done"], deps)
        assert _returns(messages) == [NOT_ADMITTED], name
        assert ran == [] and census.of(Minted) == [], name
        assert deps.tally.denials == 0, name
        assert deps.tally.drain_audits() == ()

    # Why `tools.write`: a principal holding only `tools.read` is not allowed an unknown tool at all, which policy counts
    # like any call outside its scopes.
    deps = _deps("write_note", scopes=frozenset({"tools.read"}))
    messages, _ = _run(bindings[:1], [_call("write_note", {}), "done"], deps)
    assert _returns(messages) == [NOT_ALLOWED] and ran == [] and deps.tally.denials == 1


def _consumer(name: str, body: Any) -> Any:
    """A native READ history consumer: ordered, and handed the run's history (`ctx._messages`)."""

    async def run(action, ctx):
        return await body(action, ctx)

    run.__doc__ = f"{name}: reads the history."
    binding = tool(ToolSpec(name=name, version="1", input_model=_Text, effect=EffectClass.READ,
                            scopes=frozenset({"tools.read"}), approval=NEVER))(run)
    binding.fn._agentogami_platform_history_consumer = True
    return binding


def test_a_history_consumer_reads_a_deep_detached_tuple_not_model_authority() -> None:
    seen: list[Any] = []

    async def body(action, ctx):
        seen.append(ctx._messages)
        assert isinstance(ctx._messages, tuple)
        ctx._messages[0].parts.clear()
        return ToolOutcome.success(model_result="seen")

    binding = _consumer("history_probe", body)
    messages, _ = _run([binding], [_call("history_probe", {"text": "x", "_messages": ["model supplied"]}), "done"],
                       _deps("history_probe"))
    assert seen and messages[0].parts and messages[0].parts[0].content == "hi"
    assert seen[0][0] is not messages[0]


def test_unshrinkable_refusals_publish_no_note_authority() -> None:
    async def body(action, ctx):
        return ToolOutcome.no_effect_failure(model_result="refused " + "x" * 2500)

    binding = _consumer("update_briefing", body)
    agent, model, _ = _agent([binding], [ModelResponse(parts=[
        ToolCallPart("update_briefing", {"text": "not accepted"}, tool_call_id=f"refused-{n}") for n in range(8)
    ]), "must not request"], window=10_000)
    with capture_run_messages() as messages:
        with pytest.raises(LimitReached, match="context"):
            asyncio.run(agent.run("hi", deps=_deps("update_briefing")))
    assert len(model.requests) == 1 and records.brain_state(messages) == records.BrainState()
    assert _ACTIVE.get() is None


def test_run_local_history_isolation_and_cancellation_cleanup() -> None:
    registry = ToolRegistry()
    kernel = KernelToolCapability(registry)
    note = brain_history_tools.record_needs
    note_tool = sdk_tool(note)
    registry.register(note.spec, note_tool.function)

    def respond(messages, info):
        user = next(p.content for m in messages if isinstance(m, ModelRequest) for p in m.parts
                    if isinstance(p, UserPromptPart))
        if _returns(messages):
            return ModelResponse(parts=[TextPart("done")])
        return ModelResponse(parts=[ToolCallPart("record_needs", {"statements": user}, tool_call_id="same-id")])

    agent = Agent(ScriptedModel(respond), toolsets=[kernel.guard(FunctionToolset([note_tool]))], capabilities=[kernel])

    def deps_for(name: str, *tools: str) -> RunDeps:
        deps = _deps(*(tools or ("record_needs",)))
        identity = deps.identity.model_copy(update={"run_id": name, "session_id": name, "segment_id": name})
        return deps.model_copy(update={"identity": identity})

    async def scenario() -> list[Any]:
        results = await asyncio.gather(agent.run("alpha", deps=deps_for("a")), agent.run("beta", deps=deps_for("b")))
        assert _ACTIVE.get() is None
        entered = asyncio.Event()

        async def wait(action, ctx):
            entered.set()
            await asyncio.Event().wait()
            return ToolOutcome.success(model_result="unreachable")

        wait.__doc__ = "Waits for ever."
        waiting = tool(ToolSpec(name="wait", version="1", input_model=_NoArgs, effect=EffectClass.READ,
                                scopes=frozenset({"tools.read"}), approval=NEVER))(wait)
        made = sdk_tool(waiting)
        registry.register(waiting.spec, made.function)
        cancel_agent = Agent(ScriptedModel([_call("wait", {}, "wait")]), toolsets=[kernel.guard(FunctionToolset([made]))],
                             capabilities=[kernel])
        task = asyncio.create_task(cancel_agent.run("cancel", deps=deps_for("c", "wait")))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _ACTIVE.get() is None
        third = await agent.run("gamma", deps=deps_for("d"))
        assert _ACTIVE.get() is None
        return [*results, third]

    results = asyncio.run(scenario())
    assert [records.brain_state(result.all_messages()).needs for result in results] == [
        "- [S1] alpha", "- [S1] beta", "- [S1] gamma",
    ]

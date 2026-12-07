"""The tool-path probes (work item 01.11; spec 01 §5 row 01.11, §6 row 2; design §4.6 L361–362,
§7.3 step 6, I3).

- `DispatchProbe` stands where dispatch's kernel capability will (spec 02 dispatch-policy §4): the
  outermost `wrap_tool_execute`. It records each call it sees and mints a single-use dispatch token
  for it before the handler runs.
- `GuardProbe` stands where dispatch's `GuardToolset(WrapperToolset)` will: around each toolset it
  refuses a call that brings no live token, with `GuardViolation`, and runs nothing.

How the token travels from the hook to the guard. The SDK hands the hook's handler only the
arguments (`tool_manager.py:309–314`), then calls the toolset with the call's `RunContext`
(`tool_manager.py:754–759`); that context carries the SDK's `run_id` and the call's
`tool_call_id` (`_run_context.py`), though not always as the same object. So the hook leaves the
token in a ledger it shares with the guards (`ledger.py`), under `(run_id, tool_call_id)`, and the
guard takes it from there: spec 02 dispatch-policy §4, "Refuses unless it holds the token for this
`(run_id, tool_call_id)`". Public API only (spec 01 §6, seam-failure rule).

Where the guard stands (work item 01.13; 01.11 review F6). `DispatchProbe.get_wrapper_toolset` puts
a guard around the run's whole toolset, outermost, so every tool the agent offers is behind it:
function tools, toolsets, capability toolsets and `ToolSearch`'s `search_tools`. A toolset wrapped
with `guard()` stays guarded inside it: that guard checks the call against the token the outermost
guard redeemed, once, and does not redeem it again (a token is single use).
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, NoReturn

from pydantic_ai import AgentRunResult, RunContext
from pydantic_ai.capabilities import (
    AbstractCapability,
    CapabilityOrdering,
    ValidatedToolArgs,
    WrapModelRequestHandler,
    WrapToolExecuteHandler,
)
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models import Model, ModelRequestContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset, ToolsetTool, WrapperToolset

from agentogami.contracts import GovernanceBypass, GuardViolation
from agentogami.testing.seams.ledger import (
    CallKey,
    DispatchLedger,
    Kept,
    ToolCallSignature,
    call_key,
    check_signature,
    response_json,
    result_json,
)
from agentogami.testing.seams.model import ModelGuardProbe
from agentogami.testing.seams.recorder import (
    GuardPass,
    GuardRefusal,
    HookPass,
    HookRefusal,
    ResponseRefusal,
    SeamRecorder,
)


@dataclass
class GuardProbe(WrapperToolset[Any]):
    """The guard toolset: `call_tool` runs the wrapped toolset only with the call's live token,
    minted for this tool and these arguments.

    The guard checks the name it is called with against the name the hook minted for. Compose
    (spec 02) puts the guard outermost on each toolset it builds, so a renaming wrapper (reference's
    `ConflictRenamingToolset`) sits inside it and the guard sees the name the model called.

    It stays a dataclass whose every field is a dataclass field: the SDK rebuilds wrappers with
    `dataclasses.replace(self, wrapped=…)` in `for_run`, `for_run_step` and `visit_and_replace`
    (`toolsets/wrapper.py`), and the copy must keep the same ledger and recorder.

    `outermost` marks the guard `DispatchProbe.get_wrapper_toolset` puts around the run's whole
    toolset: it always redeems, and while the call runs inside it, it lends what it redeemed to the
    first guard of the same ledger that the call reaches, for the same call. That inner guard checks
    the tool and arguments as `redeem` does, records nothing on a pass (the outermost guard
    recorded it), and refuses as any guard does. Lent once: after an inner guard took it, a second
    inner guard, or the call's callable calling a guard again, has nothing to redeem. The limit:
    while no inner guard has taken it (the call's toolset has no `guard()` of its own), the call's
    callable that reaches a guard of the same ledger with its own context, tool and arguments
    takes it and runs a second callable, which only the census names.
    """

    
    # (L94; pattern only): a WrapperToolset dataclass whose extra fields survive `replace`.
    ledger: DispatchLedger
    recorder: SeamRecorder
    outermost: bool = False

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]
    ) -> Any:
        key = call_key(ctx)
        signature = ToolCallSignature.from_call(name, tool_args)
        lent = None if self.outermost else _REDEEMED.get()
        if lent is not None and (lent.ledger is not self.ledger or lent.key != key or lent.passed_on):
            lent = None
        try:
            if lent is not None:
                lent.passed_on = True  # once, pass or refuse, as `redeem` spends a token
                check_signature(key, lent.signature, signature)
            else:
                token = self.ledger.redeem(key, signature)
        except GuardViolation as refusal:
            self.recorder.record(GuardRefusal(ctx.run_id, ctx.tool_call_id, name, str(refusal)))
            self.ledger.refuse(ctx.run_id, refusal)
            raise
        if lent is not None:
            return await super().call_tool(name, tool_args, ctx, tool)
        self.recorder.record(GuardPass(ctx.run_id, ctx.tool_call_id, name, token))
        if not self.outermost:
            return await super().call_tool(name, tool_args, ctx, tool)
        # A ContextVar, so each task of a parallel batch sees only its own call's loan.
        loan = _REDEEMED.set(_Redeemed(self.ledger, key, signature))
        try:
            return await super().call_tool(name, tool_args, ctx, tool)
        finally:
            _REDEEMED.reset(loan)


@dataclass
class _Redeemed:
    """What the outermost guard redeemed, lent to the first inner guard the call reaches."""

    ledger: DispatchLedger
    key: CallKey
    signature: ToolCallSignature
    passed_on: bool = False


# Pattern from hermes-agent@0a374d167 acp_adapter/edit_approval.py:_EDIT_APPROVAL_REQUESTER (L41;
# set and reset, L53–60): state for the call in flight, in a ContextVar set and reset around it.
_REDEEMED: ContextVar[_Redeemed | None] = ContextVar("agentogami_seams_redeemed", default=None)


@dataclass
class DispatchProbe(AbstractCapability[Any]):
    """The kernel capability's stand-in: the outermost `wrap_tool_execute` (design §4.1 rule 9).

    Outermost by an edge to every other capability, not by position alone: an `outermost`
    position ties with any other outermost capability (the SDK adds some itself), and the list
    order then decides. A rival that also claims to wrap every capability makes a cycle, and
    composing the agent fails with `UserError` (`capabilities/_ordering.py:_add_relative_edges`).

    Each call it sees goes to `admit` first, the stand-in for dispatch's decision (design §7.3
    steps 1–5). A call `admit` refuses is recorded as a `HookRefusal`, gets no token, and the
    refusal propagates. A call it admits is recorded (`HookPass`) and gets a token bound to its
    tool and arguments before the handler runs; the token is revoked when the hook returns, used
    or not.

    Its `after_*` hooks run last of all capabilities' (they run in reverse, `combined.py:236–245,
    366, 495`), so they see what the model, or the caller, will see:
    - each raises again a refusal the run had, which a capability may have swallowed (G10);
      `after_run` does so on every path that ends in a result, a recovery by `wrap_run` or
      `on_run_error` included (`agent/__init__.py:1622–1627, 1650–1690`), so a run that takes no
      further tool or model step after the refusal fails too;
    - `after_tool_execute` refuses a result other than the one its `wrap_tool_execute` returned,
      and `after_model_request` a response other than the one the run's model returned (G11):
      the one the model guard kept in the shared ledger (01.12), or, with no model guard on the
      ledger, the one its own `wrap_model_request` returned. Each is kept with its JSON then
      (`ledger.Kept`), so the same object changed in place is refused too (01.12 review, finding
      1); a result with no JSON form cannot be kept, so its `wrap_tool_execute` refuses it. The
      model path's error is `GovernanceBypass`, as the model guard's: spec 01 keeps
      `GuardViolation` for a tool call without a dispatch token (§4.1, errors row).
    - its `before_model_request`, first of all, drops a response kept for an earlier request of the
      run (a retry leaves one: `_agent_graph.py:823–835`), so no request can be answered with it.
      That response is in the history the request carries (the SDK stores it on a retry,
      `_agent_graph.py:829–834`, `:747–753`), so if it changed since the model returned it, the
      request is refused before it reaches a model. `after_run` checks one still kept the same way:
      `run_stream` ends at its first output and sends no retry request.
    """

    recorder: SeamRecorder
    ledger: DispatchLedger = field(default_factory=DispatchLedger)
    _returned: dict[CallKey, Kept] = field(default_factory=dict, init=False, repr=False)
    _responses: dict[str | None, Kept] = field(default_factory=dict, init=False, repr=False)

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="outermost", wraps=(AbstractCapability,))

    def guard(self, toolset: AbstractToolset[Any]) -> GuardProbe:
        """`toolset` behind a guard that redeems this probe's tokens. Inside the guard
        `get_wrapper_toolset` adds, it checks the call against the token that guard redeemed."""
        return GuardProbe(toolset, ledger=self.ledger, recorder=self.recorder)

    def get_wrapper_toolset(self, toolset: AbstractToolset[Any]) -> GuardProbe:
        """The run's whole toolset behind this probe's guard, outermost (01.11 review F6).

        The SDK hands each capability the run's non-output toolset (function tools, toolsets,
        capability toolsets, `prepare_tools` applied) and the first capability in the sorted list
        wraps outermost (`agent/__init__.py:2615–2635`, `capabilities/combined.py:194–201`). This
        probe is first, so its guard is outside every other capability's wrapper, `ToolSearch`'s
        included, and sees each call `ToolManager` makes (`tool_manager.py:740–760`). Output tools
        are added outside it, as they skip the tool hooks too (G5).
        """
        return GuardProbe(toolset, ledger=self.ledger, recorder=self.recorder, outermost=True)

    def model_guard(self, model: Model | None = None) -> ModelGuardProbe:
        """The model guard for an agent this probe governs, sharing its ledger and recorder.
        `model` is the `ModelProbe` compose built, the only model it lets a request reach; without
        it, the guard takes the agent's own."""
        return ModelGuardProbe(self.recorder, self.ledger, model)

    async def admit(self, ctx: RunContext[Any], call: ToolCallPart, args: ValidatedToolArgs) -> None:
        """Admits every call. A seam test overrides it to refuse one by raising: `ApprovalRequired`
        pauses the run (§7.3 step 4), `ModelRetry` sends the reason back to the model."""

    async def wrap_tool_execute(
        self,
        ctx: RunContext[Any],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: ValidatedToolArgs,
        handler: WrapToolExecuteHandler,
    ) -> Any:
        try:
            await self.admit(ctx, call, args)
        except Exception as refusal:
            self.recorder.record(HookRefusal(ctx.run_id, call.tool_call_id, call.tool_name, repr(refusal)))
            raise
        key = call_key(ctx)
        token = self.ledger.mint(key, ToolCallSignature.from_call(call.tool_name, args))
        self.recorder.record(HookPass(ctx.run_id, call.tool_call_id, call.tool_name, token))
        try:
            result = await handler(args)
        finally:
            # A token lives only while its hook runs: one left unused cannot be redeemed later.
            self.ledger.revoke(key, token)
        snapshot = result_json(result)
        if snapshot is None:
            self._refuse_result(ctx, call, "cannot be recorded: it has no JSON form")
        self._returned[key] = Kept(result, snapshot)
        return result

    async def after_tool_execute(
        self,
        ctx: RunContext[Any],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: ValidatedToolArgs,
        result: Any,
    ) -> Any:
        # Off the books first, so a refused run's parallel batch leaves no result behind.
        returned = self._returned.pop(call_key(ctx), None)
        self.ledger.check(ctx.run_id)
        # `returned` is None when `wrap_tool_execute` returned nothing: it raised, and an error hook
        # answered.
        if returned is None or not returned.holds(result, result_json(result)):
            self._refuse_result(ctx, call, "is not the one dispatch returned")
        return result

    def _refuse_result(self, ctx: RunContext[Any], call: ToolCallPart, why: str) -> NoReturn:
        refusal = GuardViolation(f"the result of {call.tool_name} (call {call.tool_call_id}) {why}")
        self.recorder.record(GuardRefusal(ctx.run_id, call.tool_call_id, call.tool_name, str(refusal)))
        self.ledger.refuse(ctx.run_id, refusal)
        raise refusal

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        self._drop_a_stale_response(ctx)
        return request_context

    async def wrap_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        response = await handler(request_context)
        snapshot = response_json(response, ctx)
        if snapshot is not None:  # no JSON form: kept nowhere, so `after_model_request` refuses it
            self._responses[ctx.run_id] = Kept(response, snapshot)
        return response

    async def after_model_request(
        self, ctx: RunContext[Any], *, request_context: ModelRequestContext, response: ModelResponse
    ) -> ModelResponse:
        returned = self._responses.pop(ctx.run_id, None)
        model_returned = self.ledger.take_response(ctx.run_id)
        self.ledger.check(ctx.run_id)
        if self.ledger.model_guarded:
            returned = model_returned
        if returned is None or not returned.holds(response, response_json(response, ctx)):
            self._refuse_response(ctx)
        return response

    async def after_run(self, ctx: RunContext[Any], *, result: AgentRunResult[Any]) -> AgentRunResult[Any]:
        self.ledger.check(ctx.run_id)
        self._drop_a_stale_response(ctx)
        return result

    def _drop_a_stale_response(self, ctx: RunContext[Any]) -> None:
        """Drops the response kept for an earlier request of the run, which no `after_model_request`
        took: a `ModelRetry` from a `wrap_model_request` skips it, and the SDK stores that response
        (`_agent_graph.py:829–834`, `:747–753`). Refuses if it changed since the model returned it."""
        own = self._responses.pop(ctx.run_id, None)
        kept = self.ledger.take_response(ctx.run_id) if self.ledger.model_guarded else own
        if kept is not None and not kept.holds(kept.value, response_json(kept.value, ctx)):
            self._refuse_response(ctx)

    def _refuse_response(self, ctx: RunContext[Any]) -> NoReturn:
        refusal = GovernanceBypass(f"the response in run {ctx.run_id} is not the one the model returned")
        self.recorder.record(ResponseRefusal(ctx.run_id, str(refusal)))
        self.ledger.refuse(ctx.run_id, refusal)
        raise refusal

"""The guard toolset, dispatch's verification point (work item 02.70; spec 02 dispatch-policy §4,
`GuardToolset(WrapperToolset)`; design §4.6 L362, I3; spec 01 App. A.2 G15).

`call_tool` refuses with `GuardViolation`, and runs nothing, unless it holds the live dispatch token
for this `(run_id, tool_call_id)`, minted for this tool and these arguments (their digest is the
prepared action's, 02.71: `ledger.TokenBinding`), and the tool object it is handed is the tool it is
asked for. Every refusal is kept for the run in the ledger, so the
kernel tool capability raises it again if a capability swallows it (G10).

Two guards, as the probes proved (01.11–01.13):
1. the run-level guard, which the capability's `get_wrapper_toolset` puts around the run's whole
   toolset, outermost, redeems the token. It covers what compose does not build: capability
   toolsets, dynamic toolsets and `ToolSearch`'s `search_tools`;
2. a toolset guard, `KernelToolCapability.guard(toolset)`, which compose (02.90) puts outermost on
   every toolset it builds, so a renaming wrapper sits inside it and it sees the name the model
   called. Inside the run-level guard it checks the call against the token that guard redeemed,
   and does not redeem it again; without one, it redeems the token itself.

A token admits exactly one callable run (the probes' F3, closed here). The run-level guard lends
what it redeemed only to the first guard of its ledger on the call's own route to the toolset that
defined the tool (`ToolsetTool.toolset`), found through `WrapperToolset.wrapped` and
`CombinedToolset.toolsets`; and only once. A guard anywhere else, such as one a callable makes or
reaches with its own context, tool and arguments, or the same guard reached again, has nothing to
take, finds the token spent and refuses. When the route cannot be read (a toolset that is neither a
wrapper nor a combination hides it), no guard takes the loan: the call is refused, never let
through twice.
"""

from __future__ import annotations

from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import dataclass
import math
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.toolsets import AbstractToolset, CombinedToolset, FunctionToolset, ToolsetTool, WrapperToolset
from pydantic_ai.toolsets.combined import _CombinedToolsetTool
from pydantic_ai.toolsets.function import FunctionToolsetTool

from agentogami.contracts import EffectClass, GovernanceBypass, GuardViolation
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.dispatch.ledger import CallKey, TokenBinding, TokenLedger, call_key
from agentogami.kernel.dispatch.observer import DispatchObserver
from agentogami.kernel.dispatch.registry import ToolRegistry
from agentogami.kernel.dispatch.prepare import _same_arguments
from agentogami.kernel.dispatch.citations import citation_call
from agentogami.kernel.dispatch.namespaces import namespace_call



# tool-object check added. Adapted
# backend/app/services/mcp_client_service.py:ConflictRenamingToolset (L94; pattern only): a
# WrapperToolset dataclass whose extra fields survive the SDK's `dataclasses.replace(self,
# wrapped=...)` in `for_run`, `for_run_step` and `visit_and_replace` (`toolsets/wrapper.py`).
@dataclass
class GuardToolset(WrapperToolset[Any]):
    """Runs the wrapped toolset only with the call's live token (module docstring)."""

    ledger: TokenLedger
    observer: DispatchObserver | None = None
    run_level: bool = False
    registry: ToolRegistry | None = None
    execution: _ExecutionBinding | None = None

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        """Check the SDK's final definitions before model admission (04.03; G4/G8).

        The pinned SDK prepares function tools and capability definitions inside
        this outer wrapper. ToolExposure later hides scope-denied tools only on
        the wire; those definitions must pass this check too. No callback text
        reaches a refusal, and the existing ledger keeps it for recovery hooks.
        """
        if not self.run_level or self.registry is None:
            return await super().get_tools(ctx)
        try:
            tools = await super().get_tools(ctx)
            for name, tool in tools.items():
                definition = tool.tool_def
                declaration = self.registry.resolve(name)
                # An ordinary function without a declaration still takes the
                # existing dispatch "unknown tool" denial (A2): no token/body.
                # It cannot use any SDK bypass shape, even when scope hides it.
                if (definition.name != name or (declaration is not None and declaration.name != name)
                        or definition.kind != "function" or definition.defer_loading
                        or definition.with_native is not None or definition.unless_native is not None
                        or definition.tool_kind is not None or definition.outer_typed_dict_key is not None
                        or not _function_name_matches(name, tool)):
                    raise GovernanceBypass("unsupported prepared tool definition (G4/G8/G15)")
                # SDK tool_manager.py:execution_mode reads these final definitions
                # before the batch runs. Preparation cannot revoke original ordered
                # producer/consumer scheduling (04.03/02.02d). Metadata is presentation.
                if self.registry._requires_order(name):
                    # The intent must belong to this actual source function, never
                    # a filtered-out same-name sibling found during registration.
                    original = tool.toolset.tools.get(name) if isinstance(tool.toolset, FunctionToolset) else None
                    if original is None or not self.registry._ordered_function_matches(name, original.function):
                        raise GovernanceBypass("unsupported prepared tool definition (G4/G8/G15)")
                    definition.sequential = True
        except Exception:
            refusal = GovernanceBypass("unsupported prepared tool definition (G4/G8/G15)")
            self.ledger.refuse(ctx.run_id, refusal)
            if self.observer is not None:
                self.observer.refused(ctx.run_id, ctx.tool_call_id, "<prepared tools>", str(refusal))
            raise refusal from None
        return tools

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]
    ) -> Any:
        key = call_key(ctx)
        loan = None if self.run_level else _LOAN.get()
        if loan is not None and not self._takes(loan, key):
            loan = None
        redeemed: tuple[str, TokenBinding] | None = None
        try:
            if loan is not None:
                loan.passed_on = True  # once, pass or refuse, as `redeem` spends a token
                loan.binding.check(key, name, tool_args)
            else:
                redeemed = self.ledger.redeem(key, name, tool_args)
            if tool.tool_def.name != name:
                # A toolset runs the tool object it is handed (`FunctionToolset.call_tool` calls its
                # function): another tool's object under this name would run that tool.
                raise GuardViolation(
                    f"call {key[1]} of run {key[0]} names {name} but brings the tool {tool.tool_def.name}"
                )
            checked = loan.binding if loan is not None else redeemed[1]
            if checked.prepared.effect is EffectClass.EXECUTE:
                # I14 / spec 03.22: an EXECUTE declaration never authorizes a
                # client callable on the host, even with a live dispatch token.
                if self.execution is None or not self.execution.permits(name):
                    raise GuardViolation("EXECUTE requires a trusted execution backend")
                if (checked.execution_bound_s is None or not math.isfinite(checked.execution_bound_s)
                        or checked.execution_bound_s <= 0):
                    raise GuardViolation("execution backend requires an admitted time bound")
                from agentogami.kernel.dispatch.capability import authorized_action
                action = authorized_action()
                if action is None or action.prepared != checked.prepared:
                    raise GuardViolation("execution backend requires the admitted action")
        except GuardViolation as refusal:
            self.ledger.refuse(ctx.run_id, refusal)
            if self.observer is not None:
                self.observer.refused(ctx.run_id, ctx.tool_call_id, name, str(refusal))
            raise
        if redeemed is None:  # checked against the run-level guard's loan, recorded there
            with citation_call(key), namespace_call(key):
                if checked.prepared.effect is EffectClass.EXECUTE:
                    return await self.execution.run(action, checked.execution_bound_s)
                return await super().call_tool(name, tool_args, ctx, tool)
        token, binding = redeemed
        if self.observer is not None:
            self.observer.redeemed(ctx.run_id, ctx.tool_call_id, name, token)
        if not self.run_level:
            with citation_call(key), namespace_call(key), _outbound(self.ledger, key, binding):
                if checked.prepared.effect is EffectClass.EXECUTE:
                    return await self.execution.run(action, checked.execution_bound_s)
                return await super().call_tool(name, tool_args, ctx, tool)
        # A ContextVar, so each task of a parallel batch sees only its own call's loan.
        taker = _taker(self.wrapped, tool, self.ledger)
        if checked.prepared.effect is EffectClass.EXECUTE and taker is None:
            # A dynamically contributed tool may have only the run-level guard.
            # It still cannot reach its host callable.
            return await self.execution.run(action, checked.execution_bound_s)
        lent = _LOAN.set(_Loan(taker, key, binding))
        try:
            with citation_call(key), namespace_call(key), _outbound(self.ledger, key, binding):
                return await super().call_tool(name, tool_args, ctx, tool)
        finally:
            _LOAN.reset(lent)

    def _takes(self, loan: _Loan, key: CallKey) -> bool:
        """Whether this guard may check the call against the run-level guard's loan instead of
        redeeming: it is the guard the loan names, for the same call, and no guard took it yet."""
        return loan.taker is self and loan.key == key and not loan.passed_on


def _function_name_matches(name: str, tool: ToolsetTool[Any]) -> bool:
    """A prepared function must still be the original function under its visible name.

    Merely finding the name in the source is insufficient: a callback can hide
    that tool and rename another function to its registered name (04.03/G15).
    FunctionToolset.get_tools retains its original schema/validator in the pinned SDK.
    """
    if not isinstance(tool.toolset, FunctionToolset):
        return True
    original = tool.toolset.tools.get(name)
    if original is None or tool.args_validator is not original.function_schema.validator:
        return False
    # CombinedToolset keeps the defining toolset/validator, but its call route
    # is source_tool, not call_func (pinned SDK combined.py:get_tools/call_tool).
    while type(tool) is _CombinedToolsetTool:
        tool = tool.source_tool
    return (type(tool) is FunctionToolsetTool
            and getattr(tool.call_func, "__self__", None) is original.function_schema)


@dataclass
class _Loan:
    """What the run-level guard redeemed, lent to the one guard on the call's route (`taker`)."""

    taker: GuardToolset | None
    key: CallKey
    binding: TokenBinding
    passed_on: bool = False


# Pattern from hermes-agent@0a374d167 acp_adapter/edit_approval.py:_EDIT_APPROVAL_REQUESTER (L41;
# set and reset, L53–60): state for the call in flight, in a ContextVar set and reset around it.
_LOAN: ContextVar[_Loan | None] = ContextVar("agentogami_dispatch_loan", default=None)


@dataclass
class _Outbound:
    ledger: TokenLedger
    key: CallKey
    binding: TokenBinding
    used: bool = False
    lookup: tuple[str, dict[str, str]] | None = None


_OUTBOUND: ContextVar[_Outbound | None] = ContextVar("agentogami_dispatch_outbound", default=None)


@contextmanager
def _outbound(ledger, key, binding):
    token = _OUTBOUND.set(_Outbound(ledger, key, binding))
    try:
        yield
    finally:
        _OUTBOUND.reset(token)


@contextmanager
def _lookup_outbound(ledger, key, binding, name, args):
    """04.15: one exact internal READ after lookup admission/token acknowledgement.

    The original write binding remains authoritative; this grants only its
    configured lookup and sole reference argument, never nested dispatch.
    """
    token = _OUTBOUND.set(_Outbound(ledger, key, binding, lookup=(name, dict(args))))
    try:
        yield
    finally:
        _OUTBOUND.reset(token)


def check_outbound(ledger: TokenLedger, name: str, args: dict[str, Any]) -> None:
    """04.14: the raw MCP seam consumes the guard's one outbound-call permit."""
    permit = _OUTBOUND.get()
    if permit is None or permit.ledger is not ledger or permit.used:
        error = GuardViolation("MCP tools/call requires its single redeemed dispatch token")
        if permit is not None and permit.ledger is ledger:
            ledger.refuse(permit.key[0], error)
        raise error
    permit.used = True
    ledger.check(permit.key[0])
    try:
        if permit.lookup is None:
            permit.binding.check(permit.key, name, args)
        elif name != permit.lookup[0] or not _same_arguments(permit.lookup[1], args):
            raise GuardViolation("MCP lookup differs from its admitted reference binding")
    except GuardViolation as error:
        ledger.refuse(permit.key[0], error)
        raise


def _taker(start: AbstractToolset[Any], tool: ToolsetTool[Any], ledger: TokenLedger) -> GuardToolset | None:
    """The first guard of `ledger` on the route from `start` to the toolset that defined `tool`."""
    for toolset in _route(start, tool.toolset) or ():
        if isinstance(toolset, GuardToolset) and toolset.ledger is ledger:
            return toolset
    return None


def _route(toolset: AbstractToolset[Any], target: AbstractToolset[Any]) -> list[AbstractToolset[Any]] | None:
    """The toolsets from `toolset` down to `target`, both included, or None if `target` is not in
    its tree. The tree is read as construction.py's `_toolsets` reads it (01.17)."""
    if toolset is target:
        return [toolset]
    if isinstance(toolset, WrapperToolset):
        children: list[AbstractToolset[Any]] = [toolset.wrapped]
    elif isinstance(toolset, CombinedToolset):
        children = list(toolset.toolsets)
    else:
        return None
    for child in children:
        route = _route(child, target)
        if route is not None:
            return [toolset, *route]
    return None

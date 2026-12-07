"""Dispatch's native tool form: `@tool(ToolSpec(...))` on `async def f(action: AuthorizedAction, ctx:
ToolContext) -> ToolOutcome` (work item 02.72; spec 02 dispatch-policy §5 row 02.72; design §5 L387–401,
§7.3 step 6, §12.2 L1227–1258). `agentogami.api` re-exports `tool`. "Native" is spec 02's word for a
tool written in this form (row 02.76: native, legacy-adapter and capability tools); it is not a
provider-run native tool, which the kernel never offers (G8).

- `tool(spec)` declares a tool: it checks the spec and the body when the tool is declared, not at call
  time, and gives a `ToolBinding`, the record a capability's tools already are (spec 04), so compose
  (02.90) registers a client's tools and a capability's the same way.
- `sdk_tool(binding, client_deps=...)` is what the SDK calls. Its parameters are `spec.input_model`'s
  JSON schema, and nothing of `action` or `ctx`. Called with the args the SDK handed on, it calls
  `f(authorized_action(), ToolContext(deps=client_deps))`: the body never sees the model's arguments, only
  the action dispatch authorized (design L1258), whose `prepared.args` are the canonical args. Without
  an authorized action for this tool and this call it raises `GuardViolation` (spec 01 L44: "a tool
  call without a dispatch token") and never runs `f`; the `ToolOutcome` the body returns passes
  through, and dispatch presents its `model_result` (02.71).
- `ToolContext.deps` is the client's own deps (design section 12.2 `ctx.deps.acme`), which compose (02.90)
  hands `sdk_tool` outside contracts, or `None`; never the run's `RunDeps`: those carry the run's
  mutable `RunTally` (its denial count and queued audits) and its stop signal, which client code must
  not reach, so `sdk_tool` refuses them as client deps.

The mechanism is the SDK's `Tool.from_schema(function, name, description, json_schema, takes_ctx=True)`
(pydantic_ai 1.107.1 `tools.py:Tool.from_schema`, L583): a public constructor that takes a prepared JSON
schema, which is what the SDK sends the model (`Tool.tool_def`, L639). Its validator accepts any object
(`core_schema.any_schema()`, L621), so the hooks receive the call's args as the flat dict the model sent:
dispatch validates that dict against `input_model` (a failure is the SDK's counted retry, 02.71 step 1),
prepares and digests it, and the guard checks the args it hands on against the token. Not taken:
- a function whose one parameter is `input_model`: the SDK then sends the model's schema as it is,
  but hands the hooks `{"<parameter>": <model instance>}`, which dispatch can neither validate against
  `input_model` nor prepare as canonical JSON;
- `Tool(function, ...)` with a signature built to match `input_model`: a second schema, made from a
  signature, that can drift from the model's.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.tools import Tool

from agentogami.contracts import AuthorizedAction, GuardViolation, RunDeps, ToolBinding, ToolOutcome, ToolSpec
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.tool_context import ClientToolContext, bind_client_deps
from agentogami.kernel.dispatch.history import detached_history
from agentogami.kernel.dispatch.cancellation import cancellation_reader
from agentogami.kernel.dispatch.citations import citation_token, cite

NativeBody = Callable[[AuthorizedAction, Any], Awaitable[ToolOutcome]]


@dataclass(frozen=True)
class _ToolContext(ClientToolContext):
    """The client's deps and opaque citation binding (04.31), with no SDK context,
    RunDeps, writer, database or caller-chosen run identity (design §5, §10.1)."""

    _citation: object = field(default_factory=object, repr=False)
    _cancelled: Callable[[], bool] = field(default_factory=cancellation_reader, repr=False)
    # Private platform consumer snapshot, never a public ToolContext expansion.
    _messages: tuple[Any, ...] = field(default=(), repr=False)

    def cancellation_requested(self) -> bool:
        return self._cancelled()

    async def cite(self, source_id: str, source: str) -> None:
        await cite(self._citation, source_id, source)


# Pattern from hermes-agent@0a374d167 tools/registry.py:ToolRegistry.register (L666; its checks
# L678–685): a tool is refused when it is declared, naming it, not when the model first calls it.
def tool(spec: ToolSpec) -> Callable[[NativeBody], ToolBinding]:
    """Declares `async def f(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome` as the tool
    `spec` describes (design §12.2 L1236). Raises `TypeError` for anything but a `ToolSpec`, or a body
    that is not an `async def`."""
    if not isinstance(spec, ToolSpec):
        raise TypeError(f"@tool takes a ToolSpec, not {type(spec).__name__}")

    def declare(fn: NativeBody) -> ToolBinding:
        if not inspect.iscoroutinefunction(fn):
            raise TypeError(f"tool {spec.name!r}: its body must be an async def")
        return ToolBinding(spec=spec, fn=fn)

    return declare


def authorized_for(spec: ToolSpec, ctx: RunContext[Any]) -> AuthorizedAction:
    """The action dispatch authorized for this call of this tool. Raises `GuardViolation` (a tool call
    without a dispatch token, spec 01 L44; `GovernanceBypass` is the model path's) when there is none:
    the tool was reached outside dispatch, or from inside another call, whose action names another
    tool, version or call (a nested call inherits the context it was made in)."""
    action = authorized_action()
    if action is None or (action.prepared.tool, action.prepared.tool_version, action.prepared.call_key[1]) != (
        spec.name,
        spec.version,
        ctx.tool_call_id,
    ):
        raise GuardViolation(f"tool {spec.name!r} was called without an action dispatch authorized for it")
    return action


def tool_context_for(spec: ToolSpec, ctx: RunContext[Any], *, client_deps: Any = None) -> _ToolContext:
    """The narrow call-time context for a platform adapter, after authorization."""
    authorized_for(spec, ctx)
    return _ToolContext(deps=client_deps, _citation=citation_token())


def sdk_tool(binding: ToolBinding, *, client_deps: Any = None) -> Tool[Any]:
    """The SDK tool of a declared tool: `input_model`'s schema, and the body called with its
    `AuthorizedAction` and a `ToolContext` whose `deps` are `client_deps` (module docstring). Raises
    `TypeError` when `client_deps` are the run's `RunDeps`."""
    if isinstance(client_deps, RunDeps):
        raise TypeError(f"tool {binding.spec.name!r}: RunDeps are the kernel's, never a tool's deps")
    spec, body = binding.spec, binding.fn
    history_consumer = getattr(body, "_agentogami_platform_history_consumer", False) is True
    # A writer of one shared document runs its batch in order, never beside a sibling writer. Ported from
    # hermes-agent@0a374d167 agent/tool_dispatch_helpers.py:_should_parallelize_tool_batch (L247: a batch holding a
    # non-parallel-safe or path-overlapping writer runs sequentially); the SDK's per-tool `sequential` is that rule.
    ordered_writer = getattr(body, "_agentogami_ordered_writer", False) is True

    # `ctx` is positional-only: the SDK calls `call(run_ctx, **args)`, and a model argument named `ctx`
    # would otherwise collide with it (`TypeError: got multiple values`).
    async def call(ctx: RunContext[Any], /, **_args: Any) -> Any:
        # The args are the ones the guard checked against the token; the body reads them from the
        # authorized action's `prepared.args`, never from here (design L1258). Its context holds the
        # client's deps and none of the run's `RunDeps` (module docstring).
        action = authorized_for(spec, ctx)
        run_deps = getattr(ctx, "deps", None)
        bound = await bind_client_deps(client_deps, run_deps.identity if isinstance(run_deps, RunDeps) else None)
        context = tool_context_for(spec, ctx, client_deps=bound)
        if history_consumer:
            from dataclasses import replace
            try:
                context = replace(context, _messages=detached_history(ctx, sequential=True))
            except RuntimeError:
                return ToolOutcome.no_effect_failure(model_result="proposal history exceeds the bounded batch limit")
        return await body(action, context)

    # Freeze the same original intent as legacy ordered consumers. This tool
    # never publishes acknowledgments; only the existing accepted-result bridge
    # can add completed note producers after dispatch's result-fidelity check.
    if history_consumer or ordered_writer:
        call._agentogami_history_authority = (True, False)

    return Tool.from_schema(
        call,
        name=spec.name,
        description=inspect.getdoc(body),
        json_schema=spec.input_model.model_json_schema(),
        takes_ctx=True,
        sequential=history_consumer or ordered_writer,
    )

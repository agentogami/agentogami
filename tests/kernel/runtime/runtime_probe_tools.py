"""The tool module of the execute and stop tests (T02.32, T02.33): compose imports it by its import path, as it imports a client's
`tools.modules` entries (the test module imports it first, so it is in `sys.modules`).

- `probe.look` is a READ tool in every test run's scope. Its body records the call it was authorized for and
  answers with what the test's `Probe.on_look` returns, `seen <key>` without one. A test's `on_look` looks at
  the store as it is while the tool runs (the frontier, A6) or moves the run on (A5); it records what it saw
  and never asserts, so a failure is the test's, not a failed read's (Hermes's flush-time capture,
  hermes-agent@0a374d167 tests/agent/test_tool_call_incremental_persistence.py L132-178).
- `probe.blocked` is registered but outside every test run's `allowed_tools`: policy denies it, and the run's
  tally counts the denial (dispatch-policy.md section 4, "Denial count").
- `probe.retry` is a READ tool a test run allows by name (`Rig(allowed_tools=...)`): its body records the call
  and raises `ModelRetry` every time, so the SDK answers it with a `RetryPromptPart`, not a `ToolReturnPart`.
- `probe.poll` (02.33) is a READ tool that polls (`ToolSpec.polling`): the same answer every time, which
  the no-progress guard never counts as a repeat.
- `probe.defer` (02.33) is a READ tool whose body defers its call (`CallDeferred`): the SDK run ends with a
  `DeferredToolRequests` output and the call unanswered, what spec 03's approvals leave pending.

All are scoped `tools.read`, the scope of `runtime_harness.principal`.
"""

from __future__ import annotations

from pydantic import BaseModel
from pydantic_ai import CallDeferred, ModelRetry

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class LookArgs(BaseModel):
    key: str = ""


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.look", version="1", input_model=LookArgs,
    effect=EffectClass.READ, scopes=frozenset({"tools.read"}), approval=NEVER,
))
async def look(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Looks `key` up."""
    probe = ctx.deps
    prepared = action.prepared
    key = str(prepared.args.get("key", ""))
    probe.looked.append((prepared.call_key[1], key))
    result = f"seen {key}" if probe.on_look is None else await probe.on_look(prepared)
    return ToolOutcome.success(receipt=None, model_result=result)


@tool(ToolSpec(
    name="probe.retry", version="1", input_model=LookArgs,
    effect=EffectClass.READ, scopes=frozenset({"tools.read"}), approval=NEVER,
))
async def retry(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Always asks the model to try again."""
    prepared = action.prepared
    ctx.deps.looked.append((prepared.call_key[1], str(prepared.args.get("key", ""))))
    raise ModelRetry("nothing found for that key yet")


@tool(ToolSpec(
    name="probe.blocked", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"tools.read"}), approval=NEVER,
))
async def blocked(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """A tool no test run is allowed: policy denies it before it runs."""
    ctx.deps.looked.append((action.prepared.call_key[1], "blocked"))
    return ToolOutcome.success(receipt=None, model_result="ran")


@tool(ToolSpec(
    name="probe.poll", version="1", input_model=LookArgs,
    effect=EffectClass.READ, scopes=frozenset({"tools.read"}), approval=NEVER, polling=True,
))
async def poll(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Polls `key`: still pending."""
    prepared = action.prepared
    ctx.deps.looked.append((prepared.call_key[1], str(prepared.args.get("key", ""))))
    return ToolOutcome.success(receipt=None, model_result="still pending")


@tool(ToolSpec(
    name="probe.defer", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"tools.read"}), approval=NEVER,
))
async def defer(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Defers its call: the run ends with the call unanswered."""
    ctx.deps.looked.append((action.prepared.call_key[1], "deferred"))
    raise CallDeferred()

"""Layer 5: the tool definitions the model sees, from the run's scope (work item 02.96; compose-context.md
section 4 "context contributions" and section 5 row 02.96; design section 10.1 L981-1000, section 4.6 L363,
I4, section 14 #17; spec 02 dispatch-policy section 4 L49).

The model is offered the tools of the run that `RunScope.allowed_tools` names, sorted by name, and no
other. Dispatch still re-checks every call at execution (design section 10.1 L991): authority is checked
twice, so the list is the first check and `policy.evaluate` the second.

The filter hides tools from the model's request ONLY. It does not filter the run's tools: the toolsets stay
whole, and no `prepare_tools` hook or `FilteredToolset` is used, because filtering the run's tools also
blocks their execution (pydantic_ai 1.107.1 `capabilities/abstract.py:prepare_tools`: "the result flows
into both the model's request parameters and `ToolManager.tools`, so filtering also blocks tool
execution"). A call the model makes anyway to a tool filtered that way would be the SDK's "unknown tool"
retry, which never reaches dispatch: `evaluate` would not deny it, and nothing would count or audit it
(A7: the hidden tool is denied if called, with the census decision `deny`). With the run's tools whole, the
call reaches `wrap_tool_execute`, where policy denies it as outside the scope and the run's tally counts
the denial like any other.

`ToolExposure` filters in `wrap_model_request`, the last hook before the model, not in
`before_model_request`. Every capability's `before_model_request` runs before any `wrap_model_request`, and
the wraps run in capability order, the first outermost (`capabilities/combined.py:349-357, 373-383`), so
the exposure, placed after every client capability and before the model guard (`compose/engine.py`), sees
the request as the last client wrap left it. A client capability that adds a definition in either hook
cannot put a hidden tool back. The exposure asks for the innermost tier, so a client capability that
claims it too still sorts before it (the SDK keeps list order within a tier, and compose lists it last
but for the guard, which the SDK orders after every other capability).

It fails closed. Without `RunDeps` in the run's deps there is no scope to read, so no function tool is
shown: a run is never offered a tool because its scope was missing. Ordinary output tools are not touched: they are
data only (G5), not tools of the run. The request the exposure receives is not changed in place; it hands
the next hook a copy with the function tools replaced.

The step-limit summary (02.65) is sent with no tools: on the one request runtime marks as the summary
(`budget.summary_request`, read with `summarizing`), the exposure offers no function or data output tool. The switch is
here, not in the request tail, because this hook owns the tool list the model sees and is the last before the
model guard, so no client capability can put a tool back; with no tool definition the SDK sends no `tools` and
no `tool_choice` on any wire. Only the request is changed: the run's tools stay whole, so a call the model makes
anyway reaches dispatch, which refuses it with the stop's reason (`runtime/lifecycle.py:_frontier`). opencode
does the same on its last step: no tool materialized, `tools: []` and `toolChoice: "none"`
(opencode@aec0b9a packages/core/src/session/runner/llm.ts L203, L221-222).

W8 (B2 render): the list is one fixed list per mode, the run's own scope sorted by name. (2026-10-18) had
offered one list for a whole session, the union across modes, to spare a Work-to-Chat switch a cache rewrite; the design
conversation then sent 70 tools (about 82 KB, 22k tokens) in Work and in Chat while Chat refused 17 of them, and Home sent 26
for 8 that worked. A conversation that stays in one mode keeps its prefix (same names, same order, same bytes on every
request), and a switch rewrites it once. `recommend_work` is offered where Work adds capabilities the run lacks (Chat) and
nowhere else, so no tool is listed that the mode refuses. A child run and the step-limit summary keep the run's own scope, as
before.

On a public channel (the chat page and widget, `/v1`, MCP; the host names their
session prefixes, `Composer(_text_only_sessions=...)`) the question card is not offered, so the model asks in its text. A
conversation whose history already calls the card keeps its definition, so no request names a tool it does not define (an
agent with no function tools would otherwise send tool calls with no `tools`); such a conversation is not repaired: a new one
is. (Issue #103): the same holds in every session of a customer agent (`spec.audience != "internal"`, compose's
`questions_off`), so its self-test and Studio try-out are offered what its visitors are, and test what they see; an internal
agent and the brain keep the card in Studio and lose it only on the public prefixes. Those surfaces
show text only (renders a card as text), and on the anthropic gateway every turn after a card turn first cost
about 88,000 input tokens and drew the gateway's "I'm Claude Code", then, after release ec6c389c, failed with the gateway's
`authentication_error` (3 of 3 turns; the same flow without a card, and on the older agent, worked). Only an internal agent's
sessions off the public prefixes keep the card (the brain, staff agents in Studio). Only the request changes: the card stays an output type of the run.

Layer 4 (skill metadata) has no code here: it is an empty slot until spec 04 fills it (listed
skills only).

Benchmark: tool exposure -> hermes-agent@0a374d167 model_tools.py:get_tool_definitions (L214-253) and
tools/registry.py:ToolRegistry.get_definitions (L843-857: the tools a run is offered are the selected
names, in `sorted` order; a name with no registered tool is left out): the same, with the selection being
the run's `RunScope` (`policy.exposed`) instead of toolsets and `check_fn`. Its callers get a shallow
copy because a shared list that downstream code appends to made providers that enforce unique tool names
answer HTTP 400 (L231-233, L251-253, #17335): the list here is a new one on every request, and each name
is in it once. Its "dynamic schema rewrites" (L344-347) take care that one tool's description never names
an absent tool; tool descriptions are the client's own text here, so that stays the client's. opencode@aec0b9a
packages/opencode/src/session/llm/request.ts:resolveTools (L210-216) filters the tools by permission before
the request, and the request lists them sorted by name (L184): the same two steps. Not taken: Hermes's
tool search, which defers tools behind a search tool (research C11), and opencode's `_noop` tool for GitHub
Copilot (L159-175, a provider quirk).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering, WrapModelRequestHandler
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.output import OutputContext

from agentogami.contracts import RunDeps, RunScope, ToolSpec
from agentogami.kernel.budget import summarizing
from agentogami.kernel.context.work import WorkRecommendation, work_candidates
from agentogami.kernel.policy import exposed

__all__ = ["ToolExposure", "visible_tools"]


# Adapted from hermes-agent@0a374d167 tools/registry.py:ToolRegistry.get_definitions (L843-857: `for name in
# sorted(tool_names)`, a name with no entry skipped) and model_tools.py:get_tool_definitions (L251-253: a
# new list for the caller), with changes: the names are `policy.exposed`'s (the scope's, sorted), and the
# result is the SDK's `ToolDefinition`s, the first one listed for a name.
def visible_tools(scope: RunScope, tool_defs: Sequence[ToolDefinition]) -> list[ToolDefinition]:
    """The definitions in `tool_defs` whose names `scope` allows (`policy.exposed`), sorted by name: one
    order whatever order the toolsets list them in, so the prefix the provider caches stays the same
    (02.97). Each name once (the first definition listed), and a new list on every call."""
    first: dict[str, ToolDefinition] = {}
    for tool_def in tool_defs:
        first.setdefault(tool_def.name, tool_def)
    return [first[name] for name in exposed(scope, first.keys())]


def _called(messages: Sequence[Any], name: str | None) -> bool:
    """Whether a response in `messages` calls the tool `name` (a conversation that already holds a card keeps the card's
    definition, so its history never names a tool the request does not define)."""
    return name is not None and any(
        isinstance(message, ModelResponse) and any(getattr(part, "tool_name", None) == name and getattr(part, "part_kind", "")
                                                   == "tool-call" for part in message.parts)
        for message in messages)


class ToolExposure(AbstractCapability[Any]):
    """Offers the model only the run's tools that its `RunScope` allows (see the module docstring).
    Compose places it after every client capability and before the model guard (`build_engine`).

    Fails closed: when the run's deps are not `RunDeps`, no function tool is offered."""

    def __init__(self, work_tools: Sequence[tuple[ToolSpec, str]] = (), *, text_only_sessions: Sequence[str] = (),
                 card_tool: str | None = None, questions_off: bool = False, unlisted: frozenset[str] = frozenset(),
                 held: Any = None) -> None:
        self._work_tools = tuple(work_tools)
        # Names left out of every request's list although the scope allows them (a tool another tool calls as a dispatched
        # child: dispatch and the scope still decide every call); it only takes away from the list
        self._unlisted = frozenset(unlisted)
        # The tools a pinned skill holds back (`compose/on_demand.py:HeldTools`), left out of a request until the
        # conversation opened their skill; the run's tools stay whole, so a call to one reaches dispatch, which refuses it
        self._held = held
        # A run whose session starts with one of these prefixes (the host's public channels) is not offered the
        # question card `card_tool`: those surfaces show text only, and a card turn broke the turns after it there.
        self._text_only = tuple(text_only_sessions)
        self._card_tool = card_tool
        # The agent is a customer agent, whose visitors are never offered the card on any channel, so none of its
        # sessions (the self-test, the Studio try-out) is: they test what a visitor gets. Same rule as the prefixes.
        self._questions_off = questions_off

    async def before_output_process(self, ctx: RunContext[Any], *, output_context: OutputContext, output: Any) -> Any:
        if isinstance(output, WorkRecommendation) and (
            summarizing() is not None or output.required_capability not in work_candidates(ctx.deps, self._work_tools)
        ):
            raise ModelRetry("Recommend only an offered Work capability, or answer normally.")
        return output

    def get_ordering(self) -> CapabilityOrdering:
        """The innermost tier, so no client capability that asks for a place sorts after it."""
        return CapabilityOrdering(position="innermost")

    def _functions(self, ctx: RunContext[Any], tool_defs: Sequence[ToolDefinition]) -> list[ToolDefinition]:
        """The function tools a request of this run offers: the scope's, less the unlisted and the held ones (and, for a child,
        `create_schedule`). Fails closed without `RunDeps`."""
        deps = ctx.deps
        if not isinstance(deps, RunDeps):
            return []
        shown = visible_tools(deps.scope, tool_defs)
        if self._unlisted:
            shown = [tool for tool in shown if tool.name not in self._unlisted]
        if self._held is not None and shown:
            closed = self._held.closed(ctx.messages, deps.scope.allowed_tools,
                                       child=deps.identity.parent_run_id is not None or deps.scope.depth > 0)
            shown = [tool for tool in shown if tool.name not in closed]
        # 04.80 / even a trusted fixture or malformed scope cannot
        # offer schedule creation to a child. Dispatch/body still refuse it.
        if deps.identity.parent_run_id is not None or deps.scope.depth > 0:
            shown = [tool for tool in shown if tool.name != "create_schedule"]
        return shown

    def _outputs(self, ctx: RunContext[Any], tool_defs: Sequence[ToolDefinition], messages: Sequence[Any]) -> list[ToolDefinition]:
        """The output tools a request of this run offers (no card on a text-only surface; `recommend_work` only with
        an offered Work capability, its enum narrowed to them)."""
        deps = ctx.deps
        candidates = work_candidates(deps, self._work_tools)
        outputs = []
        text_only = ((self._questions_off or (bool(self._text_only) and isinstance(deps, RunDeps)
                                              and deps.identity.session_id.startswith(self._text_only)))
                     and not _called(messages, self._card_tool))
        for definition in tool_defs:
            if text_only and definition.name == self._card_tool:
                continue   # No question card on a public channel or for a customer agent; it asks in text
            if definition.name != "recommend_work":
                outputs.append(definition)
            elif candidates:
                # reference skill_search names gated capabilities without enabling
                # them. Copy this request's schema; never mutate shared SDK data.
                schema = definition.parameters_json_schema
                properties = dict(schema["properties"])
                properties["required_capability"] = {**properties["required_capability"], "enum": list(candidates)}
                outputs.append(replace(definition, parameters_json_schema={**schema, "properties": properties}))
        return outputs

    def offered_names(self, ctx: RunContext[Any], tool_defs: Sequence[ToolDefinition]) -> list[str]:
        """The names of `tool_defs` (the run step's tools, function and output) that this run's request offers, sorted:
        what an answer to a call of an unknown tool name may list (dispatch's `after_node_run`), so it never names a tool the
        model was not given (a hidden one, a held one)."""
        if summarizing() is not None:
            return []
        functions = self._functions(ctx, [tool for tool in tool_defs if tool.kind == "function"])
        outputs = self._outputs(ctx, [tool for tool in tool_defs if tool.kind == "output"], ctx.messages)
        return sorted({tool.name for tool in (*functions, *outputs)})

    async def wrap_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        parameters = request_context.model_request_parameters
        if summarizing() is not None:  # the step-limit summary (02.65): no tool, on this one request
            shown: list[ToolDefinition] = []
            # 05.15 / terminal questions are data output tools on ordinary
            # turns, but the one closing summary must remain text-only.
            parameters = replace(parameters, output_tools=[], allow_text_output=True)
        else:
            shown = self._functions(ctx, parameters.function_tools)
            parameters = replace(parameters, output_tools=self._outputs(ctx, parameters.output_tools, request_context.messages))
        return await handler(
            replace(request_context, model_request_parameters=replace(parameters, function_tools=shown))
        )

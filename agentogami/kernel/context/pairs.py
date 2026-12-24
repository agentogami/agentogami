"""The pair-integrity validator: no request reaches the gateway with a tool call whose result is missing, or a
result whose call is missing (work item 02.98; invariant I13, design L534; design section 10.1 L997-1001;
compose-context.md section 5 row 02.98 and section 6 I13).

A pair. A tool call is a `ToolCallPart` of a `ModelResponse` (a function tool's, and the SDK's local tool-search
and capability-load calls, which subclass it). Its result is a part of the requests that follow that response, up
to the next response, with the call's `tool_call_id`: a `ToolReturnPart`, or a `RetryPromptPart` that names a tool
(the SDK's answer to a call the model must try again; one with no tool name is user text, not a result). A
request's pairs are whole when each call is answered exactly once in the requests right after its response, and
each result answers a call of the response right before it. A user turn (a `UserPromptPart`, or a retry prompt
with no tool name) closes the open calls, as a `user` message does in Hermes: a result behind it is an orphan, and
both providers reject that wire (the SDK itself puts the results first in a request). The provider's own calls and
results (`NativeToolCallPart`, `NativeToolReturnPart`) sit together in one response and are not checked.
`split_pairs` lists the call IDs of every split: an unanswered call, an orphaned result, a second result for one
call.

Where. `PairIntegrity` is a kernel capability whose `wrap_model_request` checks the request it is handed and hands
that very request on. Compose lists it after every client capability and right before the request tail, in the
innermost tier (`compose/engine.py`), and `check_engine` holds it there by identity: a client capability after it
is refused at build (`SpecRejected`) and at run start (`Composer.check`: `GovernanceBypass`). So it sees,
in pydantic_ai 1.107.1:

- the output of every `before_model_request` hook, client `ProcessHistory` processors among them: the SDK runs
  them all, in capability order (`capabilities/combined.py:CombinedCapability.before_model_request` L349-357),
  before any `wrap_model_request` (`_agent_graph.py:ModelRequestNode._prepare_request` L895-917, then
  `_make_request` L816 and `stream` L671);
- the change of every client `wrap_model_request`, each of which wraps it from outside
  (`CombinedCapability.wrap_model_request` L373-383: the first capability outermost);
- the request as the SDK's cleanup merged it (`_clean_message_history`, `_prepare_request` L928).

Inside it come the request tail (layers 7-8: 02.97, 02.99), which adds user text after the history on a copy,
and the tool exposure (layer 5), which reads only the tool definitions: neither moves a pair. 02.99's untrusted
labels must keep each labelled result's part and its `tool_call_id` (`replace(part, content=...)`), as the spill
does.

On a split it stops the run with `LimitReached(context)`: nothing is sent, admitted or stored, and runtime ends
the run `limit_reached(context)` with its partial output, as for the gateway's fit stop (`runtime/lifecycle.py:
_drive`). It never repairs. The warning names the run and the split call IDs, never content.

Stored messages never change. /04.75 shortening runs as a copy-only
projection in this bound hook, after optional compaction; this check validates
the resulting pairs before the gateway. It changes no arguments or pair IDs.

Deferred calls (spec 03). A call waiting on an approval is not a split: when a call is deferred, the SDK ends the
run with `DeferredToolRequests` (in stage 2 runtime fails such a run, `lifecycle.py` L776-778), so no request is
sent while it is pending; the resumed run answers it from the stored decision (`DeferredToolResults`) in the
request right after the call. If spec 03 ever sends a request while a call is pending, it hands `split_pairs` the
pending call IDs to leave unanswered.

Fit. Nothing here shrinks a request: compaction is spec 04's, and in stage 2 a request that cannot fit its model's
window is stopped, per attempt and before admission, by the gateway's fit check (`gateway/model.py:
_refuse_what_cannot_fit`, 02.53; design section 10.1 L997). The validator comes first, so a split request is
stopped before the gateway estimates it.

Benchmark: hermes-agent@0a374d167 agent/agent_runtime_helpers.py:sanitize_api_messages (L3118-3129), run on the
per-call copy of every request, "unconditionally ... so orphaned tool results from session loading or manual
message edits are always caught" (agent/turn_request_assembly.py L155-157), its pair rule
`_pair_tool_calls_positionally` (L2923-2994). Changes: the split is refused, not repaired. Hermes drops orphaned
results and adds a stub result ("[Result unavailable — see context summary above]") for an unanswered call; here
a stub is an invented tool result (design section 8.6 L897: "Never invent tool results"), a dropped result sends
another history than the stored one, checks fail closed, and I13 stops a request that cannot be
fitted safely with `limit_reached(context)`. Hermes's preflight gate stops a run the same way when its context
cannot hold the request (agent/turn_preflight_gate.py:run_preflight_gate L46-58); its compression branch
(L60-102) is spec 04's.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from collections import Counter
from collections.abc import Sequence
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering, WrapModelRequestHandler
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequestPart,
    ModelResponse,
    RetryPromptPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext

from agentogami.contracts import LimitReached, LimitReason, RunDeps
from agentogami.kernel.context.shortening import shorten_tool_results
from agentogami.kernel.events.result_insert import keep_placed
from agentogami.kernel.context.projection_guard import pending_projection

__all__ = ["PairIntegrity", "split_pairs"]

log = logging.getLogger(__name__)


def _is_result(part: ModelRequestPart) -> bool:
    """A tool result: a `ToolReturnPart`, or a `RetryPromptPart` that names a tool."""
    return isinstance(part, ToolReturnPart) or (isinstance(part, RetryPromptPart) and part.tool_name is not None)


def split_pairs(messages: Sequence[ModelMessage]) -> list[str]:
    """The `tool_call_id` of every split pair in `messages`, in order: each result in a request that answers no
    open call of the response before it (an orphan, a second answer, a result after user text, or a result before
    any response), and each call of a response that the requests after it, up to the next response or the next
    user turn, leave unanswered. `[]` is a history
    whose pairs are whole (see the module docstring)."""
    # Pattern from hermes-agent@0a374d167 agent/agent_runtime_helpers.py:_pair_tool_calls_positionally (L2923-2994):
    # one walk; a response opens its calls, which only the results right after it answer, each once; the next
    # response closes them, and so does the end, and so does a user turn. Changes: the SDK's messages, not chat
    # roles (a request holds results and user text together, the SDK putting the results first,
    # `_clean_message_history`: user text closes the calls the results after it would have answered, as a `user`
    # message does in Hermes), one ID per call (Hermes's alias variants are its providers'), and the splits are
    # reported, never repaired.
    split: list[str] = []
    open_calls: Counter[str] = Counter()
    for message in messages:
        if isinstance(message, ModelResponse):
            split.extend(open_calls.elements())
            open_calls = Counter(part.tool_call_id for part in message.parts if isinstance(part, ToolCallPart))
            continue
        for part in message.parts:
            # A user turn closes the open calls (hermes-agent agent/agent_runtime_helpers.py L2981-2983, in L2923).
            if isinstance(part, UserPromptPart) or (isinstance(part, RetryPromptPart) and part.tool_name is None):
                split.extend(open_calls.elements())
                open_calls = Counter()
                continue
            if not _is_result(part):
                continue
            if open_calls[part.tool_call_id] > 0:
                open_calls[part.tool_call_id] -= 1
            else:
                split.append(part.tool_call_id)
    split.extend(open_calls.elements())
    return split


def _shortened(history, source):
    """04.75's copy-only shortening (`source`: the run's stored history); a reply marker whose tool result it cut reads as
    the placed text (`result_insert.keep_placed`), so a later turn never shows a marker whose result it can no longer see."""
    return keep_placed(history, shorten_tool_results(history, source))


class PairIntegrity(AbstractCapability[Any]):
    """Stops a request whose tool calls and results do not pair, before the gateway (see the module docstring).
    Compose places it after every client capability and right before the request tail (`build_engine`)."""

    def get_ordering(self) -> CapabilityOrdering:
        """The innermost tier, with the tail and the exposure: after every client capability that asks for a place."""
        return CapabilityOrdering(position="innermost")

    async def wrap_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        # 04.75: deterministic, copy-only shortening inside this already-bound
        # hook. Optional compaction ran first; validate the resulting pairs last.
        candidate = pending_projection.get()
        def validate(history):
            messages = _shortened(history, ctx.messages)
            split = split_pairs(messages)
            if split:
                deps = ctx.deps
                log.warning(
                    "the request splits a tool call from its result, refused before the gateway: run_id=%s call_ids=%s",
                    deps.identity.run_id if isinstance(deps, RunDeps) else None, ",".join(split))
                raise LimitReached(LimitReason.CONTEXT)
            return messages
        messages = _shortened(request_context.messages, ctx.messages)
        split = split_pairs(messages)
        if candidate is not None:
            if split:
                candidate.rejected = True
                messages = validate(candidate.original)
            candidate.after_pairs(messages, validate)
        elif split:
            validate(messages)
        if messages != request_context.messages:
            request_context = replace(request_context, messages=messages)
        return await handler(request_context)

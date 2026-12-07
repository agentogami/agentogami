"""A run's output never comes from another run: the SDK's recovery after an empty response stays inside the SDK
run (work item 02.33b; runtime-hosts.md section 5 row 02.33; design section 7.1 L555 and "Ending a segment" L565-567;
the 02.98 review's Info-6).

The SDK's case. When the model answers with an empty or thinking-only response, pydantic_ai 1.107.1 looks back for
text before it asks again: text the model wrote beside tool calls, which the SDK set aside to run the tools
(`_agent_graph.py:CallToolsNode._run_stream` L1153-1164). Its scan (`_recover_text_from_message_history`,
L1300-1320) reads the whole history the run was given, and runtime gives it the session's earlier completed runs
(`runtime/lifecycle.py:_history`). So a run whose own responses carried no text completed with an earlier run's
answer.

The check. Recovered text goes through `_handle_text_response` and the capabilities' output process hooks
(`_output.py:run_output_with_hooks` L306-363, `run_output_process_hooks` L182-226). `RecoveryInRun.before_output_
process` raises `ModelRetry` when the run's last response is empty or thinking-only (the SDK's recovery case,
L1102-1105) and the response the SDK's scan takes the text from is not one this SDK run wrote.
`run_output_process_hooks` wraps it as a `ToolRetryError`, and the SDK drops the recovered text (L1162-1164) and asks
again, as for an empty response with nothing to recover: the empty request (L1166-1173) within the run's output
retries (`GraphAgentState.consume_output_retry`: once they are spent, `UnexpectedModelBehavior`, and runtime ends the
run `failed`), or, for a thinking-only response, its retry prompt (L1175-1176, L1240-1249). The hook's own retry
text is dropped there. Every other output passes: a final answer is in the run's last response, so the check reads
one message.

The run's start: the SDK's own stamp. A response is this SDK run's when `ModelResponse.run_id == ctx.run_id`: the SDK
stamps every response it appends (`ModelRequestNode._append_response` L1017-1025, `_utils.py:fill_run_metadata`
L399-408) and reads the stamp itself to find a run's new messages (`_first_new_message_index` L2184-2202,
`_first_run_id_index` L2176-2181). Each SDK run has a new id, so no earlier run's response carries it. A position
could be moved: history processors (a client `ProcessHistory`, and spec 04's compaction) replace the history the SDK
keeps (`_prepare_request` L917), so a count of the messages runtime handed in is off as soon as one inserts a message
before the run, and "the last request with a user prompt" falls back into an earlier run when one keeps the session's
head and summarizes the run's own prompt away (Hermes's compressor keeps the first messages, `agent/
context_compressor.py` L2772 `protect_first_n`, and can summarize the last user message with its reply,
L4711-4716). A processor that rebuilds a response drops its stamp, and the SDK only asks again. 02.97's volatile
text rides on the request copy (`context/tail.py`), never in the history read here.

One segment. The SDK run is one segment of the run (design section 7.1 L555: each claim opens a segment that records
the SDK's own run ID), so a resumed run (02.35) recovers only text its own segment wrote: text an earlier segment wrote
beside a call is not recovered, and the model is asked again. Hermes's fallback is the live turn's state, which a
restart loses too.

Its place: compose lists it after every client capability, before the pair-integrity validator, in the innermost
tier (`compose/engine.py`), and `check_engine` holds it among the capabilities by identity. Its place is free:
`before_output_process` runs for every capability in order, none wrapping another
(`capabilities/combined.py:CombinedCapability.before_output_process` L602-612), so no client capability can keep it
from running.

Benchmark: hermes-agent@0a374d167 agent/turn_empty_response.py:recover_empty_response (L182-193: the text of the
turn's last tool round, `_last_content_with_tools`, is the answer when the response after it is empty), set only by
the turn's own tool round (agent/turn_tool_round.py L256-272), reset at each turn's start (agent/turn_context.py
`_PER_TURN_RESET_STATE` L602, applied at L1072) and after compaction (agent/turn_context_compaction.py:
_reset_retry_state_after_compaction L58-64). Changes: the SDK keeps its recovery and its scan; the kernel refuses only
text from outside the SDK run, and the SDK's re-ask takes over. Hermes uses the fallback only when every tool of that
round was housekeeping (L183) and nudges otherwise (L195-218); the SDK recovers text beside any call, which stays the
SDK's. Hermes drops the fallback after a compaction; here a response a compaction keeps keeps its stamp.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ModelMessage, ModelResponse, NativeToolCallPart, TextPart, ThinkingPart
from pydantic_ai.output import OutputContext

from agentogami.contracts import RunDeps

__all__ = ["RecoveryInRun", "recovered_elsewhere"]

log = logging.getLogger(__name__)


# Ported from pydantic_ai 1.107.1 _agent_graph.py:CallToolsNode._recover_text_from_message_history (L1300-1320), with
# changes: it returns the response the text comes from, not the text.
def _recovery_source(messages: Sequence[ModelMessage]) -> ModelResponse | None:
    """The response whose text the SDK's scan recovers from `messages`: the last one with text, a provider tool call
    clearing the text before it; None when no response has any."""
    for message in reversed(messages):
        if isinstance(message, ModelResponse):
            text = ""
            for part in message.parts:
                if isinstance(part, TextPart):
                    text += part.content
                elif isinstance(part, NativeToolCallPart):
                    text = ""
            if text:
                return message
    return None


def recovered_elsewhere(messages: Sequence[ModelMessage], run_id: str | None) -> bool:
    """Whether the SDK run `run_id`, whose history is `messages`, is taking as its output text that the SDK recovered
    from a response another SDK run wrote: its last response is empty or thinking-only (`_agent_graph.py`
    L1102-1105), and the response the SDK's scan recovers text from does not carry `run_id` (see the module
    docstring)."""
    last = next((message for message in reversed(messages) if isinstance(message, ModelResponse)), None)
    if last is None or not all(isinstance(part, ThinkingPart) for part in last.parts):
        return False
    source = _recovery_source(messages)
    return source is not None and source.run_id != run_id


class RecoveryInRun(AbstractCapability[Any]):
    """Refuses an output the SDK recovered from another run's response, so the SDK asks again (see the module
    docstring). Compose lists it after every client capability, before the pair-integrity validator.

    It assumes runtime's driving of the run (`runtime/lifecycle.py`: `iter`, `node.stream` and `next`): `ctx.messages`
    holds the response being checked only on the `CallToolsNode` path, and `run_stream()` runs its final check before
    the SDK adds that response (`pydantic_ai/result.py:validate_response_output` L243-305), so under `run_stream()` the
    check would read the response before it and could refuse a valid output; an agent driven by `run_stream()` is
    unsupported."""

    def get_ordering(self) -> CapabilityOrdering:
        """The innermost tier, with the validator, the tail and the exposure: after every client capability that asks
        for a place."""
        return CapabilityOrdering(position="innermost")

    async def before_output_process(
        self,
        ctx: RunContext[Any],
        *,
        output_context: OutputContext,
        output: Any,
    ) -> Any:
        if recovered_elsewhere(ctx.messages, ctx.run_id):
            deps = ctx.deps
            log.info(
                "an empty response recovered text from another run's response, refused: run_id=%s",
                deps.identity.run_id if isinstance(deps, RunDeps) else None,
            )
            # The SDK's own retry text (`_agent_graph.py` L1243-1245), should the retry ever reach the model.
            raise ModelRetry("Please return text or call a tool.")
        return output

"""Compaction cut planning (04.70; design section 10.1; brain-growth 4.5).

"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters

from agentogami.contracts import LimitReached, LimitReason
from agentogami.kernel.context.pairs import split_pairs
from agentogami.kernel.events.estimate import estimate_request_tokens

# Existing cap, OBSERVED: agentogami/config.py:SUMMARIZER_INPUT_MAX_CHARS;
# adapted from WindowContextManager._summarize_via_model, not a new parameter.
SUMMARY_INPUT_MAX_CHARS = 200_000


def compaction_threshold(window: int) -> int:
    """'s window threshold, including the exact 512K boundary (decimal K)."""
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        raise ValueError("a context window must be a positive integer")
    # Ported from hermes-agent@0a374d167 agent/context_compressor.py:
    # _effective_threshold_percent (L2723) / _compute_threshold_tokens (L2737),
    # with changes: specifies the raw window and exact 75%/50% ratios;
    # the gateway's independent fit check reserves output headroom.
    return max(1, window * (3 if window < 512_000 else 2) // 4)


def compaction_tail(window: int) -> int:
    """Hermes's lean tail target; whole turns/groups can require a larger tail."""
    compaction_threshold(window)
    # Ported from hermes-agent@0a374d167 agent/context_compressor.py:
    # ContextCompressor.tail_token_budget (L2203-2212), with changes: integer arithmetic.
    return max(10_000, min(25_000, window // 40))


@dataclass(frozen=True)
class CompactionPlan:
    cut: int
    tail: list[ModelMessage]


def plan_compaction(
    messages: Sequence[ModelMessage], *, window: int, input_tokens: int,
) -> CompactionPlan | None:
    """Choose a whole prefix once the trigger fires; keep at least three user turns.

    A large required turn or atomic tool group wins over the tail target. If it
    leaves no prefix, return None and let the ordinary gateway fit check decide.
    """
    if input_tokens < compaction_threshold(window):
        return None
    if split_pairs(messages):
        raise LimitReached(LimitReason.CONTEXT)
    turns = [i for i, m in enumerate(messages) if isinstance(m, ModelRequest)
             and any(isinstance(p, UserPromptPart) for p in m.parts)]
    if len(turns) <= 3:
        return None
    cut = len(messages)
    tokens = 0
    target = compaction_tail(window)
    while cut > 0 and tokens < target:
        cut -= 1
        tokens += estimate_request_tokens([messages[cut]], ModelRequestParameters())
    cut = min(cut, turns[-3])
    # Ported from hermes-agent@0a374d167 agent/context_compressor.py:
    # ContextCompressor._align_boundary_backward (L4640-4648), with changes:
    # SDK requests can hold parallel results alongside user text. A boundary
    # through the final result belongs to its parent response's atomic group.
    parent = 0
    pending = 0
    for index, message in enumerate(messages):
        if isinstance(message, ModelResponse):
            pending = sum(isinstance(p, ToolCallPart) for p in message.parts)
            parent = index
        elif pending:
            if parent < cut <= index:
                cut = parent
            pending -= sum(isinstance(p, ToolReturnPart) or
                           (isinstance(p, RetryPromptPart) and p.tool_name is not None) for p in message.parts)
    if cut <= 0:
        return None
    return CompactionPlan(cut=cut, tail=list(messages[cut:]))

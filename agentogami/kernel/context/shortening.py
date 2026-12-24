"""Deterministic tool-result projection (04.75; brain-growth 4.5; I13).

Runs in the bound pair validator, after optional compaction, before final pair
validation and the gateway. No model, store or mutable cursor: originals and
arguments stay intact. This does not suppress an earlier optional compaction
call, whose provenance remains bound to the original prefix (04.70).

On return after a long pause (`events/stated.py`, the return mark) the results older than the three turns before the marked
request are shortened at once, with no 20K floor: the provider's cache is cold there, so nothing is lost by moving those
bytes, and every later request shortens the same ones.
"""

from __future__ import annotations

import json
import logging
import re
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)

from agentogami.kernel.events.compression import COMPRESSION_ARTIFACT, compression_marker
from agentogami.kernel.events.estimate import estimate_tokens_rough
from agentogami.kernel.events.stated import return_point

logger = logging.getLogger(__name__)
# Ported from opencode@aec0b9a6d8 packages/opencode/src/session/compaction.ts:
# PRUNE_MINIMUM / PRUNE_PROTECTED_TOOLS / turns guard (28-31,291-311), with
# changes: 's inclusive decimal 20K and current + two preceding turns.
SHORTEN_MIN_TOKENS = 20_000
PROTECTED_TURNS = 3
# Ported from hermes-agent@0a374d167 agent/context_compressor.py:_PRUNE_MIN_CHARS (865).
_PRUNE_MIN_CHARS = 200
# The kernel's skill entry point is invoke_skill (brain-growth 4.5). Unlike full
# compaction, shortening may never prune its body.
PROTECTED_TOOLS = frozenset({"invoke_skill"})
# Existing 02.75 persisted-output reference, rendered by dispatch/spill.py:
# persisted_block. Keep the actionable artifact, rather than only the call ID.
_PERSISTED_ARTIFACT = re.compile(r"^Full output saved to: artifact ([0-9a-f]{32})$", re.MULTILINE)


# Ported from hermes-agent@0a374d167 agent/context_compressor.py:_json_dict (1906-1914), verbatim.
def _json_dict(text: Any) -> dict:
    """Parse ``text`` as a JSON object; ``{}`` for empty, invalid, or non-object input."""
    try:
        parsed = json.loads(text) if text else {}
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# Ported from hermes-agent@0a374d167 agent/context_compressor.py:
# _summarize_tool_result (1653-1661), verbatim. Its generic fallback below fits
# arbitrary registered domain tools; Hermes's tool-name-specific handlers do not.
def _summarize_tool_result(tool_name: str, tool_args: str, tool_content: str) -> str:
    """1-line summary of a tool call + result. Never raises: a malformed historical call must not crash-loop compression."""
    try:
        return _summarize_tool_result_unguarded(tool_name, tool_args, tool_content)
    except Exception as exc:  # noqa: BLE001 — a summary must never crash compression
        logger.debug("Tool-result summary failed for %s: %s", tool_name, exc)
        _len = len(tool_content) if isinstance(tool_content, str) else 0
        return f"[{tool_name}] ({_len:,} chars result)"


# Ported from the same module:_summarize_tool_result_unguarded (1917-1928),
# with changes: generic branch only, no domain-tool registry or name heuristics.
def _summarize_tool_result_unguarded(tool_name: str, tool_args: str, tool_content: str) -> str:
    args = _json_dict(tool_args)
    content = tool_content or ""
    content_len = len(content)
    first_arg = "".join(f" {k}={str(v)[:40]}" for k, v in list(args.items())[:2])
    return f"[{tool_name}]{first_arg} ({content_len:,} chars result)"


def shorten_tool_results(messages: Sequence[ModelMessage],
                         source: Sequence[ModelMessage] | None = None) -> list[ModelMessage]:
    """The tool results of `messages` as a request sends them: before the latest return mark each eligible result older than
    the three turns before it (see the module docstring), then the eligible older ones in 20K batches. `source` is the run's
    stored history, where the mark of a request the SDK merged is found (`events/stated.py`)."""
    point = return_point(messages, source)
    if point is not None:
        messages = [*_shorten(messages[:point], min_tokens=0), *messages[point:]]
    return _shorten(messages, min_tokens=SHORTEN_MIN_TOKENS)


def _shorten(messages: Sequence[ModelMessage], *, min_tokens: int) -> list[ModelMessage]:
    """Shorten the eligible older results in batches of `min_tokens` (H3-05), preserving parts and pair IDs."""
    turns = []
    for index, message in enumerate(messages):
        if isinstance(message, ModelRequest):
            for position, part in enumerate(message.parts):
                if isinstance(part, UserPromptPart) or (isinstance(part, RetryPromptPart) and part.tool_name is None):
                    turns.append((index, position))
                    break  # One request starts one turn, at its first user part.
    if len(turns) <= PROTECTED_TURNS:
        return list(messages)
    cut, cut_part = turns[-PROTECTED_TURNS]
    candidates = []
    calls = {}
    for index, message in enumerate(messages[:cut + 1]):
        if isinstance(message, ModelResponse):
            calls = {part.tool_call_id: part for part in message.parts if isinstance(part, ToolCallPart)}
            continue
        parts = message.parts if index < cut else message.parts[:cut_part]
        for position, part in enumerate(parts):
            if not isinstance(part, ToolReturnPart) or part.tool_name in PROTECTED_TOOLS:
                continue
            call = calls.get(part.tool_call_id)
            if call is None or call.tool_name != part.tool_name:
                continue  # the final pair validator refuses malformed history, never repairs it
            text = part.model_response_str()
            if len(text) <= _PRUNE_MIN_CHARS or COMPRESSION_ARTIFACT.search(text):
                continue
            # The turn the result belongs to: one turn leaves the protected window per new turn.
            turn = max(0, bisect_right(turns, (index, position)) - 1)
            candidates.append((turn, index, position, part, call, text))
    # H3-05: batches, not a trickle. Replay the turns in the order they left the protected window: the older FULL
    # results become one line all at once when they reach 20K, and the next ones wait for their own 20K.
    # A result that left the window after a batch stays whole until then, so the history sent before it is the same
    # bytes on every turn between two batches (the provider cache). Pattern from opencode@aec0b9a6d8
    # packages/opencode/src/session/compaction.ts:prune (L285-318: stop at the parts already compacted, prune only when
    # the new total passes PRUNE_MINIMUM), with changes: stateless, the batches are derived from the immutable originals.
    batched, pending, tokens = [], [], 0
    for position, item in enumerate(candidates):
        pending.append(item)
        tokens += estimate_tokens_rough(item[5])
        if position + 1 < len(candidates) and candidates[position + 1][0] == item[0]:
            continue  # a turn's results leave the window together
        if tokens >= min_tokens:
            batched, pending, tokens = batched + pending, [], 0
    if not batched:
        return list(messages)
    projected = list(messages)
    for _turn, index, position, part, call, text in batched:
        summary = _summarize_tool_result(part.tool_name, call.args_as_json_str(), text)
        summary = " ".join(summary.replace(" chars result)", " chars, shortened)").split())
        artifact = _PERSISTED_ARTIFACT.search(text)
        reference = f"artifact:{artifact[1]}" if artifact else f"tool_call:{part.tool_call_id}"
        rendered = f"{summary} reference={reference} {compression_marker(len(text))}"
        parts = list(projected[index].parts)
        parts[position] = replace(part, content=rendered)
        projected[index] = replace(projected[index], parts=parts)
    return projected

"""Tool-call ID normalization (work item 02.54; gateway-budget.md section 5 row 02.54; design section 7.2
L598 step 4 "Normalize").

Replay keys depend on the IDs: dispatch and the frontier key everything by `(run_id, tool_call_id)`
(design section 7.3 L650), and `message_tool_calls` has that primary key. So the IDs of one response are made
unique within the logical run before the response reaches the SDK:

- a MISSING ID becomes `deterministic_call_id(tool, arguments, position)`. Missing is an empty ID, one with a
  NUL (`message_tool_calls` cannot store it; runtime strips it), or the SDK's own stand-in for an ID the
  provider left out, `pyd_ai_` + `uuid4().hex` (pydantic_ai 1.107.1 `_utils.py:generate_tool_call_id` L431,
  the default of `ToolCallPart.tool_call_id` and the fill of `_parts_manager.py:handle_tool_call_part`
  L422 and of every provider model's `... or _generate_tool_call_id()`): random, so it would differ on a
  replay and break prompt-cache prefixes;
- an ID the run already used (earlier in this response, in an earlier step, or in an earlier segment: the
  run's index, `message_tool_calls`) becomes `<id>_d<n>`, the first `n` from 2 that is free.

Everything is deterministic (never `uuid4`): the same inputs give the same IDs, and a call whose ID is fine
keeps it, byte for byte. The gateway reads the used IDs from the index and rewrites the response
(`GovernedModel`, step 4); this module is the pure part.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Sequence

from pydantic_ai.messages import ToolCallPart

_SDK_STAND_IN = re.compile(r"pyd_ai_[0-9a-f]{32}")
"""The SDK's own ID for a call whose provider sent none: `f'pyd_ai_{uuid.uuid4().hex}'`."""


# Ported from hermes-agent@0a374d167 agent/message_sanitization.py:deterministic_call_id (L492-495), verbatim.
# Its golden values are pinned by Hermes's tests/agent/test_message_sanitization_policy.py L34-38 and by ours.
def deterministic_call_id(fn_name: str, arguments: str, index: int = 0) -> str:
    """Deterministic call_id fallback when the API omits one (random ids would break caching)."""
    seed = f"{fn_name}:{arguments}:{index}"
    return f"call_{hashlib.sha256(seed.encode('utf-8', errors='replace')).hexdigest()[:12]}"


def _is_missing(tool_call_id: str) -> bool:
    return not tool_call_id.strip() or "\x00" in tool_call_id or _SDK_STAND_IN.fullmatch(tool_call_id) is not None


def candidate_ids(calls: Sequence[ToolCallPart]) -> list[str]:
    """The ID each call has before the run's index is asked: its own, or for a missing one the deterministic
    ID of its tool, its arguments and its position among `calls`. The gateway reads the index for these."""
    return [
        deterministic_call_id(call.tool_name, call.args_as_json_str(), position)
        if _is_missing(call.tool_call_id)
        else call.tool_call_id
        for position, call in enumerate(calls)
    ]


# Adapted from hermes-agent@0a374d167 agent/message_sanitization.py:uniquify_tool_call_ids (L531-569), with
# changes: `seen` starts as the IDs the run's index already holds, not empty, so an ID is unique across the
# logical run (Hermes makes the IDs of one assistant turn distinct); a missing ID gets its deterministic ID
# here, before the check, where Hermes gives it one later (`chat_completion_helpers.py:_assistant_tool_call_dict`
# L1632) and could repeat it across turns; it returns the IDs instead of mutating its entries; and a composite
# `call_id|item_id` is not split, because pydantic_ai 1.107.1 keeps the Responses API's `call_id` and item `id`
# in separate fields (`ToolCallPart.tool_call_id` and `.id`; `models/openai.py` L2100-2101).
def normalize_call_ids(calls: Sequence[ToolCallPart], used: Collection[str] = ()) -> list[str]:
    """The ID each of `calls` (a response's tool calls, in order) gets, given the IDs `used` in the run so far.

    A call whose ID is fine and free keeps it. A call whose ID is missing gets its deterministic ID. A call
    whose ID is taken (by `used`, or by an earlier call of `calls`) gets `<id>_d<n>`, the first free `n` from 2."""
    seen = set(used)
    result: list[str] = []
    for cid in candidate_ids(calls):
        if cid in seen:
            # range is bounded: at most len(seen) suffixes can already be taken.
            cid = next(f"{cid}_d{n}" for n in range(2, len(seen) + 3) if f"{cid}_d{n}" not in seen)
        seen.add(cid)
        result.append(cid)
    return result

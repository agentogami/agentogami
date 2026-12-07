"""The request fingerprint behind the cache-break detector (cache audit 2026-10-18, gap 4 (b); 02.97).

A request's fingerprint is a list of short hashes records one per request: entry 0 is what precedes the
messages in the provider's cached prefix (the model, the instructions and the tool definitions), then one entry per
message of the history the request sends, in order. Two requests share a cached prefix up to the first entry that
differs (`first_changed_index`): when a request differs from the one before it inside that one's length, the
provider can read none of it past that point, and the gateway logs where (`gateway/cache_metrics.py`).

What is hashed is what the wire is sent, rendered in the SDK's own JSON, which keeps a dict's key order (so a
reordered dict is a change, as it is on the wire): each part's kind and the fields a wire reads from it (texts,
tool names, call IDs, arguments, result texts, a re-ask's text; a file as its kind, media type, size and digest renders one), never a timestamp, the run's IDs, usage or metadata, which no wire sends. The history is the
request copy as the request tail built it before it added layers 7 and 8 (`context/tail.py`), which are new on every
step and never history: the tail hands it over in `request_history`, a `ContextVar` set around the one request (the
pattern of `budget.summarizing`), with `projected` when the copy is not the stored history as it stands (a
compaction's projection or 04.75's shortening rewrote it on purpose), so the detector records that request and
reports nothing for it.

Benchmark: reference-app@bc909070 backend/app/services/context_metrics.py:history_fingerprint (L95-102: one 16-character
sha256 per rendered `(role, text)`; ported verbatim), `request_fingerprint` (L115-135: entry 0 the instructions and
the tools, then one entry per message in the order sent), `first_changed_index` (L170-185, verbatim) and
`_prompt_part_text` (L23-38: a file by its type, media type, size and digest, a `CachePoint` as nothing). Changes:
the messages are PydanticAI's and keep their parts, so a message's text is the JSON of its parts' wire fields; entry
0 holds the tool definitions themselves in the order sent, and the model, where reference hashes the sorted tool names
(its `CACHE_FP` proxy), so a changed description, schema or order is seen too.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import pydantic_core
from pydantic_ai.messages import (
    CachePoint,
    ModelMessage,
    ModelRequest,
    RetryPromptPart,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
    is_multi_modal_content,
)
from pydantic_ai.models import ModelRequestParameters

__all__ = [
    "RequestHistory",
    "first_changed_index",
    "history_fingerprint",
    "message_hashes",
    "request_header",
    "request_history",
]


# Long enough to make an accidental match between two different messages of
# one conversation negligible; short enough to keep the stored list small.
_HASH_CHARS = 16


@dataclass(frozen=True)
class RequestHistory:
    """What the request tail hands the gateway for one request: the hashes of the history it sends
    (`message_hashes` of the request copy before layers 7 and 8) and whether that copy is a projection (compacted or
    shortened), whose change from the request before it is by design."""

    hashes: tuple[str, ...]
    projected: bool


request_history: ContextVar[RequestHistory | None] = ContextVar("agentogami_request_history", default=None)
"""The current request's history view, set by the request tail around the one request (see the module docstring)."""



def history_fingerprint(messages: list[tuple[str, str]]) -> list[str]:
    """One short hash per rendered message; equal lists mean equal bytes."""
    return [
        hashlib.sha256(f"{role}\x1f{text}".encode("utf-8")).hexdigest()[
            :_HASH_CHARS
        ]
        for role, text in messages
    ]



def first_changed_index(
    previous: list[str] | None, current: list[str]
) -> int | None:
    """Index of the first entry that differs from the previous request.

    ``None`` when there is no previous fingerprint. When the whole previous
    request is an exact prefix of this one, the result is ``len(previous)``:
    the first entry this request adds (the previous turn's answer), which is
    the best case a replayed history can reach.
    """
    if not isinstance(previous, list):
        return None
    for index, (old, new) in enumerate(zip(previous, current)):
        if old != new:
            return index
    return min(len(previous), len(current))


def _json(value: Any) -> str:
    """`value` in the SDK's JSON (`pydantic_core`, a dict's keys in their order, as the wire prints them)."""
    return pydantic_core.to_json(value, fallback=repr).decode()



# PydanticAI file part's `identifier` stands in for its URL when it has no URL.
def _file(part: Any) -> str:
    """Deterministic text for a file or other non-text content item, without binary bodies."""
    type_name = type(part).__name__
    data = getattr(part, "data", None)
    if isinstance(data, (bytes, bytearray)):
        digest = hashlib.sha256(bytes(data)).hexdigest()[:12]
        media_type = getattr(part, "media_type", "") or ""
        return f"<{type_name} {media_type} {len(data)} {digest}>"
    url = getattr(part, "url", None)
    if isinstance(url, str):
        return f"<{type_name} {url}>"
    return f"<{type_name} {getattr(part, 'identifier', '')}>"


def _items(items: Sequence[Any]) -> list[str]:
    return [item if isinstance(item, str) else _file(item) for item in items if not isinstance(item, CachePoint)]


def _wire(part: Any) -> list[Any]:
    """The fields of `part` that a wire sends (see the module docstring)."""
    if isinstance(part, (SystemPromptPart, TextPart)):
        return [part.part_kind, part.content]
    if isinstance(part, UserPromptPart):
        content = part.content
        return [part.part_kind, content if isinstance(content, str) else _items(list(content))]
    if isinstance(part, ToolReturnPart):
        return [part.part_kind, part.tool_name, part.tool_call_id, _items(part.content_items(mode="str"))]
    if isinstance(part, RetryPromptPart):
        return [part.part_kind, part.tool_name, part.tool_call_id, part.model_response()]
    if isinstance(part, ToolCallPart):
        return [part.part_kind, part.tool_name, part.tool_call_id, part.args_as_json_str()]
    if isinstance(part, ThinkingPart):
        return [part.part_kind, part.content, part.signature]
    content = getattr(part, "content", None)
    return [getattr(part, "part_kind", type(part).__name__),
            _file(content) if is_multi_modal_content(content) else content]


def message_hashes(messages: Sequence[ModelMessage]) -> tuple[str, ...]:
    """One hash per message of `messages`, of its role and its parts' wire fields (`history_fingerprint`)."""
    return tuple(history_fingerprint([
        ("user" if isinstance(message, ModelRequest) else "assistant", _json([_wire(part) for part in message.parts]))
        for message in messages
    ]))


def request_header(model_name: str, parameters: ModelRequestParameters) -> str:
    """Entry 0's hash: the model, the instructions and the tool definitions the request sends, in their order
    (`ModelRequestParameters` after the tool exposure, `context/tools.py`)."""
    tools = [[tool.name, tool.description, tool.parameters_json_schema, tool.strict, tool.kind]
             for tool in [*parameters.function_tools, *parameters.output_tools]]
    instructions = [part.content for part in parameters.instruction_parts or ()]
    header = _json({"model": model_name, "instructions": instructions, "tools": tools,
                    "native_tools": [repr(tool) for tool in parameters.native_tools],
                    "output_mode": parameters.output_mode, "allow_text_output": parameters.allow_text_output})
    return history_fingerprint([("request", header)])[0]

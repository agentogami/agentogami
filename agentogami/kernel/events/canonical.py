"""Send = save for structured tool results (cache audit 2026-10-18, gap 3; 02.97).

The stored history goes through Postgres JSONB (`state/tables.py:messages.payload`), which keeps an object's keys in
its own order (shorter keys first), not the order they were written in. A dict a tool returned
(`{"workspace_id": ..., "state": ...}`) or a dict of arguments therefore comes back from the store with its keys
reordered, and the SDK, which prints a dict in its key order (`messages.py:tool_return_ta`), sends the next turn other
bytes than the turn before it sent: the provider's cache prefix breaks at that result, every turn (the audit's d-faq
runs: 231-1,922 tokens lost at each of 8 turn boundaries).

So each request copy renders them in one canonical form, on every request, the very first included: every object's
keys sorted, at every depth. A value the SDK serializes that is not plain JSON (a model, a dataclass, a date) is first
the JSON value the SDK makes of it (`tool_return_ta.dump_python(mode="json")`), which is also what the store holds
after a reload. Each wire's renderer then prints the sorted value compactly and without escaping non-ASCII text, as
`json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)` does: the same bytes before and after a
reload. The value keeps its type (a dict stays a dict, a list a list), so each wire renders it as it did before, only
in key order. Storage is unchanged: what is stored is what the tool returned.

What is canonical here:
- a tool result's content (`ToolReturnPart`): a dict or any other structured value; in a list, each item but a file
  (the SDK's multimodal content, which it sends as it is);
- a tool call's arguments (`ToolCallPart.args`) when they are a dict (the Anthropic wire's non-streamed form). Arguments
  that are a JSON string are stored and replayed byte for byte, so they stay as they are.

Not touched: a re-ask (`RetryPromptPart`; the gateway names a re-ask by it), text, thinking and every other part.

Benchmark: hermes-agent@0a374d16 agent/conversation_loop.py:_canonicalize_tool_call_arguments (L1001-1008: the wire
form of a tool call's arguments is `json.dumps(json.loads(args), separators=(",", ":"), sort_keys=True)`) and
`_canonicalize_api_tool_calls` (L1033-1053: on the send-path copy only, copy-on-write, persisted history untouched).
Changes: the messages are PydanticAI's, so the canonical form is a key-sorted value the wire's own renderer prints
rather than a string; tool results are canonical too (Hermes's tools return JSON strings, so it has only arguments to
sort); non-ASCII text stays unescaped (`ensure_ascii=False`, fewer tokens; Hermes keeps the default `True`); a JSON
string of arguments stays as stored (here the store replays it byte for byte); and no memo: sorting a value is cheap
next to the request it rides in.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    is_multi_modal_content,
    tool_return_ta,
)

from agentogami.kernel.events.untrusted import label_tool_result

__all__ = ["canonical_message", "canonical_part", "canonical_value"]

_JSON_LEAVES = (str, int, float, bool, type(None))


def canonical_value(value: Any) -> Any:
    """`value` with every object's keys sorted, at every depth; a value that is not plain JSON is first the JSON
    value the SDK makes of it. `value` itself, the same object, when it is already canonical; never changed in
    place."""
    if isinstance(value, dict):
        keys = list(value)
        ordered = sorted(keys) if all(isinstance(key, str) for key in keys) else None
        if ordered is None:  # a key the SDK prints as text: canonical once it is JSON
            return canonical_value(tool_return_ta.dump_python(value, mode="json"))
        items = {key: canonical_value(value[key]) for key in ordered}
        if keys == ordered and all(items[key] is value[key] for key in keys):
            return value
        return items
    if isinstance(value, list):
        items = [canonical_value(item) for item in value]
        return value if all(new is old for new, old in zip(items, value)) else items
    if isinstance(value, _JSON_LEAVES):
        return value
    return canonical_value(tool_return_ta.dump_python(value, mode="json"))


def _content(content: Any) -> Any:
    """A tool result's content, canonical (see the module docstring): a file, or a list's file, as it is."""
    if isinstance(content, str) or is_multi_modal_content(content):
        return content
    if isinstance(content, list):
        items = [item if isinstance(item, str) or is_multi_modal_content(item) else canonical_value(item)
                 for item in content]
        return content if all(new is old for new, old in zip(items, content)) else items
    return canonical_value(content)


def canonical_part(part: Any) -> Any:
    """`part` as a request copy sends it: a copy with its structured content or dict arguments canonical, or
    `part` itself, the same object, when nothing changes (see the module docstring). A value with no JSON form
    (nothing serializes it, or it nests past the interpreter's depth) leaves `part` as it is, for the wire's own
    renderer to take or refuse as it did before: rendering never fails a request on its own."""
    try:
        if isinstance(part, ToolReturnPart):
            content = _content(part.content)
            return part if content is part.content else replace(part, content=content)
        if isinstance(part, ToolCallPart) and isinstance(part.args, dict):
            args = canonical_value(part.args)
            return part if args is part.args else replace(part, args=args)
    except Exception:  # noqa: BLE001 - PydanticSerializationError, RecursionError: the part goes as it came
        return part
    return part


def canonical_message(message: ModelMessage, untrusted: frozenset[str]) -> ModelMessage:
    """`message` as each request copy renders it (`context/tail.py:labelled`): every part canonical, then each
    result of an `untrusted` tool labelled (`untrusted.label_tool_result`, 02.99), so a label wraps the canonical
    text. `message` itself, the same object, when no part changes; never changed in place."""
    if isinstance(message, ModelRequest):
        parts = [label_tool_result(canonical_part(part), untrusted) for part in message.parts]
    elif isinstance(message, ModelResponse):
        parts = [canonical_part(part) for part in message.parts]
    else:  # pragma: no cover - the SDK's messages are requests and responses
        return message
    if all(new is old for new, old in zip(parts, message.parts)):
        return message
    return replace(message, parts=parts)

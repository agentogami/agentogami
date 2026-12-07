"""The record of what a request stated (layers 7 and 8), kept with the request in the stored history.

The request tail (`context/tail.py`) decides what a request states and records it in the request's `metadata` under
`TAIL_KEY`, before the runtime stores the request; the record is part of the stored payload and is never sent as metadata.
Every request copy then renders each request's record as user parts at the end of that request (`stated_texts`), so what
was sent once is sent again in the same place, and the stored parts themselves stay the person's and the tools' alone: a
reader of the stored history (compaction, shortening, the reply language, transcripts, search) sees no tail.

This module is the one both sides read: the tail, which writes and renders the record, and the gateway, whose cache
markers count a rendered statement as history (`gateway/cache.py`).
"""

from __future__ import annotations

from typing import Any, Final

from pydantic_ai.messages import ModelMessage, ModelRequest, RetryPromptPart, ToolReturnPart

__all__ = ["TAIL_KEY", "VersionedText", "merged_requests", "stated_record", "stated_texts"]

TAIL_KEY: Final = "agentogami_tail"
"""The key of the record in a request's `metadata`: `{"run": <run id>, "items": [[key, text], ...], "band": <int>,
"versions": {key: version}, "fields": {key: rows}}`."""


class VersionedText(str):
    """A layer-8 text whose `version` says when it changed materially: the tail states it again only when the version differs
    from the one it last stated (a task brief: its task's and its todo list's revisions, so a refreshed evidence excerpt alone
    is not stated again). A `str`, so every port that passes lines on keeps it as it is."""

    version: str
    fields: dict[str, Any] | None
    """The rows it shows, by name (JSON values), so a later version can be stated as the rows that changed (`update`)."""
    update: Any
    """`update(changed)`: the text that states only `changed` (rows by name) of a later version; None: state the whole text."""

    def __new__(cls, text: str, version: str, *, fields: dict[str, Any] | None = None, update: Any = None) -> VersionedText:
        line = super().__new__(cls, text)
        line.version = version
        line.fields = fields
        line.update = update
        return line


def stated_record(message: ModelMessage) -> dict[str, Any] | None:
    """`message`'s record of what it stated, or None (a response, or a request that stated nothing)."""
    if not isinstance(message, ModelRequest):
        return None
    record = (message.metadata or {}).get(TAIL_KEY)
    return record if isinstance(record, dict) and isinstance(record.get("items"), list) else None


def _layer_7(key: str) -> bool:
    """Whether an item key is layer 7's (a client section `7:<n>:<heading>`, the reply-language line, the date)."""
    return key.startswith("7:") or key in ("language", "today")


def stated_texts(message: ModelMessage) -> list[str]:
    """The user parts `message`'s statements are sent as, in order (empty for none): each run of layer-7 items joined into one
    block with a blank line between them, as layer 7 always was one block, and each layer-8 line a part of its own."""
    record = stated_record(message)
    if record is None:
        return []
    blocks: list[str] = []
    joined: list[str] = []
    for item in record["items"]:
        if not (isinstance(item, (list, tuple)) and len(item) == 2 and all(isinstance(value, str) for value in item)):
            continue
        key, text = item
        if _layer_7(key):
            joined.append(text)
            continue
        if joined:
            blocks.append("\n\n".join(joined))
            joined = []
        blocks.append(text)
    if joined:
        blocks.append("\n\n".join(joined))
    return blocks


def _runs(record: dict[str, Any]) -> dict[str, Any]:
    """The run that stated each of a record's items, by key."""
    return {**{item[0]: record.get("run") for item in record.get("items", []) if isinstance(item, (list, tuple)) and item},
            **(record.get("runs") or {})}


def _merged_record(first: dict[str, Any] | None, second: dict[str, Any] | None) -> dict[str, Any] | None:
    """Two requests' records as one, the first's items before the second's (the order their texts were sent in)."""
    if first is None or second is None:
        return second if first is None else first
    merged = {**first, **second}
    merged["items"] = [*first.get("items", []), *second.get("items", [])]
    # Each item keeps the run that stated it (`runs`, by key, when the two runs differ), and the status
    # block the band of the request that stated it
    runs = {**_runs(first), **_runs(second)}
    if len(set(runs.values())) > 1:
        merged["runs"] = runs
    holder = second if any(item[0] == "status" for item in second.get("items", [])) else first
    if "band" in holder:
        merged["band"] = holder["band"]
    else:
        merged.pop("band", None)
    for key in ("versions", "fields"):
        if key in first or key in second:
            merged[key] = {**first.get(key, {}), **second.get(key, {})}
    if "updates" in first or "updates" in second:
        merged["updates"] = sorted({*first.get("updates", ()), *second.get("updates", ())})
    return merged


# Ported from pydantic_ai 1.107.1 _agent_graph.py:_clean_message_history (L2220-2247, the request branch), with changes: the
# merged request keeps both requests' metadata, their records of what they stated (`TAIL_KEY`) joined in order.
def merged_requests(messages: list[ModelMessage]) -> list[ModelMessage]:
    """`messages` with each run of requests in a row merged into one, as the SDK merges them when a run starts (its tool
    returns and retries first, then the other parts, each group in order), but keeping each request's record of what it
    stated (review 1 of finding 1: a turn that ends in an output tool leaves a stored tool-return request, and the next
    run's request follows it; the SDK's merge has no metadata, so the next turn's statements would never be sent again).
    The runtime hands the SDK this list, so the SDK finds nothing to merge. Every other message is the same object."""
    merged: list[ModelMessage] = []
    for message in messages:
        last = merged[-1] if merged else None
        if (isinstance(message, ModelRequest) and isinstance(last, ModelRequest)
                and (not last.instructions or not message.instructions or last.instructions == message.instructions)):
            parts = [*last.parts, *message.parts]
            parts.sort(key=lambda part: 0 if isinstance(part, (ToolReturnPart, RetryPromptPart)) else 1)
            metadata = {**(last.metadata or {}), **(message.metadata or {})}
            record = _merged_record(stated_record(last), stated_record(message))
            if record is not None:
                metadata[TAIL_KEY] = record
            merged[-1] = ModelRequest(parts=parts, instructions=last.instructions or message.instructions,
                                      timestamp=message.timestamp or last.timestamp, metadata=metadata or None)
        else:
            merged.append(message)
    return merged

"""Internal, ephemeral tool frames (02.24); never durable outcome evidence."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any

from agentogami.kernel.events.redact import redact_payload


@dataclass(frozen=True, slots=True)
class ToolStarted:
    tool_call_id: str
    tool: str
    preview: str


@dataclass(frozen=True, slots=True)
class ToolCompleted:
    tool_call_id: str
    tool: str
    duration: float
    error: bool
    preview: str


ToolFrame = ToolStarted | ToolCompleted

# Private explicit binding in the shared lower layer: runtime and dispatch cannot
# import one another. Set only around the run loop; parallel tasks inherit it.
_LIVE: ContextVar[tuple[Any, str, tuple[int, str]] | None] = ContextVar("tool_progress", default=None)
_log = logging.getLogger(__name__)


@asynccontextmanager
async def tool_progress_scope(channel, run_id: str, owner: tuple[int, str]):
    """Explicit run-task lifetime; inherited by tool tasks, reset on every exit."""
    token = _LIVE.set((channel, run_id, owner))
    try:
        yield
    finally:
        _LIVE.reset(token)


def publish_tool_frame(item: ToolFrame) -> None:
    bound = _LIVE.get()
    if bound is not None:
        channel, run_id, owner = bound
        try:
            channel.publish(run_id, item, owner=owner)
        except Exception:
            _log.warning("a tool frame was dropped")

# Bound work before JSON encoding or redaction; never cut an unredacted string.
# Unsupported, cyclic, or oversized values get a fixed omission, not repr(value).
_MATERIAL_LIMIT = 65_536
_OMITTED = "[Preview unavailable]"


_preview_scrub: Callable[[str], str] | None = None


def set_preview_scrub(scrub: Callable[[str], str] | None) -> None:
    """One more pass over every preview, the live frames' and the saved read's alike: the host takes the deployment's provider names out
    (hosts/model_words.py). The kernel never imports the host."""
    global _preview_scrub
    _preview_scrub = scrub


def preview_text(value: Any) -> str:
    text = _preview_text(value)
    if _preview_scrub is None:
        return text
    try:
        return _preview_scrub(text)
    except Exception:  # a preview never stops the tool call it describes
        return _OMITTED


def _preview_text(value: Any) -> str:
    """Bound first, then redact copied values/keys before JSON can escape them.

    A string containing JSON is decoded, bounded and recursively redacted too;
    its preview is normalized JSON. The actual argument/result is never changed.
    The channel still applies its final whole-text scrub before either cap.
    """
    remaining = _MATERIAL_LIMIT

    def check(item: Any, depth: int = 0) -> None:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 16:
            raise ValueError("preview bound")
        if type(item) is str:
            remaining -= len(item)
            if remaining < 0:
                raise ValueError("preview bound")
        elif item is None or type(item) in (bool, int, float):
            return
        elif type(item) is dict:
            for key, child in item.items():
                if type(key) is not str:
                    raise ValueError("preview key")
                check(key, depth + 1)
                check(child, depth + 1)
        elif type(item) in (list, tuple):
            for child in item:
                check(child, depth + 1)
        else:
            raise ValueError("preview type")

    try:
        check(value)
        if value is None:
            return ""
        clean = redact_payload({"preview": value})["preview"]
        if isinstance(clean, str):
            try:
                decoded = json.loads(clean)
            except json.JSONDecodeError:
                return clean
            check(decoded)
            clean = redact_payload({"preview": decoded})["preview"]
        return json.dumps(clean, ensure_ascii=False, allow_nan=False)
    except Exception:
        return _OMITTED


# Ported from hermes-agent@0a374d167 agent/display.py:_oneline, verbatim.
def _oneline(text: str) -> str:
    """Collapse whitespace (including newlines) to single spaces."""
    return " ".join(text.split())


# Ported from hermes-agent@0a374d167 agent/display.py:_tail_trunc, verbatim.
def _tail_trunc(text: str, limit: int | None) -> str:
    """Tail-truncate to ``limit`` chars with ``...`` (0/None = unlimited). The result never
    exceeds ``limit``: for 1-3 the ellipsis itself is clipped (``text[:limit - 3]`` would go
    negative and hand back almost the whole string, #9439)."""
    if not limit or limit <= 0 or len(text) <= limit:
        return text
    return "." * limit if limit <= 3 else text[:limit - 3] + "..."


# Ported from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_tool_completed_preview
# and agent/display.py:_primary_arg_preview, with changes: existing safe redactor, bounded
# materialization, and redaction also BEFORE whitespace collapse and the 40-character cut.
def redacted_frame(item: ToolFrame) -> ToolFrame:
    clean = redact_payload({"tool_call_id": item.tool_call_id, "tool": item.tool,
                            "preview": preview_text(item.preview)})
    text = clean["preview"]
    if isinstance(item, ToolStarted):
        text = _oneline(text)
    return replace(item, tool_call_id=clean["tool_call_id"], tool=clean["tool"],
                   preview=_tail_trunc(text, 40 if isinstance(item, ToolStarted) else 500))

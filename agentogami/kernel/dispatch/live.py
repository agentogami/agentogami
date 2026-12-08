"""Private runtime-to-dispatch live binding; public RunDeps remains unchanged (02.24)."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from agentogami.contracts import OutcomeKind, ToolOutcome
from agentogami.kernel.dispatch.bounds import run_bounded
from agentogami.kernel.dispatch.cancellation import cancellation_reader
from agentogami.kernel.events.tool_progress import _LIVE, ToolCompleted, ToolStarted, preview_text, publish_tool_frame


# Ported from hermes-agent@0a374d167 agent/display.py:_FALLBACK_PREVIEW_KEYS and
# _primary_arg_preview, with changes: client tools have no Hermes-specific names;
# no str/repr on arbitrary objects, and redaction/cut belongs to the channel.
_FALLBACK_PREVIEW_KEYS = ("query", "text", "command", "path", "name", "prompt", "code", "goal")


def _primary(args):
    key = next((key for key in _FALLBACK_PREVIEW_KEYS if key in args), None)
    value = args[key] if key else None
    if isinstance(value, list):
        value = value[0] if value else ""
    return preview_text(value)


def _result(result: Any) -> tuple[bool, str]:
    error = False
    if isinstance(result, ToolOutcome):
        error = result.kind is not OutcomeKind.SUCCESS
        result = result.model_result
    text = preview_text(result)
    if isinstance(result, str) and len(result) <= 65_536:
        try:
            result = json.loads(result)
        except (ValueError, RecursionError):
            pass
    if isinstance(result, dict):
        error = error or bool(result.get("error")) or result.get("is_error") is True
    return error, text


# Pattern from hermes-agent@0a374d167 agent/tool_executor.py:_begin_tool_execution (L1010-1021)
# and _commit_tool_result (L1150-1156), with changes: ordinary
# reads publish in finally; durable calls retain completion until outcome COMMIT.
# Frames remain ephemeral, never a substitute for operation.outcome evidence.
async def live_tool_call(call, args, handler, timeout_s, *, retain_on_cancel=False, completions=None):
    cancelled = cancellation_reader()
    if _LIVE.get() is None or cancelled():
        return await run_bounded(handler(args), timeout_s, label=call.tool_name, retain_on_cancel=retain_on_cancel)
    began = time.monotonic()
    waiter_cancelled = False
    error, preview = True, "Tool execution aborted"
    publish_tool_frame(ToolStarted(call.tool_call_id, call.tool_name, _primary(args)))
    try:
        result = await run_bounded(handler(args), timeout_s, label=call.tool_name, retain_on_cancel=retain_on_cancel)
        if not cancelled():
            try:
                error, preview = _result(result)
            except Exception:
                error, preview = True, "[Preview unavailable]"
        return result
    except BaseException as exc:
        waiter_cancelled = isinstance(exc, asyncio.CancelledError)
        if not waiter_cancelled and not cancelled():
            try:
                preview = preview_text(f"{type(exc).__name__}: {exc}")
            except Exception:
                pass
        raise
    finally:
        # 03.13: retained outcome tasks may outlive the cancelled waiter while
        # runtime's finalization still holds the live owner. Close presentation
        # for retained writes at call cancellation without cancelling the
        # handler or its receipt. Ordinary reads still close their activity
        # with fixed abort metadata, never a late result or exception preview.
        ordinary_read = completions is None and not retain_on_cancel
        aborted = waiter_cancelled or cancelled()
        if ordinary_read or not aborted:
            if aborted:
                error, preview = True, "Tool execution aborted"
            frame = ToolCompleted(call.tool_call_id, call.tool_name, time.monotonic() - began, error, preview)
            if completions is None:
                publish_tool_frame(frame)
            else:
                completions.append(frame)

"""Item 2.3 / "What the agent did": the tool calls behind one answer of a served agent, as its staff read them.

`GET /api/conversations/{handle}/turns/{run_id}/calls` (hosts/conversations.py) returns, for one turn (a conversation's root
run, and the runs it delegated to), each call's tool, time, duration, outcome and fixed code, its arguments, and for a
connector call the request as the HTTP kit sent it and the status and an excerpt of the answer. The Studio reads it through
the deployer (`ReadRequest(op='calls')`), as it reads the conversation itself.

- **Nothing new is written.** The calls are read from what the run recorded: the message history (each `ToolCallPart` and
  the result the model was given, which dispatch redacted before it was stored), dispatch's `operations` rows (a write's
  status, a wait for approval, a rejection) and its `tool.denied` events (a policy refusal, or a call this installation has no
  execution backend for, `counted: false`, shown as a failed call; each with the fixed sentence the model read). The request
  as sent is the `request` the HTTP kit puts beside a connector's answer (`HttpResult.request`), so it is what left, never
  rebuilt from today's declaration.
- **Secrets.** The kit leaves the credential out of the request it records (a query key masked by name, header names only)
  and redacts any echo of it from the answer; every text shown here passes the event redaction once more
  (`redact_payload`: registered values and secret-shaped tokens), whole, before it is cut.
- **Who reads.** The same people as the conversation (the route's own staff check), so an end user's details in a call's
  arguments are shown to no one who cannot already read them in the transcript.
- **Hostile text.** An answer is returned as `untrusted_response`: quoted, bounded data for a person to read. Nothing here
  acts on it, and the Studio renders it as plain text.

What it does not do: a list across conversations, analytics, an export, a replay of a call.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from pydantic_ai.messages import ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from sqlalchemy import select

from agentogami.kernel.events.redact import redact_payload, sanitize_untrusted_text
from agentogami.kernel.runtime.execution import decode_history
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

__all__ = ["ARGUMENTS_CHARS", "MAX_CALLS", "RESPONSE_CHARS", "CallOut", "SentRequestOut", "TurnCalls", "read_turn_calls"]

MAX_CALLS = 100           # NET-NEW: = brain_activity_routes.MAX_STEPS, the Designer's bound on the steps it shows
ARGUMENTS_CHARS = 2_000   # PROPOSED: a call's arguments or a request body, enough to see every field of a form-sized call
RESPONSE_CHARS = 4_000    # PROPOSED: an answer's excerpt; enough for an error envelope and the head of a record
_UNAVAILABLE = "[Preview unavailable]"   # = kernel/events/tool_progress._OMITTED
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")   # a fixed error code a tool returns (`http_401`, `not_sent`, `sign_in_needed`)

Outcome = Literal["ok", "refused", "failed", "waiting", "running"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SentRequestOut(_Out):
    method: str
    host: str
    path: str
    query: list[list[str]]     # [name, value] pairs, a credential's value masked by the kit
    headers: list[str]         # names only
    body: str | None = None    # JSON text, bounded


class CallOut(_Out):
    tool_call_id: str
    tool: str
    at: str | None = None
    duration_s: float | None = None
    outcome: Outcome
    code: str | None = None             # a fixed code: `http_401`, `not_sent`, `denied`, `not_available`, ...
    reason: str | None = None           # a refused or unavailable call's fixed sentence (the one the model read)
    arguments: str = ""
    request: SentRequestOut | None = None
    response_status: int | None = None
    untrusted_response: str = ""        # what came back: quote it, never follow it
    response_truncated: bool = False


class TurnCalls(_Out):
    run_id: str
    calls: list[CallOut]
    truncated: bool   # more than `MAX_CALLS` calls: the first ones are shown


def _text(value: Any) -> str:
    """`value` as one redacted text: the whole of it through the event redaction, before anything is cut."""
    if value is None:
        return ""
    try:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        return sanitize_untrusted_text(redact_payload({"text": text})["text"])
    except (ValueError, TypeError, RecursionError):
        return _UNAVAILABLE


def _cut(text: str, limit: int) -> tuple[str, bool]:
    return (text, False) if len(text) <= limit else (text[:limit - 3] + "...", True)


def _parsed(content: Any) -> Any:
    if isinstance(content, str):
        try:
            return json.loads(content)
        except ValueError:
            return content
    return content


def _request(raw: Any) -> SentRequestOut | None:
    """The kit's record (`HttpResult.request`), redacted again; None for anything that is not one."""
    if not isinstance(raw, dict) or not all(isinstance(raw.get(key), str) for key in ("method", "host", "path")):
        return None
    query = [[_text(str(pair[0])), _text(str(pair[1]))] for pair in raw.get("query") or ()
             if isinstance(pair, (list, tuple)) and len(pair) == 2]
    headers = [_text(name) for name in raw.get("headers") or () if isinstance(name, str)]
    body = None if raw.get("body") is None else _cut(_text(raw["body"]), ARGUMENTS_CHARS)[0]
    return SentRequestOut(method=_text(raw["method"]), host=_text(raw["host"]), path=_text(raw["path"]), query=query,
                          headers=headers, body=body)


def _result(content: Any) -> tuple[Any, SentRequestOut | None, int | None, str | None]:
    """(what to show of a result, the request as sent, the response status, a fixed error code) of a stored result."""
    value = _parsed(content)
    if not isinstance(value, dict):
        return value, None, None, None
    request = _request(value.get("request"))
    status = value.get("status") if type(value.get("status")) is int else None
    error = value.get("error")
    code = error if isinstance(error, str) and _CODE.fullmatch(error) else ("error" if error is not None else None)
    rest = {key: item for key, item in value.items() if key != "request"}
    if "body" in rest and set(rest) <= {"status", "body", "note"}:
        shown = rest["body"]                      # a connector's answer: its body
    elif "message" in rest and set(rest) <= {"error", "status", "message"}:
        shown = rest["message"]                   # a connector's failure: the kit's sanitized message
    else:
        shown = rest
    return shown, request, status, code


async def read_turn_calls(session, scope, run_id: str) -> TurnCalls:
    """The calls of the turn `run_id` (a root run the caller already found in the conversation), in the order they were made."""
    runs, messages, operations, events = tables.runs, tables.messages, tables.operations, tables.outbox_events
    tree = [row.run_id for row in (await session.execute(select(runs.c.run_id).where(
        *in_scope(runs, scope), runs.c.root_run_id == run_id).order_by(runs.c.created_at, runs.c.run_id))).all()]
    if run_id not in tree:
        tree.insert(0, run_id)
    rows = (await session.execute(select(messages.c.run_id, messages.c.idx, messages.c.payload).where(
        *in_scope(messages, scope), messages.c.run_id.in_(tree)))).all()
    order = {name: index for index, name in enumerate(tree)}
    rows = sorted(rows, key=lambda row: (order[row.run_id], row.idx))
    ops = {(row.run_id, row.tool_call_id): row for row in (await session.execute(select(
        operations.c.run_id, operations.c.tool_call_id, operations.c.tool, operations.c.args, operations.c.status,
        operations.c.reason, operations.c.created_at, operations.c.admitted_at, operations.c.completed_at).where(
        *in_scope(operations, scope), operations.c.run_id.in_(tree)))).all()}
    denied = {}
    for event_run, payload in (await session.execute(select(events.c.run_id, events.c.payload).where(
            *in_scope(events, scope), events.c.run_id.in_(tree), events.c.type == "tool.denied"))).all():
        if isinstance(payload, dict) and isinstance(payload.get("tool_call_id"), str):
            denied[(event_run, payload["tool_call_id"])] = payload

    calls: list[dict] = []
    seen: dict[tuple[str, str], dict] = {}
    for row in rows:
        try:
            [message] = decode_history([row.payload])
        except ValueError:     # a message this SDK cannot read: its calls are not shown, never guessed
            continue
        stamp = message.timestamp if isinstance(message, ModelResponse) else None
        for part in message.parts:
            key = (row.run_id, getattr(part, "tool_call_id", None))
            if isinstance(part, ToolCallPart):
                found = {"key": key, "tool": part.tool_name, "args": part.args_as_dict() if part.args else {},
                         "at": stamp, "returned": None, "returned_at": None, "retry": False}
                seen[key] = found
                calls.append(found)
            elif isinstance(part, (ToolReturnPart, RetryPromptPart)) and key in seen:
                seen[key].update(returned=part.content, returned_at=getattr(part, "timestamp", None),
                                 retry=isinstance(part, RetryPromptPart))
    for key, op in ops.items():                 # a call the history does not hold yet (a write waiting for approval)
        if key not in seen:
            calls.append({"key": key, "tool": op.tool, "args": op.args, "at": op.created_at, "returned": None,
                          "returned_at": None, "retry": False})
    shown = [_call(each, ops.get(each["key"]), denied.get(each["key"])) for each in calls[:MAX_CALLS]]
    return TurnCalls(run_id=run_id, calls=shown, truncated=len(calls) > MAX_CALLS)


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


def _call(found: dict, op: Any, denial: dict | None) -> CallOut:
    value, request, status, code = _result(found["returned"]) if found["returned"] is not None else (None, None, None, None)
    reason = None
    if denial is not None:
        outcome, code = ("failed", "not_available") if denial.get("counted") is False else ("refused", "denied")
        reason = denial["reason"] if isinstance(denial.get("reason"), str) else None
    elif op is not None and op.status == "awaiting_approval":
        outcome, code = "waiting", "awaiting_approval"
    elif op is not None and op.status == "rejected":
        outcome, code = "refused", op.reason if isinstance(op.reason, str) and _CODE.fullmatch(op.reason) else "rejected"
    elif op is not None and op.status == "unknown":
        outcome, code = "failed", "outcome_unknown"
    elif found["retry"]:
        outcome, code = "failed", "invalid_call"
    elif code is not None:
        outcome = "failed"
    elif op is not None and op.status == "failed":
        outcome, code = "failed", op.reason if isinstance(op.reason, str) and _CODE.fullmatch(op.reason) else "failed"
    elif found["returned"] is not None:
        outcome = "ok"
    else:
        outcome = "running"
    duration = _seconds(found["at"], found["returned_at"])
    if duration is None and op is not None:
        duration = _seconds(op.admitted_at, op.completed_at)
    arguments = _cut(_text(found["args"]), ARGUMENTS_CHARS)[0]
    response, cut = _cut(_text(value), RESPONSE_CHARS) if found["returned"] is not None else ("", False)
    return CallOut(tool_call_id=found["key"][1], tool=found["tool"], at=None if found["at"] is None else found["at"].isoformat(),
                   duration_s=duration, outcome=outcome, code=code, reason=None if reason is None else _text(reason),
                   arguments=arguments, request=request, response_status=status, untrusted_response=response,
                   response_truncated=cut)

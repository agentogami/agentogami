"""The pieces of `Runtime.execute` (02.32) that touch no store: the deltas of a model response stream, the stored
form of an SDK message, the decoding of stored history, and the no-progress call of a tool call.

- `StreamDeltas`: one model response's stream events (`ModelRequestNode.stream`) as events' deltas (02.22): a
  `text` delta for a text part's start (when it carries text) and each `TextPartDelta`, a `tool_args` delta for
  a tool call part's start (its arguments so far, when it has any) and each `ToolCallPartDelta`, under the call's
  ID and tool name its start gave; `end_part` at each text or tool call part's `PartEndEvent`. A tool call with no
  arguments (or whose arguments were never streamed) gets one `tool_args` delta of `{}` at its end, before `end_part`,
  so every tool call is a delta a viewer can take as the end of a response's text (a call that is refused before
  it runs, on a validation error or a denial, never starts, so no `tool.started` follows). Thinking parts are
  not published (stage 2). Part indexes restart in every response, so it is made per stream. A delta that
  cannot be built (a call whose name never came) is dropped and logged by its class: a delta is ephemeral, and
  the response itself is stored by the frontier, so publishing never fails the run.
- `stored_payload(message)`: the message as `messages.payload`, the SDK's own JSON form
  (`ModelMessagesTypeAdapter`, JSON mode) with NUL removed from every string (`without_nul`). `decode_history`
  is the reverse for a list of payloads (contracts `MessageRow`'s reload).
- `progress_call(call, polling=..., execute=...)`: budget's `ProgressCall` for a tool call of the response, `None` for a call
  the guard cannot fingerprint (a call with no tool name: dispatch answers it as an unknown tool).
- `partial_output(messages)` (02.33): the latest text the model wrote, a stopped run's partial output;
  `unanswered_calls(messages)` (02.33): the calls no tool return or retry prompt answers, which keep a run from
  completing.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    RetryPromptPart,
    TextPart,
    TextPartDelta,
    ToolCallPart,
    ToolCallPartDelta,
    ToolReturnPart,
)

from agentogami.kernel.budget import ProgressCall
from agentogami.kernel.events.deltas import Delta, DeltaChannel

__all__ = [
    "StreamDeltas", "decode_history", "partial_output", "progress_call", "stored_payload", "unanswered_calls",
    "without_nul",
]

_log = logging.getLogger(__name__)


class StreamDeltas:
    """One model response stream's events published on `channel` for `run_id` (see the module docstring)."""

    def __init__(self, channel: DeltaChannel, run_id: str, *, owner: tuple[int, str] | None = None) -> None:
        self._channel = channel
        self._run_id = run_id
        self._owner = owner
        self._calls: dict[int, tuple[str, str]] = {}  # part index -> (tool call ID, tool name), from its start
        self._with_args: set[int] = set()  # tool call part indexes that have published a `tool_args` delta

    def on(self, event: object) -> None:
        """Publish what `event` carries. Never raises."""
        try:
            self._on(event)
        except Exception as exc:  # noqa: BLE001 - a delta is ephemeral; the response is stored by the frontier
            _log.warning("a delta of run %s was not published: %s", self._run_id, type(exc).__name__)

    def _on(self, event: object) -> None:
        if isinstance(event, PartStartEvent):
            part = event.part
            if isinstance(part, TextPart):
                if part.content:
                    self._channel.publish(self._run_id, Delta("text", event.index, part.content), owner=self._owner)
            elif isinstance(part, ToolCallPart):
                self._calls[event.index] = (part.tool_call_id, part.tool_name)
                args = _args_text(part.args)
                if args:
                    self._tool_args(event.index, args)
        elif isinstance(event, PartDeltaEvent):
            delta = event.delta
            if isinstance(delta, TextPartDelta):
                if delta.content_delta:
                    self._channel.publish(
                        self._run_id, Delta("text", event.index, delta.content_delta), owner=self._owner
                    )
            elif isinstance(delta, ToolCallPartDelta):
                args = _args_text(delta.args_delta)
                if args:
                    self._tool_args(event.index, args, delta.tool_call_id, delta.tool_name_delta)
        elif isinstance(event, PartEndEvent):
            if isinstance(event.part, TextPart):
                self._channel.end_part(self._run_id, "text", event.index, owner=self._owner)
            elif isinstance(event.part, ToolCallPart):
                try:
                    if event.index not in self._with_args:
                        self._tool_args(event.index, "{}", event.part.tool_call_id, event.part.tool_name)
                finally:
                    self._channel.end_part(self._run_id, "tool_args", event.index, owner=self._owner)

    def _tool_args(self, index: int, args: str, call_id: str | None = None, name: str | None = None) -> None:
        known_id, known_name = self._calls.get(index, (call_id, name))
        self._with_args.add(index)
        self._channel.publish(self._run_id, Delta("tool_args", index, args, known_id, known_name), owner=self._owner)


def _args_text(args: str | Mapping[str, Any] | None) -> str:
    """A tool call's arguments, or a piece of them, as text: a string as it is, a mapping as JSON."""
    if args is None:
        return ""
    if isinstance(args, str):
        return args
    return json.dumps(args) if args else ""



# backend/app/services/prompt_builder.py:strip_nul_chars L512-527, "PostgreSQL text cannot hold a NUL"), with
# changes: NUL is the only thing removed. A stored message is the run's own history, which the model reads back
# as it was, so no secret is scrubbed here (events and deltas are scrubbed, being shown to viewers).
def without_nul(value: Any) -> Any:
    """A copy of the JSON value `value` with every NUL (``"\\x00"``) removed from every string, mapping keys
    included: PostgreSQL JSONB cannot hold U+0000. Two keys that become one raise `ValueError` (one value would
    silently replace the other), so nothing is stored."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            clean = key.replace("\x00", "") if isinstance(key, str) else key
            if clean in out:
                raise ValueError("two keys of a stored message become one key once NUL is removed; refused")
            out[clean] = without_nul(item)
        return out
    if isinstance(value, (list, tuple)):
        return [without_nul(item) for item in value]
    return value


def stored_payload(message: ModelMessage) -> dict[str, Any]:
    """`message` as `messages.payload`: the SDK's JSON form of the message, NUL removed (`without_nul`)."""
    payload: dict[str, Any] = without_nul(ModelMessagesTypeAdapter.dump_python([message], mode="json")[0])
    return payload


def decode_history(payloads: Sequence[Any]) -> list[ModelMessage]:
    """Stored payloads, in order, as the SDK's messages (contracts `MessageRow`'s reload)."""
    return list(ModelMessagesTypeAdapter.validate_json(json.dumps(list(payloads))))


def progress_call(call: ToolCallPart, *, polling: bool, execute: bool = False) -> ProgressCall | None:
    """Budget's `ProgressCall` for `call` (its tool and its arguments as a mapping; malformed JSON arguments are
    the SDK's `{"INVALID_JSON": <raw>}`), or `None` when the guard cannot take it (no tool name, or arguments
    with no canonical JSON form). `polling` says the call's tool polls (`ToolSpec.polling`, which compose names
    for runtime: the `PollingTools` port, 02.33). `execute` says it runs code (`ToolSpec.effect` is `EXECUTE`,
    named by compose too: the `ExecuteTools` port, H1-04), so the guard cleans its result before it compares."""
    try:
        return ProgressCall(tool=call.tool_name, args=call.args_as_dict(), polling=polling, execute=execute)
    except (TypeError, ValueError):
        return None



# carries visible text", "" when none, never the transcript, bug B2), with the fallback of hermes-agent@0a374d167
# agent/turn_empty_response.py (L182-193: `_last_content_with_tools`, the text of the last turn that called tools,
# kept as the answer when the turn after it is empty), with changes: the SDK's `ModelResponse.text`, NUL removed
# (a stored value, `without_nul`), and `None` for no text (the result's "no value").
def partial_output(messages: Sequence[ModelMessage]) -> str | None:
    """A run's partial output: the text of the most recent model response in `messages` that carries visible
    text, NUL removed; `None` when no response does. Never the user's input or a tool's result."""
    for message in reversed(messages):
        if isinstance(message, ModelResponse):
            text = message.text
            if text is not None and text.strip():
                return str(without_nul(text))
    return None


# Pattern from hermes-agent@0a374d167 agent/agent_runtime_helpers.py:_classify_tool_call_orphans (L2791-2813:
# `missing_tool_calls`, the assistant's calls with no tool result), with changes: the SDK's parts, where a call
# is answered by a `ToolReturnPart` or a `RetryPromptPart` with its ID, and no ID aliases (02.54 normalizes IDs).
def unanswered_calls(messages: Sequence[ModelMessage]) -> list[str]:
    """The tool call IDs of the calls in `messages`' model responses that no tool return or retry prompt in
    `messages` answers, in order: the calls still pending (a deferred call's, for one)."""
    answered = {
        part.tool_call_id for message in messages if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, (ToolReturnPart, RetryPromptPart))
    }
    return [
        call.tool_call_id for message in messages if isinstance(message, ModelResponse)
        for call in message.tool_calls if call.tool_call_id not in answered
    ]

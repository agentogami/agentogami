"""A thinking block is sent again only with the prefix it was written after.

Providers that keep a model's earlier reasoning tie each thinking block to everything before it: on Anthropic's models with
preserved thinking (Sonnet, Opus and Haiku 5.5, Fable and Mythos 5.1 and 5.2), "Changing, inserting, moving, or deleting an
earlier message counts, whatever its role", and so does a changed `system` or `tools`; the request then gets a 400 error
(Fable and Mythos 5.2 always), or the block is dropped silently, as the live check of 2026-11-21 measured
(https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks; docs/refactor/progress.md).

The request tail keeps the common path append-only (`context/tail.py`, `RequestTail.state_request`). Some paths change what
came before on purpose: a compaction's summary, a shortened old tool result (04.75), the step-limit summary's instruction
(its request offers no tools), a new tool list or new instructions. The gateway does not leave those to the provider:

- every response it hands back carries, in its `metadata` (stored with it, never sent), `PREFIX_KEY`: a digest of the tool
  definitions and instructions the request sent and of every message before the response, in the order sent
  (`prefix_stamp`; the fingerprint of the cache-break detector, `events/fingerprint.py`, without the model's name, which a
  provider checks by itself);
- before a request is sent, each response's thinking is kept only when the digest of what now comes before it is the one it
  carries (`fresh_thinking`); otherwise its thinking parts are left out of the request copy, and a line names how many and
  from which message. A response with thinking and no digest (written before this rule) is treated the same. The stored
  history is never changed; a later request leaves the same blocks out, because the digest is compared again each time, and
  a block written after the change carries the changed prefix, so it is kept.

Leaving out a block is what the provider allows ("you can leave out the oldest, the newest, or all of them"); a block is left
out here whenever what came before it changed, and every block after such a change saw the change too, so none is kept
between two that are left out.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from dataclasses import replace
from typing import Final

from pydantic_ai.messages import ModelMessage, ModelResponse, ThinkingPart
from pydantic_ai.models import ModelRequestParameters

from agentogami.kernel.events.fingerprint import message_hashes, request_header

__all__ = ["PREFIX_KEY", "fresh_thinking", "prefix_stamp", "with_prefix"]

log = logging.getLogger(__name__)

PREFIX_KEY: Final = "agentogami_prefix"
"""The key, in a response's `metadata`, of the digest of what came before it when it was written (see the module docstring)."""


class _Prefix:
    """The running digest of a request's tool definitions, instructions and messages, one message at a time."""

    def __init__(self, parameters: ModelRequestParameters) -> None:
        self._digest = hashlib.sha256(request_header("", parameters).encode("utf-8"))

    def add(self, message: ModelMessage) -> None:
        self._digest.update(message_hashes([message])[0].encode("ascii"))

    def value(self) -> str:
        return self._digest.copy().hexdigest()[:32]


def prefix_stamp(parameters: ModelRequestParameters, messages: Sequence[ModelMessage]) -> str:
    """The digest a response to a request that sends `messages` with `parameters` carries (see the module docstring)."""
    prefix = _Prefix(parameters)
    for message in messages:
        prefix.add(message)
    return prefix.value()


def with_prefix(response: ModelResponse, stamp: str) -> ModelResponse:
    """A copy of `response` whose metadata carries `stamp` under `PREFIX_KEY`; the same parts."""
    return replace(response, metadata={**(response.metadata or {}), PREFIX_KEY: stamp})


def fresh_thinking(messages: Sequence[ModelMessage], parameters: ModelRequestParameters) -> list[ModelMessage]:
    """`messages` as a new list in which each response whose thinking was written after another prefix than the one that now
    comes before it is a copy without its thinking parts (see the module docstring). Every other message is the same object."""
    prefix = _Prefix(parameters)
    sent: list[ModelMessage] = []
    left_out = 0
    first: int | None = None
    for index, message in enumerate(messages):
        if isinstance(message, ModelResponse) and any(isinstance(part, ThinkingPart) for part in message.parts):
            if (message.metadata or {}).get(PREFIX_KEY) != prefix.value():
                left_out += sum(1 for part in message.parts if isinstance(part, ThinkingPart))
                first = index if first is None else first
                message = replace(message, parts=[part for part in message.parts if not isinstance(part, ThinkingPart)])
        sent.append(message)
        prefix.add(message)
    if left_out:
        # The same stored blocks are counted on every later request of the conversation: the line is a state, not an event.
        log.info("thinking left out of the request: %d stored block(s), from message %d on, written before the prefix changed "
                 "(skipped on every request of this conversation; only a growing count is new)", left_out, first,
                 extra={"thinking_left_out": left_out, "from_message": first})
    return sent

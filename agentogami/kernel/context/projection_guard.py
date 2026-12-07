"""04.72: one request's pending projection, owned by the existing context hooks.

No derived row is written until PairIntegrity and RequestTail have checked the
actual wire copy. The ContextVar has the same request-local lifetime as the
governed summary/guard scopes; it is never a cache or a history processor.
"""
from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace

from pydantic_ai.messages import (
    ModelMessage, ModelMessagesTypeAdapter, ModelRequest, ModelResponse,
    RetryPromptPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)

from agentogami.contracts import LimitReached, LimitReason
from agentogami.kernel.events.canonical import canonical_message


def _protected_tip(messages: Sequence[ModelMessage]) -> list:
    """Latest exact user input and the latest still-unread call/result group."""
    latest = next((p for m in reversed(messages) for p in reversed(m.parts)
                   if isinstance(p, UserPromptPart)), None)
    response = next((i for i in range(len(messages) - 1, -1, -1)
                     if isinstance(messages[i], ModelResponse)), None)
    required = [] if latest is None else [latest]
    if response is not None:
        calls = [p for p in messages[response].parts if isinstance(p, ToolCallPart)]
        ids = {p.tool_call_id for p in calls}
        required.extend(calls)
        required.extend(p for m in messages[response + 1:] for p in m.parts
                        if isinstance(p, (ToolReturnPart, RetryPromptPart)) and p.tool_call_id in ids)
    return copy.deepcopy(required)


def _contains(messages: Sequence[ModelMessage], required: list) -> bool:
    remaining = [p for m in messages for p in m.parts]
    for part in required:
        if part not in remaining:
            return False
        remaining.remove(part)
    return True


@dataclass
class PendingProjection:
    original: list[ModelMessage]
    messages: list[ModelMessage]
    save: Callable[[], Awaitable[str]]
    paired: list[ModelMessage] | None = None
    validate: Callable[[list[ModelMessage]], list[ModelMessage]] | None = None
    rejected: bool = False
    # WS-B (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3): True only for the request whose summary was made just now
    # (compaction.py's new-summary path), never for a reused one, so a client's layer-7 text can say once that history was
    # summarized (the brain's Resume block, hosts/brain_resume.py). Read only; nothing here or in the tail branches on it.
    new_summary: bool = False
    # The record (`events/stated.py`) of what the request tail states again after a summary made
    # on this request, saved with the projection (its `save`), sent after the summary on every request that reuses it, and
    # read by the tail as the summary's statements (`RequestTail.state_request`); None: nothing
    stated: dict | None = None
    required: list = field(init=False)

    def __post_init__(self) -> None:
        self.original = copy.deepcopy(self.original)
        self.required = _protected_tip(self.original)

    def after_pairs(self, messages: list[ModelMessage], validate: Callable) -> None:
        self.validate = validate
        self.paired = copy.deepcopy(messages)
        if not _contains(messages, self.required):
            self.rejected = True

    def fallback(self) -> list[ModelMessage]:
        if self.validate is None:
            raise LimitReached(LimitReason.CONTEXT)
        return self.validate(self.original)

    def accepts(self, history: list[ModelMessage], base: list[ModelMessage],
                final: list[ModelMessage], texts: list[str], untrusted: frozenset[str]) -> bool:
        """Check AFTER pairs: all checked history and exact fresh tail survive.

        A summary mentioning an objective does not count. Each authoritative
        text must be an actual appended user part, with the original goal intact.
        Compare the complete checked copy too, so dropping a whole paired group
        cannot evade the pair validator by removing both sides.
        """
        if self.rejected or self.paired is None or history != self.paired:
            return False
        # The outer message-copy producer is checked independently against the
        # shared pure part renderer. Removing a whole call/result group while
        # labelling must not evade the protected-set check either.
        # The request copy's own renderer (labels on canonical results, gap 3), so both copies are compared alike.
        expected = [canonical_message(m, untrusted) for m in self.paired]
        if base != expected:
            return False
        if not texts:
            return final == base
        if not final or not isinstance(final[-1], ModelRequest):
            return False
        suffix = final[-1].parts[-len(texts):]
        if len(suffix) != len(texts) or any(not isinstance(p, UserPromptPart) or p.content != text
                                           for p, text in zip(suffix, texts)):
            return False
        stripped = [*final[:-1], replace(final[-1], parts=final[-1].parts[:-len(texts)])]
        if not base or not isinstance(base[-1], ModelRequest):
            if stripped[-1].parts:
                return False
            stripped.pop()
        return ModelMessagesTypeAdapter.dump_python(stripped, mode="json") == ModelMessagesTypeAdapter.dump_python(base, mode="json")

    async def persist(self, messages: list[ModelMessage]) -> list[ModelMessage]:
        projection_id = await self.save()
        first = replace(messages[0], metadata={"agentogami_history_projection": projection_id})
        return [first, *messages[1:]]


pending_projection: ContextVar[PendingProjection | None] = ContextVar("agentogami_pending_projection", default=None)


def summary_made_now() -> bool:
    """WS-B: whether this request's history summary was made on this very request (compaction's new-summary path) and passed
    the pair validator, so the request will carry it. Read only, for a layer-7 port (`volatile.py`) that says once that history
    was summarized. The tail's final `accepts` compares the layer-7 text itself, so it cannot run first; what remains after the
    pair check is the kernel's own copy-consistency check. False outside a projected request."""
    candidate = pending_projection.get()
    return (candidate is not None and candidate.new_summary and candidate.paired is not None
            and not candidate.rejected)


def projected_now() -> bool:
    """WS-B review 2 (M-1): whether this request's history is projected (a summary, made now or reused), read only, so a layer-7
    port claims a summary only on a request that carries one."""
    return pending_projection.get() is not None

"""Call-scoped citation authority (04.31; design sections 7.3 and 10.1).

Only a redeemed guard opens the port. Neither client deps nor BuildContext carries
it. The call's existing timeout/cancellation closes it even for an abandoned body.
No RunDeps, SQL, EventDraft or caller-chosen identity crosses the public port.
"""

from __future__ import annotations

import asyncio
import json
from agentogami.kernel.dispatch.cancellation import cancellation_reader
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol

from agentogami.contracts import AuthorizedAction, GuardViolation, RunIdentity
from agentogami.kernel.events.estimate import estimate_tokens_rough


class CitationWriter(Protocol):
    async def write(self, identity: RunIdentity, action: AuthorizedAction, source_id: str, source: str) -> None: ...


@dataclass
class _Authority:
    key: tuple[str | None, str | None]
    identity: RunIdentity
    action: AuthorizedAction
    writer: CitationWriter | None
    remaining: int
    active: bool = True


@dataclass
class _Call:
    authority: _Authority
    task_id: int
    active: bool = True
    token: object = field(default_factory=object)

    async def cite(self, source_id: str, source: str) -> None:
        authority = self.authority
        if (not self.active or not authority.active or cancellation_reader()() or _CALL.get() is not self
                or id(asyncio.current_task()) != self.task_id or authority.writer is None):
            raise GuardViolation("citation requires an active guarded call and durable writer")
        if type(source_id) is not str or type(source) is not str:
            raise TypeError("citation accepts source_id and source strings only")
        # Reuse the tool's existing result-token bound, cumulatively across this call,
        # including JSON overhead: no new knob or unbounded stream of tiny citations.
        size = estimate_tokens_rough(json.dumps({"source_id": source_id, "source": source}, ensure_ascii=False))
        if size > authority.remaining:
            raise GuardViolation("citation exceeds the tool's result-token bound")
        authority.remaining -= size
        await authority.writer.write(authority.identity, authority.action, source_id, source)


_AUTHORITY: ContextVar[_Authority | None] = ContextVar("agentogami_citation_authority", default=None)
_CALL: ContextVar[_Call | None] = ContextVar("agentogami_citation_call", default=None)


# Same set/reset pattern as dispatch's _authorized and Hermes's
# acp_adapter/edit_approval.py:_EDIT_APPROVAL_REQUESTER (0a374d167:41,53-60).
@contextmanager
def citation_authority(key, identity: RunIdentity, action: AuthorizedAction,
                       writer: CitationWriter | None, limit: int) -> Iterator[None]:
    authority = _Authority(key, identity, action, writer, limit)
    reset = _AUTHORITY.set(authority)
    try:
        yield
    finally:
        authority.active = False
        _AUTHORITY.reset(reset)


@contextmanager
def citation_call(key) -> Iterator[None]:
    authority = _AUTHORITY.get()
    if authority is None or not authority.active or authority.key != key:
        yield
        return
    if _CALL.get() is not None:  # compose's second guard borrows this same call
        yield
        return
    call = _Call(authority, id(asyncio.current_task()))
    reset = _CALL.set(call)
    try:
        yield
    finally:
        call.active = False
        _CALL.reset(reset)


async def _unavailable(source_id: str, source: str) -> None:
    raise GuardViolation("citation requires an active guarded call and durable writer")


def citation_token() -> object:
    """An opaque binding only; the tool context retains no writer or kernel state."""
    call = _CALL.get()
    return object() if call is None else call.token


async def cite(token: object, source_id: str, source: str) -> None:
    call = _CALL.get()
    if call is None or call.token is not token:
        await _unavailable(source_id, source)
        return
    await call.cite(source_id, source)

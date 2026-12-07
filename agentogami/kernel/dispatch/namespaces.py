"""04.40 / design4.4,7.3: driver-free call authority for bounded capability stores.

Only dispatch sets the authority and only the redeemed guard opens its call.
State receives this private reader from compose, never imports dispatch. Client
API imports remain driver-free; this module imports no storage implementation.
"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from agentogami.kernel.dispatch.cancellation import cancellation_reader


@dataclass
class _Authority:
    key: tuple
    deps: object
    capability: str | None
    effect: object
    cancelled: object
    active: bool = True


@dataclass
class _Call:
    authority: _Authority
    task: object
    active: bool = True


_AUTHORITY: ContextVar[_Authority | None] = ContextVar("capability_store_authority", default=None)
_CALL: ContextVar[_Call | None] = ContextVar("capability_store_call", default=None)


# Ported from hermes-agent@0a374d167 acp_adapter/edit_approval.py:
# _EDIT_APPROVAL_REQUESTER (set/reset), with dispatch/citations.py lifetime checks.
@contextmanager
def namespace_authority(key, deps, capability, effect, cancelled=None):
    authority = _Authority(key, deps, capability, effect, cancellation_reader() if cancelled is None else cancelled)
    reset = _AUTHORITY.set(authority)
    try:
        yield
    finally:
        authority.active = False
        _AUTHORITY.reset(reset)


@contextmanager
def namespace_call(key):
    authority = _AUTHORITY.get()
    if authority is None or not authority.active or authority.key != key:
        yield
        return
    if _CALL.get() is not None:
        from agentogami.kernel.dispatch.code_bridge import namespace_child
        if _CALL.get().authority is authority or not namespace_child(key):
            yield
            return
    call = _Call(authority, asyncio.current_task())
    reset = _CALL.set(call)
    try:
        yield
    finally:
        call.active = False
        _CALL.reset(reset)


def namespace_context():
    """Private host-injected reader; neither public context exposes these objects."""
    return _AUTHORITY.get(), _CALL.get()

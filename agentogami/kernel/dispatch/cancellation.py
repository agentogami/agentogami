"""03.13 cooperative call cancellation, separate from receipt lifetime (design 7.7).

Ported from hermes-agent@0a374d167 tools/interrupt.py:is_interrupted and
agent/interrupt_control.py:_fence_cancel_before_commit, with changes: a per-call
event follows contextvars into arbitrary asyncio.to_thread workers. A caller may
read its bit, never mutate the kernel stop signal or authorize another action.
"""
from __future__ import annotations

import threading
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar


class CallCancellation:
    def __init__(self):
        self._requested = threading.Event()
        # Only acknowledged admission changes this local task-lifetime decision.
        # False says NOTHING about durable state after a lost COMMIT acknowledgment.
        self.admitted = False

    def request(self):
        self._requested.set()

    def requested(self) -> bool:
        return self._requested.is_set()


_CURRENT: ContextVar[CallCancellation | None] = ContextVar("agentogami_call_cancellation", default=None)
_COMPLETIONS: set[asyncio.Task] = set()


def retain_completion(task):
    """Strong process lifetime reference, even after compose releases the agent.

    This schedules nothing: the existing invocation owns the lock and receipt.
    Host/process loss still leaves durable unresolved intent for recovery.
    """
    _COMPLETIONS.add(task)
    task.add_done_callback(_COMPLETIONS.discard)


@contextmanager
def call_cancellation(signal):
    token = _CURRENT.set(signal)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def cancellation_reader():
    """Capture this call, so a retained context never observes a different call."""
    signal = _CURRENT.get()
    return (lambda: False) if signal is None else signal.requested


def retaining_cancelled_outcome() -> bool:
    signal = _CURRENT.get()
    return signal is not None and signal.admitted and signal.requested()

"""A session-level Postgres advisory lock (work item 02.23; state-events.md section 4, `Scope.system` "for the
scanner and relay only", and section 5 row 02.23: "a relay (advisory lock; reads committed unexported rows,
exports outside any control transaction, then sets `exported_at`)"; design section 4.3 L319; rule 4).

Its purpose: **one outbox relay per client at a time** (`agentogami.kernel.events.relay`). The relay reads a batch,
calls an exporter over the network, and marks the batch, as three steps with no transaction open across them. So
the lock cannot be a transaction's: it is held by
a connection, for the length of the `async with`, and nothing else.

`advisory_lock(units, name)` takes a connection from the unit of work factory's engine, in autocommit, so it
starts no transaction and the server shows the session as `idle`, never `idle in transaction`. On it:

1. ``SELECT pg_try_advisory_lock(key)``: it never waits. It yields True when this caller took the lock and False
   when another session holds it, and the caller then does nothing;
2. the body runs (the caller keeps the lock for exactly this long);
3. ``SELECT pg_advisory_unlock(key)`` on the same connection, in `finally`: the body returning, raising or being
   cancelled all release it. If the release itself fails (the connection broke, or a second cancel arrived), the
   connection is ended, because the server drops a session's advisory locks when the session ends: a lock cannot
   outlive its holder, and a pooled connection never goes back to the pool still holding one.

The key is a stable signed 64-bit integer from ``sha256(name)``. A connection pooler in transaction mode (PgBouncer)
would hand the lock to whichever server session ran the statement, so this needs a direct or session-pooled
connection, as the engine's other session state does.

"""

from __future__ import annotations

import hashlib
import logging
import random
import sys
import time
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from agentogami.contracts import StateUnavailable
from agentogami.kernel.state.uow import SqlUnitOfWorkFactory, _close, _unavailable

__all__ = ["BUSY_RETRIES", "BUSY_WAIT_S", "LockBusy", "advisory_key", "advisory_lock", "bound_lock_waits",
           "bounded_xact_lock", "busy", "busy_retry_delay", "lock_timed_out", "log_busy"]

logger = logging.getLogger(__name__)

# `CAST(... AS bigint)`: psycopg sends a small Python int as a smaller type, and the lock takes a bigint.
_TRY_LOCK = text("SELECT pg_try_advisory_lock(CAST(:key AS bigint))")
_UNLOCK = text("SELECT pg_advisory_unlock(CAST(:key AS bigint))")


# "a busy resource waits 2 s, then returns a retryable 'busy' error". Dispatch's admission (its total
# resource wait, `kernel/dispatch/admission.py`) and the conversation-owner lock (`kernel/policy/conversation.py`) use
# this value; it lives here, the lowest layer, so every layer can bound a lock wait with the one constant.
BUSY_WAIT_S = 2.0
_BUSY_WAIT = f"{int(BUSY_WAIT_S * 1000)}ms"

# Root decision 2026-10-22: a unit refused busy committed nothing, so a
# caller that must not fail on contention (the gateway's admission, dispatch's stored-result replay) runs the whole unit
# again, at most REFERENCE-PARAMETERS "retries / provider" (OBSERVED, hermes): 3 retries, backoff base 2.0 s x2.0,
# jitter uniform(0, 0.5 delay) (`busy_retry_delay`); past them the caller raises StateUnavailable(commit_unknown=False).
BUSY_RETRIES = 3
_BUSY_BACKOFF_BASE_S = 2.0
_LOCK_NOT_AVAILABLE = "55P03"  # SQLSTATE lock_not_available: "canceling statement due to lock timeout"
_XACT_LOCK = text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))")
_XACT_LOCK_SHARED = text("SELECT pg_advisory_xact_lock_shared(CAST(:key AS bigint))")


class LockBusy(Exception):
    """A bounded lock wait ran out ("a busy resource waits 2 s, then returns a retryable 'busy' error").

    Raised by `bounded_xact_lock` from the store's refusal (SQLSTATE 55P03, read structurally): the caller's transaction
    is aborted, so its unit rolls back and writes nothing. It is typed so that a caller classifies it by class, never by
    message: a tool that takes the lock before any effect answers it as a no-effect failure the model may retry (design
    7.6: only an effect that may have happened is uncertain); a route answers 503; admission answers `ResourceBusy`.
    Its text is safe to show a model."""

    def __init__(self, message: str = "busy: another change holds this resource; nothing was written. Try again "
                                      "shortly.") -> None:
        super().__init__(message)



# lock_timeout restored at once)
# (L326-343: `SET LOCAL lock_timeout` on a lock wait, "an unbounded wait here once held a whole turn hostage").
# The modules that only take a lock for their caller: the "where" of a busy line is the first frame outside them.
_LOCK_HELPERS = frozenset({__name__, "agentogami.kernel.policy.revisions", "agentogami.kernel.policy.conversation",
                           "agentogami.hosts.task_controls", "agentogami.testing.lock_busy"})


def _asked_by() -> str:
    """`module:function` of the first caller outside the lock helpers (asyncio's frames chain through each await)."""
    frame = sys._getframe(1)
    while frame is not None and frame.f_globals.get("__name__") in _LOCK_HELPERS:
        frame = frame.f_back
    return "?" if frame is None else f"{frame.f_globals.get('__name__', '?')}:{frame.f_code.co_name}"


def log_busy(lock: str, mode: str, waited_s: float, where: str | None = None) -> None:
    """Re-look I-1(d) of reference run 9's hang fix: ONE structured line per busy refusal, so a live run measures
    contention: `busy refusal: lock=<name> mode=<shared|exclusive> waited_ms=<int> where=<module:function>`."""
    logger.warning("busy refusal: lock=%s mode=%s waited_ms=%d where=%s", lock, mode, round(waited_s * 1000),
                   where or _asked_by())


# The locks each open transaction was granted here: {transaction: {(key, shared)}}. A transaction lock goes with its transaction, and so
# does this note of it: the next transaction of the same session is another object.
_GRANTED: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _transaction(session):
    """The open top-level transaction of `session`, or None: none is open, or it is inside a savepoint, whose ROLLBACK would release a
    lock taken there while the transaction goes on. With None the server is asked."""
    if isinstance(session, AsyncSession):
        inner = session.sync_session
    elif isinstance(session, AsyncConnection):
        inner = session.sync_connection
    else:
        return None
    return None if inner is None or inner.in_nested_transaction() else inner.get_transaction()


async def bounded_xact_lock(session, key: int, *, shared: bool = False, lock: str = "advisory") -> None:
    """Take the transaction advisory lock `key` (SHARED with `shared`) waiting at most `BUSY_WAIT_S`.

    reference run 9 (2026-10-21): a unit waiting with no bound for the client's policy lock, queued behind an EXCLUSIVE
    request, closed a lock cycle that never ended. Past the bound Postgres refuses the wait (SQLSTATE 55P03,
    `lock_timed_out`) and the error aborts the transaction: the caller's unit rolls back, nothing is written, and
    the caller may try again (dispatch's admission answers it as `ResourceBusy`). The refusal is raised as the typed
    `LockBusy`, after one `log_busy` line naming `lock`. A granted lock leaves the transaction's own lock_timeout as it
    was. Never catch the error and go on in the same transaction.

    A lock this transaction already holds, in the same mode or exclusively, is not asked for again: it is held until COMMIT or
    ROLLBACK whatever is asked, and each asking was four round trips, many times over in a unit that holds the client's
    task-controls lock while others wait for it."""
    current = _transaction(session)
    held = () if current is None else _GRANTED.get(current, ())
    if (key, False) in held or shared and (key, True) in held:
        return
    previous = (await session.execute(text("SHOW lock_timeout"))).scalar_one()
    await session.execute(text("SELECT set_config('lock_timeout', :bound, true)"), {"bound": _BUSY_WAIT})
    started = time.monotonic()
    try:
        if shared:  # two literal statements, so the single-writer scan reads each (tests/kernel/state)
            await session.execute(_XACT_LOCK_SHARED, {"key": key})
        else:
            await session.execute(_XACT_LOCK, {"key": key})
    except DBAPIError as error:
        if lock_timed_out(error):
            log_busy(lock, "shared" if shared else "exclusive", time.monotonic() - started)
            raise LockBusy() from error  # the transaction is aborted: the caller's unit rolls back
        raise
    await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous})
    current = _transaction(session)   # read again: the first statement may have begun it
    if current is not None:
        _GRANTED.setdefault(current, set()).add((key, shared))


async def bound_lock_waits(session) -> None:
    """Bound every lock wait of the rest of this transaction by `BUSY_WAIT_S` (`SET LOCAL lock_timeout`): for a
    unit that must answer, or end, even while a holder it waits for is stuck (reference run 9's cancel and the lost
    run's cancel cleanup), and for a unit a thread holding the workspace writer waits for (the brain's note check,
    a skill publication). The rule, both ways: a thread holding the workspace writer never waits for a DB lock
    without a bound; a unit holding a DB lock never waits for the writer without a bound. A refusal is SQLSTATE
    55P03 (`lock_timed_out`, `busy`), and the unit rolls back."""
    await session.execute(text("SELECT set_config('lock_timeout', :bound, true)"), {"bound": _BUSY_WAIT})


def lock_timed_out(error: BaseException) -> bool:
    """Whether `error` is the store's refusal of a bounded lock wait (SQLSTATE 55P03), read structurally."""
    return getattr(getattr(error, "orig", None), "sqlstate", None) == _LOCK_NOT_AVAILABLE


def busy(error: BaseException) -> bool:
    """Whether `error` refused a bounded lock wait: the typed `LockBusy`, or a statement's own lock timeout (55P03)
    under `bound_lock_waits`. Either way the unit rolled back before COMMIT and wrote nothing."""
    return isinstance(error, LockBusy) or lock_timed_out(error)


# Ported from hermes-agent@0a374d16 agent/retry_utils.py:jittered_backoff, with changes: base 2.0 s (REFERENCE-PARAMETERS
# "retries / provider") instead of 5.0; no max_delay (BUSY_RETRIES bounds the schedule at 8 s); the module's random,
# not a per-call time+counter seed (one process-wide generator already decorrelates the few concurrent callers here).
def busy_retry_delay(retry: int) -> float:
    """Seconds before busy retry `retry` (1-based): 2.0 s doubling, plus uniform(0, 0.5 x that) jitter
    (REFERENCE-PARAMETERS "retries / provider"; hermes-agent@0a374d167 agent/retry_utils.py:jittered_backoff)."""
    delay = _BUSY_BACKOFF_BASE_S * 2 ** max(0, retry - 1)
    return delay + random.uniform(0, 0.5 * delay)


def advisory_key(name: str) -> int:
    """The stable signed 64-bit advisory-lock key for `name`: the first 8 bytes of its sha256, big-endian.
   """
    digest = hashlib.sha256(name.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


@asynccontextmanager
async def advisory_lock(units: SqlUnitOfWorkFactory, name: str) -> AsyncIterator[bool]:
    """Hold the advisory lock named `name` for the length of the `async with` (the module docstring): True when
    it was taken, False when another session holds it (the caller does nothing then; nothing waits).
    Raises `StateUnavailable` (`commit_unknown=False`: no commit is involved) when the store cannot be reached.
    The lock is released on every way out."""
    key = advisory_key(name)
    session = units.sessionmaker()
    try:
        try:
            # AUTOCOMMIT: no BEGIN is sent, so no transaction is open while the lock is held.
            connection = await session.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
            held = bool((await connection.execute(_TRY_LOCK, {"key": key})).scalar_one())
        except Exception as error:
            if _unavailable(error):
                raise StateUnavailable(commit_unknown=False) from error
            raise
        try:
            yield held
        finally:
            if held:
                await _release(connection, key)
    finally:
        await _close(session)


async def _release(connection: AsyncConnection, key: int) -> None:
    """``pg_advisory_unlock(key)`` on the connection that took the lock. An error is logged and swallowed (the
    caller's own error or result matters more), after the connection is ended so the server drops the lock;
    a cancellation is re-raised, after the same."""
    try:
        released = (await connection.execute(_UNLOCK, {"key": key})).scalar_one()
    except BaseException as error:
        await _end(connection)
        if not isinstance(error, Exception):
            raise
        logger.warning("releasing an advisory lock failed (%s); its connection was ended", type(error).__name__)
        return
    if not released:  # cannot happen on one connection; say so rather than hide it
        logger.warning("an advisory lock was not held by its connection at release")


async def _end(connection: AsyncConnection) -> None:
    """End the connection for good: the pool discards it and the server drops its session locks."""
    try:
        await connection.invalidate()
    except Exception:
        logger.debug("ending the advisory lock's connection failed; it is gone", exc_info=True)

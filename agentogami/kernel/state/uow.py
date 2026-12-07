"""The unit of work (work item 02.10; contracts `UnitOfWork` and `UnitOfWorkFactory`; design section 4.3
L318; state-events.md section 4 "Rules"; rule 4).

`SqlUnitOfWorkFactory(engine)` is the port's `unit_of_work(scope)`. Each unit of work is one session
and one READ COMMITTED transaction, entered once and never shared (rule 4):

1. the body runs; the scope's read repositories are `uow.runs` and `uow.segments`, and each table's
   writer writes through `uow.session`;
2. `before_commit` hooks run in registration order (including outbox queue closure),
   and a hook may register more; then registration is sealed and pending business
   writes are flushed. D272's one private publication guard runs next, followed by
   events' one private final SQL flush; neither phase can append ordinary hooks;
3. COMMIT, sent once and never retried;
4. `after_commit` hooks run in registration order once the commit has landed (publish a delta, spill
   an artifact); an error from one is logged and never undoes the commit.

An error in steps 1-2 rolls the transaction back, runs no `after_commit` hook and is re-raised,
translated where the contract names a typed error:

- a violated `run_requests` key is `Conflict(request_key_reused)`; a second nonterminal run on a session
  is `Conflict(session_busy)` naming the run that holds it and its status, read after the violation;
- a lost or unreachable store is `StateUnavailable(commit_unknown=False)` (I12): nothing committed;
- anything else is the caller's own error, unchanged.

A failed COMMIT is `StateUnavailable`, with `commit_unknown=True` unless the server itself answered
with an error: the transaction may have landed, so the caller stops and never retries it; the fence
and the scanner settle the run (state-events.md L64). An error the server answered COMMIT with (a
deferred constraint) is translated as in steps 1-2: a violated key is its `Conflict`. A cancellation
during COMMIT propagates and is logged, because the commit may have landed: its outcome is
unknown. No business rule lives here (design section 4.3 L318): which write conflicts with which is
the constraints', and what to do about it is the caller's.

Swallow a database error only inside `session.begin_nested()` (a SAVEPOINT: reference's convention,
reference-app@bc909070 backend/app/repositories/model_group_repo.py L217-223). A database error caught
outside one leaves the Postgres transaction aborted, and COMMIT on an aborted transaction silently
becomes ROLLBACK: psycopg does not raise. So before the `before_commit` hooks and again before COMMIT
the unit of work reads the connection's transaction status; if it is `INERROR` it rolls back, runs no
hook and raises `RuntimeError` ("a database error was swallowed outside a savepoint"). That is not
`StateUnavailable` (a 503 that invites a retry) nor `Conflict`: it is a bug in the caller's body, and
the same body fails the same way every time.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from types import TracebackType

from psycopg import pq
from sqlalchemy import exc as sa_exc
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from agentogami.contracts import Conflict, ConflictKind, Scope, StateUnavailable
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import RunRepository, SegmentRepository

logger = logging.getLogger(__name__)

_CommitHook = Callable[[], Awaitable[None]]

# The SQLSTATEs of a store that cannot serve this connection: class 08 (connection exception), class 53
# (insufficient resources: too many connections, disk full, out of memory), and 57P01-57P03
# (admin_shutdown, crash_shutdown, cannot_connect_now; the server ending or refusing the backend).
_UNAVAILABLE_CLASSES = ("08", "53")
_UNAVAILABLE_STATES = frozenset({"57P01", "57P02", "57P03"})

_NEW, _OPEN, _COMMITTING, _CLOSED = "new", "open", "committing", "closed"


def _sqlstate(error: BaseException) -> str | None:
    return getattr(getattr(error, "orig", None), "sqlstate", None)


def _unavailable(error: BaseException) -> bool:
    """Whether `error` says the store could not be reached, or the connection to it was lost."""
    if isinstance(error, (sa_exc.TimeoutError, sa_exc.DisconnectionError)):
        return True  # the pool had no connection in time; a connection failed its ping
    if not isinstance(error, sa_exc.DBAPIError):
        return False
    if error.connection_invalidated:
        return True
    state = _sqlstate(error)
    if state is None:
        # psycopg reports a connection it could not open, or lost, without a SQLSTATE: no server answer.
        return isinstance(error, (sa_exc.OperationalError, sa_exc.InterfaceError))
    return state.startswith(_UNAVAILABLE_CLASSES) or state in _UNAVAILABLE_STATES


def _commit_unknown(error: BaseException) -> bool:
    """Whether a COMMIT that raised `error` may have landed. Only an error the server answered with,
    on a connection still alive, proves it did not; anything else leaves the outcome unknown."""
    return _unavailable(error) or _sqlstate(error) is None



# work, committed on success, rolled back on an exception) and backend/app/observability/db_listeners.py:
# on_commit and _on_transaction_end (L78-135: functions deferred to the root commit, each run after it
# and logged, never raised, if it fails), with changes: the session carries a `Scope` and its
# repositories, `before_commit` hooks run inside the transaction, and errors are translated to the
# contract's. The write discipline is hermes-agent@0a374d167 hermes_state.py:SessionDB._execute_write
# (L985-1102): roll back on any BaseException, swallowing a rollback error (L1019-1025), and never
# replay a transaction whose callback has started, because its settlement is unknown (L999-1004).
# Hermes's retry on SQLite's write lock is not taken: Postgres row locks wait instead of failing.
class SqlUnitOfWork:
    """One unit of work on one session and one transaction, for one `Scope` (contracts `UnitOfWork`)."""

    runs: RunRepository  # the scope's read repositories, built on `__aenter__`
    segments: SegmentRepository

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], scope: Scope) -> None:
        self.scope = scope
        self._sessionmaker = sessionmaker
        self._session: AsyncSession | None = None
        self._state = _NEW
        self._before: list[_CommitHook] = []
        self._after: list[_CommitHook] = []
        self._publication_guard: _CommitHook | None = None
        self._event_flush: _CommitHook | None = None

    @property
    def session(self) -> AsyncSession:
        """This unit of work's session, for the writers; it exists only while the unit of work is open."""
        if self._state not in (_OPEN, _COMMITTING) or self._session is None:
            raise RuntimeError("the unit of work is not open: use `async with unit_of_work(scope) as uow`")
        return self._session

    def before_commit(self, fn: _CommitHook) -> None:
        """Run `fn` inside the transaction, just before COMMIT, after the hooks registered before it."""
        self._register(self._before, fn)

    def after_commit(self, fn: _CommitHook) -> None:
        """Run `fn` once the commit has landed; never after a rollback."""
        self._register(self._after, fn)

    def _register(self, hooks: list[_CommitHook], fn: _CommitHook) -> None:
        if self._state != _OPEN:
            raise RuntimeError("commit hooks are registered while the unit of work is open, before it commits")
        if not callable(fn):
            raise TypeError(f"a commit hook is an async callable, not {type(fn).__name__}")
        hooks.append(fn)

    def _require_final_slot(self, current: _CommitHook | None, fn: _CommitHook) -> None:
        if self._state != _OPEN:
            raise RuntimeError('final publication registration is sealed')
        if current is not None:
            raise RuntimeError('final publication callback is already registered')
        if not callable(fn):
            raise TypeError('a final publication callback must be callable')

    def _set_publication_guard(self, fn: _CommitHook) -> None:
        """Private retained publication check, also for a UOW with no events.

        Its trusted owner gathers the complete workspace set before this phase.
        No new business locks may follow it; this is not an ordinary commit hook
        or a general transaction-stage API (D272; design 9.1).
        """
        self._require_final_slot(self._publication_guard, fn)
        self._publication_guard = fn

    def _set_event_flush(self, fn: _CommitHook) -> None:
        """Events owns this single final SQL callback; it cannot be replaced."""
        self._require_final_slot(self._event_flush, fn)
        self._event_flush = fn

    async def __aenter__(self) -> SqlUnitOfWork:
        if self._state != _NEW:
            raise RuntimeError("a unit of work is entered once: open a new one with unit_of_work(scope)")
        self._session = self._sessionmaker()
        self.runs = RunRepository(self._session, self.scope)
        self.segments = SegmentRepository(self._session, self.scope)
        self._state = _OPEN
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> bool | None:
        session = self._session
        assert session is not None, "__aexit__ without __aenter__"
        try:
            if exc is not None:
                self._state = _CLOSED
                await _rollback(session)
                translated = await self._translated(exc, session)
                if translated is not exc:
                    raise translated from exc
                return None
            try:
                await _refuse_aborted(session)  # before the hooks, which would only fail on it
                index = 0
                while index < len(self._before):  # by index: a hook may register another
                    await self._before[index]()
                    index += 1
                self._state = _COMMITTING
                await session.flush()
                await _refuse_aborted(session)  # a hook may have swallowed an error too
                # A final callback must not smuggle a deferred ORM business
                # write into a later SELECT or COMMIT's automatic flush. Final
                # callbacks still own their explicit Core SQL lock discipline.
                with session.no_autoflush:
                    if self._publication_guard is not None:
                        await self._publication_guard()
                        _refuse_pending_business(session)
                    if self._event_flush is not None:
                        await self._event_flush()
                        _refuse_pending_business(session)
                await _refuse_aborted(session)
            except BaseException as error:
                self._state = _CLOSED
                await _rollback(session)
                translated = await self._translated(error, session)
                if translated is error:
                    raise
                raise translated from error
            try:
                await session.commit()
            except asyncio.CancelledError:
                # Propagates, but COMMIT may already have been sent and landed: say so.
                logger.warning("the unit of work was cancelled during COMMIT: the outcome is unknown")
                raise
            except Exception as error:
                self._state = _CLOSED
                unknown = _commit_unknown(error)
                await _rollback(session)
                if not unknown:
                    # The server answered COMMIT with an error (a deferred constraint), so nothing landed
                    # and the error means what it means in the body. A SQLSTATE that says the store is
                    # going away (`_unavailable`) is never translated: that COMMIT's outcome is unknown.
                    translated = await self._translated(error, session)
                    if translated is not error:
                        raise translated from error
                raise StateUnavailable(commit_unknown=unknown) from error
            self._state = _CLOSED
            for fn in self._after:
                try:
                    await fn()
                except Exception:
                    logger.exception("an after_commit hook failed; the commit stands")
            return None
        finally:
            self._state = _CLOSED
            await _close(session)

    async def _translated(self, error: BaseException, session: AsyncSession) -> BaseException:
        """The contract's error for `error`, or `error` itself."""
        if isinstance(error, sa_exc.IntegrityError):
            constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
            if constraint == tables.REQUEST_KEY_CONSTRAINT:
                return Conflict(ConflictKind.REQUEST_KEY_REUSED, "this request key was already used")
            if constraint == tables.SESSION_CONSTRAINT:
                return await self._session_busy(error, session)
            return error
        if _unavailable(error):
            return StateUnavailable(commit_unknown=False)
        return error

    async def _session_busy(self, error: sa_exc.IntegrityError, session: AsyncSession) -> BaseException:
        """`Conflict(session_busy)` naming the run that holds the session, read after the violation (the
        transaction is rolled back, so the read is a new one). The violating row's own client, tenant
        and session are read from the failed statement's parameters, within this unit's scope."""
        params = error.params
        if not isinstance(params, Mapping):
            return error
        try:
            row_scope = Scope(client_id=params["client_id"], tenant_id=params["tenant_id"])
            session_id = params["session_id"]
        except (KeyError, ValueError):  # pydantic's ValidationError is a ValueError
            return error
        if row_scope.client_id != self.scope.client_id or self.scope.tenant_id not in (None, row_scope.tenant_id):
            return error  # not a row this unit of work may read: leave the error as it is
        try:
            holder = await RunRepository(session, row_scope).session_holder(session_id)
        except Exception as read_error:
            if _unavailable(read_error):
                return StateUnavailable(commit_unknown=False)
            logger.exception("reading the run that holds session %r failed", session_id)
            return error
        if holder is None:
            return error
        return Conflict(
            ConflictKind.SESSION_BUSY,
            f"session {session_id!r} has a run that is not finished",
            active_run_id=holder.run_id,
            status=holder.status,
        )


def _refuse_pending_business(session: AsyncSession) -> None:
    if session.new or session.dirty or session.deleted:
        raise RuntimeError('a final callback queued a business write after publication began')



# may fail runs inside `begin_nested()` "so the failed DELETE ... roll back without poisoning the
# caller's transaction"), with changes: reference only follows the convention; here the unit of work checks
# it, because psycopg raises nothing when COMMIT is sent on an aborted transaction (it ends as ROLLBACK).
# The status is libpq's `PQtransactionStatus`, read through psycopg 3.3.6 `Connection.info.transaction_status`
# (psycopg/_connection_info.py L124) and `pq.TransactionStatus.INERROR` (psycopg/pq/_enums.py L149).
async def _refuse_aborted(session: AsyncSession) -> None:
    """Raise `RuntimeError` if a database error was swallowed outside a savepoint, which left the
    transaction aborted: COMMIT would silently roll back. A session with no transaction has none."""
    if not session.in_transaction():
        return
    # AsyncSession -> AsyncConnection -> the pooled DBAPI connection -> psycopg's own AsyncConnection
    # (sqlalchemy/ext/asyncio/engine.py:AsyncConnection.get_raw_connection, pool/base.py:driver_connection).
    raw = await (await session.connection()).get_raw_connection()
    driver = raw.driver_connection
    if driver is not None and driver.info.transaction_status == pq.TransactionStatus.INERROR:
        raise RuntimeError(
            "a database error was swallowed outside a savepoint; nothing was committed (the transaction is "
            "aborted, so COMMIT would be a silent ROLLBACK): catch a database error only around "
            "`session.begin_nested()`"
        )


async def _rollback(session: AsyncSession) -> None:
    """Roll back, best effort: on a lost connection the server has already discarded the transaction."""
    try:
        await session.rollback()
    except Exception:
        logger.debug("rollback failed; the connection is gone", exc_info=True)


async def _close(session: AsyncSession) -> None:
    try:
        await session.close()
    except Exception:
        logger.debug("closing the session failed; the connection is gone", exc_info=True)


class SqlUnitOfWorkFactory:
    """`unit_of_work(scope) -> UnitOfWork` on one engine (contracts `UnitOfWorkFactory`). The call is
    cheap and does no I/O; the session opens on `__aenter__`. Sessions keep their objects after commit
    (``expire_on_commit=False``, rule 4), so a committed record is read without a reload."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.sessionmaker = async_sessionmaker(engine, expire_on_commit=False)

    def __call__(self, scope: Scope) -> SqlUnitOfWork:
        if not isinstance(scope, Scope):
            raise TypeError(
                f"unit_of_work takes a Scope (from the Principal, or Scope.system for the scanner and "
                f"the relay), not {type(scope).__name__}"
            )
        return SqlUnitOfWork(self.sessionmaker, scope)

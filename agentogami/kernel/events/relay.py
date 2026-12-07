"""The outbox relay: it reads committed events from the outbox and hands them to an exporter, outside every
control transaction (work item 02.23; design section 4.3 L319, "events must never block a control transaction on
an exporter", and section 7.8 L751-759, "Exporters read the outbox asynchronously. A failing exporter never changes
an outcome (I12)"; state-events.md section 4 L41 and section 5 row 02.23; rules 1 and 4).

The producer is the outbox insert itself (`outbox.emit`, 02.20): it commits with the control transaction and never
calls an exporter, so an exporter being down or slow cannot change what a run commits. The relay is the consumer.

`OutboxRelay(units, exporter, client_id).run_once()` is one pass, for one client, in three steps:

1. **Read.** A short unit of work under `Scope.system(client_id)` selects up to `batch_size` committed rows with
   ``exported_at IS NULL``, ``ORDER BY run_id, seq`` (the partial index `ix_outbox_events_unexported`), builds the
   `Event` envelopes and commits. The unit is closed before anything else happens.
2. **Export.** ``await asyncio.wait_for(exporter.export(batch), timeout=export_timeout_s)``, with no unit of work and
   no transaction open: a slow exporter holds no row lock, no connection from the pool and no snapshot (reference holds
   its ``skip_locked`` row locks across the network call; this relay must not, so it reads, commits, exports, then
   marks). If the exporter raises, or does not answer in time, nothing is marked.
3. **Mark.** A short unit of work sets ``exported_at = now()`` on the batch's rows,
   ``WHERE event_id = ANY(:ids) AND exported_at IS NULL``, and commits.

**Delivery.** At least once, in seq order per run, never dropped, never skipped, never reordered. A failed export
marks nothing, so the next pass reads the same rows in the same order and sends them again. A failure between a good
export and the mark (the store went away, the process was killed) leaves the rows unmarked too, so the batch is sent
again: an exporter sees a repeat, never a gap, and de-duplicates by `event_id`. Rows are marked only by this relay,
only after their export returned. The order is safe because `emit` allocates a run's seqs under the run's
`event_sequences` row lock, held until COMMIT: seq N+1 cannot commit before seq N, so a reader at READ COMMITTED
never sees N+1 without N, and a run's unexported rows are always a suffix of its seqs. A batch is a prefix of the
(`run_id`, `seq`) order and is marked whole, so that stays true.

**One relay per client.** The pass runs under a session-level advisory lock (`state.advisory.advisory_lock`, key from
``sha256("agentogami.outbox_relay:" + client_id)``) that is held on a connection of its own, in autocommit: no
transaction stays open while the exporter is called. A pass that finds the lock taken does nothing and returns 0
(another relay of this client is mid-pass), so two relays never export the same rows at once. The lock is released
in a ``finally`` on every way out of the pass, a cancel included.

**The loop.** `run_relay(stop)` repeats passes: straight away after a pass that exported rows, after `idle_s` when
there was nothing to export (the poll: 02.21's `wake` notifies per run inside one process, so it cannot wake a relay
that serves a whole client), and after ``backoff_s(failures)`` when the exporter or the store failed. `stop` ends it
at the next wait; cancelling its task ends it at once. Hosts start it (bootstrap, 02.40/02.41); this module does not.

**Signals.** A failed export is one WARNING line (the client, the batch size, the kind of failure, the failure
count), never a payload and never the exporter's own message, which may quote one. After each pass one line,
``outbox_lag client_id=... unexported=N oldest_age_s=S``, says how far behind the export is (`outbox_lag`, a plain
read; hosts surface it later, 02.42): INFO while N > 0, DEBUG when N is 0 (an idle relay passes once a second).

Constants. `BATCH_SIZE` 256: OBSERVED (hermes), `agent/monitoring/emitter.py:_DRAIN_BATCH` (L21). `EXPORT_TIMEOUT_S` 60.0:
OBSERVED (acme), `drain_deletion_outbox`'s `storage_timeout_seconds` (stored_content_service.py L815). `IDLE_S` 1.0:
the stream's `POLL_S` (spec 02.21). `BASE_BACKOFF_S` 0.5 and `MAX_BACKOFF_S` 60.0: NET-NEW (reference's 30 s base and 86,400 s
cap suit deleting stored objects, not a live event feed: here a first failure waits 1 s, the same as the poll, and
the wait stops growing at one minute); the exponent cap 11 is reference's (L892). All of them are constructor arguments, so
a test can shrink them.

Pattern from hermes-agent@0a374d167 agent/monitoring/emitter.py:MonitoringEmitter: a drain in batches of 256 (L21,
L80-86) and a failing subscriber that is isolated and logged (`_dispatch`, L91-97); with changes: Hermes keeps events in
a 10,000-slot memory queue that drops the oldest when full (L20) and has no delivery guarantee, where the outbox is the
durable queue here and nothing is dropped, and a failing exporter makes the batch wait, where Hermes moves on. From
reference-app@bc909070 backend/app/services/stored_content_service.py:drain_deletion_outbox (L810-909): a bounded batch,
one timeout per call to the outside (L815, `asyncio.wait_for`), a failure counted and logged without its payload
(L894-898), and the exponential delay ``min(cap, base * 2 ** min(attempts, 11))`` (L892); with changes: no row lock
is held across the call (the read, export and mark steps above), the backoff is per relay and not per row (a
failing exporter fails every row alike), and a smaller cap. The advisory key is reference's `_quota_lock_key` (L103-109),
in `state.advisory`. langgraph@49cce0c and deepagents have no outbox, relay or advisory-lock pattern to take (their
checkpointers write synchronously in the step's transaction).
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import ARRAY, Text, and_, any_, bindparam, exists, func, literal, not_, select, update

from agentogami.contracts import Event, Exporter, Scope
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.advisory import advisory_lock

__all__ = [
    "BASE_BACKOFF_S",
    "BATCH_SIZE",
    "EXPORT_TIMEOUT_S",
    "IDLE_S",
    "LOCK_PREFIX",
    "MAX_BACKOFF_S",
    "OutboxLag",
    "OutboxRelay",
    "backoff_s",
    "lock_name",
    "outbox_lag",
    "servable",
]

logger = logging.getLogger(__name__)

BATCH_SIZE = 256  # OBSERVED (hermes): agent/monitoring/emitter.py:_DRAIN_BATCH (L21)
EXPORT_TIMEOUT_S = 60.0  # OBSERVED (acme): stored_content_service.py:drain_deletion_outbox storage_timeout_seconds (L815)
IDLE_S = 1.0  # the stream's POLL_S (spec 02.21): how long an idle relay sleeps between passes
BASE_BACKOFF_S = 0.5  # NET-NEW: the first failure waits 2 * 0.5 = 1 s, like the poll
MAX_BACKOFF_S = 60.0  # NET-NEW: reference's cap (86,400 s) suits deletions; an event feed should not go quiet for a day
_MAX_EXPONENT = 11  # OBSERVED (acme): stored_content_service.py L892

LOCK_PREFIX = "agentogami.outbox_relay:"  # the advisory lock's name is this plus the client id (decision: one relay per client)

_ENVELOPE = tuple(Event.model_fields)  # the outbox row's envelope columns, as 02.21's stream reads them


def servable(outbox):
    """item 10 S7: the outbox rows the relay (and its lag) may still hand to an exporter.

    An event of a run whose workspace is retiring or erased is the owner's data being deleted: it is never read
    for export again, whether or not it was exported before (what an exporter already holds is not recalled,
    /). Two facts decide it, both written in the retirement transaction itself: the run has an
    `erased_runs` receipt, or its `runs` row (still there until the payload purge) carries the origin of a
    workspace whose lifecycle is not `active`. The retirement coordinator also takes this client's relay lock
    first (S8), so no export is in flight while the workspace retires. A run of an active workspace, of no
    workspace, and every other run of a shared conversation are served as before, in the same order."""
    erased, runs, lifecycle = tables.erased_runs, tables.runs, tables.workspace_lifecycle
    receipt = exists(select(literal(1)).where(
        erased.c.client_id == outbox.c.client_id, erased.c.tenant_id == outbox.c.tenant_id,
        erased.c.run_id == outbox.c.run_id))
    retiring = exists(select(literal(1)).select_from(runs.join(lifecycle, and_(
        lifecycle.c.client_id == runs.c.client_id, lifecycle.c.tenant_id == runs.c.tenant_id,
        lifecycle.c.workspace_id == runs.c.workspace_id))).where(
        runs.c.client_id == outbox.c.client_id, runs.c.tenant_id == outbox.c.tenant_id,
        runs.c.run_id == outbox.c.run_id, lifecycle.c.state != "active"))
    return and_(not_(receipt), not_(retiring))


def lock_name(client_id: str) -> str:
    """The name of the advisory lock that makes one relay per client (`state.advisory.advisory_key` hashes it)."""
    return LOCK_PREFIX + client_id


def backoff_s(failures: int, base_s: float = BASE_BACKOFF_S, max_s: float = MAX_BACKOFF_S) -> float:
    """The wait after `failures` failed passes in a row: ``min(max_s, base_s * 2 ** min(failures, 11))``.
   """
    return min(max_s, base_s * 2 ** min(failures, _MAX_EXPONENT))


@dataclass(frozen=True)
class OutboxLag:
    """How far behind the export is, for one client: the committed rows no exporter has taken yet, and the age of
    the oldest one (by its event time `ts`; None when there is none)."""

    unexported: int
    oldest_age_s: float | None


async def outbox_lag(units: SqlUnitOfWorkFactory, client_id: str, now: datetime) -> OutboxLag:
    """The client's outbox lag at `now` (a timezone-aware time): a plain read in one short unit of work under
    `Scope.system(client_id)`. Raises `StateUnavailable` when the store is."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now is a timezone-aware time")
    outbox = tables.outbox_events
    async with units(Scope.system(client_id)) as uow:
        result = await uow.session.execute(
            select(func.count(), func.min(outbox.c.ts)).where(
                outbox.c.client_id == client_id, outbox.c.exported_at.is_(None), servable(outbox))
        )
        unexported, oldest = result.one()
    return OutboxLag(
        unexported=int(unexported), oldest_age_s=None if oldest is None else max(0.0, (now - oldest).total_seconds())
    )


def _number(name: str, value: Any) -> float:
    """A finite number of seconds above 0 (a bool is not one)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} is a number of seconds, not {type(value).__name__}")
    if not (math.isfinite(value) and value > 0):
        raise ValueError(f"{name} is a finite number of seconds above 0")
    return float(value)


class OutboxRelay:
    """The relay of one client (the module docstring). `units` is the state core's unit of work factory,
    `exporter` is any `Exporter`; the options are the constants above."""

    def __init__(
        self,
        units: SqlUnitOfWorkFactory,
        exporter: Exporter,
        client_id: str,
        *,
        batch_size: int = BATCH_SIZE,
        export_timeout_s: float = EXPORT_TIMEOUT_S,
        idle_s: float = IDLE_S,
        base_backoff_s: float = BASE_BACKOFF_S,
        max_backoff_s: float = MAX_BACKOFF_S,
    ) -> None:
        if not isinstance(units, SqlUnitOfWorkFactory):
            raise TypeError(f"units is the state core's SqlUnitOfWorkFactory (the lock needs its engine), not {type(units).__name__}")
        if not isinstance(exporter, Exporter):
            raise TypeError(f"exporter has an async export(batch), not {type(exporter).__name__}")
        if not isinstance(client_id, str) or not client_id:
            raise ValueError("client_id is the non-empty id of the client this relay serves")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int):
            raise TypeError(f"batch_size is an int, not {type(batch_size).__name__}")
        if batch_size < 1:
            raise ValueError("batch_size is at least 1")
        self._units = units
        self._exporter = exporter
        self._client_id = client_id
        self._batch_size = batch_size
        self._export_timeout_s = _number("export_timeout_s", export_timeout_s)
        self._idle_s = _number("idle_s", idle_s)
        self._base_backoff_s = _number("base_backoff_s", base_backoff_s)
        self._max_backoff_s = _number("max_backoff_s", max_backoff_s)
        self._failures = 0

    @property
    def failures(self) -> int:
        """The passes that failed in a row (the exporter raised or timed out, or the store failed); 0 after a pass
        that exported, or that found nothing to export."""
        return self._failures

    async def run_once(self) -> int:
        """One pass (the module docstring). Returns the number of rows exported and marked: 0 when the lock is
        taken, when there was nothing to export, and when the exporter raised or timed out (logged, nothing marked,
        `failures` up by one). Raises what the store raises (`StateUnavailable`, or the database's own error from
        the mark: the batch is then sent again). A cancel releases the lock and propagates."""
        exported = await self._pass()
        await self._log_lag()
        return exported

    async def run_relay(self, stop: asyncio.Event) -> None:
        """Repeat passes until `stop` is set (the module docstring, "The loop"). A store error ends a pass, not the
        loop: it is logged and the relay backs off."""
        while not stop.is_set():
            try:
                exported = await self.run_once()
            except Exception as error:  # the store failed; the exporter's failures never get here
                self._failures += 1
                logger.warning(
                    "outbox relay: pass failed (%s) (client=%s, failures=%d)", type(error).__name__, self._client_id, self._failures
                )
                exported = 0
            if self._failures:
                delay = backoff_s(self._failures, self._base_backoff_s, self._max_backoff_s)
            elif exported:
                await asyncio.sleep(0)  # rows may be waiting: the next pass starts at once
                continue
            else:
                delay = self._idle_s
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _pass(self) -> int:
        async with advisory_lock(self._units, lock_name(self._client_id)) as held:
            if not held:
                return 0  # another relay of this client is mid-pass
            batch = await self._read()
            if not batch:
                self._failures = 0
                return 0
            # No unit of work is open here: nothing but the lock's idle connection.
            try:
                await asyncio.wait_for(self._exporter.export(batch), timeout=self._export_timeout_s)
            except Exception as error:  # includes the timeout; a cancel is not caught and ends the pass
                self._failures += 1
                logger.warning(
                    "outbox relay: export failed (%s) (client=%s, batch=%d, failures=%d); the batch stays for the next pass",
                    type(error).__name__,
                    self._client_id,
                    len(batch),
                    self._failures,
                )
                return 0
            await self._mark(batch)
            self._failures = 0
            return len(batch)

    async def _read(self) -> tuple[Event, ...]:
        """Step 1: up to `batch_size` committed, unexported rows of this client, by (`run_id`, `seq`)."""
        outbox = tables.outbox_events
        async with self._units(Scope.system(self._client_id)) as uow:
            result = await uow.session.execute(
                select(*(outbox.c[name] for name in _ENVELOPE))
                .where(outbox.c.client_id == self._client_id, outbox.c.exported_at.is_(None), servable(outbox))
                .order_by(outbox.c.run_id, outbox.c.seq)
                .limit(self._batch_size)
            )
            return tuple(Event.model_validate(dict(row)) for row in result.mappings())

    async def _mark(self, batch: tuple[Event, ...]) -> None:
        """Step 3: ``exported_at = now()`` on the batch's rows, in one short unit of work. The relay is the only
        writer of this column."""
        outbox = tables.outbox_events
        ids = bindparam("ids", [event.event_id for event in batch], type_=ARRAY(Text))
        async with self._units(Scope.system(self._client_id)) as uow:
            await uow.session.execute(
                update(outbox)
                .where(outbox.c.client_id == self._client_id, outbox.c.event_id == any_(ids), outbox.c.exported_at.is_(None))
                .values(exported_at=func.now())
            )

    async def _log_lag(self) -> None:
        """The pass's lag line: INFO while a row waits, DEBUG when none does (an idle relay passes once a second, so
        INFO would be about 86,000 lines a day from a healthy host). A failure to read it is logged and never fails
        the pass."""
        try:
            lag = await outbox_lag(self._units, self._client_id, datetime.now(timezone.utc))
        except Exception as error:
            logger.warning("outbox relay: reading the lag failed (%s) (client=%s)", type(error).__name__, self._client_id)
            return
        age = "none" if lag.oldest_age_s is None else f"{lag.oldest_age_s:.1f}"
        logger.log(
            logging.INFO if lag.unexported > 0 else logging.DEBUG,
            "outbox_lag client_id=%s unexported=%d oldest_age_s=%s",
            self._client_id,
            lag.unexported,
            age,
            extra={"client_id": self._client_id, "unexported": lag.unexported, "oldest_age_s": lag.oldest_age_s},
        )

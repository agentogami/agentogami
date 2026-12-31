"""The budget brake on the deployment, principal and root-run scopes (work items 02.60, 02.61 and 02.63;
design section 4.3 L316, section 7.2 step 2 L596, section 8.4 L861, sections 9.1-9.3 L907-954;
gateway-budget.md section 4; state-events.md section 4 "Rules").

`Budget.admit` admits one chargeable attempt in the caller's unit of work, in design section 7.2 step 2's
order: the fence, the counters, the cost rule, then the attempt record (the reservation) and its event.

- The scopes (design section 9.1 L909-921): the deployment's day row (key: the client), the
  principal's day row (key: the tenant and the subject, `principal_key`) and the root-run row (key: the
  root run, period `run`).
  `Budget.scope_keys` names them for a run, in lock order; a day scope is used only when its allowance is
  configured (`PeriodAllowances`), and then every attempt is admitted against it. A day row is made by its
  day's first admission (`INSERT ... ON CONFLICT DO NOTHING`, then locked), from the configured allowance;
  the root-run row is runtime's (`open_root_scope`) and is never made here.
- Tenancy (state-events.md section 4, Client-wide rows): the deployment row is the client's, with the
  reserved tenant `CLIENT_WIDE_TENANT` (`*`), and is read and written by client and key alone; the
  principal and root-run rows carry the run's tenant and are read within it. The table's key has no
  tenant, so a principal row's key carries it (`principal_key`): one subject id in two tenants is two rows.

- The fence is the run's generation and lease, for every purpose; the cancel flag, the deadline and the
  active time too, except for a `lookup`, which only reconciles an operation already admitted (section 8.4
  L861). The deadline is checked before the active time, so a run past both stops as `deadline`.
  Active time used is the ended segments' total (`runs.active_time_s`) plus the running segment (`now -
  runs.active_since`, when a segment runs); at or over `RunScope.limits.active_time_s` the run stops as
  `active_time` (section 9.1 L918).
- The brake (section 9.2): a new attempt is admitted while settled + held < allowance on its scope rows,
  and it holds its whole bound. An attempt already admitted may overshoot: its usage is recorded as it is.
- Model attempts (main, retry, fallback, output retry: each a request, section 7.2 step 6) also count
  against the row's `max_model_requests`.

A refusal is `Refused(reason)` and writes nothing, on any row: the day rows its admission made are rolled
back with the savepoint they were made in, and the caller's unit of work goes on. `Refused.stop()` is the
kernel stop the gateway raises, never a provider error the SDK could retry (section 7.2 L596).
`Budget.settle` moves an attempt's hold to settled once, on exactly the scope rows recorded on its
reservation, so a settlement after midnight lands on the admission day's rows;
`Budget.release_hold` is an operator's decision to release the hold of an attempt whose usage is unknown, recorded with
its reason as a `hold.released` event (design section 9.3 L953; H1-07, (8); `agentogami holds`); it is not a usage
report, so the attempt stays unsettled. `Budget.count_tool_calls` is a conditional counter update on the root-run row. A NULL `max_model_requests`
or `max_tool_calls` is no limit (a day row has neither). `Budget.remaining` reads what a run has left
(`Remaining`: the time left, the cost left and the request and tool-call counts left) with two plain selects
and no lock: it bounds timeouts (02.52, 02.74) and fills the status block (02.99), and is never an
admission decision.

The no-progress guard (02.62, its rules are `agentogami.kernel.budget.progress`): `check_progress`
decides on each tool call in the frontier transaction before it runs and appends it to the root-run row's
history (`recent_fingerprints`), `record_results` fills in the results at the checkpoint, and
`reset_progress` clears the history on a new user message or a "continue". Each fences the run, then locks
the root-run row, the same order as `admit`. A notice is one `progress.notice` event in the caller's unit; a
stop writes nothing, and its call gets the synthetic result instead of running. `Budget.progress_notice` reads,
with no lock, the notice line layer 8 shows while the streak lasts (02.99, P-GB2): the latest notice event's
message, while the row's history still ends in the repeat.

Locks follow `agentogami.kernel.state.lock_order`. `admit`: the `runs` row (the fence), then each
`budget_scopes` row in `scope_lock_key` order (deployment, principal, root run), one statement per row and
a day row's insert in its place, then `event_sequences` when the unit flushes its events. All are checked
before any is written. `settle`: the reservation row, then the scope rows in the same order, then
`event_sequences`. `admit` only inserts reservation rows and never locks an existing one, so the two never
wait on each other in opposite orders. Settlement takes no `runs` lock and no fence: a superseded worker's
usage is still recorded (I9). Its first lock, the reservation row, is in no table of `LOCK_ORDER`, so it
has a rule of its own: settle runs in its own unit of work (design section 7.2 steps 5 and 6), never
followed in that unit by a fence or an admit (see `Budget.settle`).

Ports: `fence(uow, RunFence) -> Run` is runtime's run fence (02.31), a port because runtime is above
budget in `.importlinter`'s `kernel-layers`. `emit(uow, EventDraft) -> None` is events' emit (02.20), sync,
which only queues the draft for the unit's `before_commit` flush. Events is the layer below budget, so
budget may import `emit`; it takes it as an injected port so its tests can record the drafts.

Seams for the later items: compose (02.90) and bootstrap (02.40) fill `PeriodAllowances`, and the caller
emits `limit.reached` when it ends a run on a refusal.
"""

from __future__ import annotations

import logging
from functools import partial
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Final, Literal, Protocol

from sqlalchemy import ColumnElement, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentogami.contracts import (
    BudgetScopeKey,
    BudgetScopeKind,
    Cancelled,
    Cost,
    EventDraft,
    EventType,
    LimitReached,
    LimitReason,
    Limits,
    NotFound,
    Reservation,
    ReservationPurpose,
    ReservationStatus,
    Run,
    RunFence,
    RunIdentity,
    StaleGeneration,
)
from agentogami.kernel.budget import progress
from agentogami.kernel.budget.caps import effective_allowances, read_caps
from agentogami.kernel.budget.children import ancestor_keys, covering_allocations
from agentogami.kernel.budget.hooks import SettledAttempt
from agentogami.kernel.budget.progress import ProgressCall, ProgressNotice, ProgressOk, ProgressResult, ProgressStop
from agentogami.kernel.budget.scopes import (
    RUN_PERIOD,
    PeriodAllowances,
    is_day_period,
    period_for,
    principal_key,
    reservation_record,
)
from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWork, tables
from agentogami.kernel.state.lock_order import scope_lock_key

logger = logging.getLogger(__name__)

# A refusal that is not a limit: the run was cancelled (design section 7.7), so it ends `cancelled`.
CANCELLED: Final = "cancelled"

# The purposes that are model requests (design section 7.2 step 6 L600: each retry or fallback is its own
# attempt; the step-limit summary of 02.65 is `main`). A `tool` or `lookup` holds money but no request.
MODEL_PURPOSES: frozenset[ReservationPurpose] = frozenset({
    ReservationPurpose.MAIN,
    ReservationPurpose.RETRY,
    ReservationPurpose.FALLBACK,
    ReservationPurpose.OUTPUT_RETRY,
})

# The longest reason an operator's release records. OBSERVED: reference keeps an admin's resolution note to 2,000 characters
#; here a longer one is
# refused, not cut, so the record is never a part of what the operator wrote.
MAX_RELEASE_REASON_CHARS: Final = 2000

# The token buckets a settlement's `usage` may carry: an embedding's (04.83), or a model call's with its cache reads
# and writes (cache audit gap 4 (a); `gateway/cache_metrics.py:settlement_usage`).
_EMBEDDING_USAGE: Final = frozenset({"input_tokens", "output_tokens"})
_MODEL_USAGE: Final = _EMBEDDING_USAGE | {"cache_read_tokens", "cache_write_tokens"}
# A rerank's: its input tokens and the one search it was (`gateway/rerank.py`; a provider prices reranks per search).
_RERANK_USAGE: Final = _EMBEDDING_USAGE | {"unit_count"}
# The times a model attempt's settlement may carry, in whole milliseconds from its send (`gateway/model.py:_Timing`).
_TIMING: Final = frozenset({"first_event_ms", "first_word_ms", "total_ms"})

# The scope kinds as the errors name them.
_KIND_NAMES: Final = {
    BudgetScopeKind.DEPLOYMENT: "deployment",
    BudgetScopeKind.PRINCIPAL: "principal",
    BudgetScopeKind.ROOT_RUN: "root-run",
    BudgetScopeKind.CHILD_RUN: "child-run",
}


class Emit(Protocol):
    """Events' `emit(uow, draft) -> None` (state-events.md L41; 02.20): it queues the draft in the unit,
    which writes it to the outbox in `before_commit`, so the event commits with the write it reports."""

    def __call__(self, uow: SqlUnitOfWork, draft: EventDraft) -> None: ...


class RunFenceCheck(Protocol):
    """Runtime's run fence (runtime-hosts.md L45, "part 2's admissions included"; 02.31): the run in the
    unit's scope with its `runs` row locked, else `NotFound`; `StaleGeneration` when the run is no longer
    at the fence's generation."""

    async def __call__(self, uow: SqlUnitOfWork, fence: RunFence) -> Run: ...


@dataclass(frozen=True)
class Admitted:
    """The attempt is admitted: its reservation holds its bound on the scope rows it records."""

    reservation: Reservation


@dataclass(frozen=True)
class Refused:
    """New work is refused: a `LimitReason`, or `CANCELLED`. Nothing was written."""

    reason: LimitReason | Literal["cancelled"]
    scope: BudgetScopeKind | None = field(default=None, compare=False)   # the first row, in lock order, that refused; None when no row did (a run fence)

    def stop(self) -> LimitReached | Cancelled:
        """The kernel stop the gateway raises for this refusal (design section 7.2 L596): the run ends
        `limit_reached(reason)` (section 7.6) or, after a cancel, `cancelled` (section 7.7). The reason is
        read as a value, and `LimitReason` is a `str` enum: `Refused("budget")` stops as
        `limit_reached(budget)`, and a reason that is neither a limit nor `cancelled` raises `ValueError`."""
        if self.reason == CANCELLED:
            return Cancelled()
        stop = LimitReached(LimitReason(self.reason))
        # Which row refused, for `run.limit_reached.limit_scope`: an attribute of this instance only, so the public
        # `LimitReached` constructor (a contract surface) is unchanged and a stop raised elsewhere carries none.
        stop.scope = self.scope
        return stop


@dataclass(frozen=True)
class Counted:
    """The tool calls were counted: the root-run row's count after them."""

    tool_calls: int


@dataclass(frozen=True)
class Remaining:
    """What a run has left (`Budget.remaining`), a read at one instant, never an admission decision.

    `time_left_s`: seconds before the earlier of the run's deadline and the end of its active-time
    allowance, floored at 0. `cost_left`: the root-run allowance less settled and held, in micro-units of
    the row's currency, floored at 0 (a `Cost` is never negative, and the brake lets an admitted bound
    overshoot the allowance). `model_requests_left` and `tool_calls_left`: the root-run row's limit less
    its counter, `None` where the row has no limit. `cancel_requested`: the run's cancel flag (02.34:
    dispatch's free read, which `admit` never fences, starts nothing once it is set).
    """

    time_left_s: float
    cost_left: Cost
    model_requests_left: int | None
    tool_calls_left: int | None
    cancel_requested: bool = False


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _active_time_used_s(active_time_s: float, active_since: datetime | None, now: datetime) -> float:
    """Active time a run has used at `now` (design section 9.1 L918): the ended segments' total plus the
    segment running now (`active_since` is `None` when none is). A segment that began after `now` (a
    clock behind the one that wrote `active_since`) counts zero, never negative time."""
    
    # elapsed on the clock, floored at 0) and hermes-agent@0a374d167 agent/chat_completion_helpers.py:
    # cap_to_run_budget (L679-688: `remaining = run_budget - (now - started)`), with changes: the elapsed
    # time is the stored total of ended segments plus the running segment, because a run pauses (an
    # approval wait, a restart) and a paused run uses no time; the stored `active_since` replaces the
    # in-memory start, so a restarted worker counts the same.
    if active_since is None:
        return active_time_s
    return active_time_s + max(0.0, (now - active_since).total_seconds())


def _row_tenant(key: BudgetScopeKey, tenant_id: str) -> str:
    """The `tenant_id` of the row of `key` for a run of `tenant_id`: the deployment row is the client's,
    with the reserved tenant `*` (state-events.md section 4, Client-wide rows); every other row is the
    run's tenant's."""
    return CLIENT_WIDE_TENANT if key.kind is BudgetScopeKind.DEPLOYMENT else tenant_id


def _scope_row(key: BudgetScopeKey, client_id: str, tenant_id: str) -> list[ColumnElement[bool]]:
    """The `budget_scopes` row of `key` (its primary key, `client_id, kind, key, period`) for a run of
    `client_id` and `tenant_id`. The deployment row is filtered by its client and key alone, never by the
    run's tenant (Client-wide rows); a principal or run row also by the run's tenant, so a tenant never
    reaches another's row (a principal key carries its tenant too, `principal_key`: this filter is the
    second guard)."""
    scopes = tables.budget_scopes
    where = [
        scopes.c.client_id == client_id,
        scopes.c.kind == key.kind.value,
        scopes.c.key == key.key,
        scopes.c.period == key.period,
    ]
    if key.kind is not BudgetScopeKind.DEPLOYMENT:
        where.append(scopes.c.tenant_id == tenant_id)
    return where


def _scoped(table: Any, uow: SqlUnitOfWork) -> list[ColumnElement[bool]]:
    """Rows of the unit's client, and of its tenant unless it is a system scope (state-events.md L39)."""
    where = [table.c.client_id == uow.scope.client_id]
    if uow.scope.tenant_id is not None:
        where.append(table.c.tenant_id == uow.scope.tenant_id)
    return where


class Budget:
    """The brake (design section 9.2) on the deployment, principal and root-run scopes. `emit` is events'
    emit and `fence` runtime's run fence (both ports, see the module docstring); `clock` reads the time the
    lease, the deadline and the day of `scope_keys` are taken from; `allowances` are the day allowances of
    the deployment and principal scopes, `None` (the default) when neither is used."""

    def __init__(
        self,
        *,
        emit: Emit,
        fence: RunFenceCheck,
        clock: Callable[[], datetime] = _utc_now,
        allowances: PeriodAllowances | None = None,
    ) -> None:
        self._emit = emit
        self._fence = fence
        self._clock = clock
        self._allowances = PeriodAllowances() if allowances is None else allowances
        # Private trusted-host barrier for new work. Never consulted by settle,
        # LOOKUP or recovered admission: a control cannot erase an admitted effect.
        self._admission_guard = None
        # Private host seams, `None` unless the platform host sets them.
        self._settlement_observer = None
        self._usage_observer = None
        self._start_gate = None

    async def _check_admission(self, uow, run):
        """Called under the run fence, before budget locks.

        04.46 / brain-growth4.1: the host may serialize durable task controls
        against new model/tool/child work without changing accounting or ports.
        Dispatch also calls this before approval/resource locks, so a paid tool
        reenters a guard whose transaction locks it already holds.
        """
        if self._admission_guard is not None:
            await self._admission_guard(uow, run)

    def scope_keys(self, identity: RunIdentity, now: datetime | None = None) -> list[BudgetScopeKey]:
        """The scope keys an attempt of the run `identity` is admitted against, in lock order: the
        deployment's day row (key: the client, `identity.principal.client_id`; makes the hosted
        platform one client), the principal's day row (key: `principal_key` of the principal's tenant and
        subject, since the table's key has no tenant and a subject id is unique only within its tenant),
        each only when its allowance is configured, then the root-run row (`identity.root_run_id`, period
        `run`), and a child's own child-run key. Both days are the UTC day of `now`,
        the budget's clock when `now` is `None`.

        The gateway calls it before each `admit` and hands the keys over unchanged; the reservation
        records these keys plus the immutable ancestors derived by admission, so settlement lands on the admission day's rows
       ."""
        now = self._clock() if now is None else now
        principal = identity.principal
        keys = [
            BudgetScopeKey(kind=kind, key=key, period=period_for(kind, now))
            for kind, key in (
                (BudgetScopeKind.DEPLOYMENT, principal.client_id),
                (BudgetScopeKind.PRINCIPAL, principal_key(principal.tenant_id, principal.subject_id)),
            )
            if self._allowances.of(kind) is not None
        ]
        keys.append(BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=identity.root_run_id, period=RUN_PERIOD))
        if identity.parent_run_id is not None:
            keys.append(BudgetScopeKey(kind=BudgetScopeKind.CHILD_RUN, key=identity.run_id, period=RUN_PERIOD))
        return keys

    async def release_child(self, uow, child_id):
        """Private capacity closure for runtime's child outcome lifecycle (04.61)."""
        from agentogami.kernel.budget.children import release_child
        return await release_child(self, uow, child_id)

    async def admit(self, uow: SqlUnitOfWork, attempt_id: str, scopes: Sequence[BudgetScopeKey],
                    bound: Cost, purpose: ReservationPurpose, *, fence: RunFence, segment_id: str,
                    role: str | None = None, model: str | None = None,
                    counts_request: bool | None = None) -> Admitted | Refused:
        """Ordinary worker admission always requires the live worker lease.

        `counts_request=False` (W5 F3) holds the money, and meters and settles it, as for any model purpose, but neither
        checks nor increments the run's model-request count: an embedding is paid for, but it is not a model request, so
        an ingest of 80 pages no longer stops at the brain's cap of 50. The role decides: an `embedding` and a `rerank` (a search's two calls) are uncounted and any other role is
        counted, and a `counts_request` that says otherwise is `ValueError`, before anything is written; the
        purpose stays what it is, so task occupancy (`task_controls`) and the census read it as before."""
        return await self._admit(uow, attempt_id, scopes, bound, purpose, fence=fence,
                                 segment_id=segment_id, role=role, model=model, counts_request=counts_request)

    async def admit_recovered(self, uow, attempt_id, scopes, bound, purpose, *, fence, segment_id, fence_check):
        """Internal recovery port: explicit runtime-owned recovered-generation fence.

        Share all accounting and acting/observing rules with ordinary admission.
        No caller synthesizes a worker lease or bypasses the run-row lock.
        """
        if purpose not in (ReservationPurpose.TOOL, ReservationPurpose.LOOKUP):
            raise ValueError("recovery only admits tool or lookup attempts")
        return await self._admit(uow, attempt_id, scopes, bound, purpose, fence=fence,
                                 segment_id=segment_id, _recovered_fence=fence_check)

    async def _admit(
        self,
        uow: SqlUnitOfWork,
        attempt_id: str,
        scopes: Sequence[BudgetScopeKey],
        bound: Cost,
        purpose: ReservationPurpose,
        *,
        fence: RunFence,
        segment_id: str,
        role: str | None = None,
        model: str | None = None,
        counts_request: bool | None = None,
        _recovered_fence: RunFenceCheck | None = None,
    ) -> Admitted | Refused:
        """Admit the attempt `attempt_id` of the fenced run against `scopes`, holding `bound`, or refuse it.

        `scopes` are the keys `scope_keys` names for the run: its root-run key, after its deployment's and
        its principal's day keys when their allowances are configured. A list of the root-run key alone is
        02.60's admission, unchanged. Any other list is `ValueError`, before anything is written (see
        `_checked_keys`; each key must also be the fenced run's own: its client, its tenant and subject
        (`principal_key`), its root run; and a day key is today's or yesterday's UTC day, at the clock the
        fence reads).

        The rows are locked in lock order (deployment, principal, root run) inside a savepoint, a day row
        made on its day's first use, and all are checked before any is written: the counters, then the
        brake (settled + held < allowance) on every row. A refusal by any row rolls the savepoint back
        (no new day row stays, and its locks are released) and returns `Refused`; the unit goes on, with the
        caller's earlier writes and the `runs` lock the fence took intact. An admitted attempt holds `bound`
        and counts its request on every row, inserts its reservation (status `held`, `held = bound`, the
        scope keys and periods it was admitted against) and queues `attempt.admitted`, all in `uow`: they
        commit together or not at all. A missing root-run row is `NotFound`; a principal row is the run's
        tenant's own (its key carries the tenant), so the same subject id in another tenant is another row.
        A stale worker gets `StaleGeneration`; an unreachable store raises `StateUnavailable` from the unit
        and admits nothing (I12; design section 4.1 rule 3). A reused `attempt_id` violates
        `pk_reservations` and rolls the unit back.

        The fence refuses before any budget row is locked: a run that was cancelled is refused `cancelled`,
        one at or past its deadline `deadline`, and one whose active time used (the ended segments plus the
        segment running now, at the one clock read below) has reached `RunScope.limits.active_time_s`
        `active_time`, in that order. A `lookup` is exempt from those three (section 8.4 L861); the
        generation and the lease fence it too.
        """
        if purpose is ReservationPurpose.CHILD:
            raise ValueError("a child's allowance is spec 04's (design section 9.4), not an attempt admitted here")
        derived = role not in ("embedding", "rerank")   # the role decides whether the attempt counts as a model request (W5 F3)
        if counts_request is None:
            counts_request = derived
        elif counts_request != derived:
            raise ValueError("only an embedding or a rerank is admitted without counting a model request, and neither ever "
                             "counts as one (W5 F3)")
        keys = self._checked_keys(scopes)  # in lock order: deployment, principal, root run (lock_order.py)

        # 1. The fence (design section 7.2 step 2; I9, I12): generation and lease for every purpose.
        run = await (self._fence if _recovered_fence is None else _recovered_fence)(uow, fence)
        if _recovered_fence is None and purpose is not ReservationPurpose.LOOKUP:
            await self._check_admission(uow, run)
        now = self._clock()
        if _recovered_fence is None and (run.lease_expires_at is None or run.lease_expires_at <= now):
            raise StaleGeneration(f"run {run.run_id!r}: the lease of generation {run.generation} has run out")
        if purpose is not ReservationPurpose.LOOKUP:
            # Section 8.4 L861, a lookup stays possible after a cancel or past the deadline.
            if run.cancel_requested:
                return Refused(CANCELLED)
            if now >= run.deadline:
                return Refused(LimitReason.DEADLINE)
            # Section 9.1 L918, the run's allowance of active time is spent. Checked after the
            # deadline, so a run past both stops as `deadline`.
            if _active_time_used_s(run.active_time_s, run.active_since, now) >= run.scope.limits.active_time_s:
                return Refused(LimitReason.ACTIVE_TIME)
        # Each key is the fenced run's own: its client, its principal's tenant and subject, its root run; and a
        # day key is for today or yesterday (the UTC day of the one clock read above, or the day before: a
        # `scope_keys` call at 23:59:59 may be admitted after midnight). An older or a later day would open a
        # row for a day nobody is working in, or spend on a closed one.
        own = {
            BudgetScopeKind.DEPLOYMENT: run.principal.client_id,
            BudgetScopeKind.PRINCIPAL: principal_key(run.principal.tenant_id, run.principal.subject_id),
            BudgetScopeKind.ROOT_RUN: run.root_run_id,
            BudgetScopeKind.CHILD_RUN: run.run_id,
        }
        days = [period_for(BudgetScopeKind.DEPLOYMENT, at) for at in (now, now - timedelta(days=1))]
        for key in keys:
            if key.key != own[key.kind]:
                raise ValueError(
                    f"the {_KIND_NAMES[key.kind]} key of run {run.run_id!r} is {own[key.kind]!r}, not {key.key!r} "
                    "(Budget.scope_keys)"
                )
            if key.kind not in (BudgetScopeKind.ROOT_RUN, BudgetScopeKind.CHILD_RUN) and key.period not in days:
                raise ValueError(
                    f"the {_KIND_NAMES[key.kind]} key of run {run.run_id!r} is for the day {key.period!r}, "
                    f"not today's ({days[0]}) or yesterday's ({days[1]}) (Budget.scope_keys)"
                )
        if (run.parent_run_id is not None) != any(key.kind is BudgetScopeKind.CHILD_RUN for key in keys):
            raise ValueError("a child attempt must include its own child-run budget key")
        lineage = await ancestor_keys(uow, run)
        keys = sorted(set(keys).union(lineage), key=scope_lock_key)

        # 2. Lock each scope row in lock order, making a day's row on its first use, then check them all
        # before writing any. A refusal rolls the savepoint back: no new day row stays, no lock either.
        
        # lock the wallet row, then check, then write; its docstring L194-201: "the pre-turn balance check is
        # what stops new requests once the balance hits zero", while an incurred charge is never refused),
        # with changes: up to three rows, locked in lock order and all checked before any is written. The
        # savepoint is reference's (backend/app/repositories/model_group_repo.py L205-223: the attempt "runs
        # inside a SAVEPOINT so [it can] roll back without poisoning the caller's transaction").
        rows: list[Mapping[str, Any]] = []
        table = tables.budget_scopes
        is_request = purpose in MODEL_PURPOSES and counts_request
        async with uow.session.begin_nested() as savepoint:
            for key in keys:
                row = await self._locked_row(uow, key, run)
                if row is None:
                    raise NotFound(f"run {run.run_id!r} has no budget row {key.kind.value}/{key.key}/{key.period}")
                if row["currency"] != bound.currency:
                    raise ValueError(f"the bound is in {bound.currency}, the budget of run {run.run_id!r} in {row['currency']}")
                rows.append(row)
            covered = await covering_allocations(uow, run)
            refusals = []
            for key, row in zip(keys, rows):
                allocation = covered.get(key.key) if key.kind in (BudgetScopeKind.ROOT_RUN, BudgetScopeKind.CHILD_RUN) else None
                available = dict(row)
                if allocation is not None:
                    available["held"] -= allocation["held"]
                reason = _refusal(available, is_request)
                if reason is None and key.kind is BudgetScopeKind.CHILD_RUN and key.key == run.run_id:
                    if row["settled"] + row["held"] + bound.amount > row["allowance"]:
                        reason = LimitReason.BUDGET
                if reason is not None:
                    refusals.append((reason, key.kind))
            if refusals:  # the first row in lock order that refuses names the reason, and is named as the refusing row
                await savepoint.rollback()
                return Refused(*refusals[0])

        # 3. Hold the bound and count the request on each row, then insert the attempt record.
        for key in keys:
            await uow.session.execute(
                update(table).where(*_scope_row(key, run.client_id, run.tenant_id)).values(
                    held=table.c.held + (0 if key.kind in (BudgetScopeKind.ROOT_RUN, BudgetScopeKind.CHILD_RUN)
                        and key.key in covered else bound.amount),
                    model_requests=table.c.model_requests + (1 if is_request else 0),
                )
            )
        reservations = tables.reservations
        row = (await uow.session.execute(
            insert(reservations).values(
                client_id=run.client_id,
                tenant_id=run.tenant_id,
                attempt_id=attempt_id,
                run_id=run.run_id,
                root_run_id=run.root_run_id,
                segment_id=segment_id,
                generation=run.generation,
                purpose=purpose.value,
                role=role,
                model=model,
                currency=bound.currency,
                bound=bound.amount,
                held=bound.amount,
                actual=None,
                scopes=[key.model_dump(mode="json") for key in keys],
                status=ReservationStatus.HELD.value,
            ).returning(*reservations.c)
        )).mappings().one()
        reservation = reservation_record(row)

        # 4. The event, flushed with the unit (design section 7.8 L758): it commits with the reservation.
        self._emit(uow, EventDraft(
            type=EventType.ATTEMPT_ADMITTED,
            run_id=run.run_id,
            segment_id=segment_id,
            op_id=None,
            attempt_id=attempt_id,
            payload={"purpose": purpose.value, "role": role, "model": model, "bound": bound.amount,
                     "currency": bound.currency},
        ))
        return Admitted(reservation)

    def _checked_keys(self, scopes: Sequence[BudgetScopeKey]) -> list[BudgetScopeKey]:
        """`scopes` in lock order (`scope_lock_key`), checked before anything is locked, else `ValueError`:
        exactly one root-run key, with period `run`; at most one key of each kind, including
        the child's own child-run key (design section 9.4); a deployment or principal key only for a scope whose allowance is
        configured, with a UTC day period (`YYYY-MM-DD`); and a key for every configured scope, so no cap is
        skipped. `admit` then checks each key is the fenced run's own."""
        keys = sorted(scopes, key=scope_lock_key)
        kinds = [key.kind for key in keys]
        if kinds.count(BudgetScopeKind.ROOT_RUN) != 1:
            raise ValueError(f"admit takes exactly one root-run key, the run's, not {kinds.count(BudgetScopeKind.ROOT_RUN)}")
        if len(set(kinds)) != len(kinds):
            raise ValueError(f"admit takes one key of each kind, not {[kind.value for kind in kinds]}")
        for key in keys:
            if key.kind in (BudgetScopeKind.ROOT_RUN, BudgetScopeKind.CHILD_RUN):
                if key.period != RUN_PERIOD:
                    raise ValueError(f"a root-run key's period is {RUN_PERIOD!r}, not {key.period!r}")
            elif self._allowances.of(key.kind) is None:
                raise ValueError(f"the {_KIND_NAMES[key.kind]} scope has no allowance configured (PeriodAllowances)")
            elif not is_day_period(key.period):
                raise ValueError(f"a {_KIND_NAMES[key.kind]} key's period is a UTC day, YYYY-MM-DD, not {key.period!r}")
        for kind in (BudgetScopeKind.DEPLOYMENT, BudgetScopeKind.PRINCIPAL):
            if self._allowances.of(kind) is not None and kind not in kinds:
                raise ValueError(f"the {_KIND_NAMES[kind]} scope is configured: every attempt is admitted against its key")
        return keys

    async def _locked_row(self, uow: SqlUnitOfWork, key: BudgetScopeKey, run: Run) -> Mapping[str, Any] | None:
        """The row of `key` for the fenced `run`, locked `FOR UPDATE`; a deployment or principal row is
        made first if this is its day's first admission, from the day allowance in force, with nothing
        held, settled or counted and no request or tool-call limit. The root-run row is never made here:
        runtime opens it (`open_root_scope`), and a missing one is `None`.

        The allowance in force is the operator's saved caps when there are any, else the files'
        (`caps.effective_allowances`): the `budget_caps` row is read by its primary key in this unit, only when
        a day row is about to be made, and after the rows before it in lock order are locked (`caps.py` says
        why a concurrent save is then never lost). No copy is kept, so a save reaches every process at once."""
        table = tables.budget_scopes
        locked = select(table).where(*_scope_row(key, run.client_id, run.tenant_id)).with_for_update()
        if self._allowances.of(key.kind) is None:
            return (await uow.session.execute(locked)).mappings().first()
        row = (await uow.session.execute(locked)).mappings().first()
        if row is not None:
            return row
        allowance = effective_allowances(self._allowances, await read_caps(uow, run.client_id)).of(key.kind, key.key)
        if allowance is not None:
            # Pattern from hermes-agent@0a374d167 hermes_state_compression.py:_claim_lease_row (L60-77:
            # `INSERT OR IGNORE` the row, then `SELECT` it, so racers converge on the one row whoever made
            # it), with changes: Postgres's `ON CONFLICT DO NOTHING` on the primary key, then the row is
            # locked; one statement per row, in lock order, so a wait for another transaction's insert of
            # the same day row is a wait in that order (lock_order.py). reference makes its org wallet on first
            # use with a read then an insert (reference-app backend/app/repositories/org_wallet_repo.py:
            # get_or_create_wallet L133-141), which two first users at once both attempt.
            await uow.session.execute(
                pg_insert(table).values(
                    client_id=run.client_id,
                    tenant_id=_row_tenant(key, run.tenant_id),
                    kind=key.kind.value,
                    key=key.key,
                    period=key.period,
                    currency=allowance.currency,
                    allowance=allowance.amount,
                    settled=0,
                    held=0,
                    max_model_requests=None,
                    max_tool_calls=None,
                    model_requests=0,
                    tool_calls=0,
                ).on_conflict_do_nothing(index_elements=["client_id", "kind", "key", "period"])
            )
        return (await uow.session.execute(locked)).mappings().first()

    @property
    def allowances(self) -> PeriodAllowances:
        """The files' day allowances this brake was built with (`caps.py`: an operator's saved caps replace their amounts)."""
        return self._allowances

    async def settle(self, uow: SqlUnitOfWork, attempt_id: str, actual: Cost | None,
                     *, usage: Mapping[str, int] | None = None, settled_zero: str | None = None,
                     timing: Mapping[str, int] | None = None, final: bool = False) -> Reservation:
        """Settle the attempt `attempt_id` with its actual usage, once (design section 9.3).

        `None` (unknown usage: no response, a cut stream) keeps the whole bound held and writes nothing, except with `final`
       : the model gateway's own settle of a MODEL attempt it is done with (`GatewayModel._settle`, the attempt's one
        settle call, so no settlement follows from its request) queues one `attempt.unsettled` (`bound`, `currency`) in `uow`
        while the attempt is still held. A task's next claim reads it as the hold being final, and counts it at its whole bound
        (`hosts/task_accounting.py`). No amount changes.
        An actual releases the reservation's hold and adds the actual to `settled` on exactly the scope rows
        and periods recorded on the reservation, marks it `settled` and queues `attempt.settled`, all in
        `uow`. An actual above the bound is recorded as it is, whole, on the reservation and on every
        recorded scope row, and is an overrun (design section 9.3): `budget.overrun` is queued after
        `attempt.settled` in the same unit (`run_id`, `segment_id` and `attempt_id` of the reservation;
        payload `bound`, `actual`, `over` and `currency`, in integer micro-units), and one WARNING names
        the run, the attempt and the amounts. Settling an attempt already settled is a no-op that returns
        the settled record: it emits and logs nothing again. An attempt the unit's scope cannot see is
        `NotFound`. Nothing here releases a hold but a settlement: a lease that runs out, or a generation
        that claims the run, leaves every hold as it is (design section 9.3, I9).

        For a child, ancestors are covered by durable allocation receipts: actual
        usage consumes only that lineage's remaining allocation holds, bounded at
        zero, and charges every ancestor once. Unrelated holds are unchanged.
        A CHILD receipt is capacity, closed separately after durable quiescence.

        `settled_zero` (amends (1)) names why an attempt settled at 0 when the request never
        connected (`connect_failed`); it rides on the `attempt.settled` event and changes no amount.

        `timing` is how long the attempt took, in whole milliseconds from its send: `total_ms`, and for a stream
        `first_event_ms` and `first_word_ms` (the first text or tool call a person would see). It rides on the event as
        `timing`, and changes no amount; omitted, the payload is what it was.

        Locks: the attempt reservation row (`FOR UPDATE`) comes first, then covering
        allocation receipts in attempt-id order, then scope rows in `scope_lock_key`
        order, then `event_sequences` at the flush. The reservation row is in no table of `LOCK_ORDER`
        (`agentogami.kernel.state.lock_order`), so the rule is written here: settle runs in its own unit of
        work, or after everything else the unit locks; a unit never fences or admits after settling. A
        actual-attempt reservation row is locked only by settle, and admit's insert of a fresh `attempt_id` waits on
        nothing. A settle followed by a fence or an admit in the same unit holds scope rows while it asks
        for the `runs` row, and deadlocks against a frontier transaction that holds that `runs` row and
        asks for the same scope rows.
        """
        
        # (L957-1017) and `_settle_grouped_reservation` (L613-740): lock the reservation FOR UPDATE, return
        # it unchanged unless it is still reserved (L627-628: idempotent), then apply the delta to the
        # wallet. Changes: idempotent per attempt ID, applied to the scope rows the reservation records
        # rather than to balance buckets; an overcharge is recorded whole, never clipped to what the
        # wallet can cover; a refund is the released hold, so there is no refund ledger.
        reservations = tables.reservations
        row = (await uow.session.execute(
            select(reservations).where(reservations.c.attempt_id == attempt_id, *_scoped(reservations, uow))
            .with_for_update()
        )).mappings().first()
        if row is None:
            raise NotFound(f"no attempt {attempt_id!r}")
        reservation = reservation_record(row)
        if reservation.purpose is ReservationPurpose.CHILD:
            raise ValueError("child allocations close only after durable quiescence")
        # Pattern from hermes-agent@0a374d167 agent/usage_pricing.py:_unknown_cost (L662-663): unknown
        # usage is "unknown", never zero (`amount_usd=None`); here it keeps the hold.
        if reservation.status is ReservationStatus.SETTLED or actual is None:
            if (final and actual is None and reservation.status is ReservationStatus.HELD
                    and reservation.purpose in MODEL_PURPOSES):
                self._emit(uow, EventDraft(
                    type=EventType.ATTEMPT_UNSETTLED, run_id=reservation.run_id, segment_id=reservation.segment_id, op_id=None,
                    attempt_id=attempt_id, payload={"bound": reservation.bound.amount, "currency": reservation.bound.currency},
                ))
            return reservation
        # 04.83: measured embedding tokens share the existing settlement event
        # and transaction. No provider text/metadata or new ledger is accepted;
        # callers omitting usage retain the exact prior payload. Cache audit gap 4 (a): a model call's
        # settlement carries its cache reads and writes beside its input and output (the gateway's
        # `cache_metrics.settlement_usage`), so each attempt's record holds what it read and wrote, as reference's
        # model-attempt row does (reference-app backend/app/models/agent_run.py: `cache_read_tokens`,
        # `cache_write_tokens`), and a run's totals are their sum (`cache_usage`).
        measured = None
        if usage is not None:
            if (not isinstance(usage, Mapping) or set(usage) not in (_EMBEDDING_USAGE, _MODEL_USAGE, _RERANK_USAGE)
                    or any(type(count) is not int or count < 0 or count > 2**63-1 for count in usage.values())):
                raise ValueError("settlement usage requires bounded nonnegative token counts: input and output, "
                                 "and a model call's cache reads and writes")
            measured = dict(usage)
        if timing is not None and (not isinstance(timing, Mapping) or not set(timing) <= _TIMING
                                   or any(type(ms) is not int or ms < 0 or ms > 2**31-1 for ms in timing.values())):
            raise ValueError("settlement timing requires whole nonnegative milliseconds: first_event_ms, first_word_ms, total_ms")
        if actual.currency != reservation.bound.currency:
            raise ValueError(
                f"attempt {attempt_id!r} is held in {reservation.bound.currency}: an actual in another currency "
                f"({actual.currency}) cannot settle it"
            )

        covered = await self._covering(uow, reservation)
        await self._move_to_scopes(uow, reservation, covered, actual.amount)
        settled = (await uow.session.execute(
            update(reservations).where(reservations.c.attempt_id == attempt_id)
            .values(held=0, actual=actual.amount, status=ReservationStatus.SETTLED.value)
            .returning(*reservations.c)
        )).mappings().one()
        self._emit(uow, EventDraft(
            type=EventType.ATTEMPT_SETTLED,
            run_id=reservation.run_id,
            segment_id=reservation.segment_id,
            op_id=None,
            attempt_id=attempt_id,
            payload={"bound": reservation.bound.amount, "actual": actual.amount, "currency": actual.currency,
                     **({} if measured is None else {"usage": measured}),
                     **({} if settled_zero is None else {"settled_zero": settled_zero}),
                     **({} if not timing else {"timing": dict(timing)})},
        ))
        if self._settlement_observer is not None or self._usage_observer is not None:
            seen = SettledAttempt(
                attempt_id=attempt_id, client_id=reservation.client_id, tenant_id=reservation.tenant_id,
                run_id=reservation.run_id, purpose=reservation.purpose.value, model=reservation.model,
                currency=actual.currency, actual=actual.amount, usage=measured, role=reservation.role)
            # After the commit, never inside the unit (hooks.py); a failure there is the host's sweep's to heal.
            if self._settlement_observer is not None and actual.amount > 0:
                uow.after_commit(partial(self._settlement_observer, seen))
            # Every settlement, a zero-cost one too (a call on the tenant's own key or a local server): usage, not money.
            if self._usage_observer is not None:
                uow.after_commit(partial(self._usage_observer, seen))
        over = actual.amount - reservation.bound.amount
        if over > 0:
            # An overrun (design section 9.3: "an actual above the bound is recorded truthfully, and an
            # alert fires"). The actual is already on the reservation and on every scope row, whole.
            
            # (L957-1017; `_apply_personal_settlement_delta` L744-796): an overcharge is recorded, never
            # refused or clipped, and a WARNING logs it (L782-785). Hermes logs no cost anomaly (the only
            # log in `agent/usage_pricing.py` is a cache-observability debug line, L645), so it has
            # nothing to take. Changes: the alert is also an event, `budget.overrun`, committed with the
            # settlement it reports, so a settlement that rolls back reports nothing. The WARNING is
            # written before the unit commits, so a failed commit can log it again when the settlement
            # is retried; the event lands exactly once.
            logger.warning(
                "budget overrun: attempt %s of run %s settled at %d %s micro-units, %d over its bound of %d",
                attempt_id, reservation.run_id, actual.amount, actual.currency, over, reservation.bound.amount,
            )
            self._emit(uow, EventDraft(
                type=EventType.BUDGET_OVERRUN,
                run_id=reservation.run_id,
                segment_id=reservation.segment_id,
                op_id=None,
                attempt_id=attempt_id,
                payload={"bound": reservation.bound.amount, "actual": actual.amount, "over": over,
                         "currency": actual.currency},
            ))
        return reservation_record(settled)

    @staticmethod
    async def _covering(uow: SqlUnitOfWork, reservation: Reservation) -> Mapping[str, Any]:
        """The allocations covering the reservation's ancestors, locked. Only a child's attempt has any (it alone records a
        child-run key, `admit`), so any other attempt needs no run row: an operator step's has none (`operator.py`)."""
        if not any(key.kind is BudgetScopeKind.CHILD_RUN for key in reservation.scopes):
            return {}
        return await covering_allocations(uow, await uow.runs.get(reservation.run_id), lock=True)

    async def _move_to_scopes(self, uow: SqlUnitOfWork, reservation: Reservation, covered: Mapping[str, Any],
                              actual: int) -> None:
        """Take the reservation's hold off each scope row it recorded, in lock order, and add `actual` to their `settled`
        (`settle`: the usage; `release_hold`: 0, an operator's decision records no usage). An ancestor row an allocation
        covers gives up the allocation's hold instead (the usage, at most what the allocation holds)."""
        reservations, table = tables.reservations, tables.budget_scopes
        for key in sorted(reservation.scopes, key=scope_lock_key):
            allocation = covered.get(key.key) if key.kind in (BudgetScopeKind.ROOT_RUN, BudgetScopeKind.CHILD_RUN) else None
            released = reservation.held.amount if allocation is None else min(actual, allocation["held"])
            if allocation is not None:
                await uow.session.execute(update(reservations).where(
                    reservations.c.attempt_id == allocation["attempt_id"]
                ).values(held=reservations.c.held - released))
            result = await uow.session.execute(
                update(table).where(*_scope_row(key, reservation.client_id, reservation.tenant_id)).values(
                    held=table.c.held - released,
                    settled=table.c.settled + actual,
                )
            )
            if result.rowcount != 1:
                raise NotFound(f"attempt {reservation.attempt_id!r} records budget row {key.kind.value}/{key.key}/{key.period}, "
                               "which is gone")

    async def release_hold(self, uow: SqlUnitOfWork, attempt_id: str, *, reason: str, operator: str) -> Reservation:
        """An operator's decision to release the hold of the attempt `attempt_id` whose usage is unknown, recorded with
        its reason (design section 9.3: "Holds are released only with evidence: a usage report, or an operator decision
        recorded with its reason"; H1-07).

        The hold comes off every scope row the reservation recorded, so the day caps are free again, the reservation's
        `held` becomes 0, and one `hold.released` event (`released`, `currency`, `operator`, `reason`) is queued in `uow`,
        committed with them. Nothing is added to `settled` and the attempt stays unsettled (`actual` stays `None`): the
        decision is not a usage report, and one that arrives later still settles the attempt, without taking the released hold
        off a second time. A blank `reason` (or one over `MAX_RELEASE_REASON_CHARS`) or `operator` is `ValueError`, before
        anything is read. An attempt already settled,
        or already released, is returned as it is and emits nothing; one the unit's scope cannot see is `NotFound`.
        Who may call it is the host's to decide (the CLI's `agentogami holds`): the budget component only writes.

        Locks as `settle`: the reservation row, covering allocation receipts, then the scope rows in lock order."""
        
        # a refund carries its reason, is applied exactly once and answers "already done" the second time), with changes: the
        # hold is released, not refunded (no money moved, the attempt stays unsettled); the second release changes and records
        # nothing; and the decision is a `hold.released` event with the operator, where reference keeps a transaction row.
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("an operator releases a hold with a reason: the decision is recorded with it (design section 9.3)")
        if len(reason.strip()) > MAX_RELEASE_REASON_CHARS:
            raise ValueError(f"the reason of a release is at most {MAX_RELEASE_REASON_CHARS} characters")
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("an operator release names the operator")
        reservations = tables.reservations
        row = (await uow.session.execute(
            select(reservations).where(reservations.c.attempt_id == attempt_id, *_scoped(reservations, uow)).with_for_update()
        )).mappings().first()
        if row is None:
            raise NotFound(f"no attempt {attempt_id!r}")
        reservation = reservation_record(row)
        if reservation.purpose is ReservationPurpose.CHILD:
            raise ValueError("child allocations close only after durable quiescence")
        if reservation.status is ReservationStatus.SETTLED or reservation.held.amount == 0:
            return reservation
        covered = await self._covering(uow, reservation)
        await self._move_to_scopes(uow, reservation, covered, 0)
        freed = (await uow.session.execute(
            update(reservations).where(reservations.c.attempt_id == attempt_id).values(held=0).returning(*reservations.c)
        )).mappings().one()
        self._emit(uow, EventDraft(
            type=EventType.HOLD_RELEASED,
            run_id=reservation.run_id,
            segment_id=reservation.segment_id,
            op_id=None,
            attempt_id=attempt_id,
            payload={"released": reservation.held.amount, "currency": reservation.held.currency,
                     "operator": operator.strip(), "reason": reason.strip()},
        ))
        logger.warning("hold released by operator %s: attempt %s of run %s, %d %s micro-units",
                       operator.strip(), attempt_id, reservation.run_id, reservation.held.amount, reservation.held.currency)
        return reservation_record(freed)

    async def count_tool_calls(self, uow: SqlUnitOfWork, run_id: str, n: int) -> Counted | Refused:
        """Count `n` tool calls on the run's own row and every ancestor, or refuse them all with
        `tool_calls` if the count would pass `max_tool_calls` (design section 9.1); a NULL `max_tool_calls`
        is no limit. Runtime calls it in the frontier transaction (gateway-budget.md section 4). A refusal
        writes nothing."""
        # Pattern from hermes-agent@0a374d167 agent/iteration_budget.py:IterationBudget.consume (L34-40:
        # refuse at `used >= max_total`, else count), with changes: the count is a conditional UPDATE on the
        # root-run row, so concurrent counts cannot pass the limit, and `n` calls count or fail together.
        # Hermes's `refund` is not taken: a counted call stays counted (design section 9.3).
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ValueError(f"a tool-call count is a non-negative int, not {n!r}")
        stored = await uow.runs.get(run_id)
        if stored.parent_run_id is not None:
            keys = sorted(await ancestor_keys(uow, stored), key=scope_lock_key)
            rows = [await self._locked_row(uow, key, stored) for key in keys]
            if any(row is None for row in rows):
                raise NotFound("child tool count has no durable budget row")
            await covering_allocations(uow, stored)
            if any(row["max_tool_calls"] is not None and row["tool_calls"] + n > row["max_tool_calls"] for row in rows):
                return Refused(LimitReason.TOOL_CALLS)
            for key in keys:
                await uow.session.execute(update(tables.budget_scopes).where(
                    *_scope_row(key, stored.client_id, stored.tenant_id)
                ).values(tool_calls=tables.budget_scopes.c.tool_calls + n))
            return Counted(next(row["tool_calls"] for key, row in zip(keys, rows)
                if key.kind is BudgetScopeKind.ROOT_RUN) + n)
        runs = tables.runs
        run = (await uow.session.execute(
            select(runs.c.client_id, runs.c.tenant_id, runs.c.root_run_id).where(runs.c.run_id == run_id, *_scoped(runs, uow))
        )).mappings().first()
        if run is None:
            raise NotFound(f"no run {run_id!r}")
        key = BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=run["root_run_id"], period=RUN_PERIOD)
        where = _scope_row(key, run["client_id"], run["tenant_id"])
        table = tables.budget_scopes
        # A NULL `max_tool_calls` is no limit (`BudgetScope`); in SQL `count <= NULL` is never true.
        count = (await uow.session.execute(
            update(table).where(
                *where, or_(table.c.max_tool_calls.is_(None), table.c.tool_calls + n <= table.c.max_tool_calls)
            ).values(tool_calls=table.c.tool_calls + n).returning(table.c.tool_calls)
        )).scalar_one_or_none()
        if count is not None:
            return Counted(count)
        if (await uow.session.execute(select(table.c.key).where(*where))).first() is None:
            raise NotFound(f"run {run_id!r} has no budget row {key.kind.value}/{key.key}/{key.period}")
        return Refused(LimitReason.TOOL_CALLS)

    async def check_progress(
        self, uow: SqlUnitOfWork, fence: RunFence, call: ProgressCall, *, segment_id: str | None = None
    ) -> ProgressOk | ProgressNotice | ProgressStop:
        """The no-progress guard's decision on `call`, before the call runs.

        Runtime calls it in the frontier transaction (02.32), once per tool call of the response, in order,
        with `ToolSpec.polling` in `call`. It fences the run, then locks the root-run row (`runs`, then
        `budget_scopes`, `agentogami.kernel.state.lock_order`) and decides on the row's history
        (`progress.decide`):

        - `ProgressOk`: the call runs; its key is appended with its result `PENDING`.
        - `ProgressNotice`: the call runs, appended the same way; the notice is queued as one
          `progress.notice` event (P-GB2: one status line), in `segment_id`, and commits with the entry.
        - `ProgressStop`: the call does not run and gets `ProgressStop.result_text` as its result; nothing
          is written, and the caller ends the run with `ProgressStop.stop()` (`limit_reached(no_progress)`,
          which the caller emits). Dispatch refuses the rest of the batch (02.74).

        A stale fence raises `StaleGeneration` and a run without its root-run row `NotFound`, before
        anything is written.
        """
        run = await self._fence(uow, fence)
        key, history = await self._progress_row(uow, run)
        decision = progress.decide(history, call)
        if isinstance(decision, ProgressStop):
            return decision
        await self._write_progress(uow, run, key, progress.appended(history, call))
        if isinstance(decision, ProgressNotice):
            self._emit(uow, EventDraft(
                type=EventType.PROGRESS_NOTICE,
                run_id=run.run_id,
                segment_id=segment_id,
                op_id=None,
                attempt_id=None,
                payload={"tool": decision.tool, "period": decision.period, "laps": decision.laps,
                         "message": decision.message},
            ))
        return decision

    async def record_results(self, uow: SqlUnitOfWork, fence: RunFence, results: Sequence[ProgressResult]) -> None:
        """Fill the pending entries of the calls that ran with their result fingerprints.

        Runtime's checkpoint (02.32) calls it with each executed call's result, in order. A result fills the
        oldest pending entry of its call and fills nothing when there is none (a stopped call never ran);
        a write that changed bytes (`changed=True`) is progress and clears the history.
        Fence, then the root-run row, as `check_progress`."""
        run = await self._fence(uow, fence)
        key, history = await self._progress_row(uow, run)
        entries = progress.recorded(history, results)
        if entries != history:
            await self._write_progress(uow, run, key, entries)

    async def reset_progress(self, uow: SqlUnitOfWork, fence: RunFence) -> None:
        """Clear the run's no-progress history: the count starts again. Runtime calls it when the
        run takes a new user message or a "continue" (the resume of 02.33; the question to a connected
        user is 03.03's). Fence, then the root-run row, as `check_progress`."""
        run = await self._fence(uow, fence)
        key, history = await self._progress_row(uow, run)
        if history:
            await self._write_progress(uow, run, key, [])

    async def _progress_row(self, uow: SqlUnitOfWork, run: Run) -> tuple[BudgetScopeKey, list[tuple[str, str]]]:
        """The fenced run's root-run key and its history, the row locked `FOR UPDATE`; `NotFound` without it."""
        key = BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=run.root_run_id, period=RUN_PERIOD)
        row = await self._locked_row(uow, key, run)
        if row is None:
            raise NotFound(f"run {run.run_id!r} has no budget row {key.kind.value}/{key.key}/{key.period}")
        return key, [(call_key, result) for call_key, result in row["recent_fingerprints"]]

    async def _write_progress(
        self, uow: SqlUnitOfWork, run: Run, key: BudgetScopeKey, entries: Sequence[tuple[str, str]]
    ) -> None:
        table = tables.budget_scopes
        await uow.session.execute(
            update(table).where(*_scope_row(key, run.client_id, run.tenant_id))
            .values(recent_fingerprints=[list(entry) for entry in entries])
        )

    async def remaining(self, uow: SqlUnitOfWork, run_id: str) -> Remaining:
        """What the run `run_id` has left at this instant: a plain read, never an admission decision.

        `time_left_s` = max(0, min(deadline - now, active-time allowance - used)), the running segment
        counted as `admit`'s fence counts it; the rest is read from the root-run row (see `Remaining`).
        Gateway and dispatch cap their timeouts with it (02.52, 02.74) and the status block shows it
        (02.99). It takes no lock: two plain `SELECT`s, so it never waits for the transaction that holds the
        run or the budget row, and the answer may be a moment stale. Admission is `admit`, which locks. An
        unknown run, or one outside the unit's scope, is `NotFound`; an unreachable store raises
        `StateUnavailable` from the unit.
        """
        # Pattern from hermes-agent@0a374d167 agent/chat_completion_helpers.py:cap_to_run_budget (L679-688:
        # callers cap a call's timeout with the run budget left)
        # backend/app/services/agent_runner.py (L2366-2368: `remaining_timeout = deadline - now`, none
        # left at <= 0), with changes: the time left is the lesser of the deadline and the active time
        # left, read from the run row, and Hermes's caps (half the remainder, a 60 s floor) are the
        # callers' policy, not ours.
        now = self._clock()
        runs = tables.runs
        run = (await uow.session.execute(
            select(
                runs.c.client_id, runs.c.tenant_id, runs.c.root_run_id, runs.c.deadline, runs.c.active_time_s,
                runs.c.active_since, runs.c.scope, runs.c.cancel_requested,
            ).where(runs.c.run_id == run_id, *_scoped(runs, uow))
        )).mappings().first()
        if run is None:
            raise NotFound(f"no run {run_id!r}")
        key = BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=run["root_run_id"], period=RUN_PERIOD)
        table = tables.budget_scopes
        row = (await uow.session.execute(
            select(
                table.c.currency, table.c.allowance, table.c.settled, table.c.held, table.c.max_model_requests,
                table.c.model_requests, table.c.max_tool_calls, table.c.tool_calls,
            ).where(*_scope_row(key, run["client_id"], run["tenant_id"]))
        )).mappings().first()
        if row is None:
            raise NotFound(f"run {run_id!r} has no budget row {key.kind.value}/{key.key}/{key.period}")

        stored = await uow.runs.get(run_id)
        money_left = max(0, row["allowance"] - row["settled"] - row["held"])
        requests_left, calls_left = _left(row["max_model_requests"], row["model_requests"]), _left(row["max_tool_calls"], row["tool_calls"])
        if stored.parent_run_id is not None:
            covered = await covering_allocations(uow, stored, allow_closed=True)
            money, requests, calls = [], [], []
            for own_key in await ancestor_keys(uow, stored):
                own_row = (await uow.session.execute(select(table).where(
                    *_scope_row(own_key, stored.client_id, stored.tenant_id)))).mappings().one()
                allocation = covered.get(own_key.key)
                money.append(max(0, own_row["allowance"] - own_row["settled"] - own_row["held"]
                    + (0 if allocation is None else allocation["held"])))
                requests.append(_left(own_row["max_model_requests"], own_row["model_requests"]))
                calls.append(_left(own_row["max_tool_calls"], own_row["tool_calls"]))
            money_left = min(money)
            requests_left = min((n for n in requests if n is not None), default=None)
            calls_left = min((n for n in calls if n is not None), default=None)
        allowance_s = Limits.model_validate(run["scope"]["limits"]).active_time_s
        used_s = _active_time_used_s(run["active_time_s"], run["active_since"], now)
        return Remaining(
            time_left_s=max(0.0, min((run["deadline"] - now).total_seconds(), allowance_s - used_s)),
            cost_left=Cost(amount=money_left, currency=row["currency"]),
            model_requests_left=requests_left,
            tool_calls_left=calls_left,
            cancel_requested=bool(run["cancel_requested"]),
        )

    async def progress_notice(self, uow: SqlUnitOfWork, run_id: str) -> str | None:
        """The no-progress notice line of the run `run_id` while its streak lasts, else None: a plain read, as
        `remaining` is, for layer 8 (02.99; P-GB2: "the notice is one status line, shown even when the status
        block is off").

        The streak is live while the root-run row's history ends in a repeat of at least `NOTICE_AT` laps
        (`progress.repeat`, the rule `check_progress` gave the notice by), so the line goes when a different
        call breaks the streak, a write that changed bytes clears the history, or `reset_progress` does. Its
        text is the message of the run's latest `progress.notice` event (`check_progress` emits one per streak,
        in the unit that appends the streak's call), so the line is the notice the event recorded, word for
        word. Two plain `SELECT`s and one more for the event, no lock. An unknown run, or one outside the
        unit's scope, or without its root-run row, is `NotFound`; an unreachable store raises
        `StateUnavailable` from the unit."""
        
        # plain reads with no lock). The latest event is the run's own: stage 2's runs have no children, and a
        # child's streak on its root's row is spec 04's (delegation) to show.
        runs = tables.runs
        run = (await uow.session.execute(
            select(runs.c.client_id, runs.c.tenant_id, runs.c.root_run_id).where(runs.c.run_id == run_id, *_scoped(runs, uow))
        )).mappings().first()
        if run is None:
            raise NotFound(f"no run {run_id!r}")
        key = BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=run["root_run_id"], period=RUN_PERIOD)
        table = tables.budget_scopes
        history = (await uow.session.execute(
            select(table.c.recent_fingerprints).where(*_scope_row(key, run["client_id"], run["tenant_id"]))
        )).first()
        if history is None:
            raise NotFound(f"run {run_id!r} has no budget row {key.kind.value}/{key.key}/{key.period}")
        if progress.repeat([call_key for call_key, _ in history[0]]) is None:
            return None
        events = tables.outbox_events
        payload = (await uow.session.execute(
            select(events.c.payload).where(
                events.c.run_id == run_id, events.c.type == EventType.PROGRESS_NOTICE.value, *_scoped(events, uow)
            ).order_by(events.c.seq.desc()).limit(1)
        )).scalar_one_or_none()
        return None if payload is None else str(payload["message"])


def _left(limit: int | None, used: int) -> int | None:
    """A counter's room: its limit less what is counted, `None` where the row has no limit."""
    return None if limit is None else max(0, limit - used)


def _refusal(row: Mapping[str, Any], is_request: bool) -> LimitReason | None:
    """Why the locked scope row refuses new work, or `None`: the counters first, then the cost rule
    (design section 7.2 step 2 L596)."""
    # Pattern from hermes-agent@0a374d167 agent/iteration_budget.py:IterationBudget.consume (L34-40) and
    # agent/turn_iteration_prep.py (L392-396: consumed before each API call; exhausted ends the turn), with
    # changes: the count is on the locked root-run row and ends the run `limit_reached(model_requests)`.
    limit = row["max_model_requests"]
    if is_request and limit is not None and row["model_requests"] >= limit:
        return LimitReason.MODEL_REQUESTS
    # The brake (design section 9.2): admitted while settled + held < allowance; the bound is not added,
    # so an attempt admitted below the allowance may overshoot it.
    if row["settled"] + row["held"] >= row["allowance"]:
        return LimitReason.BUDGET
    return None

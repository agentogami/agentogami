"""04.81 / brain-growth4.6: private durable trigger host, explicitly constructed.

Ported from hermes-agent@0a374d167 cron/jobs.py:claim_job_for_fire,
with changes: PostgreSQL occurrence identity replaces expiring file claims.
reference@bc909070 chat_run_manager.py:start_run supplies atomic owner/run binding;
runtime alone writes runs, requests, budgets and admission events.

Authority is the host's immutable deployment identity table; revocation
requires host restart. Task and schedule row locks fence mutable SQL facts.
These separate identity lookups do not promise an atomic snapshot of a mutable
remote identity provider. All deadline checks follow the final awaited lookup.
"""
# Ported from hermes-agent@0a374d167 cron/jobs.py:claim_job_for_fire and
# _fast_forward_missed_recurring; with changes: transactional occurrence keys,
# native runtime admission and TaskStarter's existing accounting writer.
from dataclasses import dataclass
from types import SimpleNamespace
from datetime import datetime, timezone
import hashlib
import logging
import math

from sqlalchemy import select

from agentogami.capabilities.trg.tools import fingerprint, instant
from agentogami.contracts import GuardViolation, Principal, PrincipalKind, RunScope, Scope
from agentogami.hosts.trigger_schema import occurrences, schedules
from agentogami.hosts import trigger_rows
from agentogami.kernel.budget.hooks import START_REFUSED_BACKOFF_S, StartRefused
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.erasure import fence_claim
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope
from agentogami.kernel.state.tables import runs

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _TriggerClaim:
    principal: Principal
    schedule_id: str
    scheduled_for: str
    revision: int
    session_id: str
    input: str
    request_key: str
    fingerprint: str
    task_claim: object = None


def _claim(schedule, occurrence, task_claim=None):
    principal = Principal.model_validate(schedule['trigger_principal'])
    key = 'trg:' + schedule['schedule_id'] + ':' + occurrence['scheduled_for']
    if occurrence['request_key'] != key:
        raise GuardViolation('trigger occurrence key differs')
    body = dict(schedule=schedule['schedule_id'], revision=occurrence['revision'],
        scheduled_for=occurrence['scheduled_for'], creator=schedule['creator'],
        principal=schedule['trigger_principal'], prompt=schedule['prompt'], task=schedule['task'])
    digest = fingerprint(body)
    input = schedule['prompt'] or 'Continue scheduled task ' + schedule['task']
    full_digest = digest
    if task_claim is not None:
        if (task_claim.task_id != schedule['task'] or task_claim.request_key != key
                or task_claim.session_id != 'trg_session_' + digest or task_claim.principal != principal):
            raise GuardViolation('scheduled task occurrence binding differs')
        input = task_claim.input
        full_digest = fingerprint(dict(body, task_claim=task_claim.fingerprint))
    return _TriggerClaim(principal, schedule['schedule_id'], occurrence['scheduled_for'],
        occurrence['revision'], 'trg_session_' + digest, input, key, full_digest, task_claim)


def _grace(cadence):
    # Ported from hermes-agent@0a374d167 cron/jobs.py:_compute_grace_seconds: half the period, between 2 min and 2 h.
    period = cadence['interval_s']
    return 120 if period is None else max(120, min(int(period) // 2, 7200))


class TriggerScheduler:
    """Trusted coordinator, no public port. `open_kernel` builds it for a `trg` spec and the scanner's pass ticks it
    (W11b, H2-09); `tick` is idempotent per occurrence, so a repeated or concurrent pass is safe."""

    def __init__(self, runtime, *, preflight, registry):
        self.runtime, self.preflight, self.registry = runtime, preflight, registry
        self._refused_until = {}   # schedule id -> when the start gate is asked again after a StartRefused (START_REFUSED_BACKOFF_S)
        self._stuck = {}   # schedule id -> the failure last told at WARNING (W11b review: a stuck occurrence is told once)
        runtime._trigger_starts = self

    async def _schedule(self, uow, schedule_id, *, lock=False):
        query = select(schedules).where(*in_scope(schedules, uow.scope),
            schedules.c.schedule_id == schedule_id)
        if lock:
            query = query.with_for_update()
        row = (await uow.session.execute(query)).mappings().first()
        if row is None:
            raise GuardViolation('schedule not found')
        return dict(row)

    async def origin_source(self, uow, claim):
        """item 10: `(source run id, schedule creator)`: the run whose tool call created the schedule.

        `creation_key` is the creating operation's id (`action.idempotency_key` is `prepared.op_id`), so the
        operation row names the run. A plain read that grants nothing; runtime checks the owner and origin."""
        schedule = await self._schedule(uow, claim.schedule_id)
        ops = tables.operations
        run_id = (await uow.session.execute(select(ops.c.run_id).where(
            *in_scope(ops, uow.scope), ops.c.op_id == schedule['creation_key']))).scalar_one_or_none()
        owner = (schedule['creator'] or {}).get('subject_id')
        return (run_id, owner) if isinstance(run_id, str) and isinstance(owner, str) else None

    async def _authority(self, schedule):
        original = Principal.model_validate(schedule['creator'])
        captured = Principal.model_validate(schedule['trigger_principal'])
        if (schedule['client_id'], schedule['tenant_id'], schedule['subject_id']) != (
                original.client_id, original.tenant_id, original.subject_id):
            raise GuardViolation('schedule creator scope differs')
        if captured != original.model_copy(update={'kind': PrincipalKind.TRIGGER}):
            raise GuardViolation('schedule creator cap differs')
        current = await self.preflight._creator(original)
        # Time is sampled after every awaited identity lookup, including COMMIT.
        if schedule['state'] != 'active' or instant(schedule['expires_at']) <= self.runtime._clock():
            raise GuardViolation('schedule is inactive or expired')
        return current

    async def claim(self, snapshot):
        principal = Principal.model_validate(snapshot['trigger_principal'])
        if principal.client_id != self.runtime._spec_ref.client_id:
            raise GuardViolation('schedule belongs to another client')
        async with self.runtime._units(scope_of(principal)) as uow:
            task_locked = None
            if snapshot['task'] is not None:
                if self.runtime._task_starts is None:
                    raise GuardViolation('scheduled task starter is unavailable')
                # No schedule lock is held while task accounting takes its locks.
                task_locked = await self.runtime._task_starts.trigger_lock(uow, snapshot['task'], principal)
            schedule = await self._schedule(uow, snapshot['schedule_id'], lock=True)
            # A schedule of a retiring or erased workspace fires nothing and claims nothing, so no
            # `pending` occurrence can appear after the retirement COMMIT (it would wedge the triggers purge).
            if not await fence_claim(uow, await self.origin_source(uow, SimpleNamespace(schedule_id=schedule['schedule_id']))):
                return None
            pending = (await uow.session.execute(select(occurrences).where(
                *in_scope(occurrences, uow.scope), occurrences.c.schedule_id == schedule['schedule_id'],
                occurrences.c.status == 'pending'))).mappings().first()
            if pending is not None:
                # W11b review: a restored occurrence keeps the schedule's missed policy, as a slot the host had not claimed
                # would. A prompt occurrence claimed before the host went down and found past its grace: under `skip` it
                # is recorded skipped and never runs late; under `run_once` it is skipped only when a newer slot is due
                # now (the claim below then runs that one, once for the whole outage), else it is restored and runs once,
                # late (a one-shot, or a daily slot found later the same day). A task occurrence keeps its frozen task
                # claim (TaskStarter owns that row; a skip here would leave the task's start pending) and is restored.
                # The skip and any admission both hold this schedule row's lock and need the row pending with no run.
                now_ts, slot_ts = self.runtime._clock().timestamp(), instant(pending['scheduled_for']).timestamp()
                cadence = schedule['cadence']
                stale = schedule['task'] is None and now_ts - slot_ts > _grace(cadence)
                if stale and schedule['missed_policy'] == 'run_once':
                    period = cadence['interval_s']
                    current = (None if cadence['at_ts'] is not None or now_ts < cadence['anchor_ts'] else
                               cadence['anchor_ts'] + math.floor((now_ts - cadence['anchor_ts']) / period) * period)
                    stale = current is not None and current - slot_ts > period / 2   # a newer slot, not this one again
                if not stale:
                    return await self._restore(uow, schedule, pending)
                await trigger_rows.skip_occurrence(uow, pending)
            if schedule != dict(snapshot):
                raise GuardViolation('schedule snapshot changed')
            await self._authority(schedule)
            now = self.runtime._clock().timestamp()
            cadence = schedule['cadence']
            latest = (await uow.session.execute(select(occurrences.c.scheduled_for).where(
                *in_scope(occurrences, uow.scope), occurrences.c.schedule_id == schedule['schedule_id'])
                .order_by(occurrences.c.scheduled_for.desc()).limit(1))).scalar_one_or_none()
            # Ported from hermes-agent@0a374d167 cron/jobs.py:_compute_grace_seconds
            # and _fast_forward_missed_recurring, with changes: stored occurrence
            # watermark replaces next_run_at. A miss never creates a burst.
            grace = _grace(cadence)
            if cadence['at_ts'] is not None:
                slot = cadence['at_ts']
                missed = now - slot > grace
            else:
                anchor, period = cadence['anchor_ts'], cadence['interval_s']
                if now < anchor:
                    return None
                slot = anchor + math.floor((now - anchor) / period) * period
                next_slot = anchor if latest is None else instant(latest).timestamp() + period
                missed = now - next_slot > grace
                if latest is not None and not missed:
                    slot = next_slot
            if slot > now:
                return None
            scheduled_for = datetime.fromtimestamp(slot, timezone.utc).isoformat()
            prior = (await uow.session.execute(select(occurrences).where(
                *in_scope(occurrences, uow.scope), occurrences.c.schedule_id == schedule['schedule_id'],
                occurrences.c.scheduled_for == scheduled_for))).mappings().first()
            if prior is not None:
                return None
            key = 'trg:' + schedule['schedule_id'] + ':' + scheduled_for
            values = dict(client_id=principal.client_id, tenant_id=principal.tenant_id,
                revision=schedule['revision'], occurrence_id=hashlib.sha256(key.encode()).hexdigest(),
                schedule_id=schedule['schedule_id'], scheduled_for=scheduled_for, request_key=key,
                run_id=None, status='skipped' if missed and schedule['missed_policy'] == 'skip' else 'pending',
                delivery_status='pending')
            task_claim = None
            if task_locked is not None and values['status'] == 'pending':
                task_claim = await self.runtime._task_starts.prepare_trigger(uow, _claim(schedule, values), task_locked)
            await trigger_rows.insert_occurrence(uow, values)
            async def live():
                await self._authority(schedule)
                # TaskStarter already checked its creator. The final schedule
                # lookup may await past the task's earlier deadline, so sample
                # time against that same locked snapshot after all awaits.
                if (task_claim is not None and self.runtime._clock() >=
                        RunScope.model_validate(task_locked[0]['scope_snapshot']).deadline):
                    raise GuardViolation('scheduled task deadline ended')
            uow.before_commit(live)
            return None if values['status'] == 'skipped' else _claim(schedule, values, task_claim)

    async def _restore(self, uow, schedule, occurrence):
        task_claim = None
        if schedule['task'] is not None:
            if self.runtime._task_starts is None:
                raise GuardViolation('scheduled task starter is unavailable')
            task_claim = await self.runtime._task_starts.trigger_claim(uow, schedule['task'], occurrence['request_key'])
        return _claim(schedule, occurrence, task_claim)

    async def _stored(self, uow, claim, schedule):
        if type(claim) is not _TriggerClaim or scope_of(claim.principal) != uow.scope:
            raise GuardViolation('trigger start requires its trusted scoped claim')
        row = (await uow.session.execute(select(occurrences).where(
            *in_scope(occurrences, uow.scope), occurrences.c.request_key == claim.request_key))).mappings().first()
        if row is None or await self._restore(uow, schedule, row) != claim:
            raise GuardViolation('trigger claim differs from its frozen occurrence')
        return row

    # answers the open item (brain-first-studio §3.4, review fix 2): a trigger run still carries no workspace authority (its
    # origin columns only), and the weekly quality check no longer needs one. It is not a schedule of the brain: the client
    # switches it on once on the Quality tab, and the quality scanner starts each due week as a host-made run whose body admits the
    # self-test under the weekly cap (hosts/quality_weekly_start.py). T-BF4e still pins what a trigger run of the brain does.
    async def admission(self, uow, claim, scope):
        revision = await current_revision(uow)
        task_principal = None
        if claim.task_claim is not None:
            if self.runtime._task_starts is None:
                raise GuardViolation('scheduled task starter is unavailable')
            task_principal, scope, revision_number = await self.runtime._task_starts.admission(
                uow, claim.task_claim, scope, _trigger=True)
            if revision_number != revision.revision:
                raise GuardViolation('scheduled task policy changed')
        schedule = await self._schedule(uow, claim.schedule_id, lock=True)
        stored = await self._stored(uow, claim, schedule)
        if stored['status'] != 'pending' or stored['run_id'] is not None or schedule['revision'] != claim.revision:
            raise GuardViolation('trigger claim state or revision changed')
        if (schedule['task'] is None) != (claim.task_claim is None):
            raise GuardViolation('scheduled task admission is not bound')
        principal = await self._authority(schedule)
        if task_principal is not None:
            principal = principal.model_copy(update={'scopes': principal.scopes & task_principal.scopes})
        tools = scope.allowed_tools & frozenset(name for name in schedule['allowed_tools']
            if name not in {'create_schedule', 'set_auto_resume'} and self.registry.resolve(name) is not None
            and self.registry.resolve(name).scopes <= principal.scopes)
        narrowed = scope.narrow(tools=tools, deadline=min(scope.deadline, instant(schedule['expires_at'])))
        async def live():
            if claim.task_claim is not None:
                from agentogami.hosts.task_starter_rows import owned_task
                task = await owned_task(uow, claim.task_claim.task_id, principal)
                current_task_creator = await self.runtime._task_starts._creator(task)
                if not principal.scopes <= current_task_creator.scopes:
                    raise GuardViolation('scheduled task creator authority changed')
            latest = await self._authority(schedule)
            if not principal.scopes <= latest.scopes or self.runtime._clock() >= narrowed.deadline:
                raise GuardViolation('trigger authority changed before commit')
        uow.before_commit(live)
        return principal, narrowed, revision.revision

    async def admitted(self, uow, claim, run):
        # Same COMMIT as runtime's run/request/budget/outbox. Revision retains
        # the claimed schedule revision; occurrence state advances under its lock.
        if claim.task_claim is not None:
            await self.runtime._task_starts.admitted(uow, claim.task_claim, run)
        await trigger_rows.bind_occurrence(uow, claim, run.run_id)
        async def fresh():
            # Runtime already inserted this nonterminal run. The existing
            # uq_runs_nonterminal_session(client, tenant, session) entry blocks
            # concurrent USER and TRIGGER starts until this COMMIT. READ COMMITTED
            # also sees a human run that finished before our INSERT acquired it.
            prior = (await uow.session.execute(select(runs.c.run_id).where(
                *in_scope(runs, uow.scope), runs.c.session_id == claim.session_id,
                runs.c.run_id != run.run_id).limit(1))).scalar_one_or_none()
            if prior is not None:
                raise GuardViolation('scheduled occurrence requires a fresh session')
            if self.runtime._clock() >= run.scope.deadline:
                raise GuardViolation('trigger deadline ended before commit')
        uow.before_commit(fresh)

    async def replay(self, uow, claim, run_id):
        schedule = await self._schedule(uow, claim.schedule_id)
        stored = await self._stored(uow, claim, schedule)
        run = await uow.runs.get(run_id)
        if claim.task_claim is not None:
            await self.runtime._task_starts.replay(uow, claim.task_claim, run_id)
        if (stored['status'] != 'admitted' or stored['run_id'] != run_id
                or run.session_id != claim.session_id or run.input != claim.input
                or run.principal.kind is not PrincipalKind.TRIGGER
                or run.principal.subject_id != claim.principal.subject_id):
            raise GuardViolation('trigger replay is not bound to this occurrence')

    async def record_delivery(self, claim, status):
        """Persist a trusted delivery receipt; this never delivers or starts work.

        The conversation adapter is downstream. A late failure cannot overwrite
        an acknowledged delivery, and a retry changes only presentation state.
        """
        if status not in {'failed', 'delivered'} or type(claim) is not _TriggerClaim:
            raise GuardViolation('invalid trigger delivery receipt')
        if claim.principal.client_id != self.runtime._spec_ref.client_id:
            raise GuardViolation('trigger delivery belongs to another client')
        async with self.runtime._units(scope_of(claim.principal)) as uow:
            schedule = await self._schedule(uow, claim.schedule_id, lock=True)
            stored = await self._stored(uow, claim, schedule)
            if (stored['status'] != 'admitted' or stored['run_id'] is None
                    or (stored['delivery_status'] == 'delivered' and status != 'delivered')):
                raise GuardViolation('trigger delivery state changed')
            await self.replay(uow, claim, stored['run_id'])
            await trigger_rows.set_delivery(uow, claim, stored['run_id'], status)

    async def tick(self, stopping=None):
        """Start each due occurrence of this client's active schedules; `stopping()` true ends the tick between
        schedules (W11b review: a stopping scanner does not wait behind further admissions)."""
        async with self.runtime._units(Scope.system(self.runtime._spec_ref.client_id)) as uow:
            candidates = (await uow.session.execute(select(schedules).where(
                schedules.c.client_id == uow.scope.client_id, schedules.c.state == 'active'))).mappings().all()
        runs = []
        present = {snapshot['schedule_id'] for snapshot in candidates}
        for schedule_id in set(self._refused_until) - present:
            del self._refused_until[schedule_id]   # no longer an active schedule: its back-off is not kept (review round 2)
        for snapshot in candidates:
            if stopping is not None and stopping():
                break
            schedule_id = snapshot['schedule_id']
            if self._refused_until.get(schedule_id, 0.0) > self.runtime._clock().timestamp():
                continue   # the start gate refused its occurrence a moment ago (out of credits): not asked again yet
            try:
                claim = await self.claim(snapshot)
                if claim is not None:
                    runs.append(await self.runtime._start_trigger(claim))
                self._stuck.pop(schedule_id, None)
                self._refused_until.pop(schedule_id, None)
            except Exception as error:
                # Legacy TriggerScheduler isolates candidates. Unknown COMMIT
                # leaves durable identity for rediscovery, never a fresh key.
                
                # authority leaves its occurrence pending) is told once at WARNING, again only when it changes.
                reason = type(error).__name__
                if isinstance(error, StartRefused):
                    self._refused_until[schedule_id] = self.runtime._clock().timestamp() + START_REFUSED_BACKOFF_S
                if self._stuck.get(schedule_id) != reason:
                    self._stuck[schedule_id] = reason
                    log.warning('scheduled occurrence of %s not started: %s', schedule_id, reason)
                else:
                    log.debug('scheduled occurrence of %s still not started: %s', schedule_id, reason)
        return tuple(runs)

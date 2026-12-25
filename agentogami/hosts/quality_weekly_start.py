"""The weekly check, switched on once by the client and started by the platform every seven days.

**The approval.** One workspace-ledger event, `quality_weekly_approval` (subject `quality-weekly`), written only by the host route
`PUT /api/workspaces/{ws}/quality/weekly` handling the signed-in owner's own request (`hosts/quality_evaluation_routes.py`). It
carries `on`, the weekly cap (`{amount, currency}`: what ONE weekly self-test may spend), who switched it and when, and the hash
of what the client saw (`approval_sha256` over on, cap and interval). The newest such event decides; off is the default (no event),
and the client switches it off the same way. No model, tool or scheduled run writes it.

**The start.** The quality scanner (`QualityEvaluationScan.weekly_checks`, at most every CHECK_EVERY_S) reads each active quality
workspace of this client. When its approval is on and a whole week has passed since it was switched on (slot k = the whole weeks
since; k >= 1), it starts slot k once: a host-made run in the workspace's brain session, held by WEEKLY_WORKER, origin
`unclassified` (never the `authenticated_human` a person's click carries), for the owner as the platform knows them now (the
pattern). Its body is `QualityEvaluation.admit_weekly`: the same `_admission` every self-test shares, for the committed
build, its current approved set and test world, under a host task of its own whose spend limit is the weekly cap (so the weekly
check never draws on the build card's cap, and the card's cap still bounds it). The request key names the approval event and the
slot, so a repeat, a second process or a restart starts that week at most once (I10), and a missed week is never caught up in a
burst. The starter proves the source with `require_weekly_source` (the new source `weekly`, beside the dispatched `eval_run` and
the Quality tab's route). When the drive completes, the scanner records the check and any new failure's Inbox alert through
`ImprovementHost.weekly` (the existing `quality_weekly`).

**Refusals.** Each due slot gets one `quality_weekly_start` event: the evaluation it started, or the refusal in words with its code
(the owner gone or no longer allowed to evaluate, no committed build or build approval, no approved set or test world, a cap that
cannot hold the set, a self-test of the build already running, a policy refusal). A busy conversation is not a refusal: the slot is
tried again at the next check. Nothing here approves, publishes, edits a candidate, changes the agent or goes live: the run has no
tools and its body only admits an evaluation.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math

from sqlalchemy import select

from agentogami.contracts import GuardViolation, PrincipalKind, Scope

logger = logging.getLogger(__name__)

APPROVAL_EVENT = 'quality_weekly_approval'
START_EVENT = 'quality_weekly_start'
SUBJECT = 'quality-weekly'
WEEK_S = 7 * 24 * 3600.0          # PROPOSED: the spec's "weekly check" (quality.md 04.99), seven days
CHECK_EVERY_S = 600.0             # NET-NEW: how often the scanner looks for a due week; the ledger reads take the writer
WEEKLY_INPUT = 'Run the weekly check of the current build.'
WEEKLY_WORKER = 'quality-weekly-check'
KEY_PREFIX = 'quality-weekly:'
REFUSED = 'Did not start the weekly check: '
SESSION_PREFIX = 'brain:'
# A week lost to a lock is tried again at the next tick of the weekly step while it is still that week: a bounded lock
# wait that ran out inside the admission (`busy`), or another self-test of the build that held it (`already_running`). Every
# other refusal decides its week.
RETRY_CODES = frozenset({'busy', 'already_running'})
# The stop of a weekly self-test the client switched off (its task's waiting reason, and its report's incomplete reason)
SWITCHED_OFF = 'weekly_off'


def weekly_op_id(run_id):
    return 'weekly:' + run_id


def weekly_key(run_id):
    return 'weekly-key:' + run_id


def is_weekly_claim(claim):
    return claim.op_id == weekly_op_id(claim.run_id)


def weekly_result(evaluation_id):
    return f'Started the weekly check of the current build (evaluation {evaluation_id}).'


def weekly_digest(*, run_id, scope, request, slot):
    from agentogami.capabilities.quality.models import digest
    return digest({'weekly': 'eval_run', 'run_id': run_id, 'slot': slot, 'client_id': scope.client_id,
        'tenant_id': scope.tenant_id, 'workspace_id': scope.workspace_id, 'subject_id': scope.subject_id,
        'agent_version': request.agent_version.model_dump(mode='json'), 'set_version': request.set_version,
        'set_sha256': request.set_sha256, 'fixture_version': request.fixture_version,
        'fixture_sha256': request.fixture_sha256})


def approval_sha256(on, cap):
    return hashlib.sha256(json.dumps({'on': bool(on), 'cap': cap, 'interval_s': WEEK_S}, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _ledger(store, workspace_id, kind):
    with store.writer(workspace_id):
        return [event for event in store._events(workspace_id)
                if event.get('type') == kind and event.get('subject') == SUBJECT and isinstance(event.get('payload'), dict)]


def approval_of(store, workspace_id):
    """The newest weekly approval of the workspace as {event_id, on, cap, by, at, approval_sha256}, or None: off (the default).
    The newest event decides; a malformed newest one is off, never a fall back to an older one (review 1)."""
    events = _ledger(store, workspace_id, APPROVAL_EVENT)
    if not events:
        return None
    event = events[-1]
    payload = event['payload']
    cap = payload.get('cap')
    on = payload.get('on')
    if type(on) is not bool or not isinstance(payload.get('by'), str) or not isinstance(payload.get('at'), str):
        return None
    if on and not (isinstance(cap, dict) and type(cap.get('amount')) is int and cap['amount'] > 0
                   and isinstance(cap.get('currency'), str)):
        return None
    if payload.get('approval_sha256') != approval_sha256(on, cap):
        return None
    return {**payload, 'event_id': event['event_id']}


def record_approval(store, workspace_id, payload):
    """The route's one write: the client's switch, once per request id (a replay returns the stored one; another body is refused)."""
    with store.writer(workspace_id):
        for event in store._events(workspace_id):
            if (event.get('type') == APPROVAL_EVENT and event.get('subject') == SUBJECT
                    and (event.get('payload') or {}).get('request_id') == payload['request_id']):
                if {k: v for k, v in event['payload'].items() if k != 'at'} != {k: v for k, v in payload.items() if k != 'at'}:
                    raise ValueError('this request id already switched the weekly check another way')
                return {**event['payload'], 'event_id': event['event_id']}
        event_id = store.record_weekly_approval(workspace_id, payload)
    return {**payload, 'event_id': event_id}


def still_on(store, workspace_id, slot):
    """Whether the switch that made `slot` (`<approval event>:<k>`) is still the newest approval and on."""
    approval = approval_of(store, workspace_id)
    return approval is not None and approval['on'] and slot.startswith(approval['event_id'] + ':')


async def stop_running(kernel, principal, workspace_id):
    """The client switched the weekly check off: stop each weekly self-test of the workspace that is still open, by the
    existing stop of an evaluation (its host task is stopped, waiting reason SWITCHED_OFF). The driver's next starter refuses a
    stopped task, so a running drive ends at its next step; the scanner then closes the job and its report's incomplete reason
    says why. Returns the evaluation ids stopped. The task row is written by the tasks capability's own writer."""
    from agentogami.capabilities.quality.tables import evaluation_jobs as jobs
    from agentogami.capabilities.tasks.host_tasks import move_host_task
    from agentogami.hosts.self_test_task import SCHEMA, _LIVE
    from agentogami.kernel.policy import scope_of
    stopped = []
    async with kernel.host.units(scope_of(principal)) as uow:
        rows = (await uow.session.execute(select(jobs.c.evaluation_id, jobs.c.op_id, jobs.c.claim).where(
            jobs.c.client_id == principal.client_id, jobs.c.tenant_id == principal.tenant_id,
            jobs.c.workspace_id == workspace_id, jobs.c.phase.in_(('admitted', 'running')),
            jobs.c.op_id.like('weekly:%')).order_by(jobs.c.evaluation_id))).all()
        for evaluation_id, op_id, claim in rows:
            if op_id != weekly_op_id(claim['run_id']):
                continue
            if await move_host_task(uow.session, SCHEMA, client_id=principal.client_id, tenant_id=principal.tenant_id,
                                    task_id=claim['request']['task'], state='stopped', waiting_reason=SWITCHED_OFF,
                                    from_states=_LIVE):
                stopped.append(evaluation_id)
    return stopped


def starts_of(store, workspace_id):
    """The recorded weekly starts and refusals, oldest first."""
    return [event['payload'] for event in _ledger(store, workspace_id, START_EVENT)]


def record_start(store, workspace_id, payload):
    """One record per slot and try: the evaluation it started, or its refusal in words (a retried week's try is its tick)."""
    with store.writer(workspace_id):
        for event in store._events(workspace_id):
            found = event.get('payload') or {}
            if (event.get('type') == START_EVENT and event.get('subject') == SUBJECT
                    and found.get('slot') == payload['slot'] and found.get('try') == payload.get('try')):
                return event['event_id']
        return store.record_weekly_start(workspace_id, payload)


def tick_of(now):
    """The weekly step's tick that `now` falls in (CHECK_EVERY_S each): a lost week is tried at most once per tick."""
    return math.floor(now.timestamp() / CHECK_EVERY_S)


def due_slot(approval, now, started=()):
    """The slot (`<approval event>:<k>`) due at `now`, or None: off, less than a whole week since it was switched on, or not
    later than a week of this switch already recorded in `started` (review 1: a clock step back never reopens an earlier week).
    The current week again when every record of it is a lost try (RETRY_CODES) made in an earlier tick than `now`'s."""
    if approval is None or not approval['on']:
        return None
    from agentogami.capabilities.trg.tools import instant
    weeks = math.floor((now.timestamp() - instant(approval['at']).timestamp()) / WEEK_S)
    prefix = approval['event_id'] + ':'
    mine = [item for item in started
            if isinstance(item.get('slot'), str) and item['slot'].startswith(prefix) and item['slot'][len(prefix):].isdigit()]
    done = [int(item['slot'][len(prefix):]) for item in mine]
    if weeks < 1 or (done and weeks < max(done)):
        return None
    if done and weeks == max(done):
        tries = [item for item in mine if item['slot'] == prefix + str(weeks)]
        if not all(item.get('code') in RETRY_CODES and 'evaluation_id' not in item
                   and tick_of(instant(item['at'])) < tick_of(now) for item in tries):
            return None
    return prefix + str(weeks)


async def require_weekly_source(uow, job, source, *, workspace=None):
    """The starter's proof of a weekly-started job: the claim names this source's own identifiers and digest, and its source run is
    the host-made weekly run (origin `unclassified`, held by WEEKLY_WORKER) of the owner in the workspace's brain session, which
    completed with the result that names this evaluation. Raises GuardViolation otherwise."""
    from agentogami.hosts.self_test_task import weekly_slot_of
    from agentogami.kernel.runtime.workspace_reads import verified_workspace
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    claim, scope = job.claim, job.claim.scope
    slot = await weekly_slot_of(uow, claim)
    if (not is_weekly_claim(claim) or claim.idempotency_key != weekly_key(claim.run_id) or slot is None
            or claim.digest != weekly_digest(run_id=claim.run_id, scope=scope, request=claim.request, slot=slot)):
        raise GuardViolation('evaluation weekly claim differs from its own identifiers')
    admitted = (await uow.session.execute(select(tables.outbox_events.c.payload).where(
        *in_scope(tables.outbox_events, uow.scope), tables.outbox_events.c.run_id == source.run_id,
        tables.outbox_events.c.type == 'run.admitted'))).scalars().all()
    workspace = await verified_workspace(uow, source) if workspace is None else workspace   # proved once by the starter
    if (source.session_id != SESSION_PREFIX + scope.workspace_id or source.parent_run_id is not None
            or source.principal.kind is not PrincipalKind.USER or source.principal.subject_id != scope.subject_id
            or source.mode != 'work' or source.input != WEEKLY_INPUT or source.result != weekly_result(job.evaluation_id)
            or len(admitted) != 1 or admitted[0].get('origin') != 'unclassified'
            or admitted[0].get('host_body') != WEEKLY_WORKER
            or workspace is None or workspace.workspace_id != scope.workspace_id):
        raise GuardViolation("evaluation weekly source run is not the platform's weekly start for the owner")


# ---- the scanner's step -------------------------------------------------------------------------------------------------------

async def start_due(kernel, products, *, now=None):
    """Start every due weekly slot of this client's active quality workspaces; one workspace's failure never stops the others.
    Returns {workspace_id: the recorded payload} for the slots it recorded in this pass."""
    from agentogami.capabilities.quality.tables import workspaces
    now = kernel.clock() if now is None else now
    client = kernel.spec_ref.client_id
    async with kernel.host.units(Scope.system(client)) as uow:
        rows = (await uow.session.execute(select(workspaces.c.tenant_id, workspaces.c.workspace_id,
            workspaces.c.owner_subject_id).where(workspaces.c.client_id == client, workspaces.c.state == 'active')
            .order_by(workspaces.c.workspace_id))).all()
    done = {}
    for tenant_id, workspace_id, owner in rows:
        try:
            recorded = await _start_one(kernel, products, tenant_id, workspace_id, owner, now)
        except Exception as error:   # noqa: BLE001 - one workspace's failure never stops the pass; the slot is tried again
            logger.warning('weekly check of %s not started: %s', workspace_id, type(error).__name__)
            continue
        if recorded is not None:
            done[workspace_id] = recorded
    return done


async def _start_one(kernel, products, tenant_id, workspace_id, owner, now):
    from agentogami.contracts import Conflict, ConflictKind
    from agentogami.hosts.quality_authority import may_evaluate
    store = products.store()
    approval = await asyncio.to_thread(approval_of, store, workspace_id)
    if approval is None or not approval['on']:
        return None
    started = await asyncio.to_thread(starts_of, store, workspace_id)
    slot = due_slot(approval, now, started)
    if slot is None:
        return None
    # A week tried before (a lost try) is tried again under this tick's own run key, so two processes in one tick start one
    retry = {'try': tick_of(now)} if any(item.get('slot') == slot for item in started) else {}
    key = KEY_PREFIX + workspace_id + ':' + slot + (':try:' + str(retry['try']) if retry else '')

    async def record(payload):
        payload = {'slot': slot, 'at': now.isoformat(), **retry, **payload}
        await asyncio.to_thread(record_start, store, workspace_id, payload)
        return payload

    client = kernel.spec_ref.client_id
    current = await kernel.composer._authority.current(client, tenant_id, owner)
    if approval['by'] != owner or not may_evaluate(current, client, tenant_id, owner):
        return await record({'refused': 'the owner who switched the weekly check on can no longer start a self-test here',
                             'code': 'owner_gone'})
    from agentogami.kernel.budget.hooks import StartRefused
    try:
        outcome = await _start(kernel, products, current.principal, workspace_id, approval, slot, key=key)
    except Conflict as conflict:
        if conflict.kind is ConflictKind.SESSION_BUSY:
            return None    # the client is in the conversation now: not a refusal, the slot is tried at the next check
        raise
    except StartRefused as refused:
        # review 1: the host's start gate (billing) refused the run before it existed: that week is recorded, in its
        # fixed words, like every other refusal, never retried every CHECK_EVERY_S without a trace
        outcome = {'refused': refused.message[:300], 'code': 'start_refused'}
    if outcome is None:
        return None
    return await record(outcome)


async def _start(kernel, products, principal, workspace_id, approval, slot, *, key):
    """Admit and lease the weekly host run (request key `key`), drive it with the weekly admission as its body, end it:
    {evaluation_id} or {refused, code}; None when a replay found an earlier start of the same key still unfinished."""
    from agentogami.capabilities.quality.service import QualityRefused
    from agentogami.hosts.workspace_sessions import owned_workspace
    from agentogami.kernel.runtime.lease import LeaseKeeper
    evaluation = kernel._quality_evaluation
    if evaluation is None:
        return {'refused': 'this deployment does not run self-tests', 'code': 'no_self_tests'}
    session = SESSION_PREFIX + workspace_id
    workspace = await owned_workspace(products, kernel.host.units, principal, session)
    if workspace is None:
        return {'refused': 'the workspace is no longer the owner\'s', 'code': 'owner_gone'}
    run_id, lease = await kernel.runtime._start_with_origin(principal, session, WEEKLY_INPUT, key,
        False, mode='work', origin='unclassified', workspace=workspace, hold=WEEKLY_WORKER)
    if lease is None:
        return await _replayed(kernel, principal, workspace_id, run_id)
    bound = evaluation.bind(None, kernel.spec_ref)
    outcome = []

    async def body(deps):
        try:
            job = await bound.admit_weekly(deps, workspace_id, cap=approval['cap'], slot=slot)
        except QualityRefused as refusal:
            outcome.append({'refused': str(refusal)[:300], 'code': getattr(refusal, 'code', None) or 'refused'})
            return REFUSED + str(refusal)
        outcome.append({'evaluation_id': job.evaluation_id})
        return weekly_result(job.evaluation_id)

    me = asyncio.current_task()
    keeper = LeaseKeeper(kernel.runtime, lease, lambda reason: me.cancel())
    keeper.start()
    try:
        await kernel.runtime.run_body(lease, body)
    except asyncio.CancelledError:
        raise
    except Exception as error:   # noqa: BLE001 - the run failed, nothing committed: said by name and recorded
        logger.warning('weekly check: the host run %s failed (%s: %s)', run_id, type(error).__name__,
                       str(error)[:200] if isinstance(error, GuardViolation) else '-')
        from agentogami.hosts.quality_scan import _busy
        if _busy(error):   # A lock held by another change, by type: the week is tried again at the next tick
            return {'refused': 'another change held the workspace; tried again shortly', 'code': 'busy'}
        return {'refused': 'the weekly self-test could not be started', 'code': 'not_started'}
    finally:
        await keeper.stop()
    return outcome[0] if outcome else {'refused': 'the weekly self-test could not be started', 'code': 'not_started'}


async def _replayed(kernel, principal, workspace_id, run_id):
    """The same slot again after a crash between its run and its record: what that run did, or None while it is unfinished."""
    from agentogami.capabilities.quality import evaluation_rows
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.contracts import RunStatus
    from agentogami.kernel.policy import scope_of
    scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=workspace_id,
                         subject_id=principal.subject_id)
    async with kernel.host.units(scope_of(principal)) as uow:
        job = await evaluation_rows._find(uow.session, scope, weekly_op_id(run_id), weekly_key(run_id))
        run = await uow.runs.get(run_id)
    if job is not None and job.claim.scope == scope:
        return {'evaluation_id': job.evaluation_id}
    if run.status is RunStatus.COMPLETED and (run.result or '').startswith(REFUSED):
        return {'refused': run.result[len(REFUSED):][:300], 'code': 'refused'}
    if run.status in (RunStatus.ADMITTED, RunStatus.RUNNING):
        return None
    return {'refused': 'the weekly self-test could not be started', 'code': 'not_started'}

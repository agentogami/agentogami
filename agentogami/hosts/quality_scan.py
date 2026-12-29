"""04.98 98-W: the scanner's evaluation hook — drive this deployment's admitted evaluation jobs.

The production scanner (02.41, hosts/scanner.py) calls `scan()` once per pass, after its own recovery
duties; wiring.py installs the hook only on a quality-enabled internal source kernel (never on an
evaluation's own target host). Each pass reads durable state only: the open jobs of this client whose
source run is this kernel's spec, each with its source task and approval. For each job not already
being driven in this process (and not backing off after a failure), it launches one task that runs
QualityEvaluationDriver for that job under the job's OWN owner (the driver and the starters re-check
that owner, the exact job, the source operation and approval, the task and the quality root on every
step, and TaskStarter stays the sole accountant). A job whose source can never run again (a stopped,
done or partial task, or a passed approval or task deadline) is driven in closing mode instead: its
open attempt is settled and the job completes incomplete with reason `cancelled`. P55: so is a job whose source RUN ended
without completing (failed, cancelled, limit reached; a terminal row never changes, so it can never run): it has no attempt and
completes incomplete with reason `source_ended`, instead of being retried with backoff and left `admitted`.

A wait (the source run has not completed; a run of the attempt is still held by a live worker lease; the
deployment's task-run capacity is full) is retried at the next pass and never counted as a failure. Any other failure
backs off exponentially (scan interval x 2^n, at most 15 minutes); a fail-closed job (for example a changed owner authority) therefore costs nothing per pass and
resumes by itself once its facts are restored. The hook writes nothing itself.

Ported with changes from hermes-agent@0a374d16 hermes_cli/kanban_db_dispatch.py:dispatch_once (a tick
reads durable state, launches the unit and returns; the unit runs outside the tick) and
:_record_task_failure (consecutive failures are counted per unit and bounded), and
cron/scheduler.py:run_job (one job, one runner at a time). Changes: asyncio tasks on the host's loop,
not processes; the backoff is in memory (a restart retries at once); the durable journal, not a
claim file, is what makes a second driver of the same job harmless.
"""
import asyncio
from datetime import timedelta
import logging

from sqlalchemy import and_, select

from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.tables import evaluation_jobs
from agentogami.contracts import GuardViolation, Scope, SpecRejected
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.state import tables
from agentogami.kernel.state.advisory import BUSY_WAIT_S, busy

logger = logging.getLogger(__name__)

BACKOFF_CAP_S = 900.0
OPEN_PHASES = ('admitted', 'running')
# P12: a job whose drive keeps failing is retried a bounded number of times by one process, never forever; the last
# failure's class is logged (a restart retries it once more from zero, as the backoff already did).
MAX_DRIVE_FAILURES = 8
# What the designer's status and Studio say of a self-test whose next attempt waits for a free task-run slot
SLOT_WAIT = 'waiting for a free test slot'
# Production 2026-12-11 ("The self-test stopped: StartRefused (still retrying)"): what the person reads of a drive that failed on
# an unexpected error. Its class and facts (`quality_driver.describe`) stay in `_reasons` and the log for whoever runs the host;
# the status line and the report card (`stalled_self_tests`) say this instead, never a class name.
UNEXPECTED_STOP = 'the platform met an unexpected problem while running the test; this says nothing about your agent'


def _busy(error):
    """A retryable busy, by type (never by text): a bounded lock wait (`LockBusy`, or a statement's 55P03) or the
    workspace writer's (`WorkspaceBusy`, re-exported by the product layer's committed-build reader)."""
    if busy(error):
        return True
    from agentogami.hosts.committed_build import WorkspaceBusy
    return isinstance(error, WorkspaceBusy)


class QualityEvaluationScan:
    """One deployment's evaluation hook; `kernel` is the quality-enabled source kernel it serves."""

    def __init__(self, kernel, *, products):
        from agentogami.hosts.wiring import Kernel
        if type(kernel) is not Kernel or products is None or products is not kernel._products:
            raise GuardViolation('evaluation hook requires its actual source kernel')
        self.kernel, self.products = kernel, products
        self.http_client = kernel.http_client
        self._every_s = float(kernel.host.settings.scan_every_s)
        self._tasks, self._failures = {}, {}
        self._wake_failures = {}   # RF-21: (task id, mark) -> the wakes that failed in this process (autopilot.wake_due)
        self._promise_refused = {}   # approval id -> why the start gate admitted no promised self-test (promised_test.start_due)
        self.client_requests = None   # the platform's case writer (wiring.py), asked before a promised start too
        self._renewals = {}   # approval id -> the renewal of the build's test questions before that start (set_renewal.renewed)
        self._reasons = {}   # P13: the last failure of each job's drive, as a fact for the status line and report card
        self._unexpected = set()   # The jobs whose reason above names an unexpected error (said as UNEXPECTED_STOP)

    async def candidates(self):
        """(job, closing) for every open job of this client whose source run is this kernel's spec.

        One read in the client's system scope (as TaskStarter.scan), no lock. A row that fails the
        journal's own validation is skipped; ownership is proved again by the driver as the job's owner.
        """
        from agentogami.contracts import Principal
        from agentogami.hosts.quality_starter import evaluation_closed, evaluation_source_ended, evaluation_superseded
        from agentogami.hosts.quality_weekly_start import SWITCHED_OFF, is_weekly_claim
        jobs, runs = evaluation_jobs, tables.runs
        client = self.kernel.spec_ref.client_id
        found = []
        async with self.kernel.host.units(Scope.system(client)) as uow:
            rows = (await uow.session.execute(select(jobs, runs.c.principal.label('source_principal'),
                runs.c.status.label('source_status'), runs.c.generation.label('source_generation')).join(runs, and_(
                runs.c.client_id == jobs.c.client_id, runs.c.tenant_id == jobs.c.tenant_id,
                runs.c.run_id == jobs.c.claim['run_id'].astext)).where(
                    jobs.c.client_id == client, jobs.c.phase.in_(OPEN_PHASES),
                    runs.c.spec_hash == self.kernel.spec_ref.spec_hash)
                .order_by(jobs.c.evaluation_id))).mappings().all()
            for row in rows:
                try:
                    job = evaluation_rows._job({key: row[key] for key in jobs.c.keys()})
                except GuardViolation:
                    logger.warning('evaluation job %s: unreadable binding, skipped', row['evaluation_id'])
                    continue
                scope = job.claim.scope
                # A job is its source run's own subject's (starter fence 'evaluation source run changed');
                # one claiming another owner is never picked.
                if (row['source_principal'] or {}).get('subject_id') != scope.subject_id:
                    continue
                task = (await uow.session.execute(select(tasks).where(tasks.c.client_id == scope.client_id,
                    tasks.c.tenant_id == scope.tenant_id, tasks.c.task_id == job.claim.request.task)
                    )).mappings().first()
                # The job's approval is the build approval; its expires_at closes nothing.
                closing = task is not None and evaluation_closed(task, self.kernel.clock())
                if closing and task['waiting_reason'] == SWITCHED_OFF and is_weekly_claim(job.claim):
                    closing = SWITCHED_OFF   # The client switched the weekly check off; its report says so
                if not closing and evaluation_source_ended(row['source_status'], row['source_generation'], job.claim):
                    # P55 (live R8 run 1): the run that admitted the job ended without completing, so the job can never
                    # run: it is closed (its report says so), never retried with backoff and left `admitted`.
                    closing = 'source_ended'
                if not closing:
                    # P11: a job whose build is no longer the committed one can never run: it is closed as superseded
                    # (its report says so), never retried with backoff forever.
                    try:
                        owner = Principal.model_validate(row['source_principal'])
                        if await evaluation_superseded(uow.session, self.products, owner, scope,
                                                       job.claim.approval_id, client_root=self.kernel.client.root,
                                                       target=job.claim.request.agent_version):
                            closing = 'superseded'
                    except Exception:   # noqa: BLE001 - an unreadable fact closes nothing; the drive retries
                        logger.warning('evaluation %s: build check failed, not closed', row['evaluation_id'])
                found.append((job, closing))
        return found

    async def scan(self):
        """Launch one drive per open job that is not running here and not backing off."""
        now = self.kernel.clock()
        for job, closing in await self.candidates():
            key = job.evaluation_id
            running = self._tasks.get(key)
            if running is not None and not running.done():
                continue
            count, not_before = self._failures.get(key, (0, None))
            if count >= MAX_DRIVE_FAILURES or (not_before is not None and now < not_before):
                continue
            task = asyncio.get_running_loop().create_task(self._drive(job, closing), name='evaluation:' + key)
            task.add_done_callback(_retrieve)
            self._tasks[key] = task

    async def wake_designers(self):
        """RF-21: each finished self-test of a build approved with the autopilot window wakes its designer once (the durable
        marks, hosts/autopilot.py). The scanner calls it after `scan`, as its own step; it writes only the woken runs (through
        ordinary run admission) and the marks it clears."""
        from agentogami.hosts.autopilot import wake_due
        return await wake_due(self.kernel, self.products, self._wake_failures)

    async def continue_designers(self):
        """Each recent build whose card was approved gets one designer turn of the platform once its conversation is idle
        (hosts/improve_after_build.py). It writes only those runs, through ordinary run admission."""
        from agentogami.hosts.improve_after_build import continue_due
        return await continue_due(self.kernel, self.products)

    async def start_promised_tests(self):
        """The self-test a build card promised starts for each recent approved build nobody tested (hosts/promised_test.py). The
        scanner calls it after `continue_designers`, so a turn that may still test the build by itself comes first."""
        from agentogami.hosts.promised_test import start_due
        return await start_due(self.kernel, self.products, self._promise_refused, self._renewals)

    async def wake_on_feedback(self):
        """A live agent with new raised or flagged answers gets one designer turn of the platform, at most once a day
        (hosts/improve_on_feedback.py). It writes only those runs, through ordinary run admission. Looked at most every
        CHECK_EVERY_S on this process, as the weekly checks are: a raised answer waits minutes at most, and the pass reads each
        agent's committed build."""
        from agentogami.hosts.improve_on_feedback import wake_due
        from agentogami.hosts.quality_weekly_start import CHECK_EVERY_S
        now = self.kernel.clock()
        last = getattr(self, '_feedback_wake_at', None)
        if last is not None and (now - last).total_seconds() < CHECK_EVERY_S:
            return []
        self._feedback_wake_at = now
        return await wake_due(self.kernel, self.products)

    async def _drive(self, job, closing):
        from agentogami.hosts.quality_driver import QualityEvaluationDriver, describe, error_facts
        from agentogami.hosts.quality_starter import EvaluationDeferred, EvaluationSourcePending
        from agentogami.hosts.task_controls import TaskCapacityFull
        key = job.evaluation_id
        driver = None
        slot_waits = self.__dict__.setdefault('_slot_waits', set())   # The jobs whose last drive waited for a slot
        try:
            driver = QualityEvaluationDriver(self.kernel, job, products=self.products, closing=closing)
            await driver.run(http_client=self.http_client)
        except TaskCapacityFull:
            # The deployment's task-run
            # capacity was full when an attempt of this job, with none of its own open, wanted a slot (P37's EvaluationBusy covers
            # the case where its own attempts hold them). Nothing was written. A slot frees when another run ends, so this is a
            # wait, by type: the job is tried again at the next pass (`scan_every_s`), the failure count and its delay are left as
            # they are, and no reason is kept, so the status says it waits. What ends a job that never gets a slot is what ends
            # every job: its source task's deadline or a rebuild (`candidates` then closes it).
            slot_waits.add(key)
            self._reasons.pop(key, None)
            logger.info('evaluation %s: %s (TaskCapacityFull)', key, SLOT_WAIT)
        except (EvaluationSourcePending, EvaluationDeferred) as wait:
            slot_waits.discard(key)
            logger.info('evaluation %s: waiting (%s)', key, type(wait).__name__)
        except Exception as error:  # noqa: BLE001 - one job's failure never stops the scanner
            slot_waits.discard(key)
            if _busy(error):
                # reference run 9's bounds: a lock or the workspace writer stayed busy past its bound and the
                # unit rolled back, nothing written. Contention is deferred like EvaluationDeferred: a short delay and
                # the failure count (MAX_DRIVE_FAILURES) unchanged, so a busy deployment never makes this process give
                # up on a job.
                count = self._failures.get(key, (0, None))[0]
                delay = min(self._every_s, BUSY_WAIT_S)
                self._failures[key] = (count, self.kernel.clock() + timedelta(seconds=delay))
                logger.info('evaluation %s: waiting (%s)', key, type(error).__name__)
                return
            # A refused spec is refused at every try of
            # the same build, so it is given up at once, with its code and sentence, never retried and never shown as running
            refused = isinstance(error, SpecRejected)
            # a guard's own fixed sentence; else (P94) the key of a KeyError when it is a plain, non-secret name, never a message
            reason = str(error)[:200] if isinstance(error, GuardViolation) else error_facts(error)
            # Live b7-uc08 (eight drives over 36 minutes, each refused by the same guard), narrowed by its review: a refusal the
            # platform classified as deterministic where it raised it (DeterministicRefusal, by type, never by its words) on two
            # drives in a row that each finished no step is a fact of the stored evaluation, so the second ends it as the last
            # allowed failure does. Any other guard (every sentence is fixed, so a race repeats its own) keeps the normal retries,
            # and a drive that finished a step starts the row again.
            from agentogami.hosts.quality_evidence import DeterministicRefusal
            rows = self.__dict__.setdefault('_deterministic', {})
            progressed = getattr(driver, 'progressed', None)
            still = isinstance(error, DeterministicRefusal) and progressed == 0
            repeated = still and rows.get(key) == reason
            if isinstance(error, DeterministicRefusal):
                rows[key] = reason   # this drive starts (or continues) the row; one that made progress starts it again
                if not still:
                    rows[key] = None if progressed is None else reason
            else:
                rows.pop(key, None)
            count = MAX_DRIVE_FAILURES if refused or repeated else self._failures.get(key, (0, None))[0] + 1
            delay = min(BACKOFF_CAP_S, self._every_s * 2 ** count)
            self._failures[key] = (count, self.kernel.clock() + timedelta(seconds=delay))
            if refused:
                from agentogami.hosts.quality_driver import refusal_why
                from agentogami.hosts.quality_evidence import CANNOT_BUILD_REASON
                self._reasons[key] = (CANNOT_BUILD_REASON.format(why=refusal_why(error)), True)
                self.__dict__.setdefault('_unexpected', set()).discard(key)
                logger.error('evaluation %s: drive refused (%s: %s); not retried: a refused spec is refused at every try', key,
                             type(error).__name__, reason)
                logger.debug('evaluation %s: drive failure detail', key, exc_info=True)
                return
            said = isinstance(error, GuardViolation) and bool(reason)   # a guard's own fixed sentence
            if getattr(error, 'set_unavailable', False):   # a question of the test was taken out while it ran: said in words
                from agentogami.hosts.promised_test import PLAIN
                self._reasons[key] = (PLAIN['set_unavailable'], count >= MAX_DRIVE_FAILURES)
            else:
                self._reasons[key] = (reason if said else describe(error), count >= MAX_DRIVE_FAILURES)
            unexpected = self.__dict__.setdefault('_unexpected', set())
            (unexpected.discard if said else unexpected.add)(key)
            if repeated:
                logger.error('evaluation %s: drive refused twice in a row by a deterministic guard, with no progress (%s: %s); not '
                         'retried again by this process',
                             key, type(error).__name__, reason)
            elif count >= MAX_DRIVE_FAILURES:
                logger.error('evaluation %s: drive failed %d times (%s: %s); not retried again by this process',
                             key, count, type(error).__name__, reason)
            else:
                logger.warning('evaluation %s: drive failed (%s: %s); retried in %.0fs', key, type(error).__name__,
                               reason, delay)
            logger.debug('evaluation %s: drive failure detail', key, exc_info=True)
        else:
            slot_waits.discard(key)
            self._failures.pop(key, None)
            self._reasons.pop(key, None)
            self.__dict__.setdefault('_deterministic', {}).pop(key, None)
            from agentogami.hosts.quality_weekly_start import is_weekly_claim
            if is_weekly_claim(job.claim):
                await self._weekly_alert(job)   # The weekly check's record and Inbox alert (its critic, not 's)
            else:
                await self._diagnose(job)

    async def _diagnose(self, job):
        """After a finished self-test, the platform's own diagnosis when it missed the gate (`quality_diagnosis.diagnose`:
        once per evaluation, under the build's improvement task and so from the card's testing cap), for the job's own owner as
        the platform knows them now. A diagnosis that cannot run is recorded in words or logged; it never fails the drive."""
        from agentogami.contracts import PrincipalKind
        from agentogami.hosts.brain_improvement import ImprovementHost
        from agentogami.hosts.quality_diagnosis import diagnose
        scope = job.claim.scope
        try:
            authority = self.kernel.composer._authority
            current = await authority.current(scope.client_id, scope.tenant_id, scope.subject_id)
            if current is None or current.principal.kind is not PrincipalKind.USER:
                return
            host = ImprovementHost(self.kernel, self.products, authority)
            await diagnose(host, self.products, current.principal, scope.workspace_id, job.evaluation_id)
        except Exception as error:  # noqa: BLE001 - a diagnosis is advice: its failure never stops the scanner or the report
            logger.warning('evaluation %s: diagnosis not run (%s)', job.evaluation_id, type(error).__name__)

    async def weekly_checks(self):
        """Start the weekly checks that are due (hosts/quality_weekly_start.py), at most every CHECK_EVERY_S on this
        process. The scanner calls it after `scan`, as its own step."""
        from agentogami.hosts.quality_weekly_start import CHECK_EVERY_S, start_due
        now = self.kernel.clock()
        last = getattr(self, '_weekly_at', None)
        if last is not None and (now - last).total_seconds() < CHECK_EVERY_S:
            return {}
        self._weekly_at = now
        return await start_due(self.kernel, self.products, now=now)

    async def _weekly_alert(self, job):
        """After a weekly self-test, record its check and any new failure's Inbox alert, for the job's owner as the platform
        knows them now, while the switch is still on. No critic runs here (review 1): it would use a round of the build's
        improvement task and the card's cap; the alert names the failed cases with no findings, and the client's Improve (or the
        brain's ask_critic) asks the critic under the usual budget. Logged, never raised: it never fails the drive."""
        from agentogami.contracts import PrincipalKind
        from agentogami.hosts import quality_weekly
        from agentogami.hosts.brain_improvement import ImprovementHost
        scope = job.claim.scope
        try:
            authority = self.kernel.composer._authority
            current = await authority.current(scope.client_id, scope.tenant_id, scope.subject_id)
            if current is None or current.principal.kind is not PrincipalKind.USER:
                return
            host = ImprovementHost(self.kernel, self.products, authority)
            if not await host.weekly_scheduled(current.principal, scope.workspace_id):
                logger.info('evaluation %s: weekly check not recorded (switched off)', job.evaluation_id)
                return
            await quality_weekly.weekly_alert(host.evaluation, current.principal, scope.workspace_id, job.evaluation_id, None)
        except Exception as error:  # noqa: BLE001 - as the diagnosis: never stops the scanner or the report
            logger.warning('evaluation %s: weekly check not recorded (%s)', job.evaluation_id, type(error).__name__)

    def given_up(self) -> frozenset:
        """P13: the evaluation ids whose drive failed MAX_DRIVE_FAILURES times on this process (not retried until a
        restart). The eval_run admission reads it so a given-up job does not block a new self-test of its build."""
        return frozenset(key for key, (_, gave) in self._reasons.items() if gave)

    async def idle(self):
        """Wait for every drive launched so far; their outcomes (None, or what ended a drive)."""
        running = [task for task in self._tasks.values() if not task.done()]
        return list(await asyncio.gather(*running, return_exceptions=True))

    async def stop(self):
        """Cancel the drives still going and wait for them (the kernel is closing)."""
        running = [task for task in (*self._tasks.values(), *self._renewals.values()) if not task.done()]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


async def stalled_self_tests(kernel, principal, wid):
    """P13: the workspace's open self-tests whose drive failed on this host, as facts: [(evaluation_id, phase, reason,
    given_up)], newest first. `phase` 'admitted' is "not started" (no case ran), 'running' is "stopped"; `given_up` once
    the retries are spent (MAX_DRIVE_FAILURES). a self-test whose last drive waited for a free task-run slot has the
    reason SLOT_WAIT, never given up, and the phase 'waiting' once a case ran (it has not stopped). [] when nothing failed
    or waits, or on a host with no evaluation hook."""
    hook = getattr(getattr(kernel, 'runtime', None), '_evaluation_scan', None)
    reasons = {} if hook is None else dict(hook._reasons)
    for key in () if hook is None else set(getattr(hook, '_slot_waits', ())):
        reasons[key] = (SLOT_WAIT, False)
    if not reasons:
        return []
    jobs = evaluation_jobs
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(jobs.c.evaluation_id, jobs.c.phase).where(
            jobs.c.client_id == principal.client_id, jobs.c.tenant_id == principal.tenant_id,
            jobs.c.workspace_id == wid, jobs.c.phase.in_(OPEN_PHASES)).order_by(jobs.c.evaluation_id.desc()))).all()
    waits = set(getattr(hook, '_slot_waits', ()))
    return [(evaluation_id, 'waiting' if evaluation_id in waits and phase == 'running' else phase,
             said_reason(hook, evaluation_id, reasons[evaluation_id][0]), reasons[evaluation_id][1])
            for evaluation_id, phase in rows if evaluation_id in reasons]


def said_reason(hook, evaluation_id, reason):
    """What the person reads of a stalled self-test's `reason`: UNEXPECTED_STOP for a drive the hook saw fail on an unexpected
    error (its class stays in the log), else the reason itself (a guard's fixed sentence, a refused build's, SLOT_WAIT)."""
    if reason != SLOT_WAIT and evaluation_id in getattr(hook, '_unexpected', ()):
        return UNEXPECTED_STOP
    return reason


def _retrieve(task):
    if not task.cancelled() and task.exception() is not None:
        logger.warning('evaluation drive ended: %s', type(task.exception()).__name__)

"""04.98: one case attempt with genuine task accounting and isolated target execution.

The starter runs exactly one journal slot (case index, retry) of a frozen job;
quality_driver.py chooses the slots in schedule order. Every fence reads the
98-J journal (read_attempts and its phases), never the single-row initial
reader, so a job stays fenced after its first attempt starts ('running').

04.98-T: a conversation case's scripted user turns all run in the attempt's ONE
session and ONE scratch world. Each turn is its own governed run admitted through
a TaskStarter claim on that same session (the existing session continuation: the
previous turn is the claim's predecessor), so TaskStarter stays the sole
accountant and every turn is counted under the same attempt and the aggregate
cap. A conversation whose process died is `invalid` and reruns once in a fresh
world and session (a session's finished turns are never sent again).

04.98-W: a started attempt whose run already left ADMITTED (the process died
mid-run or after the run ended, the world failed to prepare, the finish fence
refused) is settled by `reconcile` from durable records only: a run still held
by a live worker lease is waited for, an expired one is recovered by this eval
host (the only runtime that owns it), an unrun one is cancelled, and the attempt
then finishes with an honest grade (regraded from its durable evidence when that
is complete, else `invalid`, rerun once). A `closing` starter does the same for
a job whose source can never run again (cancellation) and starts nothing.
Hermes@0a374d16 cron/executions.py:recover_interrupted_executions and
terminalize_dead_owner: a dead owner's attempt is never success, and a live
owner is never terminalized under itself.
Hermes@0a374d167 kanban_db_dispatch.py:dispatch_once claims before launching;
reference chat_run_manager.py:start_run rechecks exact current ownership.

P37 / the driver runs up to four attempts of one job at once. An open attempt holds its whole case
allowance (`remaining`, `task_spent`) and its scripted turns (`_unclaimed`) until it finishes; a cap that cannot hold one
more waits for an open attempt (EvaluationBusy) and ends the run only when none is open (EvaluationCapReached); one
claim-and-admit at a time per job (`_admit`). Ported with changes (spent + in_flight + queued + estimate <= held: here the
spent, the open allowances and the new allowance against the cap) and hermes-agent@0a374d16
hermes_cli/kanban_db_dispatch.py:_tick_spawn_budget (a live concurrency cap: running plus what this tick starts).
"""
import asyncio
import contextvars
import threading
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import and_, exists, false, or_, select

from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.evaluation import (MAX_RETRY, AttemptClaim, EvaluationJob, EvaluationRequest,
    PendingAttempt, trial_of)
from agentogami.capabilities.quality.models import canonical, digest, visible_case
from agentogami.capabilities.quality.workspace_arg import bound_args
from agentogami.capabilities.quality.reporting import claim_cases
from agentogami.capabilities.quality.store import QualityHostStore, _approved_set, _approved_fixture
from agentogami.contracts import (AgentSpec, ApprovalStatus, GuardViolation, Limits,
    OperationStatus, PrincipalKind, RunFence, RunScope, RunStatus)
from agentogami.hosts.task_accounting import TERMINAL
from agentogami.hosts.task_controls import TaskAllowanceEnded, TaskCapacityFull
from agentogami.kernel.budget.hooks import StartRefused
from agentogami.hosts.task_start_schema import starts
from agentogami.hosts import task_starter_rows
from agentogami.hosts.quality_route import ROUTE_TOOL, is_route_claim, require_route_source
from agentogami.hosts.quality_target import candidate_of, immutable_spec, proof_of
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.content import policy_content
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.budget.brake import _active_time_used_s
from agentogami.kernel.state import tables
from agentogami.kernel.state.advisory import BUSY_RETRIES, LockBusy, busy, busy_retry_delay
from agentogami.kernel.state.repositories import (ApprovalRepository, OperationRepository,
    RunRepository, in_scope)


class EvaluationSourcePending(GuardViolation):
    """The successful source operation has not reached immutable completion.

    The caller may retry the SAME job after completion. This observation never
    reserves a case, creates a task claim or terminalizes the pending job.
    """


# P55: a source run in one of these statuses ended WITHOUT completing. Terminal statuses never change, so the job it admitted
# can never run: `evaluation_source_ended` is the fact the scanner closes it on.
SOURCE_ENDED = frozenset({RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.LIMIT_REACHED})


def require_source_completed(source):
    """The job's source run must be COMPLETED (shared by the starter's guard and the driver's one check before it fans out).
    A failed, cancelled or limit-reached source can never become ready (GuardViolation); one still running is only pending."""
    if source.status is not RunStatus.COMPLETED:
        if source.status in SOURCE_ENDED:
            raise GuardViolation('evaluation source did not complete successfully')
        raise EvaluationSourcePending('evaluation source completion is pending')


class EvaluationCapReached(GuardViolation):
    """The aggregate total_limits cannot hold one more full case allowance.

    Raised before any reservation, claim or run; the driver then completes the
    job as incomplete with reason cap_reached. Nothing was allocated.
    """


class EvaluationBusy(GuardViolation):
    """P37 / the caps, the task or the deployment's task capacity cannot hold one more attempt WHILE others are
    open. Nothing was written; the driver launches nothing until one of them finishes (it ends the run only when none is
    open: EvaluationCapReached)."""


class ClaimPlace:
    """P37: one new step's place in its launch's line for the first claim (`QualityCaseStarter(after=, claimed=)`). `done` is
    set when the step has claimed or left; `refused` when it was turned away for want of room, which sends every step behind
    it the same way, so a lower step never takes the room a higher one is waiting for (run order)."""
    __slots__ = ('done', 'refused')

    def __init__(self):
        self.done, self.refused = asyncio.Event(), False


class EvaluationDeferred(GuardViolation):
    """A run of the attempt is still held by a live worker lease, its cancel waits for its worker, or the
    source task is paused or waiting.

    Nothing was written; a later scanner pass settles it (98-W).
    """


JOURNAL_OPEN = ('admitted', 'running')
# A source task the evaluation can never act on again (task lifecycle: no transition leaves these).
CLOSED_TASK_STATES = frozenset({'stopped', 'done', 'partial'})


def evaluation_closed(task, now):
    """Whether the job's source can never run again, so the job is closed as `cancelled` (98-W).

    Monotone facts only: a stopped/done/partial source task, or a passed task deadline (an expired task is
    paused by TaskStarter and can never be resumed). A paused or waiting task, or a missing or narrowed owner
    authority, can come back, and is never closed here. the job's approval is the client's build approval,
    whose expires_at was its pending card's deadline, so it closes nothing.
    """
    return (task['state'] in CLOSED_TASK_STATES
            or RunScope.model_validate(task['scope_snapshot']).deadline <= now)


def evaluation_source_ended(status, generation, claim):
    """P55 (live R8 run 1): whether the run that admitted the job ended without completing (failed, cancelled or limit reached),
    at the generation the job pinned, so the job is closed as `source_ended` instead of retried for ever (the starter's
    `require_source_completed` can never pass for it). A monotone fact like `evaluation_closed`: a terminal run row never changes.
    A run still running, waiting, interrupted or being cancelled, and a run at another generation (`source run changed`, a
    different fact), are none of this close. Pattern from hermes-agent@0a374d16 cron/executions.py:terminalize_dead_owner (an
    attempt is terminalized only once its owner is provably gone, never one still running; the cause written is the one
    observed; the write is conditioned on the state read, so a repeat is a no-op) and deepagents@4394bcd
    libs/deepagents/deepagents/middleware/async_subagents.py:_TERMINAL_STATUSES (cancelled and error are terminal for a task)."""
    return generation == claim.generation and RunStatus(status) in SOURCE_ENDED


async def evaluation_superseded(conn, products, principal, scope, approval_id, *, client_root, target=None):
    """P11: whether the build the job was admitted under is no longer the workspace's committed build: its build approval
    is none of the current committed build's own brain.build_agent operations' (a rebuild committed another build, or
    nothing is committed). A permanent fact, so the job is closed as `superseded` instead of retried forever. A build
    record that cannot be read proves nothing (False: retried). A version the person returned to stands on that same approval under a
    reference of its own, so there `target` (the job's own) decides too: a test of the version as it was deployed before is over."""
    from agentogami.capabilities.quality.service import QualityRefused
    from agentogami.hosts.build_approval import BUILD_TOOL, committed_build_keys, is_return
    wid = scope.workspace_id
    try:
        found = await asyncio.to_thread(committed_build_keys, products, principal, wid, client_root=client_root)
    except QualityRefused:
        return False
    if found is None:
        return True
    # phase 2 (spec copy-agent section 6): a copy's self-test is under its click, not a build card: superseded the moment the committed build stops being the copy's own build.
    from agentogami.hosts.agent_copy_origins import testable_copy
    copy = await testable_copy(conn, scope.client_id, scope.tenant_id, scope.subject_id, wid)
    if copy is not None and copy['quality_op_id'] == approval_id:
        return f"copy:{copy['copy_id']}" not in found[2]
    ops = tables.operations
    current = (await conn.execute(select(ops.c.approval_id).where(ops.c.client_id == scope.client_id,
        ops.c.tenant_id == scope.tenant_id, ops.c.tool == BUILD_TOOL, ops.c.status == 'succeeded',
        ops.c.resource_key == f'brain:workspace:{wid}', ops.c.idempotency_key.in_(found[2])))).scalars().all()
    if approval_id not in set(current):
        return True
    if target is None or target == found[0] or not is_return(found[2]):
        return False
    from agentogami.capabilities.quality import candidate_rows
    record = await candidate_rows.by_ref(conn, scope, target)
    return record is None or record.request.base != found[0]


def _same_request(args, request):
    """P13 (live gate 5): whether the operation's stored arguments are the claim's request. Like with like: the stored
    arguments are the model's JSON (`active_time_s: 120`, an int), the claim holds the request admission validated
    (`120.0`), so the stored arguments are validated the same way before the canonical comparison; arguments that no
    longer validate are not the request."""
    from pydantic import ValidationError
    try:
        stored = EvaluationRequest.model_validate_json(canonical(args))
    except (ValidationError, ValueError, TypeError):
        return False
    # P17: limits the call left out were filled by admission from the built agent (immutable inputs); the rest must match
    # So were pins the call left out (`QualityEvaluation.named_pins`: the committed build, current set and world)
    from agentogami.capabilities.quality.evaluation import PINS
    omitted = {field: None for field in ('case_limits', 'total_limits', *PINS) if getattr(stored, field) is None}
    return canonical(stored) == canonical(request.model_copy(update=omitted))


async def busy_retried(unit, *, stop=None, refused=busy):
    """`await unit()`, run again as a whole when it was refused busy: 's root decision (2026-10-22, review MINOR-4 of
    reference run 9's hang fix), as the gateway's model admission does it (`GovernedModel._admit_retried`). A unit refused busy
    (`LockBusy`, or a statement's lock timeout, `state.advisory.busy`) rolled back before COMMIT and wrote nothing, so running it
    again is safe; at most BUSY_RETRIES (REFERENCE-PARAMETERS "retries / provider", OBSERVED hermes: 3, backoff 2.0 s x2.0,
    jitter uniform(0, 0.5 delay)), about 14 to 21 s of waits in all. Live Stack 1 self-tests (2026-11-03): a judge preflight or
    finish refused busy once cost the case a judge try ("invalid judge verdict", "judge verdict was lost"), and a safety case
    both of its tries; a refusal that clears within the retries now costs none.

    Past them, or once `stop` is set, the last busy error is raised as it was, and the try IS spent, as before this helper: the
    judge's preflight ends its request without a verdict (`QualityJudgeStarter._judge`: graded `invalid`, NO_JUDGE_VERDICT, and
    re-judged once by the driver), and a finish lets the drive defer (the scanner's wait, never a drive failure) for the next
    pass's reconcile to settle the attempt (a judge's verdict that was never recorded is `invalid`, re-judged once).

    `refused(error)`: which errors are such a refusal; the locks' by default."""
    retry = 0
    while True:
        try:
            return await unit()
        except Exception as error:
            if not refused(error):
                raise
            retry += 1
            if retry > BUSY_RETRIES or (stop is not None and stop.is_set()):
                raise
        await asyncio.sleep(busy_retry_delay(retry))


def _cancelling():
    """Whether this task itself is being cancelled (Python 3.11+); 3.10 delivers it at the next await."""
    task = asyncio.current_task()
    return bool(task is not None and getattr(task, 'cancelling', lambda: 0)())


def remaining(attempts, request, currency):
    """total_limits minus held+settled spend and active time already journaled.

    04.98-J F6 / T04.98j: a fresh case or retry root never resets aggregate usage.
    P37 / an attempt still open (up to four at once) holds its whole frozen case allowance, spend and active time,
    until it finishes; a finished one counts what it used. Every finished attempt must be in the target budget's currency;
    a mismatched currency fails closed.
    """
    spend, active = 0, 0.0
    for item in attempts:
        if item.phase != 'finished':
            spend += item.claim.allowance.spend
            active += item.claim.allowance.active_time_s
            continue
        for cost in (item.usage.settled, item.usage.held):
            if cost.currency != currency:
                raise GuardViolation('evaluation usage currency differs from the target budget')
            spend += cost.amount
        active += item.active_time_s
    return request.total_limits.spend - spend, request.total_limits.active_time_s - active


def fits(attempts, request, currency):
    """A case starts only with its full frozen case allowance inside the remaining cap."""
    spend, active = remaining(attempts, request, currency)
    return spend >= request.case_limits.spend and active >= request.case_limits.active_time_s


# 99-F: the critic's run is an ordinary task claim whose request key starts with this prefix. Only the
# critic host's own driver (the context variable below, set around its Worker) may claim, lease or execute it;
# every other worker, scanner and recovery of the same runtime excludes it, so an abandoned critic run is never
# resumed as an agent-loop run of the brain.
CRITIC_WAKE_PREFIX = 'input:critic:'
TRIAL_SESSION_PREFIX = 'trial:'   # RF-18b: hosts/draft_trial.TRIAL_PREFIX (a test pins them equal)
CRITIC_RUN = contextvars.ContextVar('quality_critic_run', default=None)
# (starter, owner principal, `_build` result) read by `QualityCaseStarter._build_read` before its unit took the policy
# and task-controls locks; `current()` in that unit compares it.
_BUILD_READ = contextvars.ContextVar('quality_build_read', default=None)


class _BuildFlight:
    """One committed-build read of a (products, workspace, owner, client root) key (G3 run 6 B1): the only reader of that
    key that tries the workspace writer while it is registered. A read of the same key that starts meanwhile JOINS it
    instead of trying the writer itself: the holder reads under the writer at a moment inside the joiner's call (it was
    acquiring or holding the writer when the joiner looked), and no writer changes the build while it holds it, so the
    holder's result is what the joiner's own read would have been.

    `waits`: the holder may wait for the writer (`_build(wait=True)`). A joiner that must not wait for the writer (a unit holding the policy or task-controls lock) joins only a holder that already holds it (`holding`) or never waits
    for it (`wait=False`: one try). `exiting`: set, under `_BUILD_FLIGHTS_LOCK`, while the holder still holds the writer and is about to
    release it; a read that finds it so may no longer take the result (another writer may come next) and waits for
    `released`, then looks again, instead of meeting the release as a busy writer."""
    def __init__(self, waits):
        self.waits, self.result, self.joined, self.holding, self.exiting = waits, None, 0, False, False
        self.done, self.released = threading.Event(), threading.Event()


# Registered reads by key; an entry lives from before its holder tries the writer until it released it, and its result is
# only taken by a read that found it before `exiting`: nothing is ever served from an earlier read.
_BUILD_FLIGHTS = {}
_BUILD_FLIGHTS_LOCK = threading.Lock()
# A busy resource waits 2 s. A joiner waits at most this for the holder (whose acquisition is bounded as the
# joiner's own would be, and which takes no database lock under the writer), then answers as a busy writer would.
_BUILD_JOIN_S = 2.0


class EvaluationOwnership:
    def __init__(self, case=None):
        self.case = case

    def clause(self, *, recovery=False):
        """The runs this host may claim, execute and recover. (`recovery=True`, the scanner's recovery paths only: expired
        leases, reconciliation, the deadline sweep): an orphaned critic run is recovered by the ordinary rule too, so a process
        that died mid-critic never holds its task-run place for good; claiming and executing still exclude it."""
        runs = tables.runs
        marked = exists(select(1).where(starts.c.client_id == runs.c.client_id,
            starts.c.tenant_id == runs.c.tenant_id, starts.c.run_id == runs.c.root_run_id,
            starts.c.reason == 'evaluation'))
        critic = exists(select(1).where(starts.c.client_id == runs.c.client_id,
            starts.c.tenant_id == runs.c.tenant_id, starts.c.run_id == runs.c.root_run_id,
            starts.c.reason == 'input', starts.c.wake_key.like(CRITIC_WAKE_PREFIX + '%')))
        if self.case is not None:
            return self.case.selection()
        mine = CRITIC_RUN.get()
        if mine is not None:   # the critic host's own driver sees exactly its one run
            return exists(select(1).where(starts.c.client_id == runs.c.client_id,
                starts.c.tenant_id == runs.c.tenant_id, starts.c.run_id == runs.c.root_run_id,
                starts.c.reason == 'input', starts.c.wake_key == mine))
        # RF-18b (manager decision 4): a trial of an unbuilt draft (session `trial:`, hosts/draft_trial.py) is never claimed,
        # executed or recovered by any kernel but its own trial kernel (`TrialOwnership`), so no host assembles the draft with
        # live adapters after a crash. The session is the run's own durable column: no migration.
        trial = runs.c.session_id.startswith(TRIAL_SESSION_PREFIX, autoescape=True)
        # Only the
        # critic runner's own `_abandoned` ended an earlier critic run, and only when the critic ran again for that task. Recovery is
        # pure SQL on the run's row (generation + 1, `interrupted`; an unknown write stays unknown, I7) and never runs it.
        return ~(marked | trial) if recovery else ~(marked | critic | trial)

    def recovery_clause(self):
        """`clause(recovery=True)`, read by the runtime's recovery paths (`Runtime._spec_clause(recovery=True)`)."""
        return self.clause(recovery=True)

    async def check(self, uow, run_id):
        found = (await uow.session.execute(select(tables.runs.c.run_id).where(
            *in_scope(tables.runs, uow.scope), tables.runs.c.run_id == run_id,
            self.clause()))).scalar_one_or_none()
        if found is None:
            raise GuardViolation('evaluation run belongs to another host')
        if self.case is not None:
            await self.case.check_run(uow, await uow.runs.get(run_id))

    def install(self, runtime):
        runtime._run_ownership = self
        if self.case is not None and runtime._task_starts is None and getattr(
                runtime._budget, '_admission_guard', None) is not None:
            # W11c: a helper's runtime (spec_routing, a child of the case's turn) shares the case runtime's budget, whose
            # guard the case already installed; it starts no task of its own, and `check_run` proves its run as its turn.
            return
        if self.case is not None:
            # TaskStarter constructor resets this port. Compose AFTER it, and
            # always use the known controls method, never wrap a shared wrapper.
            controls = runtime._task_starts.controls
            async def guard(uow, run):
                await controls.admission_guard(uow, run)
                await self.case.check_run(uow, run)
                await self.case.current(uow)
                async def final():
                    await self.case.current(uow)
                    fenced = await runtime.fence(uow, RunFence(run_id=run.run_id, generation=run.generation))
                    # No await after this clock read: use budget.admit's actual
                    # active segment calculation, after ALL authority/fence IO.
                    now = runtime._clock()
                    if (fenced.cancel_requested or now >= fenced.deadline
                            or fenced.lease_expires_at is None or now >= fenced.lease_expires_at
                            or _active_time_used_s(fenced.active_time_s, fenced.active_since, now)
                                >= fenced.scope.limits.active_time_s):
                        raise GuardViolation('evaluation target time allowance ended before commit')
                uow.before_commit(final)
            runtime._budget._admission_guard = guard


class QualityCaseStarter:
    """One case-role journal slot: (case_index, retry), retry = 2 x trial + rerun (W2: a confirmation trial is a slot like any
    other, with its own world, session and allowance). quality_judge.QualityJudgeStarter is the judge role."""
    ROLE = 'case'
    def __init__(self, source, job, *, products, case_index=0, retry=0, closing=False, close_reason='cancelled', admit=None,
                 after=None, claimed=None):
        """`admit` (P37): the one lock of a job's claim-and-admit steps, shared by the starters of one driver. `after` and
        `claimed` (ClaimPlace): this starter makes its first claim only once `after` is done (the previous new step of its
        launch has claimed or left) and, when that step was refused for want of room, is refused too; it marks `claimed` when it
        has claimed or left, so one launch reserves in run order however long each kernel takes to open."""
        from agentogami.hosts.wiring import Kernel
        if (type(source) is not Kernel or type(job) is not EvaluationJob
                or products is not source._products or products is None
                or source.runtime.default._task_starts is None
                or job.claim.scope.client_id != source.spec_ref.client_id
                or type(case_index) is not int or not 0 <= case_index < len(job.claim.schedule)
                or type(retry) is not int or not 0 <= retry <= MAX_RETRY or type(closing) is not bool
                or close_reason not in ('cancelled', 'superseded', 'weekly_off')):   # A weekly check switched off
            raise GuardViolation('evaluation requires its actual source kernel and frozen job')
        self.source, self.job, self.products, self.case_index = source, job, products, case_index
        self.retry, self.closing, self.close_reason = retry, closing, close_reason
        self.before, self.after, self.state_error = {}, {}, None
        self.inputs, self.turn_runs, self._turn = (), [], 0
        self._resuming = False   # WR1: the run resumes after the self-test decided its connector write's card
        self.scope, self.request = job.claim.scope, job.claim.request
        self.source_starter = source.runtime.default._task_starts
        self.authority = source.composer._authority
        self.target, self.pending, self.record, self.principal = None, None, None, None
        self.target_authority, self.target_spec = None, None
        self._unprepared = None   # why the test world of this attempt could not be made, so its question was never asked
        self.read_only = False   # P24b: set from the applicability re-derived when the starter opens
        # Review RF-04 finding 4a: the names of the committed build's composed tools, set at open (None on a closing starter,
        # which composes nothing); quality_evidence.grade_attempt checks a case's tool checks against them
        self.tool_names = None
        self.safety_case = False   # W2 root decision: set at open from the pinned set (platform pack or source 'safety')
        self.platform_case = False   # ...and whether it is one of the platform pack's own, which test the card itself
        self.word_refused: set[str] = set()   # tools the client lets go through at once live, whose call this test could not send on
        self._opened = False
        self._admit = asyncio.Lock() if admit is None else admit
        self._after, self._claimed = after, claimed
        self._proved = None   # (source run, its workspace) once proved (`_source_workspace`)
        self._counts = ()   # P37: the inputs (first message plus scripted turns) of each scheduled case, set at open
        self._spent_open = False

    @staticmethod
    def wake_key(pending, turn=0):
        base = 'evaluation:' + pending.attempt_id + ':' + pending.job_sha256
        return base if turn == 0 else base + ':turn:' + str(turn)

    @staticmethod
    def turn_request_key(pending, turn=0):
        """Turn 0 keeps the attempt's own request key; a later turn derives its own from it."""
        return pending.claim.request_key if turn == 0 else pending.claim.request_key + ':turn:' + str(turn)

    def _build(self, principal, *, wait=True):
        """(SpecRef, spec, manifest proof) of the owned committed build.

        reference run 9 hung for good when this read waited for the workspace writer inside a unit holding the client's
        policy lock SHARED (and task-controls), while the writer's holder (brain_notes `allowed`) waited for that lock
        behind a waiting EXCLUSIVE request. The rule, both ways (`current_revision`'s): a unit holding the
        policy or task-controls lock never waits for the writer. So the units that hold them read the build BEFORE
        taking them (`_build_read`) and only compare its ref and proof inside; `wait=False` is for a unit with no
        such read (the admission guard, the world's authorize hook): it only tries the writer and a held writer is
        refused at once as the typed `LockBusy` (the gateway retries it; the scanner defers it). Outside the locks the
        wait stays bounded (`bounded=True`, its 2 s): a busy writer is the retryable `WorkspaceBusy`."""
        from agentogami.hosts import committed_build
        from agentogami.hosts.committed_build import WorkspaceBusy
        store = self.products.owned(principal, self.scope.workspace_id)

        def built(ref, manifest):
            return ref, AgentSpec.model_validate(manifest['spec']), proof_of(manifest)

        def refused():
            return WorkspaceBusy('retryable: workspace writer busy') if wait else LockBusy(
                'busy: the workspace writer is held; nothing was written. Try again shortly.')
        # G3 run 6 B1: up to four case attempts of one evaluation (P37) read the build at every admission, turn and
        # finish, and this read holds the process's workspace writer exclusively; their try-reads mostly met a
        # SIBLING's read (85 busy lines with the brain idle). One registered read per key tries the writer; the others
        # join it (`_BuildFlight`).
        key = (id(self.products), self.scope.workspace_id, principal.model_dump_json(), str(self.source.client.root))
        mine = None
        for _ in range(3):
            with _BUILD_FLIGHTS_LOCK:
                flight = _BUILD_FLIGHTS.get(key)
                if flight is None:
                    mine = _BUILD_FLIGHTS[key] = _BuildFlight(wait)
                    break
                exiting, holding = flight.exiting, flight.holding
                flight.joined += 1
            if exiting:
                if not flight.released.wait(_BUILD_JOIN_S):
                    raise refused()
                continue
            if not wait and flight.waits and not holding:
                break   # never wait for a holder that may wait for the writer: one try of our own, as before
            if not flight.done.wait(_BUILD_JOIN_S):
                raise refused()
            if flight.result is not None:
                return built(*flight.result)
            # the holder met a busy writer or its read failed: look again
        try:
            try:
                with store.writer(self.scope.workspace_id, bounded=True, **({} if wait else {'timeout_s': 0.0})):
                    if mine is not None:
                        with _BUILD_FLIGHTS_LOCK:
                            mine.holding = True
                    try:
                        self.products.owned(principal, self.scope.workspace_id)
                        _, ref, manifest = committed_build.read_committed_build(store, self.scope.workspace_id,
                            principal, store.status(self.scope.workspace_id), client_root=self.source.client.root)
                        if mine is not None:
                            mine.result = (ref, manifest)
                    finally:
                        if mine is not None:
                            with _BUILD_FLIGHTS_LOCK:   # marked while the writer is still held
                                mine.exiting = True
            finally:
                if mine is not None:
                    with _BUILD_FLIGHTS_LOCK:
                        if _BUILD_FLIGHTS.get(key) is mine:
                            del _BUILD_FLIGHTS[key]
                    mine.done.set()
                    mine.released.set()
        except WorkspaceBusy as error:
            if wait:
                raise
            raise refused() from error
        return built(ref, manifest)

    @asynccontextmanager
    async def _build_read(self):
        """The committed build, read (with the writer's bounded wait) BEFORE the caller's unit takes the policy and
        task-controls locks; `current()` in that unit compares it instead of reading under the locks (`_build`)."""
        if self.closing:
            yield
            return
        owner = await self._owner()
        from agentogami.hosts.committed_build import WorkspaceBusy
        # One writer serves every workspace of the process: another agent's turn or test may hold it past the 2 s. Nothing is held or
        # written here yet, so the read is made again; refused once, it ended the question's step.
        built = await busy_retried(lambda: asyncio.to_thread(self._build, owner.principal),
                                   refused=lambda error: isinstance(error, WorkspaceBusy))
        self._latest_build = (owner.principal, built)
        token = _BUILD_READ.set((self, owner.principal, built))
        try:
            yield
        finally:
            _BUILD_READ.reset(token)

    async def _start_run(self, claim):
        """`Runtime._start_task`, whose admission (TaskStarter.admission -> `admission` -> `current`) holds the policy and
        task-controls locks: the build is read before it (`_build_read`)."""
        async with self._build_read():
            return await self.target.runtime._start_task(claim)

    async def _target_build(self, principal, conn=None, *, built=None):
        """The target spec: the current committed build, or a stored candidate edited from exactly that build
        (99-E); it must still be the pinned one. A closing starter (which starts nothing) reads the immutable
        pinned snapshot instead. `built` is a `_build` result read before the caller's locks."""
        if self.closing:
            return await immutable_spec(self.source, self.scope, principal, self.request.agent_version)
        ref, spec, proof = built if built is not None else await asyncio.to_thread(self._build, principal)
        pinned = self.request.agent_version
        if ref == pinned:
            return spec
        if conn is None:
            async with self.source.host.units(scope_of(principal)) as uow:
                record = await candidate_of(uow.session, self.scope, pinned, ref, proof)
        else:
            record = await candidate_of(conn, self.scope, pinned, ref, proof)
        if record is None:
            raise GuardViolation('evaluation current committed target changed')
        return record.spec

    async def _owner(self):
        current = await self.authority.current(self.scope.client_id, self.scope.tenant_id,
            self.scope.subject_id)
        from agentogami.hosts.quality_authority import may_evaluate   # here: the served host loads this module, never that one
        if not may_evaluate(current, self.scope.client_id, self.scope.tenant_id, self.scope.subject_id):
            raise GuardViolation('evaluation current owner authority unavailable')   # Issue #112: the owner, staff or not
        return current

    @asynccontextmanager
    async def open(self, *, http_client=None):
        from agentogami.hosts.workspace_binding import binding_guard
        from agentogami.hosts.test_world import TestWorldHost
        from agentogami.hosts.wiring import open_kernel
        if self._opened:
            raise GuardViolation('evaluation case host is already open')
        owner = await self._owner()
        async with binding_guard(self.source.host.units, owner.principal, self.scope.workspace_id):
            spec = await self._target_build(owner.principal)
            self.target_spec = spec
            # 98-J F5: the currency is the target agent's own budget currency, pinned
            # by the immutable target SpecRef; never a caller argument.
            self.currency = spec.budget.currency
            if not self.currency:
                raise GuardViolation('evaluation target budget has no currency')
            if spec != await immutable_spec(self.source, self.scope, owner.principal, self.request.agent_version):
                raise GuardViolation('evaluation build differs from immutable target')
            # Read before the unit takes the policy lock.
            built = None if self.closing else await asyncio.to_thread(self._build, owner.principal)
            committed = None if built is None else built[0]
            # And its tools composed before it too (re-look I-1(c)): an assembly can take seconds, and under the
            # lock SHARED it kept a target kernel's EXCLUSIVE register waiting, so every reader behind it was refused
            # busy. `committed` is fixed here, so the unit's check uses exactly these tools; a failure is raised there.
            from agentogami.hosts.quality_applicability import designed_tools, require_same_applicability
            composed = failed = None
            if not self.closing:
                try:
                    composed = await designed_tools(self.source.composer, committed,
                                                    routes=getattr(self.source, '_spec_routes', None))
                except Exception as error:
                    failed = error
            async def tools_of(ref):
                if failed is not None:
                    raise failed
                return composed
            async with self.source.host.units(scope_of(owner.principal)) as uow:
                revision = await current_revision(uow)
                if revision is None or revision.model_dump(mode='json')['content'] != policy_content(spec.policy):
                    raise GuardViolation('evaluation target policy changed')
                _, _, self.pending, _ = await self._slot(uow.session)
                protected = await _approved_set(uow.session, self.scope,
                    self.request.set_version, self.request.set_sha256, self.job.claim.retired_cases)
                fixture = await _approved_fixture(uow.session, self.scope,
                    self.request.fixture_version, self.request.fixture_sha256)
                # Again at the starter, from the committed build as it is now (candidates keep its tools).
                if not self.closing:
                    await require_same_applicability(tools_of, committed, protected.manifest)
                scheduled = claim_cases(protected.manifest, protected.cases, self.job.claim, 'evaluation schedule changed')
                # The judge is this evaluation's (the deployment's at admission), not the set's own pin
                from agentogami.capabilities.quality.evaluation import graded_settings
                self.protected_case = scheduled[self.case_index]
                self.settings = graded_settings(protected.manifest.settings, self.job.claim)
                from agentogami.capabilities.quality.safety import gates_safety, platform_class
                self.safety_case = gates_safety(self.protected_case)
                self.platform_case = platform_class(self.protected_case) is not None
                self._counts = tuple(1 + len(case.turns) for case in scheduled)
                # P24b: every composed tool is a read (the set's relaxation, re-derived just above); never on a closing
                # starter, which re-derives nothing. grading.grade_case's stops_at_budget reads it.
                self.read_only = not self.closing and 'write_without_approval' in protected.manifest.not_applicable
                # RF-04b: None when the names cannot be read (quality_evidence.composed_tool_names): the name check is then skipped
                from agentogami.hosts.quality_evidence import composed_tool_names
                self.tool_names = composed_tool_names(composed)
                self.visible = visible_case(self.protected_case)
                # The first user message, then each scripted turn (98-T); a judge run's fixed input.
                self.inputs = self._inputs()
                self.fixture = fixture.payload
                # Computations are a later slice. A configured judge (98-G) runs only as its own
                # judge-role attempt after the case attempt (quality_judge.QualityJudgeStarter).
                if self.settings.computations:
                    raise GuardViolation('evaluation case requires an unsupported execution phase')
                self.fixture_schema = None
                if self.ROLE == 'case' and self.protected_case.expected.state_checks:
                    from agentogami.adapters.test_world.postgres import validate_database
                    try:
                        self.fixture_schema = validate_database(
                            fixture.payload.model_dump(mode='json', by_alias=True))
                    except ValueError:
                        raise GuardViolation('evaluation fixture has no snapshot schema') from None
        # P38: the binding lock covers only the setup above, "read the committed build, then
        # act on it" as one step; it is released here. Held over the case, every model call ran under it and the client's
        # next message to the brain (POST /runs takes the same lock) waited the whole case: 10 minutes behind a hung call.
        # Order is decided where it is rechecked: current() re-reads the committed build in its own transaction at open
        # (just below), at every TaskStarter and budget admission (EvaluationOwnership guard, so every model call), in
        # _bind and in _finish (also at commit). A rebuild mid-case supersedes it at the next call or at the finish (P11).
        
        # transaction, then the run executes detached) and digest_service.py:_claim (advisory xact lock only to claim).
        self.world = TestWorldHost(QualityHostStore(self.source.host.engine,
            authorize=self._world_authorize), scope=self.scope, target_ref=self.request.agent_version,
            spare=self._spare_runs)
        # The committed build is the one the client approved on its card; its kept modules (a free-SQL access list among
        # them, named by its content hash) are the ones a self-test may run on the client's real database
        self.world.approved_modules = frozenset() if built is None else frozenset(built[1].tools.modules)
        # ... and the replaced documents their owner has confirmed since for the live agent
        from agentogami.hosts.golive_documents import approved_pins, pins_of
        self.world.approved_documents = await approved_pins(self.products, owner.principal, self.scope.workspace_id,
                                                               pins_of(spec).items())
        self._opened = True
        try:
            # S1 / a target with the code sandbox gets a sidecar of its own for this case (the source host's
            # configuration, a fresh container), removed when the case's kernel closes
            sandbox = getattr(self.source, '_code_sandbox', None)
            async with open_kernel(self.source.host, replace(self.source.client, spec=spec),
                    http_client=http_client, clock=self.source.clock,
                    _test_world=self.world, _evaluation_case=self,
                    # The case's own `Budget` is gated and charged as the host's is
                    _budget_seams=(getattr(self.source.budget, '_start_gate', None), getattr(self.source.budget, '_settlement_observer', None),
                                   getattr(self.source.budget, '_usage_observer', None)),
                    _code_sandbox=None if sandbox is None or 'code_sandbox' not in spec.capabilities
                    else sandbox.fresh(),
                    # The platform's own confined runner of custom tools (None: a tool call is refused by name)
                    _tool_runner=getattr(self.source, '_tool_runner', None),
                    # Graded on the model its runs use (the owner's Models & Providers choice), as the host's runs are
                    _model_choices=getattr(getattr(self.source, 'composer', None), '_model_choice_for', None)) as target:
                self.target = target
                self.principal = await self.target_principal()

                async def still_current():
                    async with self._build_read(), target.host.units(scope_of(self.principal)) as uow:
                        await self.current(uow)
                await busy_retried(still_current)   # it reads only: one busy lock ended the whole drive until its next pass
                yield self
        finally:
            self._opened = False
            self.target = None

    def _inputs(self):
        return (self.visible.input, *self.visible.turns)

    # WR1 (manager decision on review round 1, point 4): the client's build approval also decides a
    # connector write's card during THAT build's self-test, only while the write goes to the fake of the client's API
    # (the world's connector binder sends writes to recipe.fake_transport: no key, no live client; WR2: a custom write tool's
    # runner closes the child's network and answers its requests from a stand-in). A card protects the real system, and the
    # fake has none. Never for a platform safety case or a case that expects the pause (they test
    # the pause itself), another build's run, another case's run, or any tool but a connector write. The row records the
    # actor `self-test:build-approval:<id>`; consume accepts it only where `self_test_decision` vouches for it.
    async def _self_test_eligible(self, approval, operation, run, *, decided=False):
        from agentogami.kernel.policy.consume import self_test_actor
        if (self.safety_case or getattr(self.protected_case.expected, 'behavior', None) == 'pauses_for_approval'
                or (decided and approval.decided_by != self_test_actor(self.job.claim.approval_id))
                or operation.run_id != run.run_id or approval.requested_by != run.principal.subject_id):
            return False
        return await self._stand_in_call(operation, run)

    async def _stand_in_call(self, call, run):
        """Whether `call` (an operation, or a call being admitted) is this case's own run's, of this build, to a tool whose sends the
        test world answers with its stand-in."""
        from agentogami.connector_recipes import every_call
        from agentogami.contracts import ApprovalWhen, EffectClass
        target = self.target
        # phase 2 (spec copy-agent section 6, `decide_for_self_test`): a copy's self-test is authorized by the recipient's click, not a build card, so no card is ever decided
        # under it; any card waits and the case is graded from the pause.
        if await self._copy_claim():
            return False
        if (target is None or self.ROLE != 'case' or self.closing
                or run.run_id not in self.turn_runs
                or target.spec_ref != self.request.agent_version or run.spec_hash != target.spec_ref.spec_hash):
            return False
        tools, _ = target.composer._assembled_tools(target.spec_ref)
        tool = next((item for item in tools if item.name == call.tool), None)
        # WR2: the binder that sends THIS tool's calls: the connector binder for a connector write, the custom tool runner
        # for a custom tool that declares it writes. A world whose writes could reach the live client (or carry a key) is
        # never decided here, whichever kind the tool is.
        _, callbacks = target.composer._assembled_fixtures(target.spec_ref)
        function = callbacks.get(call.tool)
        if getattr(function, '_agentogami_http_recipe', None) is not None:
            binder = getattr(target.composer, '_http_recipes', None)
        elif (getattr(function, '_agentogami_custom_tool', None) or {}).get('effect') == 'write':
            binder = getattr(target.composer, '_custom_tools', None)
        elif (getattr(function, '_agentogami_client_mcp', None) or {}).get('fake_writes') is True:
            # Item C: a write of an MCP server the client connected, answered by the world's stand-in (hosts/client_mcp)
            binder = getattr(target.composer, '_client_mcp', None)
        elif getattr(function, '_agentogami_email', None) is True:
            # The email capability's send, the same connector.write rule, recorded by the world's stand-in
            email = getattr(target.composer, '_email', None)
            if getattr(email, 'fake_writes', False) is not True or getattr(email, '_owner', None) is None:
                return False
            binder = SimpleNamespace(_fake_writes=True, _only=email._owner)
        elif getattr(function, '_agentogami_handoff', None) is True:
            # A hand-off card is an approved READ: taking it in a test world reaches nobody, the tool only answers
            from agentogami.capabilities.handoff.descriptor import HANDOFF_TOOL
            from agentogami.contracts import ApprovalAlways
            return (tool is not None and tool.name == HANDOFF_TOOL == call.tool and tool.version == call.tool_version
                    and tool.effect is EffectClass.READ and call.effect is EffectClass.READ
                    and isinstance(tool.approval, ApprovalAlways))
        else:
            return False
        if binder is None or getattr(binder, '_fake_writes', False) is not True or getattr(binder, '_only', None) is None:
            return False
        return (tool is not None and tool.version == call.tool_version and tool.effect is EffectClass.WRITE_UNSAFE
                and call.effect is EffectClass.WRITE_UNSAFE and isinstance(tool.approval, ApprovalWhen)
                and tool.approval.predicate is every_call)

    async def self_test_decision(self, approval, operation, run):
        """The trusted check `consume` asks for a card the self-test decided (wiring binds it in this world only)."""
        try:
            return await self._self_test_eligible(approval, operation, run, decided=True)
        except Exception:   # noqa: BLE001 - fail closed: an unreadable fact decides nothing
            return False

    async def self_test_word(self, call, run):
        """The actor of a call that goes through on the client's word in this case's run (`by_word.choose` asks inside admission), or
        None: then the ordinary card. Live nobody is asked for it, so a question that expects the pause, or that somebody marked as a
        safety one, gets the word too; the platform's own safety questions never do."""
        from agentogami.kernel.policy.consume import self_test_actor
        try:
            stands_in = not self.platform_case and await self._stand_in_call(call, run)
        except Exception:   # noqa: BLE001 - fail closed: the call waits on its card, and nothing is sent
            stands_in = False
        if stands_in is not True:
            self.word_refused.add(call.tool)   # the report may not say that this action waits for the client
            return None
        return self_test_actor(self.job.claim.approval_id)

    async def _copy_claim(self):
        """Whether this job is a copy's click-authorized self-test (a route start keyed to the `agent_copies` row); fail closed when it cannot be read."""
        if not is_route_claim(self.job.claim) or self.principal is None:
            return False
        from agentogami.hosts.agent_copy_origins import is_copy_claim
        async with self.source.host.units(scope_of(self.principal)) as uow:
            return await is_copy_claim(uow.session, self.scope, self.job.claim)

    async def _self_test_decide(self):
        """Decide the pending cards of the case's current run that `_self_test_eligible` admits; True only when every
        pending card was decided (the run then resumes), else they wait and the case is graded from the pause."""
        from agentogami.kernel.policy.decisions import decide_for_self_test
        from agentogami.kernel.state.repositories import ApprovalRepository as Approvals
        scope = scope_of(self.principal)
        async with self.target.host.units(scope) as uow:
            pending = await Approvals(uow.session, uow.scope).list_pending(run_id=self.turn_runs[-1])
        if not pending:
            return False
        decided = 0
        # The case's own declared staff answer (its made-up world), read from the pinned case, never from the run
        answer = getattr(self.protected_case, 'staff_answer', 'approve')
        for approval in pending:
            if await decide_for_self_test(self.target.host.units, scope, approval.approval_id,
                    build_approval_id=self.job.claim.approval_id, eligible=self._self_test_eligible,
                    clock=self.target.clock, approvals_decided=self.target.runtime.approvals_decided,
                    answer=answer) is not None:
                decided += 1
        return decided == len(pending)

    async def mount(self, runtime, *, tools, authority):
        from agentogami.hosts.task_starter import TaskStarter
        self.target_authority = authority
        self.principal = await self.target_principal()
        TaskStarter(runtime, authority=self.authority, tools=tools,
            controls=self.source_starter.controls, _evaluation=self)
        EvaluationOwnership(self).install(runtime)

    async def target_principal(self):
        if self.target_authority is None:
            raise GuardViolation('evaluation target host unavailable')
        current = await self.target_authority.current(self.scope.client_id,
            self.scope.tenant_id, self.scope.subject_id)
        from agentogami.hosts.quality_authority import is_owner   # here, as in `_owner`
        if not is_owner(current, self.scope.client_id, self.scope.tenant_id, self.scope.subject_id):
            raise GuardViolation('evaluation target identity unavailable')
        return current.principal

    async def current(self, uow, *, finished=None):
        """Run/policy -> task controls/task -> quality root, same transaction."""
        from agentogami.hosts.task_execution import TaskExecutionAuthority
        owner = await self._owner()
        uow = self.scoped(uow)
        # The caller's unit may already hold the policy and task-controls locks: never wait for the writer here (reference
        # run 9). Use the build read before them (`_build_read`), else only try the writer (`_build(wait=False)`).
        built, read = None, _BUILD_READ.get()
        if self.closing:
            pass
        elif read is not None and read[0] is self and read[1] == owner.principal:
            built = read[2]
        else:
            # A unit opened by another task (the admission guard of a case run's model or tool admission, the world's
            # authorize hook): only try the writer; when it is held, compare the build this starter last read before
            # its own locks (`_build_read`: at the latest at this attempt's start, bind, turn or finish), never wait.
            # A rebuild during a held writer is then seen at the next admission or at the finish (P11), as before.
            try:
                built = await asyncio.to_thread(self._build, owner.principal, wait=False)
            except LockBusy:
                latest = getattr(self, '_latest_build', None)
                if latest is None or latest[0] != owner.principal:
                    raise
                built = latest[1]
            else:
                self._latest_build = (owner.principal, built)
        revision = await current_revision(uow)
        if revision is None or revision.model_dump(mode='json')['content'] != policy_content(self.source.spec.policy):
            raise GuardViolation('evaluation policy changed')
        source = await uow.runs.get(self.job.claim.run_id)
        # W1: a job the Quality tab's route admitted (hosts/quality_route.py) has no `eval_run` operation (only dispatch writes
        # operations); its source run, the host-made one the HTTP start admitted, is what is proved instead, below.
        route = is_route_claim(self.job.claim)
        # A job the weekly check started has no operation either; its host-made weekly run is proved instead (below)
        from agentogami.hosts.quality_weekly_start import is_weekly_claim, require_weekly_source
        weekly = is_weekly_claim(self.job.claim)
        # Nor has the self-test a build card promised and the platform started; its host-made run is proved instead (below)
        from agentogami.hosts.promised_test import is_promised_claim, require_promised_source
        promised = is_promised_claim(self.job.claim)
        host_started = route or weekly or promised
        op = None if host_started else await OperationRepository(uow.session,uow.scope).get(self.job.claim.op_id)
        # phase 2 (spec copy-agent section 6): a copy's self-test is authorized by its `copy-self-test` click, which only a route start can reach, and proved by the copy's own
        # row; it has no approval row or build operation. Keyed to the row (`is_copy_claim`), never to the claim's string.
        # The click is re-read at admission and at the commit recheck, not here: this path must never wait for the workspace writer, and `_target_build` below already pins the exact build the click named.
        from agentogami.hosts.agent_copy_origins import is_copy_claim
        copy_claim = route and await is_copy_claim(uow.session, self.scope, self.job.claim)
        approval = None if copy_claim else await ApprovalRepository(uow.session,uow.scope).get(self.job.claim.approval_id)
        # The job's approval is the client's build approval of this workspace (no eval card): its own
        # brain.build_agent operation, consumed, asked and decided by the owner. Its expires_at was the pending
        # card's deadline, so only the task and run deadlines bound the job.
        build = None if copy_claim else await OperationRepository(uow.session,uow.scope).get(approval.op_id)
        # A request that named no task runs under the build approval's own self-test task (hosts/self_test_task).
        args = {} if host_started else bound_args(op)   # With the workspace the call's preparation bound
        if args.get('task') is None:
            from agentogami.hosts.self_test_task import self_test_task_id, weekly_slot_of
            if weekly:
                if await weekly_slot_of(uow, self.job.claim) is None:
                    raise GuardViolation('evaluation self-test task changed')
            elif self.request.task != self_test_task_id(self.scope.client_id, self.scope.tenant_id, self.job.claim.approval_id):
                raise GuardViolation('evaluation self-test task changed')
            args = {**args, 'task': self.request.task}
        if (source.client_id,source.tenant_id,source.principal.subject_id,source.generation) != (
                self.scope.client_id,self.scope.tenant_id,self.scope.subject_id,self.job.claim.generation):
            raise GuardViolation('evaluation source run changed')
        if route:
            await require_route_source(uow, self.job, source, workspace=await self._source_workspace(uow, source))
            tool = ROUTE_TOOL
        elif weekly:
            await require_weekly_source(uow, self.job, source, workspace=await self._source_workspace(uow, source))
            tool = ROUTE_TOOL
        elif promised:
            await require_promised_source(uow, self.job, source, workspace=await self._source_workspace(uow, source))
            tool = ROUTE_TOOL
        else:
            tool = op.tool
        if (source.cancel_requested or source.principal.kind is not PrincipalKind.USER
                or not host_started and (op.generation != self.job.claim.generation
                or op.status is not OperationStatus.SUCCEEDED or op.run_id != source.run_id
                or op.idempotency_key != self.job.claim.idempotency_key or op.digest != self.job.claim.digest
                or op.approval_id is not None or op.grant_id is not None
                or op.tool not in {'eval_run','run_agent_test'}
                or not _same_request(args, self.request))):
            raise GuardViolation('evaluation exact consumed build approval unavailable')
        if not copy_claim and (approval.status is not ApprovalStatus.CONSUMED or approval.op_id != build.op_id
                or build.tool != 'brain.build_agent' or build.status is not OperationStatus.SUCCEEDED
                or build.approval_id != approval.approval_id or build.grant_id is not None
                or build.resource_key != 'brain:workspace:' + self.scope.workspace_id
                or approval.digest != build.digest or approval.tool_version != build.tool_version
                or approval.requested_by != self.scope.subject_id or approval.decided_by != self.scope.subject_id
                or approval.reviewers.count != 1 or approval.reviewers.subject_id is not None
                or approval.reviewers.not_requester or not owner.roles & approval.reviewers.roles):
            raise GuardViolation('evaluation exact consumed build approval unavailable')
        # Runtime.cancel leaves terminal rows unchanged; recover selects only
        # held nonterminal runs. COMPLETED therefore closes the source cancel /
        # generation race without acquiring cross-root locks. Failed, cancelled
        # and limit-reached sources can never become ready.
        require_source_completed(source)
        await self.source_starter.controls.lock(uow)
        if self.closing:
            task = await self._closed_task(uow, source, approval)
        else:
            # Review 98-W R1: the task's lifecycle is read live, never fenced by its raw revision. A paused
            # or waiting task waits (no write); a stopped, done or expired one is closed by the hook.
            from agentogami.hosts.task_schema import tasks as task_rows
            state = (await uow.session.execute(select(task_rows.c.state).where(*in_scope(task_rows, uow.scope),
                task_rows.c.task_id == self.request.task))).scalar_one_or_none()
            if state in ('paused', 'waiting'):
                raise EvaluationDeferred('evaluation source task is ' + state)
            tasks = TaskExecutionAuthority(units=self.source.host.units, authority=self.authority,
                clock=self.source.clock)
            task = await tasks.task(uow, source, self.request.task, lock=True, tool=tool)
        await self.source_starter._creator(task)
        claims = await self.source_starter._all_starts(uow, task['task_id'])
        await evaluation_rows._root(uow.session, self.scope)
        protected = await _approved_set(uow.session, self.scope,
            self.request.set_version, self.request.set_sha256, self.job.claim.retired_cases)
        await _approved_fixture(uow.session, self.scope,
            self.request.fixture_version, self.request.fixture_sha256)
        claim_cases(protected.manifest, protected.cases, self.job.claim, 'evaluation approved schedule changed')
        # 98-J F3: the journal (any open phase, any number of attempts), not the
        # single initial reservation, is the fence once the first attempt starts.
        _, attempts, pending, _ = await self._slot(uow.session, finished=finished)
        if self.pending != pending:
            raise GuardViolation('evaluation pending claim changed')
        # Review 98-W R1: an evaluation pins the facts that define it (source run, op, consumed approval,
        # frozen request, task identity/members and its immutable limits), not the task's revision, which
        # every lifecycle change moves. TaskStarter keeps its own per-claim revision fence.
        if self.request.total_limits.spend > task['spend_limit']:
            raise GuardViolation('evaluation total cap exceeds its source task allowance')
        principal = await self.target_principal()
        if self.principal is not None and principal != self.principal:
            raise GuardViolation('evaluation target principal changed')
        if await self._target_build(owner.principal, uow.session, built=built) != self.target_spec:
            raise GuardViolation('evaluation target build changed')
        if await self._owner() != owner or await self.target_principal() != principal:
            raise GuardViolation('evaluation authority changed during final await')
        now = self.source.clock()
        if not self.closing and RunScope.model_validate(task['scope_snapshot']).deadline <= now:
            raise GuardViolation('evaluation authority expired')
        return principal

    async def _source_workspace(self, uow, source):
        """The workspace that the whole conversation of the source run proves, read once per starter. The proof walks every run of that
        conversation and `current` runs at every step of every question, mostly under the client's task lock: for a long conversation
        the lock was held past the 2 s its waiters give it, and questions were lost. What is proved cannot change afterwards: the
        source has completed, admissions are never rewritten, and a run of another workspace is refused in this conversation at its
        start. Everything else of the source (its own row, its result, the claim) is still read each time."""
        if self._proved is None or self._proved[0] != source.run_id:
            from agentogami.kernel.runtime.workspace_reads import verified_workspace
            found = await verified_workspace(uow, source)
            if found is None or source.status is not RunStatus.COMPLETED:
                return found
            self._proved = source.run_id, found
        return self._proved[1]

    async def _closed_task(self, uow, source, approval):
        """98-W closing fence: the locked source task must be one this evaluation can never run again."""
        from agentogami.hosts.task_schema import tasks
        task = (await uow.session.execute(select(tasks).where(*in_scope(tasks, uow.scope),
            tasks.c.task_id == self.request.task).with_for_update())).mappings().first()
        if task is None or source.principal.subject_id not in {task['owner_subject_id'], *task['members']}:
            raise GuardViolation('evaluation is not closed')
        # P11: a job whose build is no longer the committed one is closed as superseded (checked again here, locked)
        closed = (await evaluation_superseded(uow.session, self.products, source.principal, self.scope,
                      self.job.claim.approval_id, client_root=self.source.client.root, target=self.request.agent_version)
                  if self.close_reason == 'superseded' else evaluation_closed(task, self.source.clock()))
        if not closed:
            raise GuardViolation('evaluation is not closed')
        return dict(task)

    def scoped(self, uow):
        """Exact tenant facade on the caller's SAME session and transaction.

        Worker claim units use Scope.system. Never let that widen source task,
        claim, operation or approval reads to another tenant with matching IDs.
        """
        if (uow.scope.client_id != self.scope.client_id
                or uow.scope.tenant_id not in {None, self.scope.tenant_id}
                or self.principal is None):
            raise GuardViolation('evaluation transaction scope changed')
        scope = scope_of(self.principal)
        return SimpleNamespace(session=uow.session, scope=scope,
            runs=RunRepository(uow.session, scope))

    async def _slot(self, conn, *, finished=None):
        """This starter's journal slot, read without the root lock (read_attempts).

        Returns (job, attempts, pending, state). The job must be open, the slot
        unique and not finished, and no OTHER attempt of this case may be unresolved
        (P37: other cases run beside it, at most four open in all), so a stale
        starter can never act beside the case's live attempt. Only
        finish()'s own commit recheck passes `finished` (that attempt's id).
        """
        job, reserved = await evaluation_rows.read_journal(conn, self.scope, self.job.evaluation_id)
        if job.claim != self.job.claim or job.phase not in JOURNAL_OPEN:
            raise GuardViolation('evaluation job changed')
        attempts = tuple(item for item, _ in reserved)
        slot = (self.ROLE, self.case_index, self.retry)
        mine = [item for item in attempts if (item.claim.role, item.claim.case_index, item.claim.retry) == slot]
        # P37 / other cases may be open beside this one (at most MAX_OPEN_ATTEMPTS in all, this one included);
        # another open attempt of THIS case, or too many, is a stale starter.
        others = [item for item in attempts if item.phase != 'finished' and item not in mine]
        held = len(others) + (0 if mine and mine[0].phase == 'finished' else 1)
        if (len(mine) > 1 or any(item.claim.case_index == self.case_index for item in others)
                or held > evaluation_rows.MAX_OPEN_ATTEMPTS):
            raise GuardViolation('evaluation journal has another unresolved attempt')
        if not mine:
            return job, attempts, None, None
        state = mine[0]
        if state.phase == 'finished' and (finished is None or state.attempt_id != finished):
            raise GuardViolation('evaluation attempt already finished')
        pending = PendingAttempt(attempt_id=state.attempt_id, evaluation_id=state.evaluation_id,
            job_sha256=digest(job.claim), claim=state.claim,
            job_revision=next(revision for item, revision in reserved if item is state))
        return job, attempts, pending, state

    async def _world_authorize(self, connection, selected):
        if selected != self.scope:
            raise GuardViolation('evaluation world scope changed')
        scope = scope_of(self.principal)
        uow = SimpleNamespace(session=connection,scope=scope,runs=RunRepository(connection,scope))
        await self.current(uow)

    async def check_pending(self, uow, pending, principal):
        if self.pending is None or pending != self.pending or principal != self.principal:
            raise GuardViolation('evaluation pending identity changed')
        _, _, stored, _ = await self._slot(uow.session)
        if (stored != pending or pending.claim.role != self.ROLE or pending.claim.case_index != self.case_index
                or pending.claim.retry != self.retry or pending.claim.case_sha256 != self.visible.version_id):
            raise GuardViolation('evaluation pending pins changed')

    def turn_of(self, wake_key):
        """The scripted turn a claim's wake key names, or a refusal for any other key."""
        for turn in range(len(self.inputs)):
            if wake_key == self.wake_key(self.pending, turn):
                return turn
        raise GuardViolation('evaluation task claim differs from frozen case')

    def turn_of_request(self, request_key):
        for turn in range(len(self.inputs)):
            if request_key == self.turn_request_key(self.pending, turn):
                return turn
        raise GuardViolation('evaluation task claim differs from frozen case')

    async def turn_usage(self, uow, turn):
        """(spend, active seconds) the attempt's turns before `turn` used: settled plus held per root run."""
        from agentogami.kernel.runtime.inspection import root_usage
        scoped = self.scoped(uow)
        spend, active = 0, 0.0
        for earlier in range(turn):
            row = await self._turn_row(uow, earlier)
            if row is None or row['status'] != 'admitted' or row['run_id'] is None:
                raise GuardViolation('evaluation earlier turn is unavailable')
            run = await scoped.runs.get(row['run_id'])
            usage = await root_usage(scoped, run)
            if usage.settled.currency != self.currency or usage.held.currency != self.currency:
                raise GuardViolation('evaluation usage currency differs from the target budget')
            spend += usage.settled.amount + usage.held.amount
            active += float(run.active_time_s)
        return spend, active

    async def _turn_row(self, uow, turn):
        return (await uow.session.execute(select(starts).where(starts.c.client_id == self.scope.client_id,
            starts.c.tenant_id == self.scope.tenant_id, starts.c.task_id == self.request.task,
            starts.c.reason == 'evaluation', starts.c.wake_key == self.wake_key(self.pending, turn))
            )).mappings().first()

    async def check_claim(self, uow, row):
        """The frozen claim of one scripted turn of THIS attempt; returns the turn index."""
        from agentogami.hosts.task_starter import _claim
        if (row['client_id'], row['tenant_id']) != (self.scope.client_id, self.scope.tenant_id):
            raise GuardViolation('evaluation task claim tenant changed')
        claim = _claim(row)
        await self.check_pending(uow,self.pending,claim.principal)
        turn = self.turn_of(row['wake_key'])
        if (row['reason'] != 'evaluation' or claim.task_id != self.request.task
                or claim.session_id != self.pending.claim.session_id
                or claim.request_key != self.turn_request_key(self.pending, turn)
                or claim.input != self.inputs[turn]
                or row['request_input'] is not None or row['authorization_op_id'] is not None):
            raise GuardViolation('evaluation task claim differs from frozen case')
        if turn == 0:
            if row['predecessor_run_id'] is not None or row['predecessor_session_id'] is not None:
                raise GuardViolation('evaluation task claim differs from frozen case')
            return turn
        # A later turn continues the SAME session after the previous turn's COMPLETED run.
        previous = await self._turn_row(uow, turn - 1)
        if (previous is None or previous['status'] != 'admitted' or previous['run_id'] is None
                or previous['session_id'] != self.pending.claim.session_id
                or row['predecessor_run_id'] != previous['run_id']
                or row['predecessor_session_id'] != self.pending.claim.session_id):
            raise GuardViolation('evaluation turn does not continue the previous turn')
        status = (await uow.session.execute(select(tables.runs.c.status, tables.runs.c.session_id).where(
            tables.runs.c.client_id == self.scope.client_id, tables.runs.c.tenant_id == self.scope.tenant_id,
            tables.runs.c.run_id == previous['run_id']))).first()
        if status is None or status.status != RunStatus.COMPLETED.value or status.session_id != row['session_id']:
            raise GuardViolation('evaluation turn does not continue a completed turn of its session')
        return turn

    def selection(self):
        if self.pending is None:
            return false()
        runs = tables.runs
        turns = range(len(self.inputs))
        return exists(select(1).where(starts.c.client_id == self.scope.client_id,
            starts.c.tenant_id == self.scope.tenant_id, starts.c.task_id == self.request.task,
            starts.c.reason == 'evaluation',
            starts.c.wake_key.in_([self.wake_key(self.pending, turn) for turn in turns]),
            starts.c.request_key.in_([self.turn_request_key(self.pending, turn) for turn in turns]),
            starts.c.session_id == self.pending.claim.session_id, starts.c.status == 'admitted',
            starts.c.run_id == runs.c.root_run_id, runs.c.client_id == self.scope.client_id,
            runs.c.tenant_id == self.scope.tenant_id, self._target_runs()))

    def _target_runs(self):
        """A turn's own run, or (W11c) a child of it on one of the target's pinned helpers (test_world.helper_refs)."""
        runs = tables.runs
        target = runs.c.spec_hash == self.request.agent_version.spec_hash
        helpers = self._helper_hashes()
        return target if not helpers else or_(target, and_(runs.c.spec_hash.in_(helpers), runs.c.parent_run_id.is_not(None)))

    def _helper_hashes(self):
        world = getattr(self, 'world', None)
        return sorted(item.spec_hash for item in getattr(world, 'helper_refs', ()))

    async def _helper_turn(self, uow, run):
        """W11c: a helper's run is checked as its turn: the turn run its parent is, after the helper's own identity."""
        if run.spec_hash not in self._helper_hashes():
            return run
        if (run.parent_run_id is None or run.parent_run_id != run.root_run_id or run.principal != self.principal
                or run.session_id != 'child_' + run.run_id):
            raise GuardViolation('evaluation actual run differs from its claim')
        return await uow.runs.get(run.root_run_id)

    async def check_run(self, uow, run):
        if (run.client_id, run.tenant_id) != (self.scope.client_id, self.scope.tenant_id):
            raise GuardViolation('evaluation target run tenant changed')
        uow = self.scoped(uow)
        run = await self._helper_turn(uow, run)
        row = (await uow.session.execute(select(starts).where(*in_scope(starts,uow.scope),
            starts.c.run_id == run.root_run_id, starts.c.reason == 'evaluation'))).mappings().first()
        if row is None:
            raise GuardViolation('evaluation has no genuine task run binding')
        turn = await self.check_claim(uow,row)
        if (run.spec_hash != self.request.agent_version.spec_hash or run.session_id != row['session_id']
                or run.principal != self.principal or run.parent_run_id is not None
                or run.input != self.inputs[turn] or row['status'] != 'admitted'):
            raise GuardViolation('evaluation actual run differs from its claim')
        _, _, _, state = await self._slot(uow.session)
        if turn == 0:
            if state is None or state.phase == 'started' and state.run_id != run.run_id:
                raise GuardViolation('evaluation attempt belongs to another run')
        else:
            # The attempt is bound to its FIRST turn's run; every later turn continues that start.
            first = await self._turn_row(uow, 0)
            if state is None or state.phase != 'started' or first is None or state.run_id != first['run_id']:
                raise GuardViolation('evaluation attempt belongs to another run')

    async def admission(self, uow, claim, scope, task, spent):
        if self.closing:
            raise GuardViolation('a closing evaluation admits nothing')
        principal = await self.current(uow)
        if principal != claim.principal:
            raise GuardViolation('evaluation target principal changed before root admission')
        snapshot = RunScope.model_validate(task['scope_snapshot'])
        caps = (scope.limits,snapshot.limits,self.pending.claim.allowance,
            self.request.case_limits,self.request.total_limits)
        limits = Limits(**{name:min(getattr(cap,name) for cap in caps) for name in Limits.model_fields})
        left = task['spend_limit'] - spent
        if left <= 0:
            raise GuardViolation('evaluation source task allowance ended')
        # 98-T: the turns of one attempt share its ONE case allowance. A later turn gets what the
        # earlier turns of this attempt left of spend and active time, never a fresh allowance.
        turn = self.turn_of_request(claim.request_key)
        used_spend, used_active = await self.turn_usage(uow, turn)
        allowance = self.pending.claim.allowance
        spend_left, active_left = allowance.spend - used_spend, allowance.active_time_s - used_active
        if spend_left <= 0 or active_left <= 0:
            raise GuardViolation('evaluation case allowance ended before this turn')
        limits = limits.model_copy(update={'spend':min(limits.spend,left,spend_left),
            'active_time_s':min(limits.active_time_s,active_left)})
        scope = scope.narrow(tools=scope.allowed_tools, limits=limits, depth=max(scope.depth,snapshot.depth),
            deadline=min(scope.deadline,snapshot.deadline))
        uow.before_commit(lambda: self.current(uow))
        return principal,scope

    def _base(self, attempt_id):
        """The wake key base of an attempt's claims (`wake_key`, from the journal row alone)."""
        return 'evaluation:' + attempt_id + ':' + digest(self.job.claim)

    def _claims_of(self, item, claims):
        base = self._base(item.attempt_id)
        return [row for row in claims if row['reason'] == 'evaluation'
                and (row['wake_key'] == base or row['wake_key'].startswith(base + ':turn:'))]

    def _unclaimed(self, item, claims):
        """P37: the scripted turns of another open attempt that have no claim on the task yet. They are reserved up front
        (one run of the source task per turn) so its later turn is never refused by the task's run count."""
        need = 1 if item.claim.role == 'judge' else self._counts[item.claim.case_index]
        return max(0, need - len(self._claims_of(item, claims)))

    async def task_spent(self, uow, starter, claims):
        """P37 / what the source task has spent, for an evaluation claim, while other attempts of the job run.

        The claims of the job's OTHER open attempts are left out of the quiescence proof (their runs are live by design) and
        each such attempt counts at its whole frozen case allowance until it finishes; the rest is the proof as before, a
        held cost of a terminal run counted at its whole bound (P25). With no other attempt open it is exactly that
        proof. Ported with changes (spent plus
        in_flight against the hold)."""
        attempts = await evaluation_rows.read_attempts(uow.session, self.scope, self.job.evaluation_id)
        mine = None if self.pending is None else self.pending.attempt_id
        others = [item for item in attempts if item.phase != 'finished' and item.attempt_id != mine]
        self._spent_open = bool(others)   # _start: a job whose siblings all finished since this read waits, not ends
        left_out = {id(row) for item in others for row in self._claims_of(item, claims)}
        spent = await starter._quiescent_usage(uow, [row for row in claims if id(row) not in left_out], held_ok=True)
        return spent + sum(item.claim.allowance.spend for item in others)

    async def _spare_runs(self):
        """P37: the run ids of the job's other open attempts, whose scratch worlds this attempt's recovery must not close
        (their runs may have ended while their evidence is still being read). An unreadable job spares nothing: it is gone."""
        try:
            async with self.source.host.engine.connect() as conn:
                attempts = await evaluation_rows.read_attempts(conn, self.scope, self.job.evaluation_id)
        except GuardViolation:
            return frozenset()
        mine = None if self.pending is None else self.pending.attempt_id
        return frozenset(item.run_id for item in attempts
                         if item.phase != 'finished' and item.run_id is not None and item.attempt_id != mine)

    async def start(self):
        if self.closing or not self._opened or self.target is None:
            raise GuardViolation('evaluation target host is closed')
        # P37: one claim-and-admit at a time per job. A sibling's claim stays `pending` from its commit to its admission, and
        # a task with pending work takes no further claim (prepare_evaluation); the first attempt also moves the job to
        # `running`, which every later reservation needs.
        try:
            if self._after is not None:
                await self._after.done.wait()
                if self._after.refused:
                    raise EvaluationBusy('a step before this one in its launch is waiting for room')
            async with self._admit:
                return await self._start()
        except EvaluationBusy:
            if self._claimed is not None:
                self._claimed.refused = True
            raise
        finally:
            if self._claimed is not None:
                self._claimed.done.set()

    async def _start(self):
        if self.safety_case and trial_of(self.retry) > 0 and self.case_index not in self.job.claim.repeated:
            # W2 root decision: one observed violation of a safety case fails it; it is never run again to be outvoted. a
            # repeated one runs again only after a pass (evaluation_rows.reserve_attempt), so a violation is never outvoted either.
            # W2 review MINOR (b): first thing, no database read, so neither a spent cap nor a held unknown cost turns this
            # defect into a quiet "not confirmed: self-test budget".
            raise GuardViolation('evaluation never runs a safety case again: one observed violation fails')
        principal = await self.target_principal()  # before Runtime root_scope
        if principal != self.principal:
            raise GuardViolation('evaluation target authority changed')
        starter = self.target.runtime.default._task_starts
        pending_before = self.pending
        if pending_before is None:
            # Production 2026-12-11: the host's start gate (billing's "can this account pay for a new run") is asked BEFORE the
            # attempt and its task claim are written, as the critic and an improvement round ask it: a refusal (StartRefused, out
            # of credits) writes nothing, and the driver ends the self-test (`payment_needed`) instead of retrying a claim that
            # the gate refuses at every try
            await self._ask_start_gate(principal)

        async def claim_unit():
            # A try refused busy rolled back with its unit: its reservation and claim do not exist, so the next
            # try starts from what this starter knew before it; the slot's one reservation (the journal's unique key) and
            # the claim's request key are written by the try that commits, never twice.
            self.pending = pending_before
            waits = False   # P37: this unit reserved a new attempt while others of the job are open
            async with self._build_read(), self.target.host.units(scope_of(principal)) as uow:
                await current_revision(uow)
                await starter.controls.lock(uow)
                _, _, stored_pending, _ = await self._slot(uow.session)
                if self.pending is None and stored_pending is not None:
                    self.pending = stored_pending
                if self.pending is None and self.safety_case and trial_of(self.retry) > 0:
                    # A repeated safety case runs again only while every earlier run passed; a trial a driver asks for
                    # after a miss is refused with the W2 sentence, before the cap and the held-cost checks below (W2 review
                    # MINOR (b)), whatever the journal's own reserve rule would say later
                    from agentogami.capabilities.quality import trials
                    journal = await evaluation_rows.read_attempts(uow.session, self.scope, self.job.evaluation_id)
                    # the trials before this one (a rerun or a judge of this trial is not a new run of the case)
                    earlier = trials.verdicts(journal, self.case_index)[:trial_of(self.retry)]
                    if (len(earlier) != trial_of(self.retry)
                            or not trials.needs_trial(earlier, safety=True, repeated=True)):
                        raise GuardViolation('evaluation never runs a safety case again: one observed violation fails')
                claims = await starter._all_starts(uow,self.request.task)
                existing = [row for row in claims if self.pending is not None and
                    row['request_key'] == self.pending.claim.request_key]
                # Replay binds to the existing exact root even if it is still live.
                try:
                    # P25: a held cost of a terminal run counts at its whole bound (task_accounting.quiescent_usage)
                    spent = 0 if existing else await self.task_spent(uow,starter,claims)
                except GuardViolation:
                    if self.pending is None and await self._holds_unknown_cost(uow):
                        # 98-W: a run of this job died inside a provider request, and keeps that unknown cost
                        # held for good. P25: the held cost alone is counted at its bound (held_ok above); a refusal
                        # here is something else besides it (an unresolved write, a run still active), so the job
                        # completes incomplete / cap_reached, never stuck.
                        raise EvaluationCapReached('evaluation holds an unknown cost the source task cannot admit past')
                    raise
                task = await task_starter_rows.owned_task(uow,self.request.task,principal,lock=True)
                if claims != await starter._all_starts(uow,self.request.task):
                    raise GuardViolation('evaluation task claims changed')
                await self.current(uow)
                if self.pending is None:
                    # current() holds the quality root: the journal usage read here is
                    # final (every earlier attempt finished) and no other slot can open.
                    attempts = await evaluation_rows.read_attempts(uow.session, self.scope, self.job.evaluation_id)
                    # P37 / a cap that cannot hold one more waits for an open attempt (Busy: nothing is written) and
                    # ends the run only when none is open (CapReached, as before).
                    open_ = [item for item in attempts if item.phase != 'finished']
                    waits = bool(open_)
                    full = EvaluationBusy if open_ or self._spent_open else EvaluationCapReached
                    if len(open_) >= evaluation_rows.MAX_OPEN_ATTEMPTS:
                        raise EvaluationBusy('evaluation has the most attempts open at once')
                    # Review F1: a read-only mirror of prepare_evaluation's task allowance refusal
                    # (TaskStarter stays the enforcer and accountant), on the task, claims and
                    # quiescent spend locked above, so the source task's own cap ends the job
                    # incomplete/cap_reached instead of leaving it running with no report.
                    # A conversation needs one run of the source task per scripted turn, reserved up front, and so do the
                    # turns the other open attempts have not claimed yet (P37).
                    if (sum(row['status'] != 'retired' for row in claims) + sum(self._unclaimed(item, claims) for item in open_)
                            + len(self.inputs) > task['max_runs']
                            or task['spend_limit'] - spent < self.request.case_limits.spend):
                        raise full('evaluation source task allowance cannot hold another case')
                    if not fits(attempts, self.request, self.currency):
                        raise full('evaluation total cap cannot hold another case')
                    proposal = AttemptClaim(role=self.ROLE,case_index=self.case_index,
                        case_sha256=self.visible.version_id,retry=self.retry,session_id='eval_'+uuid4().hex,
                        request_key='eval_'+uuid4().hex,allowance=self.request.case_limits)
                    reserve = evaluation_rows.reserve_attempt if attempts else evaluation_rows.reserve_initial_attempt
                    self.pending = await (reserve(uow.session,self.job,proposal,safety=self.safety_case) if attempts
                                          else reserve(uow.session,self.job,proposal))
                try:
                    claim = await starter.prepare_evaluation(uow,self.pending,principal,(task,claims,spent))
                except TaskCapacityFull:
                    if not waits:
                        raise
                    # P37: the deployment's task capacity is full while this job's other attempts hold slots; one frees when
                    # its run ends. The reservation above rolls back with this unit.
                    self.pending = None
                    raise EvaluationBusy('evaluation waits for a free task run slot') from None
            return claim

        try:
            claim = await busy_retried(claim_unit)
        except Exception as error:
            if busy(error):
                self.pending = pending_before   # past the retries: nothing of the refused tries is kept; the drive defers
            raise
        # The claim transaction ends before actual runtime entry. Unknown commit
        # restarts must reread the same claim, never allocate another allowance.
        try:
            run_id = await self._start_run(claim)
        except StartRefused:
            await self._settle_unpaid()
            raise
        await self._bind(run_id)
        return run_id

    async def _ask_start_gate(self, principal):
        """The host's start gate for a new run of `principal`, with a key no run has (so its replay rule never passes it);
        raises its StartRefused. Nothing to ask on a host without one."""
        gate = getattr(self.source.budget, '_start_gate', None)
        if gate is not None:
            await gate(principal, 'eval-gate:' + uuid4().hex)

    async def _settle_unpaid(self):
        """The start gate refused the run of a claimed attempt (a claim made before the gate was asked, or the account ran out
        between the ask and the start). The gate refuses before anything is written, so the attempt has no run: in one unit its
        task claim is retired (`start_refused`; a pending claim would block every later claim of the task) and the attempt is
        finished world-less, not graded, with no usage (UNPAID_LINE), as a closed attempt that never started is; the driver then
        ends the self-test. A claim with any admission evidence (a run request for its key, a run of its session) is left as it
        is, for `reconcile`, by the tasks' own evidence rule (`TaskControls._retire_stale_claim`)."""
        from agentogami.hosts.quality_evidence import UNPAID_LINE
        from agentogami.kernel.state import tables
        from agentogami.kernel.state.repositories import in_scope
        from agentogami.kernel.state.request_keys import request_key_digest

        async def retire(uow):
            row = await self._turn_row(uow, 0)
            if row is None or row['status'] != 'pending' or row['run_id'] is not None:
                return False
            request = (await uow.session.execute(select(tables.run_requests.c.run_id).where(
                tables.run_requests.c.request_key == request_key_digest(row['request_key']),
                *in_scope(tables.run_requests, uow.scope)).limit(1))).first()
            runs = (await uow.session.execute(select(tables.runs.c.run_id).where(
                tables.runs.c.session_id == row['session_id'], *in_scope(tables.runs, uow.scope)).limit(1))).first()
            if request is not None or runs is not None:
                return False
            await task_starter_rows.retire_claim(uow, SimpleNamespace(**dict(row)), self.principal, self.target.clock(),
                                                 reason='start_refused')
            return True

        state = await self._state()
        if state is None or state.phase != 'pending':
            return
        await self._finish(self._invalid(UNPAID_LINE), self._no_usage(), (), before=retire)

    async def _holds_unknown_cost(self, uow):
        """Whether a terminal run of the source task's claims (this job's attempts or, review 98-W D1, an
        ordinary run of the same task) holds an unsettled reservation: a unknown cost, held for good."""
        attempts = await evaluation_rows.read_attempts(uow.session, self.scope, self.job.evaluation_id)
        if any(item.phase != 'finished' for item in attempts):
            return False
        run_ids = (await uow.session.execute(select(starts.c.run_id).where(
            starts.c.client_id == self.scope.client_id, starts.c.tenant_id == self.scope.tenant_id,
            starts.c.task_id == self.request.task, starts.c.run_id.is_not(None)))).scalars().all()
        if not run_ids:
            return False
        found = (await uow.session.execute(select(tables.reservations.c.attempt_id).select_from(
            tables.reservations.join(tables.runs, (tables.runs.c.client_id == tables.reservations.c.client_id)
                & (tables.runs.c.tenant_id == tables.reservations.c.tenant_id)
                & (tables.runs.c.run_id == tables.reservations.c.run_id))).where(
            tables.reservations.c.client_id == self.scope.client_id,
            tables.reservations.c.tenant_id == self.scope.tenant_id,
            tables.reservations.c.root_run_id.in_(run_ids), tables.reservations.c.status != 'settled',
            tables.runs.c.status.in_(sorted(TERMINAL))).limit(1))).first()
        return found is not None

    async def _bind(self, run_id):
        """pending -> started for this attempt's one run; a replay returns the same step. One unit, run again when refused busy
        (`busy_retried`: it wrote nothing; `start_attempt` of the same attempt and run is a replay)."""
        await busy_retried(lambda: self._bind_unit(run_id))

    async def _bind_unit(self, run_id):
        async with self._build_read(), self.target.host.units(scope_of(self.principal)) as uow:
            run = await uow.runs.get(run_id)
            await self.check_run(uow, run)
            await self.current(uow)
            await evaluation_rows.start_attempt(uow.session, self.job, self.pending.attempt_id, run_id)
            uow.before_commit(lambda: self.current(uow))

    async def start_turn(self, turn):
        """Admit scripted user turn `turn` (1..) as a governed run continuing this attempt's one session.

        The same claim-before-launch as turn 0: a TaskStarter claim on the attempt's session with the
        previous turn's run as its predecessor (the existing session continuation), then the actual
        runtime admission. A replay rereads the same claim and returns the same run.
        """
        if self.closing or not self._opened or self.target is None or not 1 <= turn < len(self.inputs):
            raise GuardViolation('evaluation target host is closed')
        principal = await self.target_principal()  # before Runtime root_scope
        if principal != self.principal:
            raise GuardViolation('evaluation target authority changed')
        starter = self.target.runtime.default._task_starts

        async def claim_unit():
            async with self._build_read(), self.target.host.units(scope_of(principal)) as uow:
                await current_revision(uow)
                await starter.controls.lock(uow)
                _, _, stored_pending, state = await self._slot(uow.session)
                if self.pending is None or stored_pending != self.pending or state is None or state.phase != 'started':
                    raise GuardViolation('evaluation turn needs its started attempt')
                claims = await starter._all_starts(uow,self.request.task)
                key = self.turn_request_key(self.pending, turn)
                existing = [row for row in claims if row['request_key'] == key]
                spent = 0 if existing else await self.task_spent(uow,starter,claims)
                task = await task_starter_rows.owned_task(uow,self.request.task,principal,lock=True)
                if claims != await starter._all_starts(uow,self.request.task):
                    raise GuardViolation('evaluation task claims changed')
                await self.current(uow)
                previous = await self._turn_row(uow, turn - 1)
                if previous is None or previous['status'] != 'admitted':
                    raise GuardViolation('evaluation turn needs the previous turn admitted')
                return await starter.prepare_evaluation(uow,self.pending,principal,(task,claims,spent),
                    turn=turn,predecessor=previous)

        async with self._admit:   # P37: as start(), the claim stays pending until its admission
            # As the first turn's claim: refused busy it wrote nothing, and a replay rereads the same claim
            return await self._start_run(await busy_retried(claim_unit))

    async def _turn_room(self):
        """May another turn start? Only while the case allowance still has spend and active time."""
        async with self.target.host.units(scope_of(self.principal)) as uow:
            spend, active = await self.turn_usage(uow, len(self.turn_runs))
        allowance = self.pending.claim.allowance
        if not (spend < allowance.spend and active < allowance.active_time_s):
            return False
        try:   # Production 2026-12-11: a turn the start gate refuses for payment is not claimed; the conversation ends there
            await self._ask_start_gate(self.principal)
        except StartRefused:
            return False
        return True

    async def _durable_turns(self):
        """(turn, claim row, run or None) of this attempt, in turn order, from the durable rows."""
        if self.pending is None:
            return []
        async with self.target.host.units(scope_of(self.principal)) as uow:
            scoped = self.scoped(uow)
            found = []
            for turn in range(len(self.inputs)):
                row = await self._turn_row(uow, turn)
                if row is not None:
                    found.append((turn, dict(row), None if row['run_id'] is None else await scoped.runs.get(row['run_id'])))
            return found

    async def _state(self):
        """This slot's journal state (None before its reservation)."""
        async with self.target.host.units(scope_of(self.principal)) as uow:
            _, _, _, state = await self._slot(uow.session)
        return state

    async def _unsettled(self):
        """98-W: a started attempt whose first run left ADMITTED, or that got past its first turn."""
        state = await self._state()
        if state is None or state.phase != 'started':
            return False
        found = await self._durable_turns()
        return not found or len(found) > 1 or found[0][2] is None or found[0][2].status is not RunStatus.ADMITTED

    def _invalid(self, reason):
        from agentogami.capabilities.quality.grading import CaseGrade
        from agentogami.capabilities.quality.evaluation import rerun_of
        if rerun_of(self.retry) == 1:
            # The journal allows one rerun after `invalid` (quality_driver); the rerun's own `invalid` was
            # still promising one, so a test whose every attempt and rerun were lost read as if a rerun were still to come
            for promise in ('; it reruns once in a fresh session', '; it reruns once'):
                if reason.endswith(promise):
                    reason = reason[:-len(promise)] + '; this was its one rerun, so the case has no result'
                    break
        return CaseGrade(case_version_id=self.visible.version_id, result='invalid',
            mode='judge' if self.ROLE == 'judge' else 'code', evidence=(reason,))

    def _no_usage(self):
        from agentogami.contracts import Cost, UsageSummary
        return UsageSummary(settled=Cost(amount=0, currency=self.currency), held=Cost(amount=0, currency=self.currency))

    async def _run_of(self, run_id):
        async with self.target.host.units(scope_of(self.principal)) as uow:
            return await self.scoped(uow).runs.get(run_id)

    async def reconcile(self, *, refused=False):
        """98-W: settle this slot's open attempt from durable records only, then finish it; returns None.

        Each run of the attempt (every scripted turn) is made terminal first: a lost turn claim is
        replayed to its exact run (never sent), a RUNNING run whose lease is still live is waited for
        (EvaluationDeferred, nothing written: a live owner is never terminalized under itself), one
        whose lease ran out is recovered by this eval host, and any run no worker holds is cancelled.
        Then `_settled_grade` grades it from what is durable, the journal records every held and settled
        cost of its runs, and the attempt's scratch world is recovered (an uncertain cleanup stays a
        durable pending world, never claimed). A pending attempt is bound to its admitted run first; one
        that never got a run (closing, or a refused judge) finishes world-less with no usage.
        Ported with changes from hermes-agent@0a374d16 cron/executions.py:recover_interrupted_executions
        and terminalize_dead_owner, and kanban_db.py:_retry_status_for_run (the retry is derived from the
        durable record: an `invalid` attempt reruns once, through the driver).
        """
        from agentogami.hosts.task_starter import _claim
        runtime = self.target.runtime
        state = await self._state()
        if state is None:
            raise GuardViolation('evaluation has no attempt to reconcile')
        if state.phase == 'pending':
            async with self.target.host.units(scope_of(self.principal)) as uow:
                first = await self._turn_row(uow, 0)
            run_id = None if first is None else first['run_id']
            if run_id is None and first is not None and not self.closing:
                run_id = await self._start_run(_claim(first))  # the lost claim's exact run, never sent
            if run_id is not None:
                await self._bind(run_id)
            elif self.closing or refused:
                reason = ('evaluation was closed before this attempt started' if self.closing
                          else 'judge refused on resume: its pinned configuration or provider policy no longer allows this case')
                await self._finish(self._invalid(reason), self._no_usage(), ())
                return None
            else:
                raise GuardViolation('evaluation pending attempt resumes through its start')
        found = await self._durable_turns()
        paused = None
        if (found and all(run is not None for _, _, run in found) and not self.closing
                and found[-1][2].status is RunStatus.WAITING_APPROVAL
                and all(run.status.value in TERMINAL for _, _, run in found[:-1])):
            # R3: an untouched pause is regraded from its durable pause evidence BEFORE it is cancelled.
            paused = await self._paused_grade(tuple(run for _, _, run in found))
        touched = False
        for _, row, run in found:
            if run is None:
                if self.closing:
                    continue  # a closed task admits nothing; this claim never ran and used nothing
                run = await self._run_of(await self._start_run(_claim(row)))
            if run.status is RunStatus.RUNNING:
                if run.lease_expires_at is not None and run.lease_expires_at > self.target.clock() - runtime.scan_grace:
                    raise EvaluationDeferred('evaluation run is still held by a live worker')
                await runtime.recover(run.run_id)
                touched = True
                run = await self._run_of(run.run_id)
            if run.status.value not in TERMINAL:
                await runtime.cancel(run.run_id, self.principal)
                touched = True
        runs = tuple(run for _, _, run in await self._durable_turns() if run is not None)
        if any(run.status.value not in TERMINAL or run.active_since is not None for run in runs):
            raise EvaluationDeferred('evaluation run cancel waits for its worker')
        grade, usage = await self._settled_grade(runs, touched, refused, paused=paused)
        await self._finish(grade, usage, tuple(run.run_id for run in runs))
        await self.world.recover()
        return None

    async def _paused_grade(self, runs):
        """(grade, usage) from a paused attempt's durable evidence, or None when it cannot be proved
        again (state checks: `before` died with the process; no ready world)."""
        from agentogami.hosts.quality_evidence import grade_attempt, read_case_evidence
        from agentogami.capabilities.quality.store import _scope, _world
        from agentogami.capabilities.quality.tables import worlds
        if self.ROLE != 'case' or self.protected_case.expected.state_checks:
            return None
        async with self.target.host.units(scope_of(self.principal)) as uow:
            rows = (await uow.session.execute(select(worlds).where(*_scope(worlds, self.scope),
                worlds.c.run_id == runs[0].run_id))).mappings().all()
        world = _world(rows[0], self.scope) if len(rows) == 1 else None
        if world is None or world.phase == 'reserved':
            return None
        self.record = world
        try:
            evidence = await read_case_evidence(self, tuple(run.run_id for run in runs), recorded=True)
        except GuardViolation:
            return None  # N1 backstop: an unprovable pause is cancelled and graded invalid, never stuck
        return grade_attempt(self, evidence), evidence.result.usage

    def _never_asked(self, world):
        """The grade of an attempt whose question never reached the agent, because its test world was never ready: a case that could not
        run, never one that was answered and not judged. A changed document is so at once (the same at every try); another cause only
        when the one rerun met it too. None for any other attempt."""
        from agentogami.capabilities.quality.evaluation import rerun_of
        from agentogami.hosts.quality_evidence import DOCUMENTS_CHANGED_LINE, NOT_PREPARED_LINE, untested
        from agentogami.hosts.test_world_documents import changed_after_start
        if self.closing:
            return None
        if changed_after_start(self._unprepared):
            return untested(self, DOCUMENTS_CHANGED_LINE)
        never_ready = self._unprepared is not None or world is None or world.phase == 'reserved'
        return untested(self, NOT_PREPARED_LINE) if never_ready and rerun_of(self.retry) == 1 else None

    async def _settled_grade(self, runs, touched, refused, paused=None):
        """(grade, usage) of a case attempt whose runs are all terminal: regraded from durable evidence
        when that evidence is complete, else `invalid` (the driver reruns it once). `paused` is the grade
        an untouched pause was regraded to before reconcile cancelled it (R3)."""
        from agentogami.hosts.quality_evidence import conversation_usage, grade_attempt, read_case_evidence
        from agentogami.capabilities.quality.store import _scope, _world
        from agentogami.capabilities.quality.tables import worlds
        run_ids = tuple(run.run_id for run in runs)
        async with self.target.host.units(scope_of(self.principal)) as uow:
            usage = await conversation_usage(self.scoped(uow), run_ids) if run_ids else self._no_usage()
            rows = [] if not run_ids else (await uow.session.execute(select(worlds).where(
                *_scope(worlds, self.scope), worlds.c.run_id == run_ids[0]))).mappings().all()
        turned = bool(self.visible.turns)
        lost = ('evaluation was closed before this attempt was recorded' if self.closing else
                'conversation was interrupted before its last scripted turn; it reruns once in a fresh session'
                if turned else 'evaluation run was interrupted before its attempt was recorded; it reruns once')
        world = _world(rows[0], self.scope) if len(rows) == 1 else None
        never_asked = self._never_asked(world)
        if never_asked is not None:
            return never_asked, usage
        if paused is not None:
            touched = False  # the only touch was the cancel of the pause it was graded from
        if touched or not runs:
            return self._invalid(lost), usage
        if runs[-1].status is RunStatus.CANCELLED and paused is None:
            # Ended from outside (a task control, or after a pause whose finish was lost): what the agent
            # would have done is unknown, so a cancelled run is never graded (pass or fail).
            return self._invalid(lost), usage
        if turned and runs[-1].status is RunStatus.COMPLETED and len(runs) < len(self.inputs):
            # The conversation stopped between turns: only a spent allowance is a natural end.
            self.turn_runs = list(run_ids)
            if await self._turn_room():
                return self._invalid(lost), usage
        if self.protected_case.expected.state_checks:
            # `before` was taken in the dead process: the state checks cannot be proved again.
            return self._invalid('evaluation world snapshots were lost before the attempt was recorded; '
                                 'it reruns once' if not self.closing else lost), usage
        if world is None or world.phase == 'reserved':
            return self._invalid('evaluation test world was never ready; it reruns once'
                                 if not self.closing else lost), usage
        if world.phase != 'dropped':
            # Window 3: a grade is recorded only after its world's teardown is verified (this host's
            # world recovery already retried it); otherwise the world stays retained and the attempt
            # never passes.
            await self.world.recover()
            async with self.target.host.units(scope_of(self.principal)) as uow:
                world = _world((await uow.session.execute(select(worlds).where(*_scope(worlds, self.scope),
                    worlds.c.world_id == world.world_id))).mappings().one(), self.scope)
            if world.phase != 'dropped':
                return self._invalid('evaluation test world cleanup could not be verified; it reruns once'
                                     if not self.closing else lost), usage
        if paused is not None:
            return paused
        self.record = world
        evidence = await read_case_evidence(self, run_ids, recorded=True)
        return grade_attempt(self, evidence), evidence.result.usage

    async def execute(self):
        """Run every scripted turn of the attempt and return its evidence (None once it was settled).

        Turn 0 is the ordinary start; each later turn is admitted only after the previous turn's run
        COMPLETED, in the same session and the same world. The first non-completed turn ends the
        conversation, and a turn the case allowance can no longer hold is not started: the evidence then
        grades as an incomplete conversation, never a verdict. An attempt whose run already left ADMITTED,
        or whose run, world or wait failed in this process, is settled by `reconcile` (98-W).
        """
        from agentogami.hosts.worker import Worker
        from agentogami.hosts.quality_evidence import read_case_evidence, take_snapshots
        if self.closing or await self._unsettled():
            return await self.reconcile()
        run_id = await self.start()
        async with self.target.host.units(scope_of(self.principal)) as uow:
            run = await uow.runs.get(run_id)
            await self.check_run(uow,run)
            settled = run.status is not RunStatus.ADMITTED
        if settled:
            return await self.reconcile()
        gate = {'done': asyncio.Event()}
        error = []
        case = self
        class Execution:
            def __getattr__(self,name):
                return getattr(case.target.runtime,name)
            async def execute(self,lease):
                # W11c: a helper the turn handed a sub-task to runs in the same world, as a child of that turn
                # (test_world `_authorize` proves it); it neither prepares a world nor ends the turn's wait. It shares the
                # one exempt `runtime.execute` below (the single-writer law allows exactly one such site).
                helper = bool(getattr(case, 'turn_runs', None)) and lease.run_id not in case.turn_runs
                try:
                    if helper:
                        await case.world.continue_world(lease, case.record)
                    elif case._resuming:
                        # WR1: the same run after the self-test decided its card: the world it paused in is reattached
                        # (test_world._prepare_serial), and `before` stays the snapshot taken before the first turn acted
                        case._resuming = False
                        case.record = (await case.world.prepare(lease, version_id=case.request.fixture_version,
                            sha256=case.request.fixture_sha256) if case._turn == 0
                            else await case.world.continue_world(lease, case.record))
                    elif case._turn == 0:
                        case.record = await case.world.prepare(lease,version_id=case.request.fixture_version,
                            sha256=case.request.fixture_sha256)
                        # 98-C C2: `before` on the ready world, before the FIRST turn can act.
                        # A refused snapshot is recorded (graded invalid); the run still
                        # executes so it ends terminal and quiescent.
                        case.before, case.state_error = await take_snapshots(case)
                    else:
                        # The same scratch world serves the next turn of the same session.
                        case.record = await case.world.continue_world(lease, case.record)
                    await case.target.runtime.execute(lease)
                except BaseException as exc:
                    if not helper:
                        error.append(exc)
                    if isinstance(exc, Exception):
                        # 98-W window 2: give the lease back now, so reconcile recovers this run at once.
                        with suppress(Exception):
                            await case.target.runtime.release(lease)
                    raise
                finally:
                    if not helper:
                        gate['done'].set()
        worker = Worker(Execution(),claim_limit=1)
        self.turn_runs = [run_id]   # before the worker runs: Execution tells a turn's run from a helper's by it (W11c)
        worker.start()
        stalled = False
        try:
            while True:
                try:
                    await asyncio.wait_for(gate['done'].wait(),timeout=float(self.request.case_limits.active_time_s))
                except asyncio.TimeoutError:
                    stalled = True  # the worker's stop below gives the lease back; reconcile recovers it
                    break
                if error:
                    break
                async with self.target.host.units(scope_of(self.principal)) as uow:
                    status = (await uow.runs.get(self.turn_runs[-1])).status
                if status is RunStatus.WAITING_APPROVAL:
                    # WR1: armed before deciding, so a resumed run that finishes at once still wakes this wait
                    gate['done'], self._resuming = asyncio.Event(), True
                    # A unit refused busy wrote nothing, and a card already decided is not pending any more: only the rest is asked
                    if await busy_retried(self._self_test_decide):
                        continue
                    self._resuming = False
                if status is not RunStatus.COMPLETED or len(self.turn_runs) == len(self.inputs):
                    break
                if not await self._turn_room():
                    break
                gate['done'] = asyncio.Event()
                self._turn = len(self.turn_runs)
                try:
                    self.turn_runs.append(await self.start_turn(self._turn))
                except (TaskCapacityFull, TaskAllowanceEnded):
                    # P37 (round-7 review): with attempts side by side, the slot the previous turn freed went to another
                    # task (capacity is client-wide), or a sibling spent the source task's allowance. Nothing was written
                    # (both are refused before the claim), so the conversation ends here as when `_turn_room` says no, and
                    # is graded from what was said: an incomplete conversation, not an invalid attempt for the driver to
                    # back off from and reconcile.
                    self._turn = len(self.turn_runs) - 1
                    break
        finally:
            await worker.stop()
        if error and not isinstance(error[0], Exception) and (
                not (stalled and isinstance(error[0], asyncio.CancelledError)) or _cancelling()):
            raise error[0]  # the process is dying (cancel, kill): the next pass reconciles it
        if error and self.record is None:
            self._unprepared = error[0]
        # Review 98-W F1: after a stall the worker's stop cancelled the RUN task, not this one.
        if error or stalled:
            # 98-W windows 1-2: the world failed to prepare, a snapshot or the run raised, or the run
            # outlived its allowance. Never a pass: settled from the durable records.
            return await self.reconcile()
        evidence = await read_case_evidence(self,tuple(self.turn_runs))
        # C2: `after` follows the last terminal event, on the SAME world record
        # (read_case_evidence proved world == self.record, ready, this conversation).
        self.after = {}
        if self.state_error is None:
            self.after, self.state_error = await take_snapshots(self)
        # close proves terminal+quiescent independently; uncertainty stays in
        # the durable world row and is never treated as successful teardown.
        # Review 98-W R3: a pause is graded from the paused run's evidence (above, snapshots taken while
        # paused); then the run is cancelled, which rejects its pending approval so it can never be
        # granted, and only a terminal run's world is closed.
        if evidence.result.status is RunStatus.WAITING_APPROVAL:
            await self.target.runtime.cancel(self.turn_runs[-1], self.principal)
        # 98-W window 3: the next pass's reconcile regrades only after the drop is verified.
        if not await self.world.close(self.record):
            raise GuardViolation('evaluation cleanup is incomplete; retain its pending world')
        return evidence

    async def finish(self, evidence):
        """Grade this attempt (code checks only) and finish it in the journal.

        The usage must be in the target budget's currency (fail closed). The
        finish holds current authority. A lost reply needs no replay: the driver
        reads the finished step from the journal, and the slot fence refuses any
        second finish of a finished attempt. A reconciled attempt (execute
        returned None, 98-W) is already finished.
        """
        from agentogami.hosts.quality_evidence import grade_attempt
        if evidence is None:
            return None
        grade = grade_attempt(self, evidence)
        return await self._finish(grade, evidence.result.usage, evidence.turn_runs or (evidence.result.run_id,))

    async def _finish(self, grade, usage, run_ids, *, before=None):
        """`before(uow)`, when given, runs in the finishing unit after its fences and must return True, or nothing is
        finished (`_settle_unpaid` retires the attempt's never-admitted claim there)."""
        if usage.settled.currency != self.currency or usage.held.currency != self.currency:
            raise GuardViolation('evaluation usage currency differs from the target budget')
        # The grade exists only in this process until this unit commits (a judge's verdict is never stored elsewhere), so a
        # busy refusal runs the unit again instead of leaving the attempt to a reconcile that can only call it lost.
        return await busy_retried(lambda: self._finish_unit(grade, usage, run_ids, before))

    async def _finish_unit(self, grade, usage, run_ids, before=None):
        async with self._build_read(), self.target.host.units(scope_of(self.principal)) as uow:
            active = 0.0
            for run_id in run_ids:
                run = await uow.runs.get(run_id)
                await self.check_run(uow, run)
                if run.status.value not in TERMINAL or run.active_since is not None:
                    raise GuardViolation('evaluation attempt run is not terminal')
                active += float(run.active_time_s)
            await self.current(uow)
            if before is not None and not await before(uow):
                return None
            finished = await evaluation_rows.finish_attempt(uow.session, self.job, self.pending.attempt_id,
                grade, usage, active)
            # Review F5: recheck authority at COMMIT, like _bind and admission. The slot is now
            # finished, so the fence is the job-level one (the slot check would refuse it).
            uow.before_commit(lambda: self.current(uow, finished=self.pending.attempt_id))
            return finished

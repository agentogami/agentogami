"""W1 / start the committed build's self-test from the Quality tab, with no brain turn and no model request.

The only start of a self-test was the brain tool `eval_run` (a brain turn: a model request, and the brain may decline). The route
`POST /api/workspaces/{ws_id}/quality/evaluations` admits the SAME evaluation (the pins, limits, task, cap and refusals are
`QualityEvaluation._admission`, shared with `eval_run`) from a HOST-MADE governed run (`Runtime.run_body`), for the committed
build, its current approved set and its current approved test world, which the host reads (never the caller).

Why a run: an evaluation's source is a run (the scanner and the starter fence on it: its owner, its generation, that it completed;
the self-test task is linked to its session). Why no operation: `kernel.dispatch.operation_rows` is the one writer of operations and
only dispatch imports it, so a host cannot make the `eval_run` operation row; the route-started job names the run instead
(`op_id` = `route:<run_id>`), and the starter proves the run itself (`require_route_source`) where it proves the operation for a
dispatched job. Both are facts only their own writer can produce: the runtime wrote the run, its `run.admitted` event (origin
`authenticated_human`: the HTTP start), its input, its COMPLETED status and its result, which names the evaluation.

The run is in the workspace's brain session (`brain:<ws>`), admitted and leased in one unit (`Runtime._start_authenticated(_hold=)`), so
no worker ever sees it `admitted` and runs the agent loop on it. It stores no message, so the brain's history is untouched. A refusal
completes the run too (its result says what was refused), so a repeat of the same request id is answered from it.
"""
import asyncio
import logging

from sqlalchemy import select

from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.service import QualityRefused
from agentogami.contracts import Conflict, GuardViolation, PrincipalKind, RunStatus
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

logger = logging.getLogger(__name__)

ROUTE_TOOL = 'eval_run'                     # the tool whose admission this is; the self-test task allows it
ROUTE_WORKER = 'quality-evaluation-route'   # the lease holder of the host-made run
KEY_PREFIX = 'quality-evaluation:'
ROUTE_INPUT = 'Run the self-test of the current build.'
REFUSED = 'Did not start the self-test: '
MAX_REQUEST_ID = 128                        # the quality models' own bound for a name (models.Name)


def session_of(workspace_id):
    return 'brain:' + workspace_id


def route_op_id(run_id):
    return 'route:' + run_id


def route_key(run_id):
    return 'route-key:' + run_id


def route_result(evaluation_id):
    """The text the host run ends with when it admitted `evaluation_id`: the starter reads it back as part of the run's proof."""
    return f'Started the self-test of the current build (evaluation {evaluation_id}).'


def route_digest(*, run_id, scope, request):
    """What identifies a route start in the claim's `digest` (as the operation's digest does for `eval_run`): the host run, the
    owner's workspace and the pinned target, set and test world. The limits are not here: admission derives them."""
    return digest({'route': ROUTE_TOOL, 'run_id': run_id, 'client_id': scope.client_id, 'tenant_id': scope.tenant_id,
        'workspace_id': scope.workspace_id, 'subject_id': scope.subject_id,
        'agent_version': request.agent_version.model_dump(mode='json'), 'set_version': request.set_version,
        'set_sha256': request.set_sha256, 'fixture_version': request.fixture_version,
        'fixture_sha256': request.fixture_sha256})


def is_route_claim(claim):
    return claim.op_id == route_op_id(claim.run_id)


async def require_route_source(uow, job, source, *, workspace=None):
    """The starter's proof of a route-started job (where it reads the `eval_run` operation for a dispatched one): the claim names
    the route's own identifiers and digest, and its source run is the host-made run the HTTP start admitted in the owner's brain
    session, which completed with the result that names this evaluation. Raises GuardViolation otherwise.
    `workspace`: what `verified_workspace` answered for this completed source before (the starter proves it once)."""
    from agentogami.kernel.runtime.workspace_reads import verified_workspace
    claim = job.claim
    scope = claim.scope
    if (not is_route_claim(claim) or claim.idempotency_key != route_key(claim.run_id)
            or claim.digest != route_digest(run_id=claim.run_id, scope=scope, request=claim.request)):
        raise GuardViolation('evaluation route claim differs from its own identifiers')
    admitted = (await uow.session.execute(select(tables.outbox_events.c.payload).where(
        *in_scope(tables.outbox_events, uow.scope), tables.outbox_events.c.run_id == source.run_id,
        tables.outbox_events.c.type == 'run.admitted'))).scalars().all()
    workspace = await verified_workspace(uow, source) if workspace is None else workspace
    if (source.session_id != session_of(scope.workspace_id) or source.parent_run_id is not None
            or source.principal.kind is not PrincipalKind.USER or source.principal.subject_id != scope.subject_id
            or source.mode != 'work' or source.input != ROUTE_INPUT or source.result != route_result(job.evaluation_id)
            or len(admitted) != 1 or admitted[0].get('origin') != 'authenticated_human'
            or workspace is None or workspace.workspace_id != scope.workspace_id):
        raise GuardViolation('evaluation route source run is not the owner\'s host-made start')


async def _find_job(kernel, actor, workspace_id, run_id):
    """The job a route start of `run_id` admitted, or None."""
    from agentogami.capabilities.quality import evaluation_rows
    from agentogami.capabilities.quality.models import QualityScope
    scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
        subject_id=actor.subject_id)
    async with kernel.host.units(scope_of(actor)) as uow:
        job = await evaluation_rows._find(uow.session, scope, route_op_id(run_id), route_key(run_id))
    return None if job is None or job.claim.scope != scope else job


async def _answer_replay(kernel, actor, workspace_id, run_id):
    """The same request id again: the evaluation it admitted, the refusal it got, or what became of it."""
    job = await _find_job(kernel, actor, workspace_id, run_id)
    if job is not None:
        return job.evaluation_id
    async with kernel.host.units(scope_of(actor)) as uow:
        run = await uow.runs.get(run_id)
    if run.status is RunStatus.COMPLETED and run.input == ROUTE_INPUT and (run.result or '').startswith(REFUSED):
        raise QualityRefused(run.result[len(REFUSED):])
    if run.status is RunStatus.RUNNING:
        raise QualityRefused('evaluation: this request is still being admitted; repeat it in a moment')
    if run.status is RunStatus.ADMITTED:
        # a route start is leased in the unit that admits it, so it is never `admitted` for a replay to find: this key belongs to
        # an ORDINARY start of the same owner (the same key and text), which a worker will run, and which this route never drives
        raise QualityRefused('evaluation: this request id belongs to another start; send it again with a new request id')
    raise QualityRefused('evaluation: the earlier attempt of this request did not finish; send it again with a new request id')


NOT_STARTED = 'evaluation: the self-test could not be started; repeat the request with a new request id'


async def _start(kernel, evaluation, actor, workspace_id, request_id):
    """The whole start, as one task (`start_evaluation` only awaits it): admit and lease the host run, drive it with the admission as
    its body, end it. Raises QualityRefused (a named refusal), GuardViolation and the runtime's `Conflict` from the start itself."""
    from agentogami.hosts.promised_test import plain
    from agentogami.kernel.runtime.lease import LeaseKeeper
    run_id, lease = await kernel.runtime._start_authenticated(actor, session_of(workspace_id), ROUTE_INPUT,
        KEY_PREFIX + request_id, False, mode='work', _hold=ROUTE_WORKER)
    if lease is None:
        return await _answer_replay(kernel, actor, workspace_id, run_id)
    bound = evaluation.bind(None, kernel.spec_ref)
    outcome = []

    async def body(deps):
        try:
            job = await bound.admit_route(deps, workspace_id)
        except QualityRefused as refusal:
            # What the person reads, also when the same request asks again: the run's result keeps it
            said = QualityRefused(plain(refusal), code=getattr(refusal, 'code', None))
            outcome.append(said)
            return REFUSED + str(said)
        outcome.append(job)
        return route_result(job.evaluation_id)

    me = asyncio.current_task()
    keeper = LeaseKeeper(kernel.runtime, lease, lambda reason: me.cancel())
    keeper.start()
    try:
        await kernel.runtime.run_body(lease, body)
    except asyncio.CancelledError:
        raise
    except Exception as error:   # noqa: BLE001 - the run failed: said by name, never an uncertain outcome (nothing committed)
        # a guard's own fixed sentence, else only the class (the scanner's convention: a message may carry a secret)
        logger.warning('self-test route: the host run %s failed (%s: %s)', run_id, type(error).__name__,
                       str(error)[:200] if isinstance(error, GuardViolation) else '-')
        raise QualityRefused(NOT_STARTED) from None
    finally:
        await keeper.stop()
    if not outcome:
        raise QualityRefused(NOT_STARTED)
    if isinstance(outcome[0], QualityRefused):
        raise outcome[0]
    return outcome[0].evaluation_id


async def start_evaluation(kernel, actor, workspace_id, request_id):
    """Admit the self-test of the owner's committed build (the module docstring). Returns the evaluation id; the same request id
    returns the same evaluation. Raises QualityRefused (a named refusal, nothing written beyond the host run that says so),
    GuardViolation (not the signed-in owner, not allowed to evaluate, or the start's own guards: the guard's sentence) and the
    runtime's `Conflict` (the request id reused for another workspace or another request: `request_key_reused`; the brain
    session busy: `session_busy`).

    The start runs as a task of its own that the request only awaits (shielded): a client that goes away, or a request that is
    cancelled, cannot interrupt it between the run's admission (which leases the run to the host) and the run's end, which would
    leave a held run that nobody drives."""
    evaluation = kernel._quality_evaluation
    if evaluation is None:
        raise GuardViolation('this deployment does not run self-tests')
    await evaluation.route_owner(actor, workspace_id)
    task = asyncio.get_running_loop().create_task(_start(kernel, evaluation, actor, workspace_id, request_id),
        name='quality-route:' + request_id)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.cancelled():   # the start cancelled itself (its lease keeper lost the lease): this request is answered, not cancelled
            raise QualityRefused(NOT_STARTED) from None
        raise


_TASKS = set()

"""The self-test a build card promised, started by the platform when the approved build stands and nobody started it.

**The promise.** The build card says that its one approval covers building the agent and testing it, and it binds the most the test may
cost. Whether the test then ran was the model's choice: a turn that built the version and ended left the client with a kept-looking
promise and no test. `promises_test` is the one rule both sides read: the card's sentence (`buildspec_destination.build_card`) and the
start here, so a card that says no test follows starts none.

**The start.** The scanner's pass (`start_due`) finds the newest build of each workspace within LOOKBACK_S whose card the client
approved (a session grant, a restore or a copy is no build card). Once the conversation that ran it is idle and no self-test was
admitted under that approval, the platform starts it there: a host-made run (no model request, held by PROMISED_WORKER, origin
`unclassified`), whose body is `QualityEvaluation.admit_promised`. That is the admission every self-test shares, so its budget, its
set and world, the one-open-test rule and every named refusal are the same; the client's unchanged set and world are carried to the
build first, as `eval_run` carries them. The run's request key names the approval, so a replay, a second worker or a restart starts
it once. The questions are brought up to date first (hosts/set_renewal.py), outside that run. A message the client sent after the build does not take the promise back; a stop of the turn that built does.

**When it cannot start.** The host-made run ends with the reason in plain words. The reason is stated on the status line and on the
Tests page (`not_started`), and the Brain gets one turn of the platform (`UNTESTED_INPUT`), in which it can make the missing test
questions or tell the client why nothing was tested. After that turn the start is tried once more, and then it rests: the client can
start a test on the Tests page at any time.

Nothing here approves, publishes new content, edits the agent, records a result or goes live. The starter proves the source run with
`require_promised_source`, as it proves the other two starts that no tool call made.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import and_, select

from agentogami.contracts import GuardViolation, PrincipalKind, RunStatus, Scope
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest

log = logging.getLogger(__name__)

PROMISED_INPUT = 'Run the self-test the build card promised.'
PROMISED_WORKER = 'promised-self-test'
KEY_PREFIX = 'promised-self-test:'
UNTESTED_KEY = 'untested-build:'
UNTESTED_EVENT = 'untested_build'   # the transcript's event part for the platform's text (hosts/workspace_transcripts.py)
# Facts and the one open matter of the turn; the platform facts block states why the test did not start
UNTESTED_INPUT = ('[Platform event, not a message from the client] The build card the client approved covers building this version and '
                  'testing it. The version is built, and its self-test has not started; the platform facts block states why. The '
                  'approval still covers the test: where test questions or test data are missing, this turn can make them and start '
                  'it. Where it cannot run, the client does not know yet: they expect a test. The client writes in the language of '
                  'their own messages in this conversation.')
REFUSED = 'Did not start the self-test: '
# PROPOSED (docs/REFERENCE-PARAMETERS.md): the starts tried for one build. One, one more after the Brain's turn on a refusal, and one
# for a start that was lost (a lock, a restart).
MAX_TRIES = 3
# What the client reads for the refusals whose own words are written for the model
PLAIN = {'no_test_set': 'there are no approved test questions for this agent yet',
         'set_unavailable': 'A question of this test was taken out or changed since, so the test cannot run as it was. Ask the Brain to '
                            'put the test questions together again.',
         'no_test_world': 'there is no approved test data for this agent yet'}


def plain(refusal) -> str:
    """A refusal of the admission as the client reads it."""
    return PLAIN.get(getattr(refusal, 'code', None)) or str(refusal)


def promises_test(manifest) -> bool:
    """Whether the build card of `manifest` promises a self-test: it binds a positive self-test cap, and the test world can build the
    agent (`quality_evidence.world_unsupported`)."""
    from pydantic import ValidationError
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.quality_evidence import world_unsupported
    cap = manifest.get('self_test_cap')
    if not isinstance(cap, dict) or type(cap.get('amount')) is not int or cap['amount'] <= 0:
        return False
    try:
        return not world_unsupported(AgentSpec.model_validate(manifest.get('spec')))
    except ValidationError:
        return False


def promised_op_id(run_id):
    return 'promised:' + run_id


def promised_key(run_id):
    return 'promised-key:' + run_id


def is_promised_claim(claim):
    return claim.op_id == promised_op_id(claim.run_id)


def promised_result(evaluation_id):
    return f'Started the self-test the build card promised (evaluation {evaluation_id}).'


def promised_digest(*, run_id, scope, request, approval_id):
    from agentogami.capabilities.quality.models import digest
    return digest({'promised': 'eval_run', 'run_id': run_id, 'approval_id': approval_id, 'client_id': scope.client_id,
        'tenant_id': scope.tenant_id, 'workspace_id': scope.workspace_id, 'subject_id': scope.subject_id,
        'agent_version': request.agent_version.model_dump(mode='json'), 'set_version': request.set_version,
        'set_sha256': request.set_sha256, 'fixture_version': request.fixture_version,
        'fixture_sha256': request.fixture_sha256})


async def _build_run(uow, scope, approval_id):
    """The run whose approved build operation consumed `approval_id` ({session_id, status, completed_at}), or None."""
    from agentogami.hosts.autopilot import BUILD_TOOL
    ops, runs = tables.operations, tables.runs
    return (await uow.session.execute(select(runs.c.session_id, runs.c.status, ops.c.completed_at).select_from(ops.join(runs, and_(
        runs.c.client_id == ops.c.client_id, runs.c.tenant_id == ops.c.tenant_id, runs.c.run_id == ops.c.run_id))).where(
        ops.c.client_id == scope.client_id, ops.c.tenant_id == scope.tenant_id, ops.c.tool == BUILD_TOOL,
        ops.c.status == 'succeeded', ops.c.grant_id.is_(None), ops.c.approval_id == approval_id))).mappings().one_or_none()


async def require_promised_source(uow, job, source, *, workspace=None):
    """The starter's proof of a job the platform started for a build card's promise: the claim names this source's own identifiers and
    digest, and its source run is the host-made run (origin `unclassified`, held by PROMISED_WORKER) of the owner, in the conversation
    that ran the approved build, which completed with the result that names this evaluation. Raises GuardViolation otherwise."""
    from agentogami.kernel.runtime.workspace_reads import verified_workspace
    from agentogami.kernel.state.repositories import in_scope
    claim, scope = job.claim, job.claim.scope
    if (not is_promised_claim(claim) or claim.idempotency_key != promised_key(claim.run_id)
            or claim.digest != promised_digest(run_id=claim.run_id, scope=scope, request=claim.request, approval_id=claim.approval_id)):
        raise GuardViolation('evaluation promised claim differs from its own identifiers')
    events = tables.outbox_events
    admitted = (await uow.session.execute(select(events.c.payload).where(*in_scope(events, uow.scope),
        events.c.run_id == source.run_id, events.c.type == 'run.admitted'))).scalars().all()
    workspace = await verified_workspace(uow, source) if workspace is None else workspace   # proved once by the starter
    build = await _build_run(uow, scope, claim.approval_id)
    if (build is None or source.session_id != build['session_id'] or source.parent_run_id is not None
            or source.principal.kind is not PrincipalKind.USER or source.principal.subject_id != scope.subject_id
            or source.mode != 'work' or source.input != PROMISED_INPUT or source.result != promised_result(job.evaluation_id)
            or len(admitted) != 1 or admitted[0].get('origin') != 'unclassified'
            or admitted[0].get('host_body') != PROMISED_WORKER
            or workspace is None or workspace.workspace_id != scope.workspace_id):
        raise GuardViolation("evaluation promised source run is not the platform's start for the approved build")


# ---- what is known of one build's promise ----------------------------------------------------------------------------------------

def _keys(approval_id):
    return [KEY_PREFIX + approval_id + ':' + str(number) for number in range(1, MAX_TRIES + 1)]


async def _started(uow, client, tenant, subject, approval_id):
    """([the start tried under each key, oldest first], the Brain's turn on the refusal or None), each {status, result, created_at,
    updated_at}."""
    requests, runs = tables.run_requests, tables.runs
    keys = [*_keys(approval_id), UNTESTED_KEY + approval_id]
    rows = {row['request_key']: dict(row) for row in (await uow.session.execute(select(requests.c.request_key, runs.c.status,
        runs.c.result, runs.c.created_at).select_from(requests.join(runs, and_(runs.c.client_id == requests.c.client_id,
        runs.c.tenant_id == requests.c.tenant_id, runs.c.run_id == requests.c.run_id))).where(requests.c.client_id == client,
        requests.c.tenant_id == tenant, requests.c.subject_id == subject,
        requests.c.request_key.in_([request_key_digest(key) for key in keys])))).mappings()}
    found = [rows.get(request_key_digest(key)) for key in keys]
    return [row for row in found[:-1] if row is not None], found[-1]


async def _tested(uow, client, tenant, approval_id):
    from agentogami.capabilities.quality.tables import evaluation_jobs as jobs
    return (await uow.session.execute(select(jobs.c.evaluation_id).where(jobs.c.client_id == client, jobs.c.tenant_id == tenant,
        jobs.c.claim['approval_id'].astext == approval_id).limit(1))).first() is not None


def _reason(row):
    """The plain reason a finished start was refused with, else None (it started, was lost or still runs)."""
    if row is None or row['status'] != RunStatus.COMPLETED.value or not (row['result'] or '').startswith(REFUSED):
        return None
    return row['result'][len(REFUSED):]


def next_step(tries, told) -> str | None:
    """What a promised, untested build of an idle conversation gets now: 'start', 'tell' (the Brain's turn on the refusal), or None."""
    if not tries:
        return 'start'
    if _reason(tries[-1]) is None:
        return 'start' if len(tries) < MAX_TRIES else None      # the last start was lost, never answered
    if told is None:
        return 'tell'
    return 'start' if tries[-1]['created_at'] < told['created_at'] and len(tries) < MAX_TRIES else None


async def _promise(kernel, uow, principal, wid):
    """(the committed build's approval id, whether its card promised a self-test), or None without an approved build. A version the
    person returned to was promised none by its return: its test is theirs to start."""
    from agentogami.capabilities.quality.service import QualityRefused
    evaluation = kernel._quality_evaluation
    if evaluation is None:
        return None
    try:
        approval, manifest = await evaluation.bind(None, kernel.spec_ref).build_approval(uow, principal, wid, with_manifest=True)
    except QualityRefused:
        return None
    return None if manifest.get('restore') is not None else (approval.approval_id, promises_test(manifest))


async def outlook(kernel, principal, wid) -> tuple:
    """(why the self-test the committed build's card promised has not started, in plain words, or None; whether the platform will still
    act on it by itself). (None, False) when nothing was promised or a self-test of the build exists."""
    from agentogami.hosts.improve_after_build import LOOKBACK_S
    from agentogami.kernel.policy import scope_of
    if getattr(kernel, '_quality_evaluation', None) is None:
        return None, False   # this host runs no self-tests, so its cards promise none
    async with kernel.host.units(scope_of(principal)) as uow:
        found = await _promise(kernel, uow, principal, wid)
        if found is None or not found[1] or await _tested(uow, principal.client_id, principal.tenant_id, found[0]):
            return None, False
        tries, told = await _started(uow, principal.client_id, principal.tenant_id, principal.subject_id, found[0])
        build = await _build_run(uow, uow.scope, found[0])
    reasons = [reason for reason in map(_reason, tries) if reason is not None]
    hook = getattr(kernel.runtime, '_evaluation_scan', None)
    recent = (build is not None and build['status'] != RunStatus.CANCELLED.value and build['completed_at'] is not None
              and (datetime.now(timezone.utc) - build['completed_at']).total_seconds() < LOOKBACK_S)
    return (reasons[-1] if reasons else getattr(hook, '_promise_refused', {}).get(found[0]),
            recent and next_step(tries, told) is not None)


# ---- the scanner's step ----------------------------------------------------------------------------------------------------------

async def start_due(kernel, products, refused, renewals=None, *, now=None) -> list[str]:
    """One pass: the promised self-test, or the Brain's turn on its refusal, for each recent build that is due. Returns the run ids it
    started. `refused` ({approval_id: reason}) keeps, on this process, why the host's start gate admitted no run at all: there is no
    run to hold it, and the next pass asks the gate again. `renewals` holds the renewal of each build's test questions
    (`set_renewal.renewed`), which comes before its start. One build's failure never stops the pass."""
    from agentogami.hosts.improve_after_build import recent_builds
    started, renewals = [], {} if renewals is None else renewals
    recent = list((await recent_builds(kernel, now or datetime.now(timezone.utc))).values())
    for approval_id in [key for key, task in renewals.items() if task.done() and key not in {build['approval_id'] for build in recent}]:
        del renewals[approval_id]
    for build in recent:
        try:
            run_id = await _one(kernel, products, build, refused, renewals)
        except Exception:   # noqa: BLE001 - one build's failure never stops the pass; the next pass decides again
            log.warning('promised self-test: approval %s not started', build['approval_id'], exc_info=True)
            continue
        if run_id is not None:
            started.append(run_id)
    return started


async def _one(kernel, products, build, refused, renewals):
    from agentogami.contracts import TERMINAL_RUN_STATUSES, Conflict, ConflictKind
    from agentogami.hosts.quality_authority import may_evaluate
    from agentogami.hosts.workspace_sessions import owned_workspace
    from agentogami.kernel.budget.hooks import StartRefused
    from agentogami.kernel.policy import scope_of
    client, tenant, approval_id = kernel.spec_ref.client_id, build['tenant_id'], build['approval_id']
    session, wid = build['session_id'], build['workspace_id']
    subject = (build['principal'] or {}).get('subject_id')
    if not session or not wid or not isinstance(subject, str) or build['status'] == RunStatus.CANCELLED.value:
        return None      # a client who stopped the turn that built has stopped its test too
    runs = tables.runs
    async with kernel.host.units(Scope.system(client)) as uow:
        if await _tested(uow, client, tenant, approval_id):
            return None
        busy = (await uow.session.execute(select(runs.c.run_id).where(runs.c.client_id == client, runs.c.tenant_id == tenant,
            runs.c.session_id == session, runs.c.status.notin_(sorted(status.value for status in TERMINAL_RUN_STATUSES)))
            .limit(1))).first()
        if busy is not None:
            return None      # a turn, or a card that waits, holds the conversation: looked at again at the next pass
        tries, told = await _started(uow, client, tenant, subject, approval_id)
    step = next_step(tries, told)
    if step is None:
        return None
    current = await kernel.composer._authority.current(client, tenant, subject)
    if not may_evaluate(current, client, tenant, subject):
        return None
    principal = current.principal
    async with kernel.host.units(scope_of(principal)) as uow:
        if await _promise(kernel, uow, principal, wid) != (approval_id, True):
            return None      # the card promised no test, or another build is the committed one
    workspace = await owned_workspace(products, kernel.host.units, principal, session)
    if workspace is None:
        return None
    from agentogami.hosts.set_renewal import renewed
    if step == 'start' and not await renewed(kernel, products, principal, wid, approval_id, renewals):
        return None      # the case writer still reads the client's words: the next pass starts the test
    try:
        if step == 'start':
            run_id = await _start(kernel, principal, session, wid, workspace, approval_id, _keys(approval_id)[len(tries)])
        else:
            run_id = await _tell(kernel, products, principal, session, wid, workspace, approval_id)
    except Conflict as conflict:
        if conflict.kind is ConflictKind.SESSION_BUSY:
            return None
        raise
    except StartRefused as refusal:
        refused[approval_id] = refusal.message[:300]
        return None
    refused.pop(approval_id, None)
    return run_id


async def _tell(kernel, products, principal, session, wid, workspace, approval_id):
    from agentogami.hosts.session_mode import selected_session_mode
    mode = await selected_session_mode(products, kernel.host.units, principal, wid, session)
    if mode is None or mode.get('selected_mode') != 'work' or 'workspace.build' not in principal.scopes:
        return None      # the client put the conversation in chat mode: the status line and the Tests page still say it
    return await kernel.runtime._start_host_continuation(principal, session, UNTESTED_INPUT, UNTESTED_KEY + approval_id,
                                                         workspace=workspace)


async def _start(kernel, principal, session, wid, workspace, approval_id, key):
    """Admit and lease the host-made run, drive it with the admission as its body, end it. Returns the run id, or None for a key another
    worker already started. A run that fails is a lost start: nothing was committed, and the next pass takes the next key."""
    from agentogami.capabilities.quality.service import QualityRefused
    from agentogami.kernel.runtime.lease import LeaseKeeper
    run_id, lease = await kernel.runtime._start_with_origin(principal, session, PROMISED_INPUT, key, False, mode='work',
        origin='unclassified', workspace=workspace, hold=PROMISED_WORKER)
    if lease is None:
        return None
    bound = kernel._quality_evaluation.bind(None, kernel.spec_ref)

    async def body(deps):
        try:
            job = await bound.admit_promised(deps, wid, session=session, approval_id=approval_id)
        except QualityRefused as refusal:
            return REFUSED + plain(refusal)
        return promised_result(job.evaluation_id)

    me = asyncio.current_task()
    keeper = LeaseKeeper(kernel.runtime, lease, lambda reason: me.cancel())
    keeper.start()
    try:
        await kernel.runtime.run_body(lease, body)
    except asyncio.CancelledError:
        raise
    except Exception as error:   # noqa: BLE001 - the run failed and committed nothing; the class only, a message may carry a secret
        log.warning('promised self-test: the host run %s failed (%s: %s)', run_id, type(error).__name__,
                    str(error)[:200] if isinstance(error, GuardViolation) else '-')
    finally:
        await keeper.stop()
    return run_id

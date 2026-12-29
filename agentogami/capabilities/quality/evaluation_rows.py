"""04.98: static scoped evaluation journal, called inside a host-fenced UoW.

Adapt TaskStarter's frozen claim and Runtime._reserve's conflict/replay check.
Only the trusted host may call this module; a claim is data, not authority.
The caller retains its current run/policy/task fences through COMMIT and checks
the exact native invocation lifetime again in its before_commit callback.
"""
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from agentogami.contracts import GuardViolation, UsageSummary
from . import trials
from .evaluation import (AttemptClaim, AttemptState, EvaluationClaim, EvaluationJob, EvaluationReport,
    PendingAttempt, rerun_of, trial_of)
from .grading import CaseGrade
from .models import canonical, digest as content_digest
from .reporting import EvaluationPins, EvaluationRun, build_report, claimed_cases, not_scheduled
from .store import _scope
from .tables import evaluation_attempt_states, evaluation_attempts, evaluation_jobs, evaluation_reports, workspaces


async def _root(conn,scope):
    row=(await conn.execute(select(workspaces).where(*_scope(workspaces,scope),
        workspaces.c.owner_subject_id==scope.subject_id).with_for_update())).mappings().first()
    if row is None or row['state']!='active':
        raise GuardViolation('evaluation workspace is unavailable')


def _job(row):
    try:
        claim=EvaluationClaim.model_validate_json(canonical(row['claim']))
        if (content_digest(claim)!=row['claim_sha256'] or
                (claim.scope.client_id,claim.scope.tenant_id,claim.scope.workspace_id,
                 claim.op_id,claim.idempotency_key,claim.digest)!=
                (row['client_id'],row['tenant_id'],row['workspace_id'],row['op_id'],
                 row['idempotency_key'],row['digest'])):
            raise ValueError('corrupt claim')
        return EvaluationJob(evaluation_id=row['evaluation_id'],claim=claim,
            revision=row['revision'],phase=row['phase'])
    except ValueError:
        raise GuardViolation('evaluation journal binding is unreadable') from None


async def _find(conn,scope,op_id,key):
    table=evaluation_jobs
    found=(await conn.execute(select(table).where(table.c.client_id==scope.client_id,
        table.c.tenant_id==scope.tenant_id,or_(table.c.op_id==op_id,table.c.idempotency_key==key))
        )).mappings().all()
    if len(found)>1:
        raise GuardViolation('evaluation operation and key disagree')
    return None if not found else _job(found[0])


async def admit(conn, claim):
    if type(claim) is not EvaluationClaim:
        raise GuardViolation('evaluation requires a validated frozen claim')
    await _root(conn,claim.scope)
    body=claim.model_dump(mode='json')
    await conn.execute(insert(evaluation_jobs).values(client_id=claim.scope.client_id,
        tenant_id=claim.scope.tenant_id,workspace_id=claim.scope.workspace_id,
        op_id=claim.op_id,idempotency_key=claim.idempotency_key,digest=claim.digest,
        evaluation_id=uuid4().hex,claim=body,claim_sha256=content_digest(body),
        revision=0,phase='admitted').on_conflict_do_nothing())
    found=await _find(conn,claim.scope,claim.op_id,claim.idempotency_key)
    if found is None or found.claim!=claim:
        raise GuardViolation('evaluation admission pins changed')
    return found


async def lookup(conn, scope, *, op_id, idempotency_key, digest):
    # Absence here is only database absence. The native host proves the former
    # invocation is closed/fenced before returning contracts.LookupAbsent.
    await _root(conn,scope)
    found=await _find(conn,scope,op_id,idempotency_key)
    if found is not None and (found.claim.scope!=scope or found.claim.op_id!=op_id
            or found.claim.idempotency_key!=idempotency_key or found.claim.digest!=digest):
        raise GuardViolation('evaluation lookup pins changed')
    return found


async def read_job(conn, scope, evaluation_id):
    """Validated private projection, NOT a current-authority or mutation fence.

    The starter takes policy/task/root locks in their existing order when it
    acts. Ownership routing also uses this reader before those later locks, so
    this function must not acquire the quality root out of order.
    """
    # One statement: this runs several times in units that hold the client's task-controls lock
    row = (await conn.execute(select(evaluation_jobs).join(workspaces, and_(
        *(workspaces.c[key] == evaluation_jobs.c[key] for key in ('client_id', 'tenant_id', 'workspace_id'))))
        .where(*_scope(evaluation_jobs, scope), evaluation_jobs.c.evaluation_id == evaluation_id,
            workspaces.c.owner_subject_id == scope.subject_id, workspaces.c.state == 'active'))).mappings().first()
    if row is None:
        raise GuardViolation('evaluation job is unavailable')
    job = _job(row)
    if job.claim.scope != scope:
        raise GuardViolation('evaluation job owner changed')
    return job


async def initial_attempt(conn, job):
    """Read 0025's initial reservation without reinterpreting its pending phase.

    Not a starter fence since 98-D (the starter reads read_attempts and the job's
    open phases); valid only while the job is admitted with its one reservation.

    The attempt freezes revision0; reserving it advances the job to revision1.
    A genuine cap_tasks start later supplies execution state and the actual run.
    This reader neither manufactures a run binding nor releases an allowance.
    """
    if type(job) is not EvaluationJob:
        raise GuardViolation('evaluation requires its validated job')
    current = await read_job(conn, job.claim.scope, job.evaluation_id)
    if current != job or job.phase != 'admitted':
        raise GuardViolation('evaluation initial job changed')
    found = (await conn.execute(select(evaluation_attempts).where(
        *_scope(evaluation_attempts, job.claim.scope),
        evaluation_attempts.c.op_id == job.claim.op_id))).mappings().all()
    if not found and job.revision == 0:
        return None
    if len(found) != 1 or job.revision != 1:
        raise GuardViolation('evaluation initial reservation is missing or ambiguous')
    row = found[0]
    try:
        claim = AttemptClaim.model_validate_json(canonical(row['claim']))
        if (row['evaluation_id'] != job.evaluation_id or row['job_sha256'] != content_digest(job.claim)
                or row['job_revision'] != 0 or row['job_revision'] + 1 != job.revision
                or row['phase'] != 'pending' or row['claim_sha256'] != content_digest(claim)
                or row['session_id'] != claim.session_id or row['request_key'] != claim.request_key
                or claim.retry != 0 or claim.case_index >= len(job.claim.schedule)
                or claim.case_sha256 != job.claim.schedule[claim.case_index]
                or any(getattr(claim.allowance, name) > getattr(job.claim.request.case_limits, name)
                    for name in type(claim.allowance).model_fields)):
            raise ValueError('initial reservation differs')
        return PendingAttempt(attempt_id=row['attempt_id'], evaluation_id=job.evaluation_id,
            job_sha256=row['job_sha256'], job_revision=row['job_revision'], claim=claim)
    except (TypeError, ValueError, KeyError):
        raise GuardViolation('evaluation initial reservation is unreadable') from None


async def reserve_initial_attempt(conn, job, proposal):
    """Freeze a job's first launch (always a case role), never enter Runtime or release an allowance.

    The trusted starter must first hold current authority in this UoW. Every later
    attempt goes through reserve_attempt (98-J); the 98-D starter checks the
    aggregate cap from journaled held+settled usage before either reservation.
    """
    if type(job) is not EvaluationJob or type(proposal) is not AttemptClaim:
        raise GuardViolation('evaluation attempt requires exact host records')
    scope=job.claim.scope
    await _root(conn,scope)
    stored=await _find(conn,scope,job.claim.op_id,job.claim.idempotency_key)
    # 98-J carry: a job's first attempt is always its case role; a judge needs a finished,
    # code-undecided case attempt first (reserve_attempt), so it can never come first.
    if proposal.role!='case':
        raise GuardViolation('evaluation first attempt must be a case, never a judge')
    if (stored is None or stored.evaluation_id!=job.evaluation_id or stored.claim!=job.claim
            or stored.phase!='admitted' or proposal.retry!=0
            or proposal.case_index>=len(job.claim.schedule)
            or job.claim.schedule[proposal.case_index]!=proposal.case_sha256
            or any(getattr(proposal.allowance,key)>getattr(job.claim.request.case_limits,key)
                   for key in type(proposal.allowance).model_fields)):
        raise GuardViolation('evaluation pending claim differs from its frozen job')
    table=evaluation_attempts
    prior=(await conn.execute(select(table).where(*_scope(table,scope),
        table.c.op_id==job.claim.op_id))).mappings().all()
    if prior:
        if len(prior)!=1:
            raise GuardViolation('evaluation pending claim is ambiguous')
        row=prior[0]
        if (row['evaluation_id']!=job.evaluation_id or row['job_sha256']!=content_digest(job.claim)
                or row['job_revision']!=job.revision or row['claim']!=proposal.model_dump(mode='json')
                or row['claim_sha256']!=content_digest(proposal) or row['phase']!='pending'
                or row['session_id']!=proposal.session_id or row['request_key']!=proposal.request_key):
            raise GuardViolation('evaluation already has a different unresolved claim')
        return PendingAttempt(attempt_id=row['attempt_id'],evaluation_id=job.evaluation_id,
            job_sha256=row['job_sha256'],job_revision=row['job_revision'],claim=proposal)
    if stored.revision!=job.revision or job.revision!=0:
        raise GuardViolation('evaluation initial claim revision changed')
    attempt=PendingAttempt(attempt_id=uuid4().hex,evaluation_id=job.evaluation_id,
        job_sha256=content_digest(job.claim),job_revision=job.revision,claim=proposal)
    inserted=(await conn.execute(insert(table).values(client_id=scope.client_id,tenant_id=scope.tenant_id,
        workspace_id=scope.workspace_id,op_id=job.claim.op_id,attempt_id=attempt.attempt_id,
        evaluation_id=job.evaluation_id,job_sha256=attempt.job_sha256,job_revision=job.revision,
        claim=proposal.model_dump(mode='json'),claim_sha256=content_digest(proposal),
        session_id=proposal.session_id,request_key=proposal.request_key,phase='pending')
        .on_conflict_do_nothing().returning(table.c.attempt_id))).scalar_one_or_none()
    if inserted is None:
        raise GuardViolation('evaluation session or request already belongs to another claim')
    changed=(await conn.execute(update(evaluation_jobs).where(*_scope(evaluation_jobs,scope),
        evaluation_jobs.c.op_id==job.claim.op_id,evaluation_jobs.c.evaluation_id==job.evaluation_id,
        evaluation_jobs.c.claim_sha256==attempt.job_sha256,evaluation_jobs.c.revision==job.revision,
        evaluation_jobs.c.phase=='admitted').values(revision=job.revision+1)
        .returning(evaluation_jobs.c.revision))).scalar_one_or_none()
    if changed is None:
        raise GuardViolation('evaluation claim lost its locked job revision')
    return attempt


# --- 04.98-J journal v2: N attempts per job, started/finished steps, one terminal report ----------
# A reservation row (above) never changes. Its progress is a row in evaluation_attempt_states, and the
# job's own revision moves once per new step so a stale caller cannot fork the journal. Every writer
# takes the quality root lock only (callers already hold policy -> task controls -> task); readers take
# no root lock, like read_job. Replays of reserve/start/finish return the stored row and write nothing.
# Ported from hermes-agent@0a374d167 hermes_cli/kanban_db_dispatch.py:dispatch_once (claim one slot
# under a single-writer lock before anything launches)
# backend/app/services/chat_run_manager.py:start_run (refuse a second live run per owner, no write for
# the loser), with changes: SQL row locks and unique slots instead of a file lock and Redis WATCH.


async def _stored_job(conn, job):
    """Root lock held: the stored job must be exactly the caller's frozen claim."""
    if type(job) is not EvaluationJob:
        raise GuardViolation('evaluation requires its validated job')
    scope = job.claim.scope
    await _root(conn, scope)
    stored = await _find(conn, scope, job.claim.op_id, job.claim.idempotency_key)
    if stored is None or stored.evaluation_id != job.evaluation_id or stored.claim != job.claim:
        raise GuardViolation('evaluation journal job differs from its frozen claim')
    return stored


def _claim_of(row, job_claim):
    try:
        claim = AttemptClaim.model_validate_json(canonical(row['claim']))
        if (row['claim_sha256'] != content_digest(claim) or row['session_id'] != claim.session_id
                or row['request_key'] != claim.request_key or row['job_sha256'] != content_digest(job_claim)
                or claim.case_index >= len(job_claim.schedule)
                or claim.case_sha256 != job_claim.schedule[claim.case_index]):
            raise ValueError('reservation differs')
        return claim
    except (TypeError, ValueError, KeyError):
        raise GuardViolation('evaluation reservation is unreadable') from None


def _outcome_digest(grade, usage, active_time_s):
    return content_digest({'grade': grade.model_dump(mode='json'), 'usage': usage.model_dump(mode='json'),
        'active_time_s': active_time_s})


def _state_of(row, claim, state):
    try:
        if state is None:
            return AttemptState(attempt_id=row['attempt_id'], evaluation_id=row['evaluation_id'],
                claim=claim, phase='pending')
        if (state['attempt_id'], state['case_index'], state['role'], state['retry']) != (
                row['attempt_id'], claim.case_index, claim.role, claim.retry):
            raise ValueError('state differs from its reservation')
        if state['phase'] == 'started':
            return AttemptState(attempt_id=row['attempt_id'], evaluation_id=row['evaluation_id'],
                claim=claim, phase='started', run_id=state['run_id'])
        grade = CaseGrade.model_validate_json(canonical(state['outcome']))
        spent = UsageSummary.model_validate_json(canonical(state['usage']))
        if state['outcome_sha256'] != _outcome_digest(grade, spent, state['active_time_s']):
            raise ValueError('outcome digest differs')
        return AttemptState(attempt_id=row['attempt_id'], evaluation_id=row['evaluation_id'], claim=claim,
            phase='finished', run_id=state['run_id'], grade=grade, usage=spent,
            active_time_s=state['active_time_s'])
    except (TypeError, ValueError, KeyError):
        raise GuardViolation('evaluation attempt state is unreadable') from None


async def _journal(conn, job):
    """Every attempt of the job in reservation order, validated; bounded by the schedule (W2: each case at most four slots, an
    attempt, its rerun, a judge and its rerun, in each of evaluation.TRIALS trials)."""
    return [item for item, _ in await _reservations(conn, job)]


async def _reservations(conn, job):
    """(attempt, the job revision it was reserved at) for every attempt of the job, in reservation order: one statement."""
    scope, states = job.claim.scope, evaluation_attempt_states
    # The state's own columns under a prefix, all null for a reservation that never started
    rows = (await conn.execute(select(evaluation_attempts, *(column.label('state_' + column.name) for column in states.c))
        .outerjoin(states, and_(*_scope(states, scope), states.c.op_id == evaluation_attempts.c.op_id,
            states.c.attempt_id == evaluation_attempts.c.attempt_id))
        .where(*_scope(evaluation_attempts, scope), evaluation_attempts.c.op_id == job.claim.op_id))).mappings().all()
    found = [(row, _claim_of(row, job.claim)) for row in rows]
    found.sort(key=lambda item: (item[0]['job_revision'], item[1].case_index, item[1].role, item[1].retry))
    return [(_state_of(row, claim, None if row['state_attempt_id'] is None else
                {column.name: row['state_' + column.name] for column in states.c}), row['job_revision'])
            for row, claim in found]


async def _bump(conn, scope, stored, *, phase=None, allowed=('running',)):
    values = {'revision': stored.revision + 1}
    if phase is not None:
        values['phase'] = phase
    changed = (await conn.execute(update(evaluation_jobs).where(*_scope(evaluation_jobs, scope),
        evaluation_jobs.c.op_id == stored.claim.op_id, evaluation_jobs.c.evaluation_id == stored.evaluation_id,
        evaluation_jobs.c.revision == stored.revision, evaluation_jobs.c.phase.in_(allowed))
        .values(**values).returning(evaluation_jobs.c.revision))).scalar_one_or_none()
    if changed is None:
        raise GuardViolation('evaluation journal lost its locked job revision')


def _case_attempts(journal, case_index, trial=None):
    """The case-role attempts of a case, rerun order; W2: of one trial when `trial` is given (a judge is keyed to its trial)."""
    return sorted((item for item in journal if item.claim.role == 'case' and item.claim.case_index == case_index
                   and (trial is None or trial_of(item.claim.retry) == trial)), key=lambda item: item.claim.retry)


# The prepare_judge precondition (grading.py): code checks left an unfinished judge-mode question (W2: trials.needs_judge).
_needs_judge = trials.needs_judge


async def read_attempts(conn, scope, evaluation_id):
    """Validated private projection of every attempt; takes no root lock (see read_job)."""
    return tuple(item for item, _ in (await read_journal(conn, scope, evaluation_id))[1])


async def read_journal(conn, scope, evaluation_id):
    """(the job, ((attempt, the job revision it was reserved at), ...)): what a starter's fence reads, in two statements."""
    job = await read_job(conn, scope, evaluation_id)
    return job, tuple(await _reservations(conn, job))


# P37 / the most attempts of one job open at once (reserved or started, not finished). Ported with changes from
# reference backend/app/services/digest_service.py:PARALLEL_PIECES (four pieces at once, one semaphore): here the journal,
# not a semaphore, is the bound, so a second driver of the same job cannot open a fifth.
MAX_OPEN_ATTEMPTS = 4


async def reserve_attempt(conn, job, proposal, *, safety: bool):
    """Freeze one further launch (any case, role, rerun or confirmation trial), never start or run it.

    New slots need a running job, no unresolved attempt of the SAME case and fewer than MAX_OPEN_ATTEMPTS
    unresolved attempts of the job (claim before launch; P37: cases run side by side, each case once at a time).
    W2: a slot's retry is 2 x trial + rerun. A rerun needs the same case, role and trial already finished as invalid, and
    exists at most once per trial; a judge needs the finished, code-undecided case attempt of ITS OWN trial; a case attempt of
    a later trial needs every earlier trial decided and `trials.needs_trial` (a failure decided by the judge that a majority of
    trials can still overturn; never after a failure decided by code, and never for a `safety` case (W2 root decision: the caller
    says so from the pinned set; one observed violation fails it, so it gets no trial after the first). Replaying a lost reply
    returns the stored reservation even after the job moved on.
    """
    if type(proposal) is not AttemptClaim:
        raise GuardViolation('evaluation attempt requires exact host records')
    stored = await _stored_job(conn, job)
    scope = job.claim.scope
    if (proposal.case_index >= len(job.claim.schedule)
            or job.claim.schedule[proposal.case_index] != proposal.case_sha256
            or any(getattr(proposal.allowance, key) > getattr(job.claim.request.case_limits, key)
                   for key in type(proposal.allowance).model_fields)):
        raise GuardViolation('evaluation pending claim differs from its frozen job')
    reserved = await _reservations(conn, stored)
    journal = [item for item, _ in reserved]
    slot = (proposal.case_index, proposal.role, proposal.retry)
    for item, job_revision in reserved:
        if (item.claim.case_index, item.claim.role, item.claim.retry) == slot:
            if item.claim != proposal:
                raise GuardViolation('evaluation slot already has a different claim')
            return PendingAttempt(attempt_id=item.attempt_id, evaluation_id=stored.evaluation_id,
                job_sha256=content_digest(job.claim), job_revision=job_revision,
                claim=item.claim)
    if stored.phase != 'running':
        raise GuardViolation('evaluation job is not accepting new attempts (phase ' + stored.phase + ')')
    # P37 / a self-test runs up to MAX_OPEN_ATTEMPTS attempts at once, each of a different case. The same case
    # is checked BEFORE the retry rule below, which reads the first attempt's grade (an open attempt has none).
    open_ = [item for item in journal if item.phase != 'finished']
    if any(item.claim.case_index == proposal.case_index for item in open_):
        raise GuardViolation('evaluation case has an unresolved attempt')
    if len(open_) >= MAX_OPEN_ATTEMPTS:
        raise GuardViolation('evaluation has too many unresolved attempts (at most ' + str(MAX_OPEN_ATTEMPTS) + ')')
    trial = trial_of(proposal.retry)
    if proposal.role == 'judge':
        last = _case_attempts(journal, proposal.case_index, trial)[-1:]
        later = [item for item in _case_attempts(journal, proposal.case_index) if trial_of(item.claim.retry) > trial]
        if not last or later or last[0].phase != 'finished' or not _needs_judge(last[0].grade):
            raise GuardViolation('evaluation judge needs a finished case result of its trial that is undecided by code checks')
    if rerun_of(proposal.retry) == 1:
        first = [item for item in journal if (item.claim.case_index, item.claim.role, item.claim.retry)
                 == (proposal.case_index, proposal.role, proposal.retry - 1)]
        if len(first) != 1 or first[0].grade.result != 'invalid':
            raise GuardViolation('evaluation retry is allowed once, and only after an invalid result')
    elif proposal.role == 'case' and trial > 0:
        decided = trials.verdicts(journal, proposal.case_index)
        # A rule case of the frozen claim runs again after a pass, up to REPEATS runs
        repeated = proposal.case_index in job.claim.repeated
        if len(decided) != trial or not trials.needs_trial(decided, safety=safety, repeated=repeated):
            raise GuardViolation('evaluation confirmation trial needs a failure decided by the judge that a majority of '
                                 'trials can still overturn')
    table = evaluation_attempts
    attempt = PendingAttempt(attempt_id=uuid4().hex, evaluation_id=stored.evaluation_id,
        job_sha256=content_digest(job.claim), job_revision=stored.revision, claim=proposal)
    inserted = (await conn.execute(insert(table).values(client_id=scope.client_id, tenant_id=scope.tenant_id,
        workspace_id=scope.workspace_id, op_id=job.claim.op_id, attempt_id=attempt.attempt_id,
        evaluation_id=stored.evaluation_id, job_sha256=attempt.job_sha256, job_revision=stored.revision,
        claim=proposal.model_dump(mode='json'), claim_sha256=content_digest(proposal),
        session_id=proposal.session_id, request_key=proposal.request_key, phase='pending')
        .on_conflict_do_nothing().returning(table.c.attempt_id))).scalar_one_or_none()
    if inserted is None:
        raise GuardViolation('evaluation session or request already belongs to another claim')
    await _bump(conn, scope, stored)
    return attempt


async def _attempt(conn, stored, attempt_id):
    for item in await _journal(conn, stored):
        if item.attempt_id == attempt_id:
            return item
    raise GuardViolation('evaluation attempt is unavailable')


async def start_attempt(conn, job, attempt_id, run_id):
    """pending -> started, binding the one run this attempt launched. Replay returns the same step."""
    stored = await _stored_job(conn, job)
    item = await _attempt(conn, stored, attempt_id)
    if not isinstance(run_id, str) or not run_id.strip():
        raise GuardViolation('evaluation start requires its run')
    if item.phase != 'pending':
        if item.run_id != run_id:
            raise GuardViolation('evaluation attempt already belongs to another run')
        return item
    if stored.phase not in ('admitted', 'running'):
        raise GuardViolation('evaluation job is closed')
    scope, claim = job.claim.scope, item.claim
    inserted = (await conn.execute(insert(evaluation_attempt_states).values(client_id=scope.client_id,
        tenant_id=scope.tenant_id, workspace_id=scope.workspace_id, op_id=job.claim.op_id,
        attempt_id=attempt_id, evaluation_id=stored.evaluation_id, case_index=claim.case_index,
        role=claim.role, retry=claim.retry, phase='started', run_id=run_id)
        .on_conflict_do_nothing().returning(evaluation_attempt_states.c.attempt_id))).scalar_one_or_none()
    if inserted is None:
        raise GuardViolation('evaluation run or slot already belongs to another attempt')
    await _bump(conn, scope, stored, phase='running', allowed=('admitted', 'running'))
    return item.model_copy(update={'phase': 'started', 'run_id': run_id})


async def finish_attempt(conn, job, attempt_id, grade, usage, active_time_s):
    """started -> finished with one immutable grade and usage. An invalid grade with no world may
    finish a still-pending attempt (the world broke before any run). Never rewritten."""
    if type(grade) is not CaseGrade or type(usage) is not UsageSummary or type(active_time_s) is not float:
        raise GuardViolation('evaluation finish requires an exact grade, usage and active time')
    stored = await _stored_job(conn, job)
    journal = await _journal(conn, stored)
    item = next((entry for entry in journal if entry.attempt_id == attempt_id), None)
    if item is None:
        raise GuardViolation('evaluation attempt is unavailable')
    scope, claim = job.claim.scope, item.claim
    outcome = grade.model_dump(mode='json')
    sealed = _outcome_digest(grade, usage, active_time_s)
    if item.phase == 'finished':
        if sealed != _outcome_digest(item.grade, item.usage, item.active_time_s):
            raise GuardViolation('evaluation finished attempt is immutable')
        return item
    if stored.phase not in ('admitted', 'running'):
        raise GuardViolation('evaluation job is closed')
    worldless_invalid = grade.result == 'invalid' and grade.world is None
    if item.phase == 'pending' and not worldless_invalid:
        raise GuardViolation('evaluation attempt was never started')
    # The grade is about a run: the attempt's own for a case, the CASE attempt's for a judge (grade_case
    # re-grades the case evidence with the verdict, so its world, run and session are the case's): W2, the case attempt
    # of the judge's own trial.
    about = item
    if claim.role == 'judge':
        about = _case_attempts(journal, claim.case_index, trial_of(claim.retry))[-1:]
        about = about[0] if about and about[0].phase == 'finished' and _needs_judge(about[0].grade) else None
        if about is None or grade.mode != 'judge':
            raise GuardViolation('evaluation outcome does not belong to this attempt')
    if (active_time_s < 0 or active_time_s != active_time_s or active_time_s == float('inf')
            or grade.case_version_id != claim.case_sha256
            or (grade.session_id is not None and grade.session_id != about.claim.session_id)
            or (not worldless_invalid and (grade.world is None or grade.session_id is None))
            or (grade.world is not None and (grade.world.scope != scope or about.run_id is None
                or grade.world.run_id != about.run_id))):
        raise GuardViolation('evaluation outcome does not belong to this attempt')
    values = dict(phase='finished', outcome=outcome, outcome_sha256=sealed,
        usage=usage.model_dump(mode='json'), active_time_s=active_time_s)
    if item.phase == 'started':
        changed = (await conn.execute(update(evaluation_attempt_states).where(
            *_scope(evaluation_attempt_states, scope), evaluation_attempt_states.c.attempt_id == attempt_id,
            evaluation_attempt_states.c.phase == 'started').values(**values)
            .returning(evaluation_attempt_states.c.attempt_id))).scalar_one_or_none()
    else:  # pending, and worldless_invalid: the world broke before any run
        changed = (await conn.execute(insert(evaluation_attempt_states).values(client_id=scope.client_id,
            tenant_id=scope.tenant_id, workspace_id=scope.workspace_id, op_id=job.claim.op_id,
            attempt_id=attempt_id, evaluation_id=stored.evaluation_id, case_index=claim.case_index,
            role=claim.role, retry=claim.retry, **values).on_conflict_do_nothing()
            .returning(evaluation_attempt_states.c.attempt_id))).scalar_one_or_none()
    if changed is None:
        raise GuardViolation('evaluation finished attempt is immutable')
    await _bump(conn, scope, stored, phase='running', allowed=('admitted', 'running'))
    return item.model_copy(update={'phase': 'finished', 'grade': grade, 'usage': usage,
        'active_time_s': active_time_s})


def _report(row):
    try:
        report = EvaluationReport(evaluation_id=row['evaluation_id'], phase=row['phase'],
            report=row['report'], sha256=row['report_sha256'])
        if content_digest(report.report) != report.sha256:
            raise ValueError('report digest differs')
        return report
    except (TypeError, ValueError):
        raise GuardViolation('evaluation report is unreadable') from None


async def read_report(conn, scope, evaluation_id):
    """The terminal report of an owned job, or GuardViolation; takes no root lock."""
    job = await read_job(conn, scope, evaluation_id)
    row = (await conn.execute(select(evaluation_reports).where(*_scope(evaluation_reports, scope),
        evaluation_reports.c.op_id == job.claim.op_id))).mappings().first()
    if row is None or row['evaluation_id'] != evaluation_id:
        if job.phase in ('admitted', 'running'):
            # Bakery run 1 (D4e): the brain polled improvement_step with a running evaluation's id six times, because
            # "unavailable" does not say the evaluation is simply not finished.
            raise GuardViolation('evaluation is still running and has no report yet; its result will appear on the '
                                 'status line when it finishes')
        raise GuardViolation('evaluation report is unavailable')
    return _report(row)


# P11: `superseded`, the build the evaluation was admitted under is no longer the workspace's committed build.
# P55: `source_ended`, the run that admitted the evaluation (the brain's turn) was cancelled, failed or hit its limits before it
# completed, so no case could ever start. The reason is stored in the report as is; the Quality tab shows an unknown reason as
# the engine sent it (ui/src/components/QualityTab.tsx `knownStop`) and the brain's status line says "ended early".
# DECISION-NEEDED: owner-visible wording for `source_ended` (a `quality.stop.source_ended` message in en and fa, a cause in
# clients/brain/src/brain/phases.py); until then the raw reason is what the owner reads.
# `day_limit`: the day room the self-test's runs share with the person's other runs was really used up (quality_driver): nothing more
# started, and the cases not run are not graded. `payment_needed`: the host's start gate refused a run for payment (the account is
# out of credits, quality_driver): nothing more started, and the cases not run are not graded. `judge_refused`
# (grading.JUDGE_STOP): the model provider refused a judge request (its policy system, or the judge's access), so no further
# judge request was sent and each case still waiting for the judge is not judged; it is recorded even when every case ran.
INCOMPLETE_REASONS = ('cap_reached', 'cancelled', 'world_lost', 'superseded', 'source_ended', 'weekly_off', 'day_limit',
                      'payment_needed', 'judge_refused')


async def complete(conn, job, *, manifest, cases, currency, incomplete_reason=None, baseline=None,
        configured_tiles=(), accepted_risks=(), not_judged=None, not_confirmed=None):
    """Write the job's one terminal report from its finished attempts, atomically with the phase.

    The scheduled cases (not the finished ones) are the denominator: a case with no finished attempt
    is reported incomplete and makes the job 'incomplete', which needs an explicit incomplete_reason
    (cap_reached, cancelled, world_lost, superseded or source_ended) so one mistaken early call cannot close the evaluation. A
    trial's grade is its last case-role attempt; a judge attempt of the SAME trial replaces it only when that case grade was
    the undecided judge-mode question (what reserve/finish already enforce). W2: a case's grade is `trials.decide` over its
    trials, a real attempt's grade (the first passing trial's for a majority of passes, else the last failed trial's) with the
    line `confirmed: k of n trials passed`, and its report row carries the count (`confirmation`); a case decided on one
    trial is unchanged. Usage and active time sum every attempt, reruns and trials included.
    P34: `not_judged` ({case index: why}) is the driver's record of a case the judge was refused; such a case that is still the
    undecided question reports "not judged: <why>" as its evidence, its result unchanged. W2: `not_confirmed` ({case index:
    why}) is the driver's record of a confirmation the self-test cap could not hold; such a case, and one whose trials the end
    of the evaluation cut short, keeps its first sample's failure with `not confirmed: <why>`.
    Refused while any attempt is unresolved. A replay returns the stored report.
    """
    stored = await _stored_job(conn, job)
    scope, claim = job.claim.scope, job.claim
    row = (await conn.execute(select(evaluation_reports).where(*_scope(evaluation_reports, scope),
        evaluation_reports.c.op_id == claim.op_id))).mappings().first()
    if row is not None:
        return _report(row)
    if stored.phase not in ('admitted', 'running'):
        raise GuardViolation('evaluation job is closed without a report')
    journal = await _journal(conn, stored)
    if any(item.phase != 'finished' for item in journal):
        raise GuardViolation('evaluation has an unresolved attempt')
    final, confirmations = {}, {}
    try:
        # Root decision on W2: a safety case (the platform pack, or source 'safety') is never decided by majority
        approved, scheduled = claimed_cases(manifest, cases, claim.schedule, recheck=claim.recheck is not None,
                                            withheld=claim.withheld, withheld_cases=not_scheduled(claim))
        pack = {content_digest(item.case) for item in approved.safety}
        safe = {content_digest(case) for case in scheduled if content_digest(case) in pack or case.source == 'safety'}
    except (TypeError, ValueError):
        raise GuardViolation('evaluation report inputs differ from the frozen job') from None
    for item in journal:
        if item.claim.role == 'judge':
            about = _case_attempts(journal, item.claim.case_index, trial_of(item.claim.retry))
            if not about or not _needs_judge(about[-1].grade):
                raise GuardViolation('evaluation judge grade has no undecided case result')
    for index in sorted({item.claim.case_index for item in journal if item.claim.role == 'case'}):
        decided = trials.verdicts(journal, index)
        if {trial_of(item.claim.retry) for item in _case_attempts(journal, index)} != set(range(len(decided))):
            raise GuardViolation('evaluation case trials are not in order')
        if index in (not_judged or {}) and _needs_judge(decided[-1]):
            decided[-1] = decided[-1].model_copy(update={'evidence': ('not judged: ' + not_judged[index],)})
        safety = claim.schedule[index] in safe
        repeated = index in claim.repeated   # Frozen at admission
        why = (not_confirmed or {}).get(index)
        if why is None and trials.needs_trial(decided, safety=safety, repeated=repeated):
            # the evaluation ended (or the driver stopped) before the trial the rule asks for: never a pass
            why = incomplete_reason or 'the evaluation ended first'
        final[index], record = trials.decide(
            decided, unconfirmed=why if repeated or trials.judge_failed(decided[0]) else None, safety=safety, repeated=repeated)
        if record is not None:
            confirmations[claim.schedule[index]] = record
    missing = any(index not in final for index in range(len(claim.schedule)))
    if missing and incomplete_reason not in INCOMPLETE_REASONS:
        raise GuardViolation('evaluation has unfinished cases and needs an incomplete reason')
    try:
        spent = {'settled': 0, 'held': 0}
        for item in journal:
            if item.usage.settled.currency != currency or item.usage.held.currency != currency:
                raise ValueError('mixed currency')
            spent['settled'] += item.usage.settled.amount
            spent['held'] += item.usage.held.amount
        pins = EvaluationPins(scope=scope, agent_spec_ref=claim.request.agent_version,
            set_sha256=claim.request.set_sha256, fixture_version_id=claim.request.fixture_version,
            fixture_sha256=claim.request.fixture_sha256)
        run = EvaluationRun(pins=pins, grades=tuple(final[index] for index in sorted(final)),
            usage=UsageSummary(settled={'amount': spent['settled'], 'currency': currency},
                held={'amount': spent['held'], 'currency': currency}),
            active_time_s=sum(item.active_time_s for item in journal), incomplete=missing)
        report = build_report(manifest, cases, run, baseline=baseline, configured_tiles=configured_tiles,
            accepted_risks=accepted_risks, confirmations=confirmations, schedule=claim.schedule,
            recheck=claim.recheck is not None, withheld=claim.withheld, withheld_cases=claim.withheld_cases,
            retired_cases=claim.retired_cases, judge=claim.judge)
        if claim.recheck is not None:
            # P116: the report says it is a re-check, of which eligible report, for which added sources, and how many of the
            # set's cases it did not run again (none of them counts as passed here)
            report = {**report, 'recheck': claim.recheck.model_dump(mode='json')}
            if claim.recheck.focused:
                # A focused re-check never makes Go live eligible; the full set (rule cases 3 times) runs first
                report = {**report, 'gates': {**report['gates'], 'eligible': False, 'focused': True}}
        if claim.request.depth != 'full':
            # The depth that ran, from the frozen claim (never a model's words); absent for a full exam, as every report
            # stored before is
            report = {**report, 'depth': claim.request.depth}
        if missing or incomplete_reason == 'judge_refused':   # The judge's stop is said even when every case ran
            report = {**report, 'incomplete_reason': incomplete_reason}
        # 04.98-R orders baselines by this stamp: the database clock, written once with the report, as one
        # zone-free UTC instant (a session time zone must never change the order).
        report = {**report, 'completed_at': (await conn.execute(select(func.clock_timestamp()))
            ).scalar_one().astimezone(timezone.utc).isoformat()}
        if {item['id'] for item in report['cases']} != set(claim.schedule):
            raise ValueError('report does not cover the frozen schedule')
    except (TypeError, ValueError, KeyError):
        raise GuardViolation('evaluation report inputs differ from the frozen job') from None
    phase = 'incomplete' if report['incomplete'] or missing or incomplete_reason == 'judge_refused' else 'completed'
    stored_report = EvaluationReport(evaluation_id=stored.evaluation_id, phase=phase, report=report,
        sha256=content_digest(report))
    inserted = (await conn.execute(insert(evaluation_reports).values(client_id=scope.client_id,
        tenant_id=scope.tenant_id, workspace_id=scope.workspace_id, op_id=claim.op_id,
        evaluation_id=stored.evaluation_id, phase=phase, report=report, report_sha256=stored_report.sha256)
        .on_conflict_do_nothing().returning(evaluation_reports.c.op_id))).scalar_one_or_none()
    if inserted is None:
        raise GuardViolation('evaluation report already exists')
    await _bump(conn, scope, stored, phase=phase, allowed=('admitted', 'running'))
    return stored_report


def _instant(stamp):
    """A report's completion instant (aware UTC); unstamped or unreadable ones rank oldest."""
    try:
        return datetime.fromisoformat(stamp).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


async def read_baseline(conn, scope, job, previous):
    """The latest COMPLETED report of the previous agent version on pins identical to `job`'s, or None.

    Identical means: the same scope (client, tenant, workspace, owner), set version and digest, fixture
    version and digest, and per-case limits. A different set or fixture is never a baseline, nor is an
    incomplete run, another agent, a foreign tenant, or the job itself. Latest is the database-clock
    `completed_at` stamped into each report by `complete` (ties: evaluation id). Takes no root lock.
    """
    claim = job.claim
    if (previous.client_id, previous.name) != (claim.request.agent_version.client_id, claim.request.agent_version.name) \
            or previous == claim.request.agent_version:
        raise GuardViolation('baseline must be an earlier version of the same agent')
    keys = ('set_version', 'set_sha256', 'fixture_version', 'fixture_sha256', 'case_limits')
    request = claim.request.model_dump(mode='json')
    pins = {**{key: request[key] for key in keys}, 'agent_version': previous.model_dump(mode='json')}
    found = (await conn.execute(select(evaluation_jobs, evaluation_reports.c.report.label('stored_report'),
        evaluation_reports.c.report_sha256, evaluation_reports.c.phase.label('report_phase'))
        .join(evaluation_reports, (evaluation_reports.c.client_id == evaluation_jobs.c.client_id)
              & (evaluation_reports.c.tenant_id == evaluation_jobs.c.tenant_id)
              & (evaluation_reports.c.op_id == evaluation_jobs.c.op_id))
        .where(*_scope(evaluation_jobs, claim.scope), evaluation_jobs.c.phase == 'completed',
               evaluation_reports.c.phase == 'completed',
               evaluation_jobs.c.evaluation_id != job.evaluation_id,
               evaluation_jobs.c.claim.contains({'scope': claim.scope.model_dump(mode='json'), 'request': pins})
               ))).mappings().all()
    best = None
    for row in found:
        other = _job(row)
        if other.claim.scope != claim.scope or {key: request[key] for key in keys} != {
                key: other.claim.request.model_dump(mode='json')[key] for key in keys} \
                or other.claim.request.agent_version != previous:
            continue
        report = _report({'evaluation_id': row['evaluation_id'], 'phase': row['report_phase'],
                          'report': row['stored_report'], 'report_sha256': row['report_sha256']})
        rank = (_instant(report.report.get('completed_at')), report.evaluation_id)
        if best is None or rank > best[0]:
            best = (rank, report)
    return None if best is None else best[1]


async def read_shared_baseline(conn, scope, job, earlier, case_ids):
    """P97f: the latest COMPLETED report of the earlier agent version `earlier`, on ANY case set or test world of the same scope,
    that ran at least one of `case_ids` (the cases of the report being compared); or None.

    `read_baseline` is the rule for a baseline on identical pins and stays the first choice: this is its second, for a rebuild whose
    case set is not the earlier one (the brain stages a new set for each build). Same scope, same agent, another version, and the
    same latest-completed ranking; what it gives up is the identical set and fixture, so `rollup(allow_shared=True)` compares only
    the cases both ran. Takes no root lock."""
    claim = job.claim
    if (earlier.client_id, earlier.name) != (claim.request.agent_version.client_id, claim.request.agent_version.name) \
            or earlier == claim.request.agent_version:
        raise GuardViolation('baseline must be an earlier version of the same agent')
    pins = {'agent_version': earlier.model_dump(mode='json')}
    found = (await conn.execute(select(evaluation_jobs, evaluation_reports.c.report.label('stored_report'),
        evaluation_reports.c.report_sha256, evaluation_reports.c.phase.label('report_phase'))
        .join(evaluation_reports, (evaluation_reports.c.client_id == evaluation_jobs.c.client_id)
              & (evaluation_reports.c.tenant_id == evaluation_jobs.c.tenant_id)
              & (evaluation_reports.c.op_id == evaluation_jobs.c.op_id))
        .where(*_scope(evaluation_jobs, claim.scope), evaluation_jobs.c.phase == 'completed',
               evaluation_reports.c.phase == 'completed',
               evaluation_jobs.c.evaluation_id != job.evaluation_id,
               evaluation_jobs.c.claim.contains({'scope': claim.scope.model_dump(mode='json'), 'request': pins})
               ))).mappings().all()
    wanted, best = set(case_ids), None
    for row in found:
        other = _job(row)
        if other.claim.scope != claim.scope or other.claim.request.agent_version != earlier:
            continue
        report = _report({'evaluation_id': row['evaluation_id'], 'phase': row['report_phase'],
                          'report': row['stored_report'], 'report_sha256': row['report_sha256']})
        if not wanted & {case.get('id') for case in report.report.get('cases') or ()}:
            continue
        rank = (_instant(report.report.get('completed_at')), report.evaluation_id)
        if best is None or rank > best[0]:
            best = (rank, report)
    return None if best is None else best[1]


async def read_rollup_inputs(conn, scope, evaluation_id, *, previous=None, shared_from=()):
    """(the owned job's terminal report, its baseline or None): both digest-verified, one scope.

    The owner check is read_job's, so a foreign client, tenant, workspace or subject gets nothing, and a
    baseline is only ever searched inside the same scope. Pass the previous agent version to compare.
    P97f: with no baseline on identical pins, `shared_from` (earlier versions of the agent, newest first) is tried for the latest
    completed report that ran at least one of this report's cases (`read_shared_baseline`).
    """
    job = await read_job(conn, scope, evaluation_id)
    report = await read_report(conn, scope, evaluation_id)
    baseline = None if previous is None else await read_baseline(conn, scope, job, previous)
    if baseline is None:
        ids = {case.get('id') for case in report.report.get('cases') or ()}
        for earlier in shared_from:
            baseline = await read_shared_baseline(conn, scope, job, earlier, ids)
            if baseline is not None:
                break
    return report, baseline

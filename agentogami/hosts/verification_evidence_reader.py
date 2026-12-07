"""04.92 / brain-growth 4.7: task-specific, read-only authoritative evidence.

Adapt VerificationService.read's 04.90 receipt/freshness checks for a consumer
that already owns its transaction. No model verdict, run aggregate, or cached
task revision is authority to finish a task.
"""
from dataclasses import dataclass
from types import SimpleNamespace

from sqlalchemy import select

from agentogami.capabilities.ver.tool import result_key
from agentogami.contracts import GuardViolation, VerificationStatus
from agentogami.hosts.verification_schema import results
from agentogami.kernel.dispatch.receipt import receipt_parts
from agentogami.kernel.state.repositories import in_scope
from agentogami.kernel.state.tables import operations, runs, spec_snapshots


@dataclass(frozen=True)
class TaskEvidence:
    status: VerificationStatus
    passed: int
    total: int


async def task_evidence(service, uow, actor, task_id, *, history=None, required_spec_ref=None, prelocked=False):
    """Read current ACL and every criterion under the task lock.

    Completion additionally holds the exclusive policy lock before entering,
    preventing operation admission phantoms until its COMMIT. A read-only caller
    must keep this unit open while relying on the snapshot. Optional history is
    for run aggregates; absence means all verification operations for this task.
    Run aggregates prelock every task in sorted order before evidence I/O and
    pass prelocked=True; facts still rereads the current actor's task ACL.
    """
    subject = SimpleNamespace(principal=actor)
    if not prelocked:
        await service.snapshot(uow, subject, task_id, locked=True)
    current = await service.facts(uow, subject, task_id)
    evidence = current['evidence']
    passed, total = sum(g['result'] == 'passed' for g in evidence), len(evidence)
    unknown = TaskEvidence(VerificationStatus.UNVERIFIED, passed, total)
    judge_required = False
    if required_spec_ref is not None:
        if required_spec_ref.client_id != uow.scope.client_id:
            raise GuardViolation('completion specification is unavailable')
        spec = (await uow.session.execute(select(spec_snapshots.c.spec).where(
            spec_snapshots.c.client_id == uow.scope.client_id,
            spec_snapshots.c.spec_hash == required_spec_ref.spec_hash))).scalar_one_or_none()
        if spec is None or 'ver' not in spec.get('capabilities', {}):
            raise GuardViolation('completion specification is unavailable')
        judge_required = 'judge' in spec.get('models', {})
    if history is None:
        history = (await uow.session.execute(select(operations).where(
            *in_scope(operations, uow.scope), operations.c.tool == 'verify_task',
            operations.c.args['task'].astext == task_id)
            .order_by(operations.c.created_at, operations.c.op_id))).mappings().all()
    if not total or any(op['status'] in {'unknown', 'admitted', 'awaiting_approval'} for op in history):
        return unknown
    applicable = [op for op in history if op['args'].get('task') == task_id
        and op['preconditions'].get('files_revision') == current['files_revision']
        and op['preconditions'].get('criteria_hash') == current['criteria_hash']]
    if not applicable or applicable[-1]['status'] != 'succeeded':
        return unknown
    operation = applicable[-1]
    try:
        destination = receipt_parts(operation['receipt'])[0]
    except (AttributeError, KeyError, TypeError, ValueError):
        return unknown
    if destination is None:
        return unknown
    row = (await uow.session.execute(select(results).where(*in_scope(results, uow.scope),
        results.c.result_id == result_key(current), results.c.task_id == task_id,
        results.c.files_revision == current['files_revision'],
        results.c.criteria_hash == current['criteria_hash']))).mappings().first()
    if row is None:
        return unknown
    origin = (await uow.session.execute(select(operations).where(*in_scope(operations, uow.scope),
        operations.c.op_id == row['op_id'], operations.c.run_id == row['run_id'],
        operations.c.tool == 'verify_task', operations.c.status == 'succeeded'))).mappings().first()
    if (origin is None or origin['args'] != {'task': task_id}
            or any(origin['preconditions'].get(key) != row[key]
                   for key in ('task_id', 'task_revision', 'files_revision', 'criteria_hash', 'evidence'))):
        return unknown
    try:
        if receipt_parts(origin['receipt'])[0] != row['receipt']:
            return unknown
    except (AttributeError, KeyError, TypeError, ValueError):
        return unknown
    expected = {'task_id': task_id, 'files_revision': current['files_revision'],
        'criteria_hash': current['criteria_hash'], 'verification_status': row['result'],
        'passed': passed, 'total': total, 'evidence': evidence}
    if row['gate'] == 'judge':
        expected['judge_attempt'] = row['judge_attempt']
    if row['receipt'] != destination or row['receipt'] != expected or row['evidence'] != evidence:
        return unknown
    if row['gate'] == 'judge':
        if current['result'] != 'passed':
            return unknown
        if required_spec_ref is not None:
            source_hash = (await uow.session.execute(select(runs.c.spec_hash).where(
                *in_scope(runs, uow.scope), runs.c.run_id == row['run_id']))).scalar_one_or_none()
            if source_hash != required_spec_ref.spec_hash:
                return unknown
        # 04.91 owns the exact gateway-attempt proof. The independent 04.92
        # slice fails closed until that optional implementation is installed.
        try:
            from agentogami.hosts.verification_judge import judge_receipt_valid
        except ModuleNotFoundError as error:
            if error.name != 'agentogami.hosts.verification_judge':
                raise
            return unknown
        if not await judge_receipt_valid(uow, row):
            return unknown
    elif (row['gate'] != 'deterministic' or row['judge_attempt'] is not None
            or row['result'] != current['result'] or (judge_required and current['result'] == 'passed')):
        return unknown
    return TaskEvidence(VerificationStatus(row['result']), passed, total)

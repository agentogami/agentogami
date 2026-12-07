"""04.44/04.71 / brain-growth4.1,4.5; private context reads.

The admitted starter row is the only run-to-task binding. No caller chooses a
task ID, and neither a session name nor workspace content confers authority.
"""
import hashlib

from sqlalchemy import and_, select

from agentogami.contracts import BlobRef, Cancelled, GuardViolation, NotFound
from agentogami.hosts.task_schema import files, todos, workspaces
from agentogami.hosts.task_start_schema import starts, task_for_run
from agentogami.kernel.context.tasks import render_task_brief
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

# OBSERVED: Hermes kanban_db.py:_CTX_MAX_PRIOR_ATTEMPTS (325). Keep the
# newest ten row references; the renderer visibly caps their evidence excerpt.
_EVIDENCE_ROWS = 10


def _run_join(table):
    return and_(starts.c.client_id == table.c.client_id, starts.c.tenant_id == table.c.tenant_id,
                starts.c.run_id == table.c.run_id)


async def _plan_ref(uow, task_id):
    """Exact current manifest entry, never a caller-selected path or blob name."""
    manifest = (await uow.session.execute(select(workspaces.c.manifest).where(
        *in_scope(workspaces, uow.scope), workspaces.c.task_id == task_id))).scalar_one_or_none()
    if manifest is None or "PLAN.md" not in manifest:
        return None
    row = (await uow.session.execute(select(files).where(*in_scope(files, uow.scope),
        files.c.task_id == task_id, files.c.file_id == manifest["PLAN.md"],
        files.c.path == "PLAN.md", files.c.deleted.is_(False)))).mappings().first()
    if row is None:
        raise NotFound("task plan unavailable")
    # Existing task workspace byte bound (04.45); cap before artifact I/O.
    from agentogami.capabilities.tasks.workspace import MAX_FILE_BYTES
    if not 0 <= row["size"] <= MAX_FILE_BYTES:
        raise GuardViolation("task plan exceeds the workspace bound")
    return BlobRef(name=row["blob_name"], sha256=row["sha256"], size=row["size"])


def _same_run(run, identity):
    if (run.principal != identity.principal or run.session_id != identity.session_id
            or run.generation != identity.generation):
        raise GuardViolation("task context run identity changed")
    # 04.82: a valid run's durable stop is a normal runtime cancellation, not a
    # context-integrity failure. Identity mismatch still wins over cancellation.
    if run.cancel_requested:
        raise Cancelled()


async def task_evidence(uow, task_id):
    """The brief's latest evidence: the task's newest admitted ordinary starts and their operations.

    04.98 T04.98f / review 98-G F1: never an evaluation start (a tested case run or a judge run). Their
    outputs and verdicts reach the brain only through the 04.99 critic projection, which drops expected
    results, withheld and sensitive cases and judge configuration field by field.
    """
    runs, operations = tables.runs, tables.operations
    ordinary = (*in_scope(starts, uow.scope), starts.c.task_id == task_id, starts.c.status == "admitted",
                starts.c.reason != "evaluation")
    task_runs = (await uow.session.execute(select(runs.c.run_id, runs.c.status, runs.c.result)
        .join(starts, _run_join(runs)).where(*in_scope(runs, uow.scope), *ordinary)
        .order_by(starts.c.seq.desc()).limit(_EVIDENCE_ROWS))).mappings().all()
    task_operations = (await uow.session.execute(select(operations.c.op_id, operations.c.tool,
        operations.c.status, operations.c.result_ref, operations.c.receipt, operations.c.evidence)
        .join(starts, _run_join(operations)).where(*in_scope(operations, uow.scope), *ordinary)
        .order_by(operations.c.created_at.desc(), operations.c.op_id.desc())
        .limit(_EVIDENCE_ROWS))).mappings().all()
    return {"operations": [dict(row) for row in task_operations], "runs": [dict(row) for row in task_runs]}


async def read_task_brief(units, deps, *, artifacts=None):
    """Fresh scoped rows for this step; an unreadable bound task fails closed.

    reference@bc909070 backend/app/services/stored_content_service.py:get_owned
    (530-550) supplies the precaution: scope every lookup by all owner columns,
    never by the supplied handle alone. The reviewed starter resolver also
    checks current owner/member ACL and the actual admitted run/session.
    """
    identity = deps.identity
    async with units(scope_of(identity.principal)) as uow:
        run = await uow.runs.get(identity.run_id)
        _same_run(run, identity)
        binding = (await uow.session.execute(select(starts.c.task_id).where(
            *in_scope(starts, uow.scope), starts.c.run_id == run.run_id,
            starts.c.reason != "evaluation",
            starts.c.status == "admitted"))).scalar_one_or_none()
        if binding is None:
            return None
        task = await task_for_run(uow, run)
        if task is None:
            raise NotFound("task context unavailable")
        todo = (await uow.session.execute(select(todos).where(
            *in_scope(todos, uow.scope), todos.c.task_id == task["task_id"]))).mappings().first()
        if todo is None:
            raise NotFound("task context unavailable")
        evidence = await task_evidence(uow, task["task_id"])
        plan_ref = await _plan_ref(uow, task["task_id"]) if artifacts is not None else None
        # No session, lock or capability dispatch authority survives I/O.
        task, todo = dict(task), dict(todo)
    plan = None
    if plan_ref is not None:
        data = await artifacts.open(plan_ref)
        if len(data) != plan_ref.size or hashlib.sha256(data).hexdigest() != plan_ref.sha256:
            raise GuardViolation("task plan bytes differ from their current reference")
        plan = data.decode("utf-8")
        # A concurrent ACL loss, takeover or manifest change must fail before
        # provider admission, even if the store returned the old bytes.
        async with units(scope_of(identity.principal)) as uow:
            run = await uow.runs.get(identity.run_id)
            _same_run(run, identity)
            current = await task_for_run(uow, run)
            if current is None or current["task_id"] != task["task_id"]:
                raise NotFound("task context unavailable")
            current_todo = (await uow.session.execute(select(todos.c.revision).where(
                *in_scope(todos, uow.scope), todos.c.task_id == task["task_id"]))).scalar_one_or_none()
            if current["revision"] != task["revision"] or current_todo != todo["revision"]:
                raise GuardViolation("task context changed during the plan read")
            if await _plan_ref(uow, task["task_id"]) != plan_ref:
                raise GuardViolation("task plan changed during the context read")
    return render_task_brief(task, todo, evidence, plan=plan)

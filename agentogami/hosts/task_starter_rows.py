"""04.42 / design8.1: the private Tasks starter's single row writer.

Ported with changes from hermes-agent@0a374d167 hermes_cli/kanban_db_dispatch.py:
_dispatch_lane_task (claim before launch) and _reclaim_dead_workers (exact CAS).
Only capability rows are written here; runtime owns admission and resume flags.
No capability callback receives this module, a UOW or its SQL handles.
"""
from sqlalchemy import insert, select, update
from agentogami.contracts import GuardViolation, NotFound
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts, automatic_resumes
from agentogami.kernel.state.repositories import in_scope


class TaskRevisionMoved(GuardViolation):
    """The task's revision moved under a write (a lost compare-and-set). Not a `TaskRefused`: it carries no `model_reason`, so the
    model-facing text of the paths that raise it is as it always was (review); the person's route answers it as a stale 409."""


def may_control(row, actor) -> bool:
    """The one ownership rule: the task's owner and its members. `owned_task` and the person's task list both use it."""
    return actor.subject_id in {row["owner_subject_id"], *row["members"]}


async def owned_task(uow, task_id, actor, *, lock=False):
    query = select(tasks).where(tasks.c.task_id == task_id, *in_scope(tasks, uow.scope))
    if lock:
        query = query.with_for_update()
    row = (await uow.session.execute(query)).mappings().first()
    if row is None or not may_control(row, actor):
        raise NotFound("no owned task")
    return dict(row)


def require_eligible(task, *, explicit=False):
    if not (task["state"] in {"open", "active"}
            or (explicit and task["state"] == "waiting" and task["waiting_reason"] == "input")):
        raise GuardViolation("task is not active")


async def activate(uow, task, *, explicit=False):
    require_eligible(task, explicit=explicit)
    if task["state"] != "active":
        row = (await uow.session.execute(update(tasks).where(
            tasks.c.task_id == task["task_id"], tasks.c.revision == task["revision"],
            *in_scope(tasks, uow.scope)).values(state="active", waiting_reason=None,
                revision=tasks.c.revision + 1).returning(*tasks.c))).mappings().one()
        return dict(row)
    return task


async def set_state(uow, task, state, reason):
    if task["state"] == state and task["waiting_reason"] == reason:
        return task
    row = (await uow.session.execute(update(tasks).where(
        tasks.c.task_id == task["task_id"], tasks.c.revision == task["revision"],
        *in_scope(tasks, uow.scope)).values(state=state, waiting_reason=reason,
            revision=tasks.c.revision + 1).returning(*tasks.c))).mappings().one_or_none()
    if row is None:
        raise TaskRevisionMoved("task revision changed")
    return dict(row)


async def insert_claim(uow, values):
    # No NEW claim for a task whose workspace is retiring or erased. A pending claim written after the
    # retirement COMMIT would be refused at admission and then wedge the tasks purge (S6.3 review F3).
    from agentogami.kernel.policy.erasure import fence_claim
    found = (await uow.session.execute(select(tasks.c.source_message, tasks.c.owner_subject_id).where(
        tasks.c.task_id == values["task_id"], *in_scope(tasks, uow.scope)))).first()
    run_id = None if found is None else (found.source_message or {}).get("run_id")
    source = (run_id, found.owner_subject_id) if isinstance(run_id, str) and run_id else None
    if not await fence_claim(uow, source):
        raise GuardViolation("the task's workspace is being deleted")
    row = (await uow.session.execute(insert(starts).values(**values).returning(*starts.c))).mappings().one()
    return dict(row)


async def bind_claim(uow, claim, run_id):
    row = (await uow.session.execute(update(starts).where(
        starts.c.task_id == claim.task_id, starts.c.seq == claim.seq,
        starts.c.fingerprint == claim.fingerprint, starts.c.status == "pending",
        *in_scope(starts, uow.scope)).values(status="admitted", run_id=run_id)
        .returning(starts.c.run_id))).scalar_one_or_none()
    if row != run_id:
        raise GuardViolation("task claim already changed")


async def retire_claim(uow, claim, actor, now, *, reason="stale_task_revision"):
    """Retire a pending, never-admitted claim. `reason`: `stale_task_revision` (the task moved past it), or `start_refused`
    (the host's start gate refused its run before anything was written: hosts/quality_starter.py `_settle_unpaid`)."""
    if reason not in ("stale_task_revision", "start_refused"):
        raise GuardViolation("unknown task claim retirement reason")
    retired = (await uow.session.execute(update(starts).where(
        starts.c.task_id == claim.task_id, starts.c.seq == claim.seq,
        starts.c.fingerprint == claim.fingerprint, starts.c.status == "pending", starts.c.run_id.is_(None),
        *in_scope(starts, uow.scope)).values(status="retired", retired_by=actor.subject_id,
            retired_at=now, retirement_reason=reason).returning(starts.c.seq))).scalar_one_or_none()
    if retired != claim.seq:
        raise GuardViolation("task claim already changed")


async def charge_resume(uow, task, run, authorization):
    await uow.session.execute(insert(automatic_resumes).values(client_id=run.client_id, tenant_id=run.tenant_id,
        task_id=task["task_id"], run_id=run.run_id, generation=run.generation, authorization_op_id=authorization))


async def explicit_resume(uow, run):
    await uow.session.execute(update(automatic_resumes).where(
        automatic_resumes.c.run_id == run.run_id, automatic_resumes.c.generation == run.generation,
        *in_scope(automatic_resumes, uow.scope)).values(explicit_subject_id=run.principal.subject_id))


async def context_exhausted(uow, run):
    task_id = (await uow.session.execute(select(starts.c.task_id).where(
        starts.c.run_id == run.run_id, *in_scope(starts, uow.scope)))).scalar_one_or_none()
    if task_id is None:
        return
    try:
        task = await owned_task(uow, task_id, run.principal, lock=True)
    except NotFound:
        # Revocation forbids continuation; it must not roll back runtime's
        # already fenced terminal transition or strand its worker lease.
        return
    await uow.session.execute(update(starts).where(starts.c.run_id == run.run_id,
        *in_scope(starts, uow.scope)).values(context_exhausted_generation=run.generation))
    if not task["auto_resume"] and task["state"] == "active":
        await uow.session.execute(update(tasks).where(tasks.c.task_id == task_id,
            tasks.c.revision == task["revision"], *in_scope(tasks, uow.scope))
            .values(state="waiting", waiting_reason="input", revision=tasks.c.revision + 1))

"""04.42 private starter rows; not exposed through CapabilityStore aliases."""
from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKeyConstraint, Index, Integer, PrimaryKeyConstraint, Table, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from agentogami.hosts.task_schema import metadata


def common():
    return [Column("client_id", Text, nullable=False), Column("tenant_id", Text, nullable=False),
            Column("task_id", Text, nullable=False)]


def root(name):
    return ForeignKeyConstraint(["client_id", "tenant_id", "task_id"],
        ["cap_tasks.tasks.client_id", "cap_tasks.tasks.tenant_id", "cap_tasks.tasks.task_id"], name=name)


starts = Table("starts", metadata, *common(),
    Column("seq", Integer, nullable=False), Column("wake_key", Text, nullable=False),
    Column("request_key", Text, nullable=False), Column("session_id", Text, nullable=False),
    Column("input", Text, nullable=False), Column("principal", JSONB, nullable=False),
    Column("request_input", Text),
    Column("fingerprint", Text, nullable=False), Column("task_revision", Integer, nullable=False),
    Column("reason", Text, nullable=False), Column("predecessor_run_id", Text),
    Column("predecessor_session_id", Text), Column("authorization_op_id", Text),
    Column("status", Text, nullable=False), Column("run_id", Text),
    Column("context_exhausted_generation", Integer),
    Column("retired_by", Text), Column("retired_at", DateTime(timezone=True)), Column("retirement_reason", Text),
    PrimaryKeyConstraint("client_id", "tenant_id", "task_id", "seq", name="pk_task_starts"),
    UniqueConstraint("client_id", "tenant_id", "task_id", "wake_key", name="uq_task_start_wake"),
    UniqueConstraint("client_id", "tenant_id", "request_key", name="uq_task_start_request"),
    UniqueConstraint("client_id", "tenant_id", "run_id", name="uq_task_start_run"),
    CheckConstraint("seq >= 1 AND task_revision >= 0", name="ck_task_start_sequence"),
    CheckConstraint("(status IN ('pending', 'retired') AND run_id IS NULL) OR (status = 'admitted' AND run_id IS NOT NULL)", name="ck_task_start_binding"),
    CheckConstraint("(status = 'retired' AND retired_by IS NOT NULL AND retired_at IS NOT NULL AND retirement_reason IS NOT NULL AND retirement_reason IN ('stale_task_revision', 'start_refused')) OR (status != 'retired' AND retired_by IS NULL AND retired_at IS NULL AND retirement_reason IS NULL)", name="ck_task_start_retirement"),
    root("fk_task_start_task"), schema="cap_tasks")
Index("uq_task_start_pending", starts.c.client_id, starts.c.tenant_id, starts.c.task_id,
      unique=True, postgresql_where=text("status = 'pending'"))

automatic_resumes = Table("automatic_resumes", metadata, *common(),
    Column("run_id", Text, nullable=False), Column("generation", Integer, nullable=False),
    Column("authorization_op_id", Text, nullable=False),
    Column("explicit_subject_id", Text),
    PrimaryKeyConstraint("client_id", "tenant_id", "task_id", "run_id", "generation", name="pk_task_automatic_resumes"),
    CheckConstraint("generation >= 1", name="ck_task_resume_generation"),
    root("fk_task_resume_task"), schema="cap_tasks")


async def task_for_run(uow, run):
    """Private read-only context binding, using actual admitted run identity.

    D157 successors have new sessions. Neither the original task session nor a
    conversation link is evidence that the current run belongs to a task.
    """
    from copy import deepcopy
    from sqlalchemy import and_, or_, select
    from agentogami.contracts import NotFound
    from agentogami.hosts.task_schema import tasks
    from agentogami.kernel.state.repositories import in_scope
    try:
        stored = await uow.runs.get(run.run_id)
    except NotFound:
        return None
    if stored.principal != run.principal or stored.session_id != run.session_id:
        return None
    row = (await uow.session.execute(select(tasks).join(starts, and_(
        starts.c.client_id == tasks.c.client_id, starts.c.tenant_id == tasks.c.tenant_id,
        starts.c.task_id == tasks.c.task_id)).where(
        *in_scope(starts, uow.scope), *in_scope(tasks, uow.scope),
        starts.c.status == "admitted", starts.c.run_id == stored.run_id,
        starts.c.reason != "evaluation",
        starts.c.session_id == stored.session_id,
        or_(tasks.c.owner_subject_id == stored.principal.subject_id,
            tasks.c.members.contains([stored.principal.subject_id]))))).mappings().first()
    return None if row is None else deepcopy(dict(row))

"""The tasks capability's own writer for a task a trusted host makes from trusted state (the build approval's
self-test task, hosts/self_test_task.py), so the host never writes `cap_tasks` itself (the single-writer map:
`cap_tasks` belongs to capabilities/tasks).

The rows are the ones `adapter.create_transaction` writes for a model's create_task (the task, its empty todo list and
its conversation link), in the caller's unit of work; the host computes their values from the build approval. The
tables come from the host's task schema (agentogami.hosts.task_schema; this package does not import hosts), so each
insert names its table for the single-writer scan.
"""
from __future__ import annotations

from sqlalchemy import insert, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

__all__ = ["clear_host_task_mark", "insert_host_link", "insert_host_task", "insert_host_task_if_absent", "move_host_task",
           "replace_host_task_mark"]


async def insert_host_task(session, schema, *, common, task, link):
    """Insert one task with its empty todo list and its conversation link. `schema` maps 'tasks', 'todos' and 'links'
    to the capability's tables; `common` is the tenancy and revision every row carries."""
    await session.execute(insert(schema['tasks']).values(**common, **task))  # writer-check: cap_tasks.tasks
    await session.execute(insert(schema['todos']).values(**common, task_id=task['task_id'], items=[]))  # writer-check: cap_tasks.todos
    await session.execute(insert(schema['links']).values(**common, **link))  # writer-check: cap_tasks.links


async def insert_host_link(session, schema, *, common, link):
    """Link one more conversation to a host-made task (RF-19: a new designer conversation of the same workspace reaches its
    workbench). The caller checks the conversation is the workspace's. A link already there (a parallel first call of the same
    conversation committed it) is left as it is (ON CONFLICT DO NOTHING, review M3)."""
    await session.execute(pg_insert(schema['links']).values(**common, **link).on_conflict_do_nothing())  # writer-check: cap_tasks.links


async def insert_host_task_if_absent(session, schema, *, common, task, link):
    """`insert_host_task` for a task whose id is derived (RF-19's workbench): a parallel first call that already made it wins
    and these inserts do nothing (ON CONFLICT DO NOTHING waits for that unit, then skips), so the second call reads the task
    instead of failing on its key (review M3). The caller re-reads the task."""
    await session.execute(pg_insert(schema['tasks']).values(**common, **task).on_conflict_do_nothing())  # writer-check: cap_tasks.tasks
    await session.execute(pg_insert(schema['todos']).values(**common, task_id=task['task_id'], items=[]).on_conflict_do_nothing())  # writer-check: cap_tasks.todos
    await session.execute(pg_insert(schema['links']).values(**common, **link).on_conflict_do_nothing())  # writer-check: cap_tasks.links


async def move_host_task(session, schema, *, client_id, tenant_id, task_id, state, waiting_reason=None, from_states,
                         scope_snapshot=None):
    """Move one host-made task to `state` (revision + 1) when it is now in one of `from_states`; True when it moved.
    `scope_snapshot`, when given, replaces the task's (the host's reopen gives the later run its own time window).

    The self-test task ends with its evaluation (H2: a finished self-test left its task `active`, so after two agents
    the person's active-task cap was full and the third agent's self-test never ran), and is reopened for a later
    evaluation of the same build. The host decides which; this is the capability's own writer of the row, so the
    single-writer map holds. A task already elsewhere (a human stopped it, say) is left as it is."""
    tasks = schema['tasks']
    moved = await session.execute(update(tasks).where(  # writer-check: cap_tasks.tasks
        tasks.c.client_id == client_id, tasks.c.tenant_id == tenant_id, tasks.c.task_id == task_id,
        tasks.c.state.in_(sorted(from_states))).values(state=state, waiting_reason=waiting_reason,
            revision=tasks.c.revision + 1, **({} if scope_snapshot is None else {'scope_snapshot': scope_snapshot}))
        .returning(tasks.c.task_id))
    return moved.first() is not None


async def clear_host_task_mark(session, schema, *, client_id, tenant_id, task_id, mark):
    """RF-21: clear the host's wake mark (`waiting_reason` == `mark`) of an ended host-made task, leaving its state as it is;
    True when it was there. A task that moved on (reopened, which clears the mark, or marked again by a later evaluation) is
    left as it is, so a late clear never removes a newer mark."""
    tasks = schema['tasks']
    cleared = await session.execute(update(tasks).where(  # writer-check: cap_tasks.tasks
        tasks.c.client_id == client_id, tasks.c.tenant_id == tenant_id, tasks.c.task_id == task_id,
        tasks.c.waiting_reason == mark).values(waiting_reason=None, revision=tasks.c.revision + 1)
        .returning(tasks.c.task_id))
    return cleared.first() is not None


async def replace_host_task_mark(session, schema, *, client_id, tenant_id, task_id, mark, by):
    """RF-21 review finding 5: replace the host's wake mark (`waiting_reason` == `mark`) of an ended host-made task with `by`
    (the wake was given up), leaving its state as it is; True when it was there."""
    tasks = schema['tasks']
    replaced = await session.execute(update(tasks).where(  # writer-check: cap_tasks.tasks
        tasks.c.client_id == client_id, tasks.c.tenant_id == tenant_id, tasks.c.task_id == task_id,
        tasks.c.waiting_reason == mark).values(waiting_reason=by, revision=tasks.c.revision + 1)
        .returning(tasks.c.task_id))
    return replaced.first() is not None

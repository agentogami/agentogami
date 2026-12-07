"""04.93 / design 8.1: the private, immutable build-task marker.

A build task is a task the HOST marked, from host state, bound to one workspace and one candidate SpecRef
(its exact spec hash). The marker is never a model argument: nothing here is reachable from a tool or from
a criterion, and a row cannot change once written. A marker that cannot be read back exactly is refused,
never read as "no marker", so a damaged row cannot switch the completion requirement off.
The caller owns the unit of work and retains its task and run fences through COMMIT.
"""
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from agentogami.contracts import GuardViolation, SpecRef
from .candidate_rows import _root
from .models import Frozen, Name, QualityScope, digest
from .tables import build_tasks


class BuildMarker(Frozen):
    workspace_id: Name
    task_id: Name
    candidate: SpecRef


def _marker(row):
    try:
        marker = BuildMarker.model_validate({'workspace_id': row['workspace_id'], 'task_id': row['task_id'],
                                             'candidate': row['candidate']})
        if digest(marker) != row['sha256'] or marker.candidate.client_id != row['client_id']:
            raise ValueError('build marker binding changed')
        return marker
    except ValueError:
        raise GuardViolation('build task marker is unreadable') from None


async def mark(conn, scope, task_id, candidate):
    """Bind `task_id` to this workspace and candidate, once. The same call again is a replay; any other is refused."""
    if type(scope) is not QualityScope or type(candidate) is not SpecRef:
        raise GuardViolation('a build marker needs a trusted workspace scope and an exact SpecRef')
    if candidate.client_id != scope.client_id or candidate.name != scope.workspace_id:
        raise GuardViolation('the candidate is not an agent of this workspace')
    marker = BuildMarker(workspace_id=scope.workspace_id, task_id=task_id, candidate=candidate)
    await _root(conn, scope)
    values = dict(client_id=scope.client_id, tenant_id=scope.tenant_id, task_id=task_id,
                  workspace_id=scope.workspace_id, candidate=candidate.model_dump(mode='json'), sha256=digest(marker))
    await conn.execute(insert(build_tasks).values(**values).on_conflict_do_nothing())
    found = await read(conn, scope.client_id, scope.tenant_id, task_id)
    if found != marker:
        raise GuardViolation('a build task marker is immutable')
    return found


async def read(conn, client_id, tenant_id, task_id):
    """The task's marker, or None when the host never marked it."""
    row = (await conn.execute(select(build_tasks).where(build_tasks.c.client_id == client_id,
        build_tasks.c.tenant_id == tenant_id, build_tasks.c.task_id == task_id))).mappings().first()
    return None if row is None else _marker(row)

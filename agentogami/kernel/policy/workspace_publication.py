"""D272 native run custodians collect provenance without taking lifecycle early.

Hermes@0a374d167 gateway/hosted_rooms.py:append_event L942-980 keeps
publication and authority in one transaction. reference@bc909070
backend/app/repositories/agent_run_repo.py:record_tool_completed L269-347
takes the run row before operation evidence. Keep Agentogami's existing run-lock
discipline, including final/late receipts; take lifecycle only in the final slot.
"""
from pydantic import ValidationError
from sqlalchemy import select

from agentogami.contracts import GuardViolation, NotFound
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope


def origin_from_row(uow, row):
    """Decode exact private storage, not a Run or a new ownership assertion."""
    if (row['client_id'] != uow.scope.client_id
            or uow.scope.tenant_id not in (None, row['tenant_id'])):
        raise GuardViolation('workspace run origin scope differs')
    pair = row['workspace_id'], row['workspace_owner_subject_id']
    if pair == (None, None):
        return None  # Unproved. Erasure inventory may not accept this as unbound.
    if None in pair:
        raise GuardViolation('workspace run origin is incomplete')
    try:
        return WorkspaceAttribution(client_id=row['client_id'], tenant_id=row['tenant_id'],
            workspace_id=pair[0], subject_id=pair[1], kind='user')
    except ValidationError:
        raise GuardViolation('workspace run origin is invalid') from None


def stage_locked_run(uow, row):
    """Caller ALREADY holds this scoped run FOR UPDATE (or its own INSERT).

    Only collection occurs here; budgets/tasks/ordinary hooks still precede the
    final lifecycle lock. A NULL origin is not an erasure exemption: adoption
    must take this SAME retained run lock, and deletion refuses unproved custody.
    Never use this shortcut for an unfenced event producer or a plain read.
    """
    workspace = origin_from_row(uow, row)
    if workspace is not None:
        stage_publication(uow, [workspace])
    return workspace


async def read_origin(uow, run_id):
    """Plain exact read for inheritance/replay checks; grants no publication."""
    runs = tables.runs
    row = (await uow.session.execute(select(runs.c.client_id, runs.c.tenant_id,
        runs.c.workspace_id, runs.c.workspace_owner_subject_id).where(
            *in_scope(runs, uow.scope), runs.c.run_id == run_id))).mappings().first()
    if row is None:
        raise NotFound('no run origin')
    return origin_from_row(uow, row)


def _identity(uow, workspace):
    if not isinstance(workspace, WorkspaceAttribution):
        raise GuardViolation('workspace lifecycle requires verified attribution')
    # model_copy may contain unchecked updates; revalidate the strict record.
    workspace = WorkspaceAttribution.model_validate(workspace.model_dump())
    if (workspace.client_id != uow.scope.client_id
            or uow.scope.tenant_id not in (None, workspace.tenant_id)):
        raise GuardViolation('workspace lifecycle scope differs')
    return workspace


def _key(workspace):
    return workspace.client_id, workspace.tenant_id, workspace.workspace_id


def _where(workspace):
    table = tables.workspace_lifecycle
    return (table.c.client_id == workspace.client_id, table.c.tenant_id == workspace.tenant_id,
            table.c.workspace_id == workspace.workspace_id)


async def require_publication(uow, workspaces):
    """Final business lock, held through this UOW's commit; missing fails closed.

    Supply the complete set once, in any input order. Later calls may only
    recheck a subset; expanding it could reverse a lock already held. Callers
    must take no new business locks after this check, including commit hooks.
    """
    checked = {}
    for raw in workspaces:
        workspace = _identity(uow, raw)
        key = _key(workspace)
        if key in checked and checked[key].subject_id != workspace.subject_id:
            raise GuardViolation('workspace lifecycle owner differs')
        checked[key] = workspace
    requested = frozenset(checked)
    previous = getattr(uow, '_workspace_publication_keys', None)
    if previous is not None and not requested <= previous:
        raise GuardViolation('workspace publication set expanded after final locks')
    # A refusal after the first SELECT does not release that row lock. Freeze
    # the set before acquiring anything, even if a caller catches the refusal.
    uow._workspace_publication_keys = requested if previous is None else previous
    table = tables.workspace_lifecycle
    for key in sorted(checked):
        workspace = checked[key]
        row = (await uow.session.execute(select(table).where(*_where(workspace))
            .with_for_update(read=True, key_share=True))).mappings().first()
        if row is None:
            raise GuardViolation('workspace lifecycle is unavailable')
        if row['owner_subject_id'] != workspace.subject_id:
            raise GuardViolation('workspace lifecycle owner differs')
        if row['contract_version'] != 1:
            raise GuardViolation('workspace lifecycle contract is unavailable')
        if row['state'] != 'active':
            raise GuardViolation('workspace is retiring or erased')


def stage_publication(uow, workspaces):
    """Collect exact origins now; acquire their locks only in the final UOW slot.

    Business/ordinary-hook writes can extend this set before registration seals.
    Never install a second guard, silently replace another owner, or append a
    workspace after final processing has begun (including caught late calls).
    """
    pending = getattr(uow, '_workspace_pending_publication', None)
    if pending is None:
        pending = {}
        async def final_guard():
            await require_publication(uow, tuple(pending.values()))
        guard = final_guard
    else:
        guard = uow._workspace_final_guard
    # This existing private check validates OPEN even for repeat collection.
    uow._require_final_slot(None, guard)
    checked = dict(pending)
    for raw in workspaces:
        workspace = _identity(uow, raw)
        if workspace.kind != 'user':
            raise GuardViolation('workspace origin requires its human owner')
        key = _key(workspace)
        if key in checked and checked[key] != workspace:
            raise GuardViolation('workspace lifecycle owner differs')
        checked[key] = workspace
    if getattr(uow, '_workspace_pending_publication', None) is None:
        uow._set_publication_guard(guard)
        uow._workspace_pending_publication = pending
        uow._workspace_final_guard = guard
    elif uow._publication_guard is not guard:
        raise GuardViolation('workspace final publication guard differs')
    pending.update(checked)

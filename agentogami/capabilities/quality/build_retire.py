"""The test questions a build's card retires: those that no longer fit the new design, whoever wrote them.

A client who changed their mind approved one card per such question beside the build card. Now the build card lists them (the question
and, where it was written from the client's own words, those words), and the client's approval of that card retires them. What is retired is only what the approval's digest
bound (`hosts/buildspec_destination.py`: the case versions in the build's preconditions), written here, beside the other writers of
these tables, after the build committed: the same compare-and-set on the case version as `QualityService.transition_case`, with one
receipt per build operation. A retirement that is part of no build keeps its own card (transition_quality_case).
"""
from sqlalchemy import insert, select, update

from agentogami.contracts import GuardViolation
from .models import digest
from .service import draft_key, version_key
from .store import _scope
from .tables import drafts, versions, workspaces


async def retire_listed(conn, scope, listed, *, op_id, idempotency_key, approval_id):
    """Retire every case version of `listed` ({version_id, sha256, revision}, as the approved card bound them), or none: a version that
    changed since is refused. A replay of the same operation reads its receipt. The caller owns the transaction and proved that the
    workspace's owner approved the card."""
    root = (await conn.execute(select(workspaces.c.state).where(*_scope(workspaces, scope),
        workspaces.c.owner_subject_id == scope.subject_id).with_for_update())).scalar_one_or_none()
    if root != 'active' or not approval_id:
        raise GuardViolation('quality workspace is unavailable')
    binding = {'cases': [{key: item[key] for key in ('version_id', 'sha256', 'revision')} for item in listed], 'op_id': op_id,
               'idempotency_key': idempotency_key, 'approval_id': approval_id}
    receipt = draft_key(scope.workspace_id, 'build_retire', op_id)
    prior = (await conn.execute(select(drafts.c.sha256).where(*_scope(drafts, scope), drafts.c.draft_key == receipt))).scalar_one_or_none()
    if prior is not None:
        if prior != digest(binding):
            raise GuardViolation('the retirement receipt of this build changed')
        return
    for item in binding['cases']:
        changed = await conn.execute(update(versions).where(*_scope(versions, scope), versions.c.kind == 'case',
            versions.c.version_key == version_key(scope.workspace_id, 'case', item['version_id']), versions.c.sha256 == item['sha256'],
            versions.c.revision == item['revision'], versions.c.state == 'approved').values(state='retired', revision=item['revision'] + 1))
        if changed.rowcount != 1:
            raise GuardViolation('a test question changed after the build card was approved')
    await conn.execute(insert(drafts).values(client_id=scope.client_id, tenant_id=scope.tenant_id, workspace_id=scope.workspace_id,
        draft_key=receipt, draft_id=op_id, revision=0, payload=binding, sha256=digest(binding), state='approved'))


__all__ = ['retire_listed']

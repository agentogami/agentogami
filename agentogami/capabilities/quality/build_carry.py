"""The unchanged test set and test world of an earlier build, carried to a build whose self-test the platform starts by itself.

`QualityService.carry_for_build` does this for the `eval_run` call a model makes. The self-test a build card promised starts with no
call at all (hosts/promised_test.py), so the same receipt is written here, beside the other writers of these tables: only for a version
that is approved in this workspace with exactly that sha256, and only while the build has no version of that kind of its own. No set or
world content is written, so what runs is what the client already approved.
"""
from sqlalchemy import insert, select

from agentogami.contracts import GuardViolation
from .models import digest
from .service import publication_key, version_key
from .store import _scope
from .tables import drafts, versions, workspaces


async def carry_unchanged(conn, scope, named, *, approval_id, carried_by):
    """Write the build's publication receipt for each of `named` ((kind, version_id, sha256), ...) it does not have yet; returns the
    kinds carried. The caller owns the transaction and proved that `approval_id` is the owner's approval of the committed build."""
    root = (await conn.execute(select(workspaces.c.state).where(*_scope(workspaces, scope),
        workspaces.c.owner_subject_id == scope.subject_id).with_for_update())).scalar_one_or_none()
    if root != 'active' or not approval_id:
        raise GuardViolation('quality workspace is unavailable')
    wid, carried = scope.workspace_id, []
    for kind, version, sha in named:
        known = (await conn.execute(select(versions.c.state, versions.c.sha256, versions.c.approval_id).where(*_scope(versions, scope),
            versions.c.kind == kind, versions.c.version_key == version_key(wid, kind, version)))).mappings().first()
        if known is None or known['state'] != 'approved' or known['sha256'] != sha:
            raise GuardViolation('a carried test version is not the approved one')
        receipt = publication_key(wid, kind, approval_id)
        own = (await conn.execute(select(versions.c.version_id).where(*_scope(versions, scope), versions.c.kind == kind,
            versions.c.approval_id == approval_id).limit(1))).first()
        if own is not None or (await conn.execute(select(drafts.c.draft_key).where(*_scope(drafts, scope),
                drafts.c.draft_key == receipt))).first() is not None:
            continue
        binding = {'kind': kind, 'version_id': version, 'sha256': sha, 'approval_id': approval_id, 'carried_by': carried_by}
        await conn.execute(insert(drafts).values(client_id=scope.client_id, tenant_id=scope.tenant_id, workspace_id=wid,
            draft_key=receipt, draft_id=kind + ':' + approval_id, revision=0, payload=binding, sha256=digest(binding), state='approved'))
        carried.append(kind)
    return tuple(carried)


__all__ = ['carry_unchanged']

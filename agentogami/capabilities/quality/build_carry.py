"""The unchanged test set and test world of an earlier build, carried to a build whose self-test the platform starts by itself.

`QualityService.carry_for_build` does this for the `eval_run` call a model makes. The self-test a build card promised starts with no
call at all (hosts/promised_test.py), so the same receipt is written here, beside the other writers of these tables: only for a version
that is approved in this workspace with exactly that sha256, and only while the build has no version of that kind of its own. No set or
world content is written, so what runs is what the client already approved.

`renew_set` is the one exception, for that same start: the build's first set, which its build approval covers as it covers the one the
Brain stages, where the earlier set is not what the build can be tested with. It holds the earlier questions that still stand and the ones
the platform's case writer made of the client's own words; it never leaves out a question that stands.
"""
from sqlalchemy import insert, select

from agentogami.contracts import GuardViolation
from .models import MAX_SET_CASES, SetManifest, canonical, digest, make_manifest, normalize_case
from .service import publication_key, version_key
from .store import _scope
from .tables import drafts, versions, workspaces


async def renew_set(conn, scope, current, cases, *, approval_id, op_id):
    """Publish the first set of the build of `approval_id`: the questions of the set `current` (version id) that are still approved, in
    their order, then those of `cases` (the writer's, not retired) it does not hold yet, under `current`'s own settings. Returns its
    (version_id, sha256); None when that is `current` itself, when no question is left, or when the build has a set of its own already.
    `op_id` is the build's own operation, which that approval authorized. The caller owns the transaction."""
    root = (await conn.execute(select(workspaces.c.state).where(*_scope(workspaces, scope),
        workspaces.c.owner_subject_id == scope.subject_id).with_for_update())).scalar_one_or_none()
    if root != 'active' or not approval_id or not op_id:
        raise GuardViolation('quality workspace is unavailable')
    wid, receipt = scope.workspace_id, publication_key(scope.workspace_id, 'set', approval_id)
    rows = {(row['kind'], row['version_id']): row for row in (await conn.execute(select(versions).where(*_scope(versions, scope),
        versions.c.kind.in_(('case', 'set'))))).mappings()}
    held = rows.get(('set', current))
    if held is None or held['state'] != 'approved' or digest(held['payload']) != held['sha256']:
        raise GuardViolation('a carried test version is not the approved one')
    if (any(kind == 'set' and row['approval_id'] == approval_id for (kind, _), row in rows.items())
            or (await conn.execute(select(drafts.c.draft_key).where(*_scope(drafts, scope), drafts.c.draft_key == receipt))).first() is not None):
        return None
    earlier = SetManifest.model_validate_json(canonical(held['payload']))
    kept = [rows[('case', pin.version_id)]['payload'] for pin in earlier.cases
            if rows.get(('case', pin.version_id), {}).get('state') == 'approved']
    known = {digest(case) for case in kept}
    for case in (normalize_case(item).model_dump(mode='json') for item in cases):
        row = rows.get(('case', digest(case)))
        if digest(case) not in known and len(kept) < MAX_SET_CASES and (row is None or row['state'] == 'approved'):
            known.add(digest(case))
            kept.append(case)
    if not kept:
        return None
    manifest = make_manifest(kept, settings=earlier.settings.model_dump(mode='json'), not_applicable=earlier.not_applicable)
    version, content = manifest.sha256, manifest.model_dump(mode='json')
    if version == current:
        return None
    if ('set', version) in rows:
        raise GuardViolation('the renewed test set is an earlier version')   # its row names another operation: never the newest set
    for kind, name, payload in (*(('case', digest(case), case) for case in kept if ('case', digest(case)) not in rows),
                                ('set', version, content)):
        await conn.execute(insert(versions).values(client_id=scope.client_id, tenant_id=scope.tenant_id, workspace_id=wid,
            version_key=version_key(wid, kind, name), version_id=name, revision=0, kind=kind, payload=payload, sha256=digest(payload),
            approval_id=approval_id, op_id=op_id, state='approved'))
    binding = {'kind': 'set', 'version_id': version, 'sha256': digest(content), 'approval_id': approval_id}
    await conn.execute(insert(drafts).values(client_id=scope.client_id, tenant_id=scope.tenant_id, workspace_id=wid, draft_key=receipt,
        draft_id='set:' + approval_id, revision=0, payload=binding, sha256=digest(binding), state='approved'))
    return version, digest(content)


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


__all__ = ['carry_unchanged', 'renew_set']

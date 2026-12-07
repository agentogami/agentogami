"""04.99 / design8.1: private append-only scoped candidate storage.

This is the existing quality metadata registry and workspace root. No oracle
table, NamespaceStore API, UPDATE or activation writer is exposed here. The
host owns the UOW and retains the native run/policy/task fences through COMMIT.
"""
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert

from agentogami.contracts import GuardViolation
from agentogami.kernel.compose.load import spec_hash
from .candidate import CandidateRecord
from .models import canonical, digest
from .store import _scope
from .tables import candidates, workspaces  # table is owned by tables.py; canonical migration 0029


async def _root(conn, scope):
    await conn.execute(insert(workspaces).values(client_id=scope.client_id,tenant_id=scope.tenant_id,
        workspace_id=scope.workspace_id,owner_subject_id=scope.subject_id,revision=0,state='active')
        .on_conflict_do_nothing())
    row = (await conn.execute(select(workspaces).where(*_scope(workspaces,scope),
        workspaces.c.owner_subject_id==scope.subject_id).with_for_update())).mappings().first()
    if row is None or row['state']!='active':
        raise GuardViolation('candidate workspace is unavailable')


def _record(row):
    try:
        value = CandidateRecord.model_validate_json(canonical(row['payload']))
        if (digest(value)!=row['sha256'] or value.spec_hash!=spec_hash(value.spec)
                or value.operations_sha256!=digest(value.request.model_dump(mode='json')['operations'])
                or (value.scope.client_id,value.scope.tenant_id,value.scope.workspace_id,
                    value.candidate_id,value.request.parent,value.op_id,value.idempotency_key)!=
                   (row['client_id'],row['tenant_id'],row['workspace_id'],row['candidate_id'],
                    row['parent_id'],row['op_id'],row['idempotency_key'])
                or value.request.workspace_id!=value.scope.workspace_id
                or value.request.base.client_id!=value.scope.client_id):
            raise ValueError('candidate binding changed')
        return value
    except ValueError:
        raise GuardViolation('candidate record is unreadable') from None


async def parent(conn, scope, request):
    if request.parent is None:
        return None
    row = (await conn.execute(select(candidates).where(*_scope(candidates,scope),
        candidates.c.candidate_id==request.parent))).mappings().first()
    if row is None:
        raise GuardViolation('candidate parent is unavailable')
    value = _record(row)
    if value.scope!=scope or value.request.base!=request.base:
        raise GuardViolation('candidate parent base or owner changed')
    return value


async def append(conn, record):
    if type(record) is not CandidateRecord:
        raise GuardViolation('candidate requires an exact immutable host record')
    expected_id = digest([record.scope.model_dump(mode='json'),record.op_id,
        record.request.model_dump(mode='json'),spec_hash(record.spec)])
    if (record.candidate_id!=expected_id or record.spec_hash!=spec_hash(record.spec)
            or record.operations_sha256!=digest(record.request.model_dump(mode='json')['operations'])
            or record.request.base.client_id!=record.scope.client_id
            or record.request.workspace_id!=record.scope.workspace_id):
        raise GuardViolation('candidate immutable host record changed')
    await _root(conn,record.scope)
    await parent(conn,record.scope,record.request)
    existing = (await conn.execute(select(candidates).where(
        candidates.c.client_id==record.scope.client_id,candidates.c.tenant_id==record.scope.tenant_id,
        or_(candidates.c.op_id==record.op_id,candidates.c.idempotency_key==record.idempotency_key))))
    found = existing.mappings().all()
    if found:
        # A fresh authorized recovery generation observes the original receipt.
        # It cannot rewrite the first publication's run/generation provenance.
        if len(found)!=1 or _record(found[0]).model_dump(exclude={'generation'})!=record.model_dump(exclude={'generation'}):
            raise GuardViolation('candidate operation replay changed')
        return _record(found[0])
    await conn.execute(insert(candidates).values(client_id=record.scope.client_id,
        tenant_id=record.scope.tenant_id,workspace_id=record.scope.workspace_id,
        candidate_id=record.candidate_id,parent_id=record.request.parent,op_id=record.op_id,
        idempotency_key=record.idempotency_key,payload=record.model_dump(mode='json'),sha256=digest(record)))
    return record


async def by_ref(conn, scope, ref):
    """99-E: the one stored candidate that this exact SpecRef pins in this scope, or None. Read only.

    The reference names the candidate by its spec (name, version and spec hash), which is how an evaluation
    pins the agent it runs. An unreadable row is refused, never read as "no candidate".
    """
    if ref.client_id != scope.client_id or ref.name != scope.workspace_id:
        return None
    rows = (await conn.execute(select(candidates).where(*_scope(candidates,scope),
        candidates.c.payload['spec_hash'].astext==ref.spec_hash).order_by(candidates.c.candidate_id))).mappings().all()
    found = [_record(row) for row in rows]
    found = [item for item in found if item.scope==scope and (item.spec.name,item.spec.version)==(ref.name,ref.version)]
    return found[0] if found else None

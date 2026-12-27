"""04.93 (93-2): the workspace's current golden-set pin, read from host state.

"Current" is the approved set version the client approved most recently, ordered by the admission time of
the operation that approved it (the publisher's trail; versions carry no clock of their own). The pin is the
fixed point a build task's evaluation must match at completion, so a set approved after the evaluation made
the stored verification stale. Fail closed (None, never an arbitrary pick) when no set is approved, when two
sets were approved at the same instant or one has no approving operation, or when a payload no longer matches
its digest.
"""
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, or_, select

from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.store import _scope
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.hosts.agent_copy_origins import agent_copies
from agentogami.hosts.approval_routes import BUILD_TOOL
from agentogami.kernel.state.tables import operations


class SetPin(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    version_id: str
    sha256: str


def serves(scope, kind, builds):
    """The versions of `kind` published for one of `builds` (receipt keys of build operations): under its approval, carried to it, or
    changed for it on the client's own card (capabilities/quality/service.py writes one receipt for each)."""
    approvals = select(operations.c.approval_id).where(operations.c.client_id == scope.client_id, operations.c.tenant_id == scope.tenant_id,
        operations.c.tool == BUILD_TOOL, operations.c.status == 'succeeded', operations.c.approval_id.is_not(None),
        operations.c.resource_key == 'brain:workspace:' + scope.workspace_id, operations.c.idempotency_key.in_(builds))
    return or_(versions.c.approval_id.in_(approvals), versions.c.version_id.in_(select(drafts.c.payload['version_id'].astext).where(
        *_scope(drafts, scope), drafts.c.draft_id.like(kind + ':%'), drafts.c.payload['kind'].astext == kind,
        drafts.c.payload['approval_id'].astext.in_(approvals))))


async def _current_pin(conn, scope, kind, builds=()):
    """`builds`: of a version the person returned to (`build_approval.returned_builds`), whose own newest version of `kind` is the
    current one again. A version that never had one is tested with the workspace's newest, as any build is before its first."""
    if builds:
        own = await _newest(conn, scope, kind, serves(scope, kind, builds))
        if own is not None:
            return own
    return await _newest(conn, scope, kind)


async def _newest(conn, scope, kind, *only):
    # A copy's version names no operation; `quality_op_id` joined to the exact published copy of this
    # workspace and owner gives it the copy's publication time, so a later real set wins and a copy's set never sorts first.
    approved = versions.outerjoin(operations, and_(operations.c.client_id == versions.c.client_id,
        operations.c.tenant_id == versions.c.tenant_id, operations.c.op_id == versions.c.op_id
    )).outerjoin(agent_copies, and_(agent_copies.c.client_id == versions.c.client_id,
        agent_copies.c.target_tenant_id == scope.tenant_id, agent_copies.c.target_subject_id == scope.subject_id,
        agent_copies.c.target_workspace_id == versions.c.workspace_id, agent_copies.c.state == 'published',
        agent_copies.c.quality_op_id == versions.c.op_id))
    created = func.coalesce(operations.c.created_at, agent_copies.c.published_at)
    top = (await conn.execute(select(versions.c.version_id, versions.c.sha256, versions.c.payload,
        created.label('created_at')).select_from(approved)
        .where(*_scope(versions, scope), versions.c.kind == kind, versions.c.state == 'approved', *only)
        .order_by(created.desc().nulls_first(), versions.c.version_id).limit(2))).mappings().all()
    if not top or top[0]['created_at'] is None or (len(top) > 1 and top[1]['created_at'] == top[0]['created_at']):
        return None
    pin = top[0]
    if digest(pin['payload']) != pin['sha256']:
        return None
    return SetPin(version_id=pin['version_id'], sha256=pin['sha256'])


async def current_set_pin(conn, scope, builds=()):
    """The workspace's current golden-set pin, or None when it cannot be named exactly."""
    return await _current_pin(conn, scope, 'set', builds)


async def current_fixture_pin(conn, scope, builds=()):
    """W1: the workspace's current test-world pin, named as the set's is (the approved fixture whose approving operation is
    newest; None when none is approved, two were approved at the same instant, one has no approving operation or a payload no
    longer matches its digest). A self-test the Quality tab starts uses the current set with the current test world."""
    return await _current_pin(conn, scope, 'fixture', builds)

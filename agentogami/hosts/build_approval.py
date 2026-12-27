"""The client's one build approval authorizes the workspace's quality set and its self-test.

The client confirms once, on the build card (`brain.build_agent`). That consumed approval, read here by trusted host code
from engine records, is the authority for publishing the quality set and fixture and for the evaluation claim: their
stored `approval_id` points to it (the NOT NULL columns stay, no migration). Nothing the model sends names it.

The approval is found from the committed build itself, never from a caller: the workspace's current binding
(`status.spec_ref` with its `build_keys` receipt, proven by `read_committed_build`) names the build operation's
idempotency key; that succeeded `brain.build_agent` operation carries the approval. The approval must be the build
card's own (consumed, for exactly that operation and digest, asked and decided by the workspace owner, a current human
reviewer holding the role). A build under a session grant has no card of its own and authorizes nothing here. Its
`expires_at` is the pending card's deadline (dispatch/ask_unit.py: the build run's deadline), so it is never read as the
self-test's: run and task deadlines govern that.

Pattern from hosts/quality.py `_BoundQuality.check` and hosts/quality_evaluation.py `_BoundEvaluation.admit` (their
consumed-approval checks, verbatim in substance); changes: the approval is the build operation's, located from the
committed build's receipt instead of the calling operation.

A version the person returned to is no new build: the return is their choice of that very version again, so the approval of its own
build (the same version and source hash, `committed_build.own_build`) stands for its self-test and for publishing its test questions,
with that card's own limits. Without such an approved build it is refused, and the refusal says what to do.
"""
from __future__ import annotations

from sqlalchemy import select

from agentogami.capabilities.quality.service import QualityRefused
from agentogami.contracts import ApprovalStatus, GuardViolation, NotFound, PrincipalKind
from brain.ext.workspace import WorkspaceError
from agentogami.hosts.committed_build import CARD_FIELDS, own_build, own_builds, read_committed_build
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import ApprovalRepository, in_scope

BUILD_TOOL = 'brain.build_agent'
NO_BUILD = 'requires a committed build of this workspace'
NO_APPROVAL = "requires the client's approval of the committed build"
NO_CARD = 'This version was not built from a build card you approved, so it cannot be tested. Ask the Brain to build it again.'
UNPROVEN = 'requires a committed build of this workspace whose record can be read'


def committed_build_keys(products, principal, wid, *, client_root):
    """(SpecRef, manifest, receipt keys) of the owned committed build, read under the workspace writer; None before any
    build. A broken or ambiguous build record is refused, never read as "no build". For a version the person returned to, the keys are
    its own build's too, and the manifest carries what that build's card bound for the self-test (`CARD_FIELDS`).

    P8: every refusal here is a QualityRefused (no effect, a bare named reason the model reads): it is read inside a
    quality write's transaction, before anything is written, so a build record that cannot be proven never makes that
    write's outcome uncertain."""
    try:
        store = products.owned(principal, wid)
        with store.writer(wid):
            products.owned(principal, wid)
            status = store.status(wid)
            if not any(status.get(field) for field in ('spec_ref', 'spec_current', 'build_keys')):
                return None
            _, ref, manifest = read_committed_build(store, wid, principal, status, client_root=client_root,
                                                    refused=QualityRefused)
            from agentogami.hosts.committed_build import current_receipts
            keys = tuple(sorted(current_receipts(status)))   # review HIGH-2: the receipts of the manifest the binding names
            own = own_build(store, wid, status)
            if own is not None:
                keys = (*keys, *own[0])
                manifest = {**manifest, **{field: own[1][field] for field in CARD_FIELDS if field in own[1]}}
    except QualityRefused:
        raise
    except (GuardViolation, WorkspaceError, OSError, ValueError, KeyError, TypeError, AttributeError):
        raise QualityRefused(UNPROVEN) from None
    return ref, manifest, keys


def is_return(keys):
    """Whether these receipt keys (`committed_build_keys`) are of a version the person returned to."""
    return any(key.startswith('restore:') for key in keys)


def returned_builds(products, principal, wid):
    """The receipt keys of every build of the version the person returned to, or () for any other build: the test questions and the test
    data published for one of them are that version's own (`build_task`)."""
    return tuple(key for key, _ in own_builds(products.owned(principal, wid).status(wid)))


async def build_approval(uow, principal, wid, keys, *, authority):
    """The consumed approval of the committed build's own `brain.build_agent` operation, or a bare refusal.

    `keys` are the committed build's receipt keys (`committed_build_keys`). Read on the caller's unit of work.

    P8: a workspace may hold several succeeded build operations whose keys all resolve to the same committed build (the
    same spec_ref and version, built again before the no-op existed). Each is checked in full; the authority is the most
    recently decided valid one (approval_id breaks a tie), so the choice is deterministic. None valid is the refusal."""
    if not keys:
        raise QualityRefused(NO_APPROVAL)
    refusal = NO_CARD if is_return(keys) else NO_APPROVAL
    ops = tables.operations
    rows = [row for row in (await uow.session.execute(select(ops).where(*in_scope(ops, uow.scope),
        ops.c.tool == BUILD_TOOL, ops.c.tool_version == '1', ops.c.resource_key == f'brain:workspace:{wid}',
        ops.c.status == 'succeeded', ops.c.idempotency_key.in_(keys)))).mappings().all()
        if row['approval_id'] is not None and row['grant_id'] is None]
    if not rows:
        raise QualityRefused(refusal)
    approvals = tables.approvals
    decided = {row['approval_id']: row['decided_at'] for row in (await uow.session.execute(
        select(approvals.c.approval_id, approvals.c.decided_at).where(*in_scope(approvals, uow.scope),
            approvals.c.approval_id.in_([row['approval_id'] for row in rows])))).mappings().all()}
    rows.sort(key=lambda row: (decided.get(row['approval_id']) is not None, decided.get(row['approval_id']) or 0,
                               row['approval_id']), reverse=True)
    for op in rows:
        approval = await _card_approval(uow, principal, op, authority)
        if approval is not None:
            return approval
    raise QualityRefused(refusal)


async def _card_approval(uow, principal, op, authority):
    """The build card's own consumed approval of `op`, asked and decided by the workspace owner, or None."""
    try:
        approval = await ApprovalRepository(uow.session, uow.scope).get(op['approval_id'])
        run = await uow.runs.get(op['run_id'])
    except (NotFound, ValueError):
        return None
    reviewer = None if approval.decided_by is None else await authority.current(
        principal.client_id, principal.tenant_id, approval.decided_by)
    if (approval.status is not ApprovalStatus.CONSUMED or approval.op_id != op['op_id'] or approval.digest != op['digest']
            or approval.tool_version != op['tool_version']
            or approval.requested_by != principal.subject_id or approval.decided_by != principal.subject_id
            or run.principal.kind is not PrincipalKind.USER or run.principal.subject_id != principal.subject_id
            or reviewer is None or reviewer.principal.kind is not PrincipalKind.USER
            or (reviewer.principal.client_id, reviewer.principal.tenant_id, reviewer.principal.subject_id)
                != (principal.client_id, principal.tenant_id, principal.subject_id)
            or approval.reviewers.count != 1 or approval.reviewers.subject_id is not None
            or approval.reviewers.not_requester or not reviewer.roles & approval.reviewers.roles):
        return None
    return approval


def build_numbers(products, principal, wid):
    """P11: ({receipt key: spec version}, the committed spec version) of the owned workspace, as facts for a reason or
    the status line (the spec version is the "build vN" the client and the designer see)."""
    store = products.owned(principal, wid)
    with store.writer(wid):
        status = store.status(wid)
    return ({key: row.get('version') for key, row in (status.get('build_keys') or {}).items() if isinstance(row, dict)},
            status.get('spec_current'))


def build_spec_refs(products, principal, wid):
    """G3 run 5: {receipt key: the SpecRef (JSON) it built} of the owned workspace: which agent each build card built."""
    store = products.owned(principal, wid)
    with store.writer(wid):
        status = store.status(wid)
    return {key: row.get('spec_ref') for key, row in (status.get('build_keys') or {}).items() if isinstance(row, dict)}


async def build_keys_of(conn, client_id, tenant_id, wid, approval_id):
    """The receipt keys of the succeeded brain.build_agent operations of this workspace whose card approval is `approval_id`."""
    ops = tables.operations
    return (await conn.execute(select(ops.c.idempotency_key).where(ops.c.client_id == client_id,
        ops.c.tenant_id == tenant_id, ops.c.tool == BUILD_TOOL, ops.c.status == 'succeeded',
        ops.c.resource_key == f'brain:workspace:{wid}', ops.c.approval_id == approval_id))).scalars().all()


async def build_number_of(conn, client_id, tenant_id, wid, approval_id, numbers):
    """The spec version of the build whose card approval is `approval_id` (its brain.build_agent operation's receipt), or
    None when it names no build of this workspace."""
    keys = await build_keys_of(conn, client_id, tenant_id, wid, approval_id)
    found = sorted({numbers[key] for key in keys if numbers.get(key) is not None})
    return found[-1] if found else None


async def version_approvals(conn, client_id, tenant_id, wid, kind, version_id):
    """P11: the build approvals a published `kind` version serves: the one it was first published under (its immutable
    row) and every later build's whose first version it is (the publication receipts, capabilities/quality/service.py
    publication_key)."""
    from agentogami.capabilities.quality.tables import drafts, versions
    found = set((await conn.execute(select(versions.c.approval_id).where(versions.c.client_id == client_id,
        versions.c.tenant_id == tenant_id, versions.c.workspace_id == wid, versions.c.kind == kind,
        versions.c.version_id == version_id))).scalars().all())
    receipts = (await conn.execute(select(drafts.c.payload).where(drafts.c.client_id == client_id,
        drafts.c.tenant_id == tenant_id, drafts.c.workspace_id == wid,
        drafts.c.draft_id.like(kind + ':%')))).scalars().all()
    found.update(item['approval_id'] for item in receipts
                 if isinstance(item, dict) and item.get('kind') == kind and item.get('version_id') == version_id)
    return found

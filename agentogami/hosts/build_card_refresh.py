"""The client changes audience or profile ON the build card and gets the updated card at once, no designer turn.

The card is the pending approval of the designer's `brain.build_agent` call. Its digest binds the build manifest (the
stored choices included), so a changed choice makes that card unapprovable. This host route re-prepares exactly that
pending call from the current draft and stored choices, through the build destination's own `preconditions` and
`describe` (the same callbacks dispatch ran): the operation's preconditions, description and digest, and the approval's
digest, are replaced in one transaction, and the approval's revision moves on, so the old card (its revision) can no
longer be decided. The call's arguments, run, operation and approval identities stay; when nothing changed it is a
no-op (idempotent). On resume, dispatch rebuilds the action from the operation row (`replay.stored_action`, which
recomputes the digest) and the destination's capture compares the stored choices with this manifest.

Only the workspace's current human owner with build authority may refresh (the Composition routes' rule), only a
pending card of their own run, and only while the recorded digest is still the one its current row computes.
"""
from __future__ import annotations

import asyncio

from sqlalchemy import select
from starlette.exceptions import HTTPException

from agentogami.contracts import ApprovalStatus, SpecRejected
from brain.ext.workspace import WorkspaceError
from agentogami.kernel.dispatch.prepare import action_digest, canonical_args
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import ApprovalRepository, in_scope

BUILD_TOOL = 'brain.build_agent'


async def refresh_build_card(kernel, products, principal, wid):
    """The pending build card of `wid`, re-prepared for the current choices: {approval_id, revision, description,
    build_manifest_hash, refreshed}. 404 with no pending card; 409 when it changed under the caller."""
    from brain.build_destination import BuildArgs
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    ops, approvals = tables.operations, tables.approvals
    async with kernel.host.units(scope_of(principal)) as uow:
        rows = (await uow.session.execute(select(ops).where(*in_scope(ops, uow.scope), ops.c.tool == BUILD_TOOL,
            ops.c.resource_key == f'brain:workspace:{wid}', ops.c.status == 'awaiting_approval'))).mappings().all()
        if len(rows) != 1 or rows[0]['approval_id'] is None:
            raise HTTPException(404, 'No build card is waiting.')
        op = dict(rows[0])
        approval = await ApprovalRepository(uow.session, uow.scope).get(op['approval_id'])
        run = await uow.runs.get(op['run_id'])
    if (approval.status is not ApprovalStatus.PENDING or approval.requested_by != principal.subject_id
            or run.principal.subject_id != principal.subject_id or approval.digest != op['digest']
            or action_digest(run.principal, tool=op['tool'], version=op['tool_version'], args=op['args'],
                             resource=op['resource_key'], preconditions=op['preconditions']) != op['digest']):
        raise HTTPException(409, 'The build card changed. Reload it.')
    services = getattr(kernel, '_brain_services', None)
    meta = getattr(services, '_compile_meta', None) or {}
    destination = _KernelBuildDestination(products, kernel._spec_routes, principal, wid, client=kernel.client,
                                          compile_meta=meta.get(wid))
    destination._loop = asyncio.get_running_loop()   # The connection mark of a no-filter query is read in this loop
    args = BuildArgs.model_validate(op['args'])
    try:
        fresh = canonical_args(await asyncio.to_thread(destination.preconditions, wid, args.spec_hash, args.retire_tests))
        view = {'approval_id': approval.approval_id}
        if fresh == op['preconditions']:
            return {**view, 'revision': approval.revision, 'description': op['description'], 'refreshed': False,
                    'build_manifest_hash': fresh['build_manifest_hash']}
        description = await asyncio.to_thread(destination.describe, args, fresh)
    except SpecRejected:
        # the stored choices compile to a spec this deployment refuses: the card stays as it was
        raise HTTPException(409, 'The build card cannot be updated: the chosen setup cannot be built.') from None
    except WorkspaceError:
        # the design changed, or it is already the committed build (P8): the pending card is not re-prepared
        raise HTTPException(409, 'The build card no longer matches the current design.') from None
    digest = action_digest(run.principal, tool=op['tool'], version=op['tool_version'], args=op['args'],
                           resource=op['resource_key'], preconditions=fresh)
    from agentogami.kernel.dispatch.card_refresh import reprepare_pending
    from agentogami.kernel.policy.card_refresh import redigest_pending
    async with kernel.host.units(scope_of(principal)) as uow:
        # Through the owning writers (dispatch's operations, policy's approvals): one transaction, both or neither.
        moved = await reprepare_pending(uow, op['op_id'], expected_digest=op['digest'], preconditions=fresh,
                                        description=description, digest=digest)
        card = None if moved is None else await redigest_pending(uow, approval.approval_id,
            expected_revision=approval.revision, expected_digest=op['digest'], digest=digest)
        if moved is None or card is None:
            raise HTTPException(409, 'The build card changed. Reload it.')
    return {**view, 'revision': approval.revision + 1, 'description': description, 'refreshed': True,
            'build_manifest_hash': fresh['build_manifest_hash']}

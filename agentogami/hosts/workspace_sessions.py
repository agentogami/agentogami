"""05.10/05.19: authenticated workspace selection (design 4.4, 7.1, I11)."""

import asyncio
import re

from agentogami.kernel.events.registry import WorkspaceAttribution


async def register_owned_workspace(products, units, principal, workspace_id, *, binding_uow):
    """Trusted producer while the caller retains the canonical binding lock.

    reference stored_content_service.py:get_owned L530-558 checks the
    complete owner tuple. Recheck the actual filesystem owner after its writer
    wait too; a preparation marker must refuse registration/admission.

    Registration commits on an operational UOW before nested admission needs
    the row. The binding UOW remains held throughout. This is NOT retirement
    publication: that irreversible decision must use the binding UOW itself.
    A crash after FS creation leaves an owned workspace which this same producer
    can register on first use; an unknown registration outcome is never a 201.
    """
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.workspace_binding import finish_thread
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.runtime.workspace_lifecycle import register_workspace
    expected = (principal.client_id, principal.tenant_id, workspace_id, principal.subject_id, 'user')
    if (principal.kind.value != 'user'
            or getattr(binding_uow, '_workspace_binding', None) != expected
            or not binding_uow.session.in_transaction()):
        raise GuardViolation('workspace registration requires its retained binding lock')
    def prove_owner():
        store = products.owned(principal, workspace_id)
        with store.writer(workspace_id):
            products.owned(principal, workspace_id)
    await finish_thread(prove_owner)
    workspace = WorkspaceAttribution(client_id=principal.client_id, tenant_id=principal.tenant_id,
        workspace_id=workspace_id, subject_id=principal.subject_id, kind='user')
    async with units(scope_of(principal)) as uow:
        await register_workspace(uow, workspace)
    return workspace


async def owned_workspace(products, units, principal, session_id):
    """A session name selects a candidate; only the retained owner grants access.

    _assert_conversation_owner L384-390; foreign and absent are the same 404.
    """
    match = re.fullmatch(r"brain:(ws_[0-9a-f]{12})|agent:(ws_[0-9a-f]{12})(?::[0-9a-f]{32})?", session_id)
    if match is None:
        if re.fullmatch(r"session_[0-9a-f]{32}", session_id) is None:
            return None
        from agentogami.kernel.runtime.workspace_reads import workspace_for_session
        existing = await workspace_for_session(units, principal, session_id)
        if existing is None:
            return None
        workspace_id = existing.workspace_id
    else:
        workspace_id = match.group(1) or match.group(2)
    await asyncio.to_thread(products.owned, principal, workspace_id)
    return WorkspaceAttribution(workspace_id=workspace_id, client_id=principal.client_id,
        tenant_id=principal.tenant_id, subject_id=principal.subject_id, kind=principal.kind.value)


async def stuck_on_context(units, principal, session_id, request_key):
    """W6 review (H3-01 stopgap): the run ID of this conversation's latest root run when it ended
    `limit_reached(context)`, else None. Such a conversation stops every later message the same way (its history no
    longer fits, and (1) keeps the last three turns whole), so the host continues it fresh instead.

    None as well for a request key that already names a run of this conversation (I10): its ordinary start answers
    it, a retry of the stuck run's own message included, exactly as before. A key naming the fresh run this route
    started goes to continue-fresh again, which answers it with that run."""
    from sqlalchemy import and_, select
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    from agentogami.kernel.state.request_keys import request_key_digest
    runs, requests = tables.runs, tables.run_requests
    async with units(scope_of(principal)) as uow:
        if (await uow.session.execute(select(runs.c.run_id).join(requests, and_(
                requests.c.run_id == runs.c.run_id, requests.c.client_id == runs.c.client_id,
                requests.c.tenant_id == runs.c.tenant_id)).where(
                *in_scope(runs, uow.scope), runs.c.session_id == session_id,
                requests.c.subject_id == principal.subject_id,
                requests.c.request_key == request_key_digest(request_key),
        ))).first() is not None:
            return None
        latest = (await uow.session.execute(select(runs.c.run_id, runs.c.status, runs.c.limit_reason).where(
            *in_scope(runs, uow.scope), runs.c.session_id == session_id, runs.c.parent_run_id.is_(None),
            runs.c.principal["subject_id"].astext == principal.subject_id,
            runs.c.principal["kind"].astext == principal.kind.value,
        ).order_by(runs.c.created_at.desc(), runs.c.run_id.desc()).limit(1))).first()
    if latest is not None and (latest.status, latest.limit_reason) == ("limit_reached", "context"):
        return latest.run_id
    return None

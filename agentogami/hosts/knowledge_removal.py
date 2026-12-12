"""A document the client removed in Studio leaves the agent's draft, by the platform, never by the brain's word.

The person presses "Remove from the agent" and confirms; the host issues the removal selection for their own request
(`KnowledgeIngestion.select_removal`) and the designer's `remove_source` deletes exactly that source under it. That complete
removal job is the evidence: the draft stops reading the source in the same action (`KnowledgeIngestion.removed`, set by the
kernel's wiring), so the next build card simply does not include it and no guard asks the person's words again. A draft that
still reads a removed source (one removed before this existed, or a follow-up that failed) is put right before the designer's
next call (`hosts/brain_designer_tools`). The brain can drop nothing this way: only a complete removal job names a source.
"""
from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


async def follow_removals(units, store, principal, workspace_id) -> str | None:
    """Drop from `workspace_id`'s draft every source it reads that the client removed (`KnowledgeStore.removed_by_client`):
    the draft's new spec hash, or None when nothing changed. File work runs off the event loop."""
    from brain.designer_destination import draft_knowledge, drop_removed_sources
    from agentogami.capabilities.knowledge.store import KnowledgeStore
    from agentogami.contracts import TenantScope
    from agentogami.hosts import brain_designer_ops
    from agentogami.kernel.policy import scope_of
    read = await asyncio.to_thread(draft_knowledge, store, workspace_id)
    if read is None or not read[1]:
        return None
    index, listed = read
    scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
    async with units(scope_of(principal)) as uow:
        removed = await KnowledgeStore(None).removed_by_client(index, listed, scope=scope, workspace_id=workspace_id,
                                                               connection=await uow.session.connection())
    if not removed:
        return None
    changed = await asyncio.to_thread(drop_removed_sources, store, workspace_id, removed, brain_designer_ops)
    if changed is not None:
        logger.info('workspace %s: the draft no longer reads %d source(s) the client removed', workspace_id, len(removed))
    return changed


def removal_follower(units, products):
    """`KnowledgeIngestion.removed` for this host: after a removal, the owner's workspace draft follows it."""
    async def follow(principal, workspace_id):
        store = await asyncio.to_thread(products.owned, principal, workspace_id)
        return await follow_removals(units, store, principal, workspace_id)
    return follow

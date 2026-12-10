"""Who owns a workspace: the tenant of the principal the workspace was made by (it never changes).

Read by the hosted-run allowance (`byok_runtime.workspace_model_choices`) and handed to a billing provider's pause check
(`billing_port.BillingPort.owner_pause`) and live-agent usage pull. A workspace being retired still names its owner.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

__all__ = ["owner_lookup", "workspace_owner"]


def workspace_owner(products: Any, client_id: str, workspace_id: str) -> str | None:
    """The tenant of the person who owns `workspace_id` (the principal the workspace was made by; it never changes), or `None` when
    there is no such workspace of this client. Synchronous file reads: call it in a thread. A workspace being retired still names its
    owner: what its agent spent before the retirement is still theirs."""
    store = None if products is None else products.store()
    if store is None:
        return None
    try:
        store.status_projection(workspace_id)   # validates the canonical location
        binding = store.status(workspace_id).get("principal")
    except (KeyError, OSError, UnicodeError, ValueError, TypeError, RecursionError):
        return None
    if (isinstance(binding, dict) and binding.get("client_id") == client_id and isinstance(binding.get("tenant_id"), str)
            and binding["tenant_id"]):
        return binding["tenant_id"]
    return None


def owner_lookup(golive: Any, client_id: str) -> Callable[[str], Awaitable[str | None]]:
    """`workspace_owner` over the go-live entry's product services, off the loop."""
    async def lookup(workspace_id: str) -> str | None:
        return await asyncio.to_thread(workspace_owner, getattr(golive, "products", None), client_id, workspace_id)
    return lookup

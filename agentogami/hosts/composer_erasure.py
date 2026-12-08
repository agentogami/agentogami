"""item 10: the composer cache's eviction at retirement. No durable rows, so no manifest member.

A designed agent of the workspace is a registered spec snapshot (content-addressed, shared by identical specs and
never deleted here) plus in-memory state keyed by its `SpecRef`: the cached `Runtime` of `_SpecRoutes` and the
`Composer`'s published tool surface and remembered engine. At retirement the coordinator evicts them for every
ref the workspace's status names (the current ref and every build receipt's), so the process holds nothing it built
for the workspace. Eviction is idempotent and safe to repeat; a ref the deployment's own default runtime uses is
never evicted. It needs only the workspace's status file, so the coordinator reads the refs BEFORE the physical purge.
"""

from __future__ import annotations

import asyncio

from agentogami.contracts import SpecRef


def workspace_spec_refs(store, workspace_id: str) -> tuple[SpecRef, ...]:
    """The refs of the workspace's builds: `status.spec_ref` and every `build_keys[*].spec_ref`. Blocking. A
    status that cannot be read raises (the caller treats it as "cannot evict", not "nothing to evict")."""
    status = store.status(workspace_id)
    found: dict[tuple, SpecRef] = {}
    candidates = [status.get("spec_ref"), *(row.get("spec_ref") for row in (status.get("build_keys") or {}).values()
                                           if isinstance(row, dict))]
    for raw in candidates:
        if raw:
            ref = SpecRef.model_validate(raw)
            found[(ref.client_id, ref.name, ref.version, ref.spec_hash)] = ref
    return tuple(found[key] for key in sorted(found))


async def evict_workspace_agents(spec_routes, store, workspace_id: str) -> int:
    """Evict the workspace's cached runtimes and composer surfaces. Returns how many runtimes were dropped; 0 when
    the host has no spec routing facade (a kernel-only composition caches nothing per workspace)."""
    if spec_routes is None:
        return 0
    refs = await asyncio.to_thread(workspace_spec_refs, store, workspace_id)
    return spec_routes.evict(refs)


__all__ = ["evict_workspace_agents", "workspace_spec_refs"]

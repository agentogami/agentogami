"""/ item 10: the memory custodian of a workspace retirement.

A designed agent's try-out remembers people and keeps agent-wide notes in `cap_memory`, keyed by the workspace id
(`agent`, the `agent:<workspace>` session). Retiring the workspace erases all of it. The rows are fully determined by
the workspace id, so the custodian has no manifest member (as policy and composer have none); its census is the row
counts, it keeps nothing back (no shared reference: a workspace's try-out memory is nobody else's), and the purge
follows the retirement COMMIT like every payload purge. The deletes themselves are
`capabilities/memory/pg_store.py:erase_workspace_rows`, the one writer of `cap_memory`.
"""
from __future__ import annotations

from dataclasses import dataclass

from agentogami.capabilities.memory.pg_store import count_workspace_rows, erase_workspace_rows
from agentogami.contracts import GuardViolation
from agentogami.kernel.policy.erasure import erasure_scope, erasure_workspace, refuse_inside_retirement


@dataclass(frozen=True)
class MemoryCensus:
    """`erasure_complete` asks for `complete`; memory keeps nothing back, so a returned census is complete."""

    counts: dict
    members: tuple = ()
    blobs: tuple = ()
    shared: tuple = ()
    residue: tuple = ()
    complete: bool = True


async def memory_census(uow, workspace) -> MemoryCensus:
    workspace = erasure_workspace(workspace)
    erasure_scope(uow, workspace)
    return MemoryCensus(counts=await count_workspace_rows(
        uow.session, workspace.client_id, workspace.tenant_id, workspace.workspace_id))


async def check_memory_manifest(uow, census: MemoryCensus) -> None:
    """Nothing is frozen for memory (the rows are fully determined by the workspace id). This only proves the census is this
    custodian's own type; the purge counts the rows again and verifies none is left."""
    if not isinstance(census, MemoryCensus):
        raise GuardViolation("memory erasure census differs from the frozen manifest")


async def purge_memory_rows(uow, workspace) -> dict:
    """After the retirement COMMIT: delete the workspace's memory rows, in the caller's unit; verify none is left."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    erasure_scope(uow, workspace)
    counts = await erase_workspace_rows(uow.session, workspace.client_id, workspace.tenant_id, workspace.workspace_id)
    left = await count_workspace_rows(uow.session, workspace.client_id, workspace.tenant_id, workspace.workspace_id)
    if any(left.values()):
        raise GuardViolation("workspace memory erasure left rows")
    return counts

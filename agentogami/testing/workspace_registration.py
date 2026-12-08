"""Register the workspace lifecycle root for fixtures that skip the routed host.

Migration 0027: the final UOW publication guard requires a canonical lifecycle
root for every workspace-attributed run. The routed host creates it in
SpecRoutes._start_authenticated (hosts/workspace_sessions.register_owned_workspace).
Fixtures that admit through the base runtime, or that must have the root present
before a control-table census, register it here with the same primitive and the
same identity tuple. Idempotent; the guard itself is never bypassed.

Benchmark: reuse tests/kernel/runtime/test_workspace_writers.py and eb9146f5
(register_workspace on default._units(scope_of(principal)) before base admission).
"""
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_lifecycle import register_workspace


async def register_fixture_workspace(units, principal, workspace_id, *, workspace=None):
    """Register the human owner's lifecycle root; return its attribution."""
    if workspace is None:
        from agentogami.kernel.events.registry import WorkspaceAttribution
        workspace = WorkspaceAttribution(client_id=principal.client_id, tenant_id=principal.tenant_id,
            workspace_id=workspace_id, subject_id=principal.subject_id, kind='user')
    async with units(scope_of(principal)) as uow:
        await register_workspace(uow, workspace)
    return workspace

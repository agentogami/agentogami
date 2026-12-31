"""04.88 / D153: private current Work/run/owner binding for connection actions."""
import asyncio
from dataclasses import dataclass

from brain.connection_destination import BrainConnectionDestination, _BoundConnections
from brain.ext.workspace import WorkspaceError
from agentogami.hosts.brain import _fresh_workspace
from agentogami.hosts.brain_notes import _NoteServices
from agentogami.hosts.credentials import CredentialService
from agentogami.hosts.credential_introspection import CredentialIntrospection
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding, bind_client_deps


@dataclass(frozen=True)
class _ConnectionServices(_NoteServices):
    credentials: object = None
    introspection: object = None
    shop: object = None   # P66: (principal) -> this deployment's (key ref, secret ref) of its WooCommerce connector for them, or None
    shop_host: object = None   # P109: (principal) -> the shop's own host from the same file, or None

    def bind_host(self, units, *, authority, fence, clock, recovered_fence=None):
        # Notes now bind after the host has its current authority and both
        # fences. Keep the connection mapping on that same reviewed boundary.
        current = super().bind_host(units, authority=authority, fence=fence,
            recovered_fence=recovered_fence, clock=clock)
        async def bind(identity):
            wid = await _fresh_workspace(units, identity)
            bound = await bind_client_deps(current, identity)
            destination = bound.destination
            if destination.workspace_id != wid:
                raise WorkspaceError("connection workspace differs from persisted run")
            # Fixed host destinations retain their original principal binding.
            # Recheck current filesystem ownership/location for READs as well.
            await asyncio.to_thread(destination.bound._status, wid)
            if not isinstance(destination, BrainConnectionDestination):
                from agentogami import connections
                from agentogami.hosts.client_mcp import stage as stage_mcp
                from agentogami.hosts.http_recipes import stage as stage_connector
                from brain.connector_drafts import BrainConnectorDestination
                destination = BrainConnectionDestination(destination.bound,
                    shop=self.shop(identity.principal) if callable(self.shop) else self.shop,
                    shop_host=self.shop_host(identity.principal) if callable(self.shop_host) else self.shop_host,
                    # The ready connections (data files shipped with the platform) and the stagers a catalog card uses
                    catalog=connections, mcp_stager=stage_mcp,
                    connectors=BrainConnectorDestination(destination.bound, stager=stage_connector, catalog=connections))
            service = self.credentials() if callable(self.credentials) else self.credentials
            if service is not None and not isinstance(service, CredentialService):
                raise WorkspaceError("connections require the host credential service")
            metadata = self.introspection() if callable(self.introspection) else self.introspection
            if metadata is None and service is not None:
                metadata = CredentialIntrospection(service)
            if metadata is not None and (not isinstance(metadata, CredentialIntrospection)
                    or metadata._credentials is not service):
                raise WorkspaceError("connection metadata has a different credential service")
            trials = None
            if service is not None and metadata is not None:
                # RF-18: the dry runs of this run's person, over this workspace's own staged connectors only
                from functools import partial
                from brain.connector_drafts import staged_modules
                from agentogami.hosts.brain_trials import BrainTrials
                from agentogami.hosts.trial_receipts import append_receipt
                store = destination.store
                trials = BrainTrials(service, metadata, identity.principal,
                    getattr(getattr(destination.bound, "client", None), "root", None),
                    staged_connectors=lambda: staged_modules(store, wid),
                    http_client_factory=getattr(service, "_http_client_factory", None), run_id=identity.run_id,
                    root_run_id=identity.root_run_id,
                    # Each try's receipt, in this workspace's own store, for this turn
                    record_receipt=partial(append_receipt, store, wid, run_id=identity.run_id))
            return _BoundConnections(destination, service, metadata, identity.principal,
                identity.run_id, identity.generation, bound.check, trials)
        return _ClientDepsBinding(self.bind, _bind_async=bind)


def connection_client_deps(source, credentials, *, introspection=None, shop=None, shop_host=None):
    """Wrap the existing host-bound destination, never model-supplied services.

    A trusted zero-argument factory may defer resolving the card's service until
    create_app has finished. It is evaluated once per binding, never by a model.
    None permits only drafts.
    """
    def refuse(identity):
        raise WorkspaceError("connections require a trusted current Work run")
    return _ConnectionServices(refuse, source=source, credentials=credentials, introspection=introspection, shop=shop,
        shop_host=shop_host)

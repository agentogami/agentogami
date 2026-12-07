"""Product file services on the one host (05.10; product-ux sections 2-5).

WorkspaceStore remains the sole writer. A persisted binding comes only from
the authenticated Principal; legacy unbound rows are inaccessible.
Construction does no I/O. These synchronous services run in worker threads.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.exceptions import HTTPException

from agentogami.contracts import Principal

if TYPE_CHECKING:  # the store is a client service (agentogami.services): built on first use, so the host imports without it
    from brain.ext.workspace import WorkspaceStore

logger = logging.getLogger(__name__)


def principal_binding(principal: Principal) -> dict[str, str]:
    return {key: getattr(principal, key)
            for key in ("client_id", "tenant_id", "subject_id")}


def owner_folder(principal: Principal) -> str:
    """The folder of a caller's workspaces under the root. It is derived from trusted identity, so an arbitrary
    tenant/subject string cannot become a path (I11)."""
    return hashlib.sha256(json.dumps(
        principal_binding(principal), sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


class ProductServices:
    """The real file/vault dependencies shared by all product area routers.

    A host may inject its existing WorkspaceStore/Vault. Otherwise the store
    is opened lazily, on the first create; reads of a missing root never
    create directories. No agent, model, event loop or listener is built.
    """

    def __init__(self, root: str | Path | Callable[[], Path], *, workspaces: WorkspaceStore | None = None, vault=None) -> None:
        self._root = root
        self._store = workspaces
        self.vault = vault
        self._lock = threading.Lock()

    @property
    def root(self) -> Path:
        return Path(self._root() if callable(self._root) else self._root)

    def store(self, *, create: bool = False) -> WorkspaceStore | None:
        with self._lock:
            if self._store is None and (
                    create or (self.root / ".platform" / "workspace-ids").is_dir()):
                from brain.ext.workspace import WorkspaceStore

                self._store = WorkspaceStore(self.root)
            return self._store

    def create(self, principal: Principal) -> str:
        binding = principal_binding(principal)
        store = self.store(create=True)
        assert store is not None
        return store.create(owner_folder(principal), principal=tuple(binding.values()))

    def _owned(self, principal: Principal, ws_id: str, allow_retiring: bool = False) -> WorkspaceStore | None:
        """`owned`'s test, answering None instead of refusing, and logging nothing."""
        store = self.store()
        try:
            if store is None:
                raise KeyError(ws_id)
            store.status_projection(ws_id)  # validates the canonical location
            status = store.status(ws_id)
            if status.get("principal") == principal_binding(principal):
                if not allow_retiring and store.retirement_state(ws_id) is not None:
                    raise KeyError(ws_id)
                return store
        except (KeyError, OSError, UnicodeError, ValueError, TypeError, RecursionError):
            pass
        return None

    def owned(self, principal: Principal, ws_id: str, *, allow_retiring: bool = False) -> WorkspaceStore:
        """The store of a workspace the caller owns. S7: a workspace that is preparing or retiring is
        `404 unknown workspace` to every route (listing, reads, streams), exactly as a foreign one: nothing is
        served from it while it is being deleted. Only the retirement coordinator's own recovery passes
        `allow_retiring=True` to resolve its decision."""
        store = self._owned(principal, ws_id, allow_retiring)
        if store is None:
            logger.warning("product workspace access refused")
            raise HTTPException(404, "unknown workspace")
        return store

    def account_member(self, principal: Principal, ws_id: str) -> WorkspaceStore:
        """The store of a workspace whose owner is in the caller's own account (the same client and tenant): the people a
        team agent's team chat is for. A person, never a service principal; a workspace that is preparing or retiring, another
        account's and an unknown one are the same `404 unknown workspace` as in `owned`. It opens the team chat only: every other
        route keeps `owned`."""
        from agentogami.contracts import PrincipalKind
        store = self.store()
        try:
            if store is None or principal.kind is not PrincipalKind.USER:
                raise KeyError(ws_id)
            store.status_projection(ws_id)  # validates the canonical location
            owner = store.status(ws_id).get("principal") or {}
            if (owner.get("client_id") != principal.client_id or owner.get("tenant_id") != principal.tenant_id
                    or store.retirement_state(ws_id) is not None):
                raise KeyError(ws_id)
            return store
        except (KeyError, OSError, UnicodeError, ValueError, TypeError, RecursionError, AttributeError):
            logger.warning("product workspace access refused (team chat)")
            raise HTTPException(404, "unknown workspace") from None

    def operator_owned(self, principal: Principal, ws_id: str) -> WorkspaceStore:
        """Read another subject only inside the operator's exact client/tenant.

        reference@bc909070 backend/app/api/v1/org_console.py:org_dashboard L112-127:
        privilege precedes reads, whose scope comes only from authenticated
        context. A legacy user_id or caller-supplied association grants nothing.
        """
        from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE

        if OPERATOR_SCOPE not in principal.scopes:
            raise HTTPException(404, "unknown workspace")
        store = self.store()
        try:
            if store is None:
                raise KeyError(ws_id)
            store.status_projection(ws_id)
            binding = store.status(ws_id).get("principal")
            if store.retirement_state(ws_id) is not None:
                raise KeyError(ws_id)  # S7: operators read nothing of a workspace being deleted either
            if (isinstance(binding, dict)
                    and set(binding) == {"client_id", "tenant_id", "subject_id"}
                    and all(isinstance(value, str) and value for value in binding.values())
                    and binding["client_id"] == principal.client_id
                    and binding["tenant_id"] == principal.tenant_id):
                return store
        except (KeyError, OSError, UnicodeError, ValueError, TypeError, RecursionError):
            pass
        logger.warning("product workspace access refused")
        raise HTTPException(404, "unknown workspace")

    def list(self, principal: Principal, stop: threading.Event | None = None) -> list[dict]:
        """The caller's own workspaces, read from the caller's own folder only (N6): the cost does not grow with the
        other people's workspaces, and a foreign one is never opened, so it is never logged as refused. Each one is
        still checked by `owned`'s test. `stop`, set by a cancelled request, ends the scan between workspaces."""
        store = self.store()
        if store is None:
            return []
        rows, _faults = store.list_readable(owner_folder(principal))
        visible = []
        for row in rows:
            if stop is not None and stop.is_set():
                raise InterruptedError("the request was cancelled")
            if self._owned(principal, row["workspace_id"]) is not None:
                visible.append(store.status(row["workspace_id"]))
        return visible


def product_services(kernel) -> ProductServices | None:
    """Default app wiring, with no I/O in create_app. A client whose own service did not ask for the product layer
    (`agentogami.hosts.services.brings_product_layer`, A1-01) has none: `None`."""
    configured = getattr(kernel, "_products", None)
    if configured is not None:
        return configured
    from agentogami.hosts.services import brings_product_layer
    return ProductServices(lambda: kernel.client.root / "workspaces") if brings_product_layer(getattr(kernel, "client", None)) else None


class _MemoryFolders:
    """04.65: the same lazy product custodian at existing worker boundaries.

    Reads do not open a missing root. The existing session-index mechanism
    intentionally persists missing entries, after MemoryHost's authority check.
    Only its existing publication path calls memory_commit.
    """
    def __init__(self, products):
        self._products = products

    def memory_read(self, *args, **kwargs):
        store = self._products.store()
        return None if store is None else store.memory_read(*args, **kwargs)

    def memory_paths(self, *args, **kwargs):
        store = self._products.store()
        return () if store is None else store.memory_paths(*args, **kwargs)

    def memory_receipt(self, *args, **kwargs):
        store = self._products.store()
        return None if store is None else store.memory_receipt(*args, **kwargs)

    def memory_commit(self, *args, **kwargs):
        return self._products.store(create=True).memory_commit(*args, **kwargs)

    def _memory_session_index(self, *args, **kwargs):
        return self._products.store(create=True)._memory_session_index(*args, **kwargs)


def open_product_services(kernel) -> ProductServices:
    """Off-loop startup on a ClientFiles or built kernel, using configured stores.

    WORKSPACES_DIR and VAULT_DB retain their meaning. Defaults are relative
    to the actual client folder. The optional vault is opened only when the
    operator configured a key or its database (keyring); no key is minted
    merely because a kernel host starts. Vault's connections are per call,
    so these services own no background task or persistent connection.
    """
    from brain.ext.vault import VaultError, audit_to_store, open_vault

    # _run opens once before kernel construction; serve's existing callers may
    # still pass their built kernel. Both use the same actual client folder.
    client = getattr(kernel, "client", kernel)
    root = Path(os.environ.get("WORKSPACES_DIR") or client.root / "workspaces")
    products = ProductServices(root)
    def audit(event, payload):
        audit_to_store(products.store(create=True))(event, payload)
    if os.environ.get("AGENTOGAMI_VAULT_KEY") or os.environ.get("VAULT_DB"):
        path = Path(os.environ.get("VAULT_DB") or client.root / "platform-data" / "vault.sqlite")
        try:
            products.vault = open_vault(path, workspaces_root=root, audit=audit)
        except VaultError:
            logger.warning("product vault unavailable: configure its master key and sealer")
    return products

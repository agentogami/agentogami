"""item 10: the vault custodian's deletion port (S6 pattern).

The secrets vault (`ext/vault.py`) is one SQLite file under the platform data dir (never inside a workspace tree)
that holds every workspace's sealed secrets and an audit log, keyed by `workspace_id`. Its index rows follow the
census / manifest / purge shape; the workspace's own files (brain notes, the vault references in the workspace
tree) are the S9 physical purge's.

- `vault_census(uow, workspace, vault)`: one `vault` member per secret of the workspace (name, kind, backend are
  its identity and provenance; never a value, scope or destination). No vault configured, or no secret, freezes
  nothing. Nothing is busy: a resolve in flight meets a deleted row and fails closed.
- `check_vault_manifest(uow, census, vault)`: in the retirement transaction, before its COMMIT. Writes nothing.
- `purge_vault_rows(uow, workspace, vault)`: only after COMMIT. A secret that is not a frozen member (stored after
  the retirement: a fence failure, the routes are gated) refuses the purge; otherwise the vault erases the
  workspace's secret and audit rows with `secure_delete` and a TRUNCATE checkpoint. A replay deletes nothing more.

The vault is not Postgres: its delete is atomic in SQLite, not in the retirement transaction. That is why the purge
follows COMMIT and why it is idempotent.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field

from agentogami.contracts import GuardViolation
from agentogami.kernel.policy.erasure import erasure_scope, erasure_workspace, refuse_inside_retirement, retired_lifecycle

MAX_MEMBERS = 10_000
_IDENTITY_DOMAIN = b"agentogami/erasure/vault/secret/v1\x00"
_PROVENANCE_DOMAIN = b"agentogami/erasure/vault/secret-provenance/v1\x00"


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class VaultCensus:
    workspace: object
    names: tuple[str, ...]
    members: tuple[dict, ...]
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        return True  # a secret belongs to exactly one workspace


@dataclass(frozen=True)
class VaultPurge:
    """Rows deleted by this call (zero on a replay)."""

    secrets: int
    audit: int


async def _inventory(vault, workspace_id):
    return [] if vault is None else await asyncio.to_thread(vault.workspace_inventory, workspace_id)


def _members(scope, workspace_id, rows) -> set[tuple[str, str, str]]:
    return {("vault", _sha(_IDENTITY_DOMAIN, [scope.client_id, scope.tenant_id, workspace_id, row["name"]]),
             _sha(_PROVENANCE_DOMAIN, [row["name"], row["kind"], row["backend"]])) for row in rows}


async def vault_census(uow, workspace, vault) -> VaultCensus:
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    rows = await _inventory(vault, workspace.workspace_id)
    members = _members(scope, workspace.workspace_id, rows)
    if len(members) > MAX_MEMBERS:
        raise GuardViolation("workspace vault secrets exceed the manifest bound")
    return VaultCensus(
        workspace=workspace, names=tuple(row["name"] for row in rows),
        members=tuple({"custodian": "vault", "kind": kind, "identity_digest": identity, "provenance_digest": provenance}
                      for kind, identity, provenance in sorted(members, key=lambda item: item[1])),
        counts={"secrets": len(rows)})


def _frozen(row) -> set[tuple[str, str, str]]:
    document = row["manifest"] or {}
    return {(member["kind"], member["identity_digest"], member["provenance_digest"])
            for member in document.get("members", ()) if member.get("custodian") == "vault"}


async def check_vault_manifest(uow, census: VaultCensus, vault) -> None:
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, VaultCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = erasure_workspace(census.workspace)
    row = await retired_lifecycle(uow, workspace, ("retiring",))
    again = await vault_census(uow, workspace, vault)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != _frozen(row):
        raise GuardViolation("vault erasure census differs from the frozen manifest")


async def purge_vault_rows(uow, workspace, vault) -> VaultPurge:
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    row = await retired_lifecycle(uow, workspace)
    if vault is None:
        return VaultPurge(0, 0)
    rows = await _inventory(vault, workspace.workspace_id)
    if not _members(scope, workspace.workspace_id, rows) <= _frozen(row):
        raise GuardViolation("workspace vault secrets differ from the frozen manifest")
    counts = await asyncio.to_thread(vault.erase_workspace, workspace.workspace_id)
    if await _inventory(vault, workspace.workspace_id):
        raise GuardViolation("workspace vault erasure left rows")
    return VaultPurge(secrets=counts["secrets"], audit=counts["audit"])


__all__ = ["VaultCensus", "VaultPurge", "check_vault_manifest", "purge_vault_rows", "vault_census"]

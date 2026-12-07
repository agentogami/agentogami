"""item 10: the credentials custodian's deletion port (S6 pattern).

A sealed credential (`cap_credentials.sealed`, keyed (client, tenant, ref), owned by one subject) belongs to a
workspace when that workspace's connection files reference it: `connections.md` of the workspace's brain notes
holds one fenced JSON block per connection request, naming a `ref` and, for a database behind a bastion, the
bastion's `destination.ssh.credential`. Credentials are owner-level, so the same ref may serve several of the
owner's workspaces; erasing one workspace must not break another. Therefore:

- ERASED: a credential this workspace's files reference, that the workspace OWNER owns, and that NO other
  workspace of the tenant references (any owner: a ref is (client, tenant)-wide).
- KEPT and listed (switch `SHARED_REFERENCE_POLICY`; any value but keep_shared refuses): a referenced
  credential another workspace also references, or one a different subject owns.
- REFUSED (never a guess): another workspace of the tenant whose files cannot be read, or a connection block that
  does not parse. Not being able to prove "nobody else uses it" is not proof.

Credential values are never read: the custodian touches `ref`, `owner_subject_id` and the row's existence. The
manifest member of a credential is `(client, tenant, ref)` hashed, with the owner and kind in the provenance; the
revision is NOT in it, so a rotation between census and purge does not stall the erasure (the ref is what is
erased). The purge needs no file: it scans the OWNER's sealed rows of the tenant, deletes those whose identity
digest is frozen, and re-reads the other workspaces' files once more so a reference added since the census keeps
the row. A replay deletes nothing more. The files themselves are the S9 physical purge's.

**Invites (05.56, migration 0036).** A "send to my developer" link (`cap_credentials.invites`, up to 24 h) names a credential
ref the helper may write, and it can exist before the credential does. A link that survives its credential's erasure would
bring the credential back, so the links follow the credentials: a link of the workspace owner, for a ref this workspace
names that is erased (no other workspace names it; no other subject owns its sealed row), is a manifest member (domain
separated, kind `credential`) and is DELETED after COMMIT in the same transaction as the sealed rows, before them, so a
helper racing the purge either loses the link (the write rolls back) or leaves a value the same purge erases (the sealed
row of every frozen link's ref goes too, even one that did not exist at the census). A LIVE link of a ref that is kept (another
workspace names it, or another subject owns it) is kept and listed as `invite:<id>` (the link belongs to the
credential that stays); a used, revoked or expired link of a kept ref is not listed. Link rows hold no secret.

Three private steps, called by the retirement coordinator (S8) with the retained `WorkspaceStore`:
`credentials_census(uow, workspace, store)`, `check_credentials_manifest(uow, census, store)` (inside the
retirement transaction, writes nothing) and `purge_credentials(uow, workspace, store)` (after COMMIT).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select

from agentogami.contracts import GuardViolation
from agentogami.hosts.credential_schema import invites, sealed
from agentogami.kernel.policy.erasure import (
    CustodyRefused, erasure_scope, erasure_workspace, keeps_shared, refuse_inside_retirement, retired_lifecycle,
)
from agentogami.kernel.state.repositories import in_scope

MAX_MEMBERS = 10_000
_NOTE = "connections.md"
_BLOCK = re.compile(r"```json\n(.*?)\n```", re.S)
_IDENTITY_DOMAIN = b"agentogami/erasure/credentials/credential/v1\x00"
_PROVENANCE_DOMAIN = b"agentogami/erasure/credentials/credential-provenance/v1\x00"
_INVITE_DOMAIN = b"agentogami/erasure/credentials/invite/v1\x00"
_INVITE_PROVENANCE = b"agentogami/erasure/credentials/invite-provenance/v1\x00"


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def connection_refs(store, workspace_id: str) -> frozenset[str]:
    """The credential refs the workspace's connection requests name. Blocking (file reads).

    A workspace without the note names none. A block that is not a JSON object, or a note that is not a bounded
    regular file, raises `GuardViolation`: an unreadable file cannot prove that a credential is unreferenced."""
    path = store._proposal_path(workspace_id, _NOTE)
    if not path.exists():
        return frozenset()
    if not path.is_file() or path.stat().st_size > 1_048_576:
        raise GuardViolation("connection note is not a bounded regular file")
    refs: set[str] = set()
    for block in _BLOCK.findall(store.read_file(workspace_id, _NOTE)):
        try:
            need = json.loads(block)
        except ValueError:
            raise GuardViolation("connection note holds a block that is not JSON") from None
        if not isinstance(need, dict) or not isinstance(need.get("ref"), str):
            raise GuardViolation("connection note holds a block without a ref")
        refs.add(need["ref"])
        destination = need.get("destination")
        ssh = destination.get("ssh") if isinstance(destination, dict) else None
        if isinstance(ssh, dict) and isinstance(ssh.get("credential"), str):
            refs.add(ssh["credential"])
    return frozenset(refs)


def _others(store, workspace) -> tuple[frozenset[str], tuple[str, ...]]:
    """`(refs, unreadable workspace ids)` of every OTHER workspace of the workspace's client and tenant. Blocking.

    Workspaces of other tenants cannot reference this tenant's credentials (a ref is client/tenant scoped), so they
    are not looked at. A workspace in the tenant whose status or note cannot be read is reported, never skipped."""
    refs: set[str] = set()
    unreadable: list[str] = []
    rows, faults = store.list_rehydration_statuses()
    unreadable.extend(fault["workspace_id"] or "unknown" for fault in faults)
    for row in rows:
        other = row.get("workspace_id")
        if other == workspace.workspace_id:
            continue
        try:
            principal = store.status(other).get("principal") or {}
            if (principal.get("client_id"), principal.get("tenant_id")) != (workspace.client_id, workspace.tenant_id):
                continue
            refs |= connection_refs(store, other)
        except Exception:  # noqa: BLE001 -- anything unreadable is "cannot prove", not "no reference"
            unreadable.append(str(other))
    return frozenset(refs), tuple(sorted(set(unreadable)))


@dataclass(frozen=True)
class CredentialsCensus:
    workspace: object
    refs: tuple[str, ...]  # the refs to erase (sorted)
    members: tuple[dict, ...]
    shared: tuple[str, ...] = ()  # kept and listed
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        return not self.shared


@dataclass(frozen=True)
class CredentialsPurge:
    """Rows deleted by this call (zero on a replay); `kept` counts frozen rows another workspace now references."""

    sealed: int
    kept: int = 0
    invites: int = 0


async def _classify(uow, scope, workspace, store):
    refs = await asyncio.to_thread(connection_refs, store, workspace.workspace_id)
    others, unreadable = await asyncio.to_thread(_others, store, workspace)
    rows = {}
    links = []
    if refs:
        rows = {row["ref"]: dict(row) for row in (await uow.session.execute(select(
            sealed.c.ref, sealed.c.owner_subject_id, sealed.c.kind).where(
            *in_scope(sealed, scope), sealed.c.ref.in_(sorted(refs))))).mappings()}
        links = [dict(row) for row in (await uow.session.execute(select(
            invites.c.invite_id, invites.c.ref, invites.c.owner_subject_id, invites.c.kind,
            ((invites.c.used_at.is_(None)) & (invites.c.revoked_at.is_(None))
             & (invites.c.expires_at > func.now())).label("live")).where(
            *in_scope(invites, scope), invites.c.ref.in_(sorted(refs))))).mappings()]
    erased = {ref: row for ref, row in rows.items() if row["owner_subject_id"] == workspace.subject_id and ref not in others}
    shared = sorted(set(rows) - set(erased))
    # A link goes with an erased ref: its owner is the workspace owner, and no other workspace names the ref and no other
    # subject owns its credential. Any other LIVE link is kept and listed.
    gone = {link["invite_id"]: link for link in links
            if link["owner_subject_id"] == workspace.subject_id and link["ref"] not in others
            and (link["ref"] not in rows or link["ref"] in erased)}
    kept_links = sorted(f"invite:{link['invite_id']}" for link in links if link["invite_id"] not in gone and link["live"])
    return erased, shared, unreadable, gone, kept_links


def _members(scope, erased, links=None) -> set[tuple[str, str, str]]:
    found = {("credential", _sha(_IDENTITY_DOMAIN, [scope.client_id, scope.tenant_id, ref]),
              _sha(_PROVENANCE_DOMAIN, [ref, row["owner_subject_id"], row["kind"]])) for ref, row in erased.items()}
    found |= {("credential", _sha(_INVITE_DOMAIN, [scope.client_id, scope.tenant_id, invite_id]),
               _sha(_INVITE_PROVENANCE, [link["ref"], link["owner_subject_id"], link["kind"]]))
              for invite_id, link in (links or {}).items()}
    return found


async def credentials_census(uow, workspace, store) -> CredentialsCensus:
    """Reads only. Raises `CustodyRefused` (nothing written) or returns the credentials and links to erase."""
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    erased, shared, unreadable, gone, kept_links = await _classify(uow, scope, workspace, store)
    listed = (*shared, *kept_links)
    if unreadable or (listed and not keeps_shared()):
        raise CustodyRefused("credentials", residue=unreadable, shared=listed,
            reason=None if not unreadable else "another workspace's connection files cannot be read, so a "
                                               "credential cannot be proved unused by it")
    members = _members(scope, erased, gone)
    if len(members) > MAX_MEMBERS:
        raise GuardViolation("workspace credentials exceed the manifest bound")
    return CredentialsCensus(
        workspace=workspace, refs=tuple(sorted(erased)),
        members=tuple({"custodian": "credentials", "kind": kind, "identity_digest": identity,
                       "provenance_digest": provenance}
                      for kind, identity, provenance in sorted(members, key=lambda item: item[1])),
        shared=tuple(listed), counts={"sealed": len(erased), "invites": len(gone)})


def _frozen(row) -> set[tuple[str, str, str]]:
    document = row["manifest"] or {}
    return {(member["kind"], member["identity_digest"], member["provenance_digest"])
            for member in document.get("members", ()) if member.get("custodian") == "credentials"}


async def check_credentials_manifest(uow, census: CredentialsCensus, store) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT. Writes nothing."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, CredentialsCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = erasure_workspace(census.workspace)
    row = await retired_lifecycle(uow, workspace, ("retiring",))
    again = await credentials_census(uow, workspace, store)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != _frozen(row):
        raise GuardViolation("credentials erasure census differs from the frozen manifest")


async def purge_credentials(uow, workspace, store) -> CredentialsPurge:
    """After the retirement COMMIT: delete the frozen links and the frozen credentials no other workspace references now."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    row = await retired_lifecycle(uow, workspace)
    frozen = {identity for _, identity, _ in _frozen(row)}
    if not frozen:
        return CredentialsPurge(0)
    others, unreadable = await asyncio.to_thread(_others, store, workspace)
    if unreadable:
        raise GuardViolation("another workspace's connection files cannot be read")
    links = (await uow.session.execute(select(invites.c.invite_id, invites.c.ref).where(
        *in_scope(invites, scope), invites.c.owner_subject_id == workspace.subject_id))).all()
    doomed = [link for link in links
              if _sha(_INVITE_DOMAIN, [scope.client_id, scope.tenant_id, link.invite_id]) in frozen]
    kept_links = [link for link in doomed if link.ref in others]
    doomed = [link for link in doomed if link.ref not in others]
    if doomed:  # first: a helper racing this purge either loses its link (its write rolls back) or is erased below
        await uow.session.execute(delete(invites).where(*in_scope(invites, scope),
            invites.c.owner_subject_id == workspace.subject_id,
            invites.c.invite_id.in_(sorted(link.invite_id for link in doomed))))
        if await uow.session.scalar(select(func.count()).select_from(invites).where(
                *in_scope(invites, scope), invites.c.invite_id.in_(sorted(link.invite_id for link in doomed)))):
            raise GuardViolation("workspace credential link erasure left rows")
    link_refs = {link.ref for link in doomed}
    mine = (await uow.session.execute(select(sealed.c.ref, sealed.c.owner_subject_id).where(
        *in_scope(sealed, scope), sealed.c.owner_subject_id == workspace.subject_id))).all()
    chosen = [r.ref for r in mine
              if r.ref in link_refs or _sha(_IDENTITY_DOMAIN, [scope.client_id, scope.tenant_id, r.ref]) in frozen]
    keep = [ref for ref in chosen if ref in others]
    chosen = [ref for ref in chosen if ref not in others]
    deleted = 0
    if chosen:
        deleted = (await uow.session.execute(delete(sealed).where(
            *in_scope(sealed, scope), sealed.c.owner_subject_id == workspace.subject_id,
            sealed.c.ref.in_(sorted(chosen))))).rowcount
        if await uow.session.scalar(select(func.count()).select_from(sealed).where(
                *in_scope(sealed, scope), sealed.c.ref.in_(sorted(chosen)))):
            raise GuardViolation("workspace credential erasure left rows")
    return CredentialsPurge(sealed=deleted, kept=len(keep) + len(kept_links), invites=len(doomed))


__all__ = ["CredentialsCensus", "CredentialsPurge", "check_credentials_manifest", "connection_refs",
           "credentials_census", "purge_credentials"]

"""item 10 S6.2: dispatch's custodian deletion port (0030 definition; S6.1 pattern).

Dispatch writes `operations`, `artifacts`, `attachment_sources` and `artifact_write_intents` (writers.py). A
workspace's dispatch rows are found from durable identities only, the same way before and after the runtime
purge (S6.1 carry C2), never from a raw session that only a purged `runs` row held:

- runs: the exact 0027 origin while the `runs` rows exist, and the runtime `erased_runs` receipts by
  `workspace_id` (`kernel/policy/erasure.py:workspace_runs`);
- operations (with their args, receipt and evidence payloads): `run_id` of those runs;
- write intents: the exact workspace origin, OR `run_id` of those runs, OR `session_digest` of their
  conversations (S3 carry: by run and by workspace); a NULL-origin pending intent is legacy residue (its writer was
  not under the workspace writer fence, so its bytes are unproved), a NULL-origin published one is this
  workspace's through its run or conversation;
- attachment sources: the workspace's conversations, matched by raw id or by session digest;
- artifact rows: `run_id` of those runs, the final name of an included intent, or an included attachment's
  three artifact ids. A row is never inferred from an intent being `published` (S4b carry): both are found and
  erased by their own identity, and every name of both is frozen.

Three private steps for one workspace, called by the retirement coordinator (S8), never by a route:

1. `dispatch_census(uow, workspace)`: plain scoped reads under the retirement barrier. It refuses busy work (an
   unresolved operation). Rows that cannot be erased with the workspace are kept and listed, never frozen:
   RESIDUE (a NULL-origin pending intent, a row tied to a run of NULL origin or none) always, and
   SHARED rows (a stored name another artifact row or intent of the client holds, an attachment source
   of another conversation naming the artifact, a row of another workspace's run or origin) by the one
   shared-reference decision (`kernel/policy/erasure.py:SHARED_REFERENCE_POLICY`; any value but keep_shared
   refuses instead). Marking spreads over linked rows (an attachment source with its text and index
   artifacts; an artifact row with the intent that stored its name), so no unit is half erased; the census is
   `complete` only when nothing is kept. It returns the dispatch `ManifestMember`s and the exact physical
   names (artifact final names, intent final AND temporary names) that the coordinator freezes into the
   published manifest (`ManifestBlob`), so S9 can remove the bytes after these rows are gone.
2. `check_dispatch_manifest(uow, census)`: in the canonical binding-owned retirement transaction, after
   `publish_retirement` and before its COMMIT. Dispatch keeps no receipt table of its own (no reader answers
   "erased" for a dispatch row; a missing row is NotFound): the frozen manifest is its receipt. The census is
   repeated and must equal the census given and the manifest's dispatch members and blob names exactly, so
   an incomplete manifest never commits. Writes nothing.
3. `purge_dispatch_rows(uow, workspace)`: only after that COMMIT (`retiring`/`erased`), after policy's purge
   (an approval keeps its operation: `fk_approvals_op_id_operations`) and the tasks, triggers and exec purges
   (a task keeps its execution-scope operation, `fk_task_execution_operation`; schedules and PR phases
   are found only through these operations). Every row it finds must be a frozen
   member and every name it would lose a frozen blob; then it deletes the attachment sources, artifact rows,
   intents and operations, and verifies absence. A replay deletes nothing more. Physical bytes are S9's.

Pattern from hermes-agent@0a374d16 hermes_cli/profiles.py:delete_profile (L1779-1869: stop every writer first,
`mark_named_profile_deleted` tombstone before the removal, L1812; identity settlement `_purge_identity`, L1817,
separate from the directory removal `_rmtree_with_retry`, L1856) (L225-302: recheck in the changing transaction, refuse unknown
outcomes), with changes: names are frozen in the durable retirement manifest before any row naming them is
deleted, the busy check refuses instead of stopping work, and the purge is one transaction that rolls back.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import Column, MetaData, Table, Text, delete, false, or_, select

from agentogami.contracts import GuardViolation
from agentogami.kernel.policy.erasure import (
    CustodyRefused, erasure_scope, erasure_workspace, keeps_shared, refuse_inside_retirement, retired_lifecycle,
    workspace_runs,
)
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope
from agentogami.kernel.state.session_digest import session_digest

MAX_MEMBERS = 10_000  # the manifest's NET-NEW member bound (workspace_lifecycle.ErasureManifest)
MAX_BLOBS = 20_000  # ErasureManifest.blobs
# The same unresolved set as hosts/workspace_binding.py:require_quiescent and run_erasure._UNRESOLVED_OPERATIONS.
_UNRESOLVED_OPERATIONS = ("awaiting_approval", "admitted", "unknown")
# The one column dispatch may read of the tasks namespace: `fk_task_execution_operation` (migration 0019) makes a
# task a second holder of an operation. Dispatch cannot import the hosts' table; the physical schema is
# translated like every capability schema.
_TASK_OPERATIONS = Table("tasks", MetaData(), Column("client_id", Text), Column("tenant_id", Text),
                         Column("execution_scope_operation", Text), schema="cap_tasks")
# Dispatch is the LAST operation-keyed purge. Two more custodians find their rows only
# through this workspace's `operations`: the triggers custodian (`schedules.creation_key` is an op id) and the
# exec custodian (`pr_phases.op_id`). Without these reads a dispatch purge that ran first would leave them
# unfindable and undeleted, silently. The columns are all dispatch reads of those namespaces.
_TRIGGER_OPERATIONS = Table("schedules", MetaData(), Column("client_id", Text), Column("tenant_id", Text),
                            Column("creation_key", Text), schema="cap_trg")
_PHASE_OPERATIONS = Table("pr_phases", MetaData(), Column("client_id", Text), Column("tenant_id", Text),
                          Column("op_id", Text), schema="cap_exec")
_DOMAINS = {kind: (f"agentogami/erasure/dispatch/{kind}/v1\x00".encode(),
                   f"agentogami/erasure/dispatch/{kind}-provenance/v1\x00".encode())
            for kind in ("operation", "artifact", "write-intent", "attachment-source")}


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _plain(value):
    return value.astimezone(timezone.utc).isoformat() if isinstance(value, datetime) else value


@dataclass(frozen=True)
class DispatchCensus:
    """The dispatch members (custodian, kind, identity and provenance digests) and the exact stored names."""

    workspace: object
    members: tuple[dict, ...]
    blobs: tuple[str, ...]
    shared: tuple[str, ...] = ()  # listed, never erased; empty unless the policy keeps shared references
    residue: tuple[str, ...] = ()  # Unattributable rows (NULL origin), listed, never erased
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        """False when any row stays behind (shared or legacy): never claim complete erasure then."""
        return not self.shared and not self.residue


@dataclass(frozen=True)
class DispatchPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    operations: int
    artifacts: int
    attachment_sources: int
    artifact_write_intents: int


@dataclass
class _Rows:
    operations: dict
    intents: dict
    attachments: dict
    artifacts: dict
    busy: set
    residue: set
    shared: set

    def kept(self, rows: dict) -> dict:
        """The rows this workspace erases: not shared with an outside holder, not unattributable."""
        return {key: row for key, row in rows.items() if key not in self.shared and key not in self.residue}

    def spread(self) -> None:
        """Shared and residue marking spreads to every row linked to a marked one (S6.2 F4), until stable:
        an attachment source and its text and index artifacts are one unit; an artifact row and the write
        intent that stored the same final name are one unit. A half-erased unit would orphan its bytes."""
        groups = [{key, row["text_artifact_id"], row["index_artifact_id"]} for key, row in self.attachments.items()]
        by_name: dict[str, set[str]] = {}
        for key, row in self.artifacts.items():
            by_name.setdefault(row["name"], set()).add(key)
        for key, row in self.intents.items():
            by_name.setdefault(row["blob_name"], set()).add(key)
        groups.extend(by_name.values())
        changed = True
        while changed:
            changed = False
            for group in groups:
                for marked in (self.shared, self.residue):
                    if marked & group and not group <= marked:
                        marked |= group
                        changed = True

    def members(self, scope) -> set[tuple[str, str, str]]:
        found = set()
        groups = (("operation", "operation", self.operations, "op_id", (
                       "run_id", "tool_call_id", "tool", "tool_version", "digest", "status", "created_at")),
                  ("artifact", "artifact", self.artifacts, "artifact_id", (
                       "name", "sha256", "size", "run_id", "owner", "created_at")),
                  ("artifact", "write-intent", self.intents, "intent_id", (
                       "owner_subject_id", "workspace_id", "workspace_owner_subject_id", "run_id", "session_digest",
                       "blob_name", "temporary_name", "sha256", "size", "state", "created_at")),
                  ("artifact", "attachment-source", self.attachments, "artifact_id", (
                       "digest", "owner", "text_artifact_id", "index_artifact_id", "source_key", "created_at")))
        for kind, domain, rows, key, columns in groups:
            identity, provenance = _DOMAINS[domain]
            for row in self.kept(rows).values():
                found.add((kind, _sha(identity, [scope.client_id, scope.tenant_id, row[key]]),
                           _sha(provenance, [_plain(row[name]) for name in columns])))
        return found

    def blobs(self) -> set[str]:
        names = {row["name"] for row in self.kept(self.artifacts).values()}
        for row in self.kept(self.intents).values():
            names.update((row["blob_name"], row["temporary_name"]))
        return names


async def _foreign_runs(uow, scope, run_ids: set[str]) -> dict[str, str]:
    """Runs outside the workspace that its rows name: 'shared' (another proved origin, live or erased) or
    'residue' (NULL origin, or no row and no receipt: custody unproved)."""
    if not run_ids:
        return {}
    runs, erased = tables.runs, tables.erased_runs
    ids = sorted(run_ids)
    owned = {row.run_id: row.workspace_id for row in (await uow.session.execute(select(
        runs.c.run_id, runs.c.workspace_id).where(*in_scope(runs, scope), runs.c.run_id.in_(ids)))).all()}
    owned.update({row: "erased" for row in (await uow.session.execute(select(erased.c.run_id).where(
        *in_scope(erased, scope), erased.c.run_id.in_(ids)))).scalars()})
    return {run_id: "shared" if owned.get(run_id) is not None else "residue" for run_id in ids}


async def _dispatch_rows(uow, scope, workspace) -> _Rows:
    run_ids, sessions, gone_digests = await workspace_runs(uow, scope, workspace)
    digests = {session_digest(scope, session) for session in sessions} | gone_digests
    ops, intents, sources, artifacts = (tables.operations, tables.artifact_write_intents, tables.attachment_sources,
                                        tables.artifacts)
    runs_in = sorted(run_ids)
    rows = _Rows({}, {}, {}, {}, set(), set(), set())
    if runs_in:
        for row in (await uow.session.execute(select(ops.c.op_id, ops.c.run_id, ops.c.tool_call_id, ops.c.tool,
                ops.c.tool_version, ops.c.digest, ops.c.status, ops.c.created_at).where(
                *in_scope(ops, scope), ops.c.run_id.in_(runs_in)))).mappings():
            rows.operations[row["op_id"]] = dict(row)
            if row["status"] in _UNRESOLVED_OPERATIONS:
                rows.busy.add(row["op_id"])
    named_runs: dict[str, list[str]] = {}  # an outside run a row names -> those rows
    for row in (await uow.session.execute(select(*(intents.c[name] for name in (
            "intent_id", "owner_subject_id", "workspace_id", "workspace_owner_subject_id", "run_id",
            "session_digest", "blob_name", "temporary_name", "sha256", "size", "state", "created_at"))).where(
            *in_scope(intents, scope), or_(intents.c.workspace_id == workspace.workspace_id,
            intents.c.run_id.in_(runs_in) if runs_in else false(),
            intents.c.session_digest.in_(sorted(digests)))))).mappings():
        row, key = dict(row), row["intent_id"]
        origin = (row["workspace_id"], row["workspace_owner_subject_id"])
        if row["workspace_id"] == workspace.workspace_id and origin[1] != workspace.subject_id:
            raise GuardViolation("workspace write intent origin owner differs")
        rows.intents[key] = row
        if origin == (None, None):
            if row["state"] != "published":
                rows.residue.add(key)  # S3 carry: an unfenced pending write is never proved drained
        elif origin != (workspace.workspace_id, workspace.subject_id):
            rows.shared.add(key)  # another workspace's write tied to this one's run or conversation
        if row["run_id"] is not None and row["run_id"] not in run_ids:
            named_runs.setdefault(row["run_id"], []).append(key)
    attachment_ids: set[str] = set()
    for row in (await uow.session.execute(select(*(sources.c[name] for name in (
            "artifact_id", "session_id", "owner", "text_artifact_id", "index_artifact_id", "source_key",
            "created_at"))).where(*in_scope(sources, scope), or_(sources.c.session_id.in_(sorted(sessions)),
            sources.c.owner == workspace.subject_id)))).mappings():
        digest = session_digest(scope, row["session_id"])
        if row["session_id"] not in sessions and digest not in digests:
            continue  # the owner's attachment in a conversation of another workspace or none
        record = {name: row[name] for name in row.keys() if name != "session_id"} | {"digest": digest}
        rows.attachments[row["artifact_id"]] = record
        if row["owner"] != workspace.subject_id:
            rows.shared.add(row["artifact_id"])
        attachment_ids.update((row["artifact_id"], row["text_artifact_id"], row["index_artifact_id"]))
    intent_names = sorted(row["blob_name"] for row in rows.intents.values())
    for row in (await uow.session.execute(select(*(artifacts.c[name] for name in (
            "artifact_id", "name", "sha256", "size", "run_id", "owner", "created_at"))).where(
            *in_scope(artifacts, scope), or_(artifacts.c.run_id.in_(runs_in) if runs_in else false(),
            artifacts.c.name.in_(intent_names) if intent_names else false(),
            artifacts.c.artifact_id.in_(sorted(attachment_ids)) if attachment_ids else false())))).mappings():
        rows.artifacts[row["artifact_id"]] = dict(row)
        if row["run_id"] is not None and row["run_id"] not in run_ids:
            named_runs.setdefault(row["run_id"], []).append(row["artifact_id"])
    for run_id, verdict in (await _foreign_runs(uow, scope, set(named_runs))).items():
        (rows.shared if verdict == "shared" else rows.residue).update(named_runs[run_id])
    await _outside_references(uow, scope, rows)
    rows.spread()
    return rows


async def _outside_references(uow, scope, rows: _Rows) -> None:
    """A stored name or artifact id of this closure that a dispatch row OUTSIDE it holds (any tenant of the
    client: stored names are client-unique) makes the closure row shared."""
    holders: dict[str, set[str]] = {}
    for key, row in rows.artifacts.items():
        holders.setdefault(row["name"], set()).add(key)
    for key, row in rows.intents.items():
        holders.setdefault(row["blob_name"], set()).add(key)
        holders.setdefault(row["temporary_name"], set()).add(key)
    if not holders:
        return
    names = sorted(holders)
    artifacts, intents, sources = tables.artifacts, tables.artifact_write_intents, tables.attachment_sources
    client = artifacts.c.client_id == scope.client_id
    for row in (await uow.session.execute(select(artifacts.c.tenant_id, artifacts.c.artifact_id, artifacts.c.name)
            .where(client, artifacts.c.name.in_(names)))).all():
        if row.tenant_id != scope.tenant_id or row.artifact_id not in rows.artifacts:
            rows.shared.update(holders[row.name])
    for row in (await uow.session.execute(select(intents.c.tenant_id, intents.c.intent_id, intents.c.blob_name,
            intents.c.temporary_name).where(intents.c.client_id == scope.client_id, or_(
            intents.c.blob_name.in_(names), intents.c.temporary_name.in_(names))))).all():
        if row.tenant_id != scope.tenant_id or row.intent_id not in rows.intents:
            for name in (row.blob_name, row.temporary_name):
                rows.shared.update(holders.get(name, ()))
    ids = sorted(rows.artifacts)
    if ids:
        for row in (await uow.session.execute(select(sources.c.tenant_id, sources.c.artifact_id,
                sources.c.text_artifact_id, sources.c.index_artifact_id).where(sources.c.client_id == scope.client_id,
                or_(sources.c.artifact_id.in_(ids), sources.c.text_artifact_id.in_(ids),
                    sources.c.index_artifact_id.in_(ids))))).all():
            if row.tenant_id != scope.tenant_id or row.artifact_id not in rows.attachments:
                rows.shared.update({row.artifact_id, row.text_artifact_id, row.index_artifact_id} & set(ids))


def _member_dicts(found) -> tuple[dict, ...]:
    return tuple({"custodian": "dispatch", "kind": kind, "identity_digest": identity, "provenance_digest": provenance}
                 for kind, identity, provenance in sorted(found, key=lambda item: item[1]))


async def dispatch_census(uow, workspace) -> DispatchCensus:
    """Plain scoped reads only. Raises `CustodyRefused` (nothing written) or returns the members and names.

    The members are plain dicts of `workspace_lifecycle.ManifestMember`'s fields (dispatch may not import
    runtime); the coordinator builds the manifest members from them and one `ManifestBlob` per name."""
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    rows = await _dispatch_rows(uow, scope, workspace)
    shared = sorted(rows.shared)  # a row both shared and legacy is listed as shared (fail closed)
    if rows.busy or (shared and not keeps_shared()):
        raise CustodyRefused("dispatch", busy=sorted(rows.busy), shared=shared)
    members, blobs = rows.members(scope), rows.blobs()
    if len(members) > MAX_MEMBERS or len(blobs) > MAX_BLOBS:
        raise GuardViolation("workspace dispatch rows exceed the manifest bound")
    counts = {name: len(rows.kept(getattr(rows, name))) for name in ("operations", "intents", "attachments", "artifacts")}
    return DispatchCensus(workspace=workspace, members=_member_dicts(members), blobs=tuple(sorted(blobs)),
                          shared=tuple(shared), residue=tuple(sorted(rows.residue - rows.shared)), counts=counts)


def _frozen(row) -> tuple[set[tuple[str, str, str]], set[str]]:
    document = row["manifest"] or {}
    members = {(member["kind"], member["identity_digest"], member["provenance_digest"])
               for member in document.get("members", ()) if member.get("custodian") == "dispatch"}
    blobs = {blob["name"] for blob in document.get("blobs", ()) if blob.get("custodian") == "dispatch"}
    return members, blobs


async def check_dispatch_manifest(uow, census: DispatchCensus) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT: the census again, which
    must equal `census` and the frozen manifest's dispatch members and blob names. Writes nothing; run it once,
    in the transaction that publishes the retirement (a replay after COMMIT purges from the frozen manifest)."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, DispatchCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = erasure_workspace(census.workspace)
    row = await retired_lifecycle(uow, workspace, ("retiring",))
    again = await dispatch_census(uow, workspace)
    members, blobs = _frozen(row)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != members:
        raise GuardViolation("dispatch erasure census differs from the frozen manifest")
    if set(census.blobs) != blobs:
        raise GuardViolation("dispatch erasure blob names differ from the frozen manifest")


async def purge_dispatch_rows(uow, workspace) -> DispatchPurge:
    """After the retirement COMMIT, policy's purge and the tasks purge: delete the workspace's dispatch rows in the caller's unit.

    Refuses (deleting nothing) unless the lifecycle is `retiring`/`erased`, nothing is busy or unproved, every
    row found is a frozen dispatch member and every stored name it names is a frozen dispatch blob."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    row = await retired_lifecycle(uow, workspace)
    rows = await _dispatch_rows(uow, scope, workspace)
    if rows.busy or (rows.shared and not keeps_shared()):
        raise GuardViolation("workspace dispatch rows changed after the retirement")
    members, blobs = _frozen(row)
    if not rows.members(scope) <= members:
        raise GuardViolation("workspace dispatch rows differ from the frozen manifest")
    if not rows.blobs() <= blobs:
        raise GuardViolation("a stored name is not frozen in the retirement manifest")
    operations = sorted(rows.kept(rows.operations))
    approvals = tables.approvals
    if operations and (await uow.session.execute(select(approvals.c.approval_id).where(
            *in_scope(approvals, scope), approvals.c.op_id.in_(operations)).limit(1))).first() is not None:
        raise GuardViolation("policy's approvals of these operations must be purged first")
    if operations and (await uow.session.execute(select(_TASK_OPERATIONS.c.execution_scope_operation).where(
            *in_scope(_TASK_OPERATIONS, scope), _TASK_OPERATIONS.c.execution_scope_operation.in_(operations)
            ).limit(1))).first() is not None:
        raise GuardViolation("the tasks custodian's rows holding these operations must be purged first")
    for table, column, owner in ((_TRIGGER_OPERATIONS, "creation_key", "triggers"), (_PHASE_OPERATIONS, "op_id", "exec")):
        if operations and (await uow.session.execute(select(table.c[column]).where(
                *in_scope(table, scope), table.c[column].in_(operations)).limit(1))).first() is not None:
            raise GuardViolation(f"the {owner} custodian's rows keyed by these operations must be purged first")
    counts = dict.fromkeys(("operations", "artifacts", "attachment_sources", "artifact_write_intents"), 0)
    sources = tables.attachment_sources
    artifacts = tables.artifacts
    intents = tables.artifact_write_intents
    ops = tables.operations
    # Order: the references first (attachment sources name artifact rows), operations last.
    if ids := sorted(rows.kept(rows.attachments)):
        counts["attachment_sources"] = (await uow.session.execute(delete(sources).where(
            *in_scope(sources, scope), sources.c.artifact_id.in_(ids)))).rowcount
    if ids := sorted(rows.kept(rows.artifacts)):
        counts["artifacts"] = (await uow.session.execute(delete(artifacts).where(
            *in_scope(artifacts, scope), artifacts.c.artifact_id.in_(ids)))).rowcount
    if ids := sorted(rows.kept(rows.intents)):
        counts["artifact_write_intents"] = (await uow.session.execute(delete(intents).where(
            *in_scope(intents, scope), intents.c.intent_id.in_(ids)))).rowcount
    if operations:
        counts["operations"] = (await uow.session.execute(delete(ops).where(
            *in_scope(ops, scope), ops.c.op_id.in_(operations)))).rowcount
    left = await _dispatch_rows(uow, scope, workspace)
    if any(left.kept(getattr(left, name)) for name in ("operations", "intents", "attachments", "artifacts")):
        raise GuardViolation("workspace dispatch erasure left rows")
    return DispatchPurge(**counts)


__all__ = ["DispatchCensus", "DispatchPurge", "check_dispatch_manifest", "dispatch_census", "purge_dispatch_rows"]

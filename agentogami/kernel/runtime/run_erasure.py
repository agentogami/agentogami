"""item 10 S6.1: runtime's run custodian deletion port (0030 definition).

Three private steps for one workspace, called by the retirement coordinator (S8), never by a route:

1. `run_census(uow, workspace)`: plain reads (the retirement barrier forbids new run locks). The runs are the
   exact 0027 origin (`runs.workspace_id` and `workspace_owner_subject_id`, set at admission, inherited by
   children and fresh continuations, or adopted for proved roots). It refuses busy work (a nonterminal run, a
   held lease, an unresolved operation, a pending approval, a held reservation: never cancels and never
   treats cancellation as quiescence), unproved custody (a run whose request reservation cannot be verified, a
   half-recorded origin, an unknown linked run: NULL is never proof) and a related run that is not finished.
   Related runs outside the closure are listed, never erased: another workspace's run that shares a
   conversation, run tree or fresh link by the one shared-reference decision below, and a legacy run
   whose origin was never recorded as residue (the census is then not `complete`). It returns the
   frozen `RunClosure` and the runtime `ManifestMember`s the coordinator puts into the published manifest.
2. `write_run_receipts(permit, closure)`: in the canonical binding-owned retirement transaction, after
   `publish_retirement`, before its COMMIT. The census is repeated and must equal the closure and the
   manifest's runtime members; then one identity-only `erased_runs` receipt per run (fingerprint from the
   run's own `run_requests` row, `session_digest` of its conversation, original `created_at`). The receipt
   commits with the retirement, so the S5 lookups answer `RunErased` from then on.
3. `purge_run_payloads(uow, closure)`: only after that COMMIT (`retiring` or `erased`), and only when every
   run of the closure has its receipt and the receipts are exactly the manifest's runtime members. It deletes
   runtime's payload rows: `message_tool_calls`, `messages`, `run_segments`, then the `runs` row (input,
   result, principal and scope JSON). It never deletes `run_requests` (a request is permanent; erased-key
   replay joins it to the receipt) or `erased_runs`, and it touches no other custodian's table. A replay
   deletes nothing more and verifies absence again.

Out of scope here: the coordinator (S8), physical blobs (S9), and the other custodians' rows that name these
runs (`outbox_events` payloads: events; `history_projections`: context; `operations`, `artifacts`,
`artifact_write_intents`: dispatch; `reservations`: budget). They find the runs through the receipts'
`workspace_id`, since the `runs` row and its origin are gone after step 3. no forensic zeroing.

Pattern from hermes-agent@0a374d16 hermes_cli/profiles.py:delete_profile (L1779-1869: stop every writer
first, `mark_named_profile_deleted` tombstone before `_rmtree_with_retry`, so a stale writer cannot relist
the name) and hermes_constants.py:mark_named_profile_deleted (L360-363); reference-app@bc909070
backend/app/tasks/agent_recovery_tasks.py (L225-302: recheck the claimed row under its lock in the
transaction that changes it, refuse unknown outcomes rather than retry them), with changes: the tombstone is
a durable, scoped identity receipt committed with the retirement barrier, the busy check refuses instead of
stopping work, and the purge is one database transaction that rolls back whole.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from sqlalchemy import delete, false, func, or_, select, true
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentogami.contracts import TERMINAL_RUN_STATUSES, GuardViolation, Scope
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.policy import erasure as erasure_policy
from agentogami.kernel.runtime.workspace_lifecycle import ManifestMember, _RetirementPermit
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope
from agentogami.kernel.state.session_digest import session_digest

# A run OUTSIDE this workspace that shares a conversation, a run tree or a
# fresh-continuation link with one of its runs. The one decision point for every custodian is
# `kernel/policy/erasure.py:SHARED_REFERENCE_POLICY` (S6.2: dispatch and policy cannot import runtime):
# "keep_shared" (accepted; the default) erases this workspace's exclusive runs and keeps and lists the shared
# ones; any other value refuses complete erasure and lists them. a related run whose origin was never
# recorded (NULL: legacy) can never be attributed; it is always kept and listed as residue, whatever the switch.

MAX_RUNS = 10_000  # the manifest's NET-NEW member bound (workspace_lifecycle.ErasureManifest)
_TERMINAL = tuple(sorted(status.value for status in TERMINAL_RUN_STATUSES))
# The same unresolved set as hosts/workspace_binding.py:require_quiescent.
_UNRESOLVED_OPERATIONS = ("awaiting_approval", "admitted", "unknown")
_IDENTITY_DOMAIN = b"agentogami/erasure/runtime/run/v1\x00"
_PROVENANCE_DOMAIN = b"agentogami/erasure/runtime/run-provenance/v1\x00"
_SUBJECT_DOMAIN = b"agentogami/erasure/runtime/principal-subject/v1\x00"
# Every receipt column the port derives (all but `created_at`, the receipt's own time).
_RECEIPT_FIELDS = (
    "client_id", "tenant_id", "run_id", "workspace_id", "workspace_owner_subject_id", "root_run_id",
    "parent_run_id", "principal_kind", "principal_subject_digest", "session_digest", "status", "mode",
    "generation", "spec_hash", "request_fingerprint", "provenance_digest", "run_created_at")


class RunErasureRefused(GuardViolation):
    """Complete erasure of the workspace's runs is refused; nothing was written. Each tuple holds sorted run
    ids: `busy` (unfinished or uncertain work), `residue` (custody unproved: an unverifiable request, a
    half-recorded origin or an unknown linked run; a plain NULL origin is listed) and
    `shared` (another workspace's runs linked to this one)."""

    def __init__(self, *, busy=(), residue=(), shared=()) -> None:
        super().__init__("workspace runs cannot be erased completely")
        self.busy, self.residue, self.shared = tuple(busy), tuple(residue), tuple(shared)


def _workspace(raw) -> WorkspaceAttribution:
    if not isinstance(raw, WorkspaceAttribution):
        raise GuardViolation("run erasure requires a verified workspace attribution")
    workspace = WorkspaceAttribution.model_validate(raw.model_dump())  # model_copy updates are unchecked
    if workspace.kind != "user":
        raise GuardViolation("run erasure requires the workspace's human owner")
    return workspace


@dataclass(frozen=True)
class RunClosure:
    """The frozen input of the receipt and purge steps: one exact workspace (client, tenant, workspace id and
    its human owner) and the sorted ids of every run attributed to it by its immutable origin."""

    workspace: WorkspaceAttribution
    run_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspace", _workspace(self.workspace))
        ids = tuple(self.run_ids)
        if any(not isinstance(run_id, str) or not run_id for run_id in ids) or len(set(ids)) != len(ids):
            raise GuardViolation("run erasure closure ids are invalid")
        if len(ids) > MAX_RUNS:
            raise GuardViolation("run erasure closure exceeds the manifest bound")
        object.__setattr__(self, "run_ids", tuple(sorted(ids)))


@dataclass(frozen=True)
class RunCensus:
    closure: RunClosure
    members: tuple[ManifestMember, ...]
    shared: tuple[str, ...] = ()  # listed, never erased; empty unless the policy keeps shared references
    residue: tuple[str, ...] = ()  # Legacy NULL-origin related runs, listed, never erased
    _receipts: tuple[dict, ...] = field(default=(), repr=False, compare=False)

    @property
    def complete(self) -> bool:
        """False when anything related stays behind (shared or legacy): never claim complete erasure then."""
        return not self.shared and not self.residue


@dataclass(frozen=True)
class RunPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    runs: int
    run_segments: int
    messages: int
    message_tool_calls: int


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _member(receipt: dict) -> ManifestMember:
    return ManifestMember(custodian="runtime", kind="run",
        identity_digest=_sha(_IDENTITY_DOMAIN, [receipt["client_id"], receipt["tenant_id"], receipt["run_id"]]),
        provenance_digest=receipt["provenance_digest"])


def _check_scope(uow, workspace) -> Scope:
    scope = uow.scope
    if (scope.client_id, scope.tenant_id) != (workspace.client_id, workspace.tenant_id):
        raise GuardViolation("run erasure scope differs from the workspace")
    return scope


def shared_reference_decision(shared: tuple[str, ...]) -> tuple[str, ...]:
    """Apply the shared-reference policy to the shared runs found: refuse (default) or keep and list them."""
    if not shared:
        return ()
    if erasure_policy.keeps_shared():
        return shared
    raise RunErasureRefused(shared=shared)


async def run_census(uow, workspace) -> RunCensus:
    """Plain scoped reads only. Raises `RunErasureRefused` (nothing written) or returns the frozen closure."""
    workspace = _workspace(workspace)
    scope = _check_scope(uow, workspace)
    runs, requests, events = tables.runs, tables.run_requests, tables.outbox_events
    rows = (await uow.session.execute(select(
        runs.c.client_id, runs.c.tenant_id, runs.c.run_id, runs.c.session_id, runs.c.root_run_id,
        runs.c.parent_run_id, runs.c.status, runs.c.mode, runs.c.generation, runs.c.spec_hash, runs.c.lease_owner,
        runs.c.created_at, runs.c.workspace_id, runs.c.workspace_owner_subject_id,
        runs.c.principal["kind"].astext.label("principal_kind"),
        runs.c.principal["subject_id"].astext.label("principal_subject_id"),
    ).where(*in_scope(runs, scope), runs.c.workspace_id == workspace.workspace_id)
        .order_by(runs.c.run_id))).mappings().all()
    if len(rows) > MAX_RUNS:
        raise GuardViolation("workspace runs exceed the manifest bound")
    if any(row["workspace_owner_subject_id"] != workspace.subject_id for row in rows):
        raise GuardViolation("workspace run origin owner differs")
    ids = [row["run_id"] for row in rows]
    busy = {row["run_id"] for row in rows if row["status"] not in _TERMINAL or row["lease_owner"] is not None}
    residue: set[str] = set()
    if ids:
        ops, approvals, reservations = tables.operations, tables.approvals, tables.reservations
        busy.update((await uow.session.execute(select(ops.c.run_id).where(*in_scope(ops, scope),
            ops.c.run_id.in_(ids), ops.c.status.in_(_UNRESOLVED_OPERATIONS)))).scalars())
        busy.update((await uow.session.execute(select(approvals.c.run_id).where(*in_scope(approvals, scope),
            approvals.c.run_id.in_(ids), approvals.c.status == "pending"))).scalars())
        busy.update((await uow.session.execute(select(reservations.c.run_id).where(
            *in_scope(reservations, scope), reservations.c.run_id.in_(ids), reservations.c.status == "held"))).scalars())
    # The original reservation: exactly one `run_requests` row of the run's own subject (lifecycle._reserve).
    fingerprints: dict[str, list[tuple[str, str]]] = {}
    for row in (await uow.session.execute(select(requests.c.run_id, requests.c.subject_id, requests.c.fingerprint)
            .where(*in_scope(requests, scope), requests.c.run_id.in_(ids)))).all() if ids else ():
        fingerprints.setdefault(row.run_id, []).append((row.subject_id, row.fingerprint))
    receipts = []
    for row in rows:
        stored = fingerprints.get(row["run_id"], [])
        if len(stored) != 1 or stored[0][0] != row["principal_subject_id"] or row["principal_kind"] not in (
                "user", "service", "trigger"):
            residue.add(row["run_id"])
            continue
        receipt = {name: row[name] for name in (
            "client_id", "tenant_id", "run_id", "workspace_id", "workspace_owner_subject_id", "root_run_id",
            "parent_run_id", "principal_kind", "status", "mode", "generation", "spec_hash")}
        receipt.update(
            principal_subject_digest=_sha(_SUBJECT_DOMAIN, [row["client_id"], row["tenant_id"],
                row["principal_kind"], row["principal_subject_id"]]),
            session_digest=session_digest(scope, row["session_id"]),
            request_fingerprint=stored[0][1], run_created_at=row["created_at"])
        receipt["provenance_digest"] = _sha(_PROVENANCE_DOMAIN, [
            _stamp(receipt[name]) if name == "run_created_at" else receipt[name]
            for name in _RECEIPT_FIELDS if name != "provenance_digest"])
        receipts.append(receipt)

    # Related runs outside the closure: the same conversations (and the workspace's own session names), the
    # same run trees, and fresh-continuation links either way. Another origin is shared; a NULL origin is
    # legacy residue: kept and listed, never refused for. A related run that is not finished (or holds a
    # lease) is busy either way: its history or tree would lose runs underneath it.
    sessions = {row["session_id"] for row in rows} | {f"brain:{workspace.workspace_id}", f"agent:{workspace.workspace_id}"}
    links = {row["root_run_id"] for row in rows} | {row["parent_run_id"] for row in rows if row["parent_run_id"]}
    outside = runs.c.run_id.not_in(ids) if ids else true()
    related_columns = (runs.c.run_id, runs.c.workspace_id, runs.c.workspace_owner_subject_id, runs.c.status,
                       runs.c.lease_owner)
    related_rows = (await uow.session.execute(select(*related_columns).where(
        *in_scope(runs, scope), outside, or_(runs.c.session_id.in_(sorted(sessions)),
        runs.c.root_run_id.in_(sorted(links)), runs.c.run_id.in_(sorted(links)))))).all()
    related = {row.run_id: (row.workspace_id, row.workspace_owner_subject_id) for row in related_rows}
    admitted = events.c.type == "run.admitted"
    fresh_from = events.c.payload["fresh_from"].astext
    linked = set((await uow.session.execute(select(events.c.run_id).where(*in_scope(events, scope), admitted,
        events.c.run_id.not_in(ids) if ids else true(),
        or_(events.c.payload["workspace"]["workspace_id"].astext == workspace.workspace_id,
            fresh_from.in_(ids) if ids else false())))).scalars())
    if ids:
        linked.update(source for source in (await uow.session.execute(select(fresh_from).where(
            *in_scope(events, scope), admitted, events.c.run_id.in_(ids), fresh_from.isnot(None)))).scalars()
            if source not in ids)
    missing = sorted(linked - set(related))
    if missing:
        found = (await uow.session.execute(select(*related_columns).where(
            *in_scope(runs, scope), runs.c.run_id.in_(missing)))).all()
        related_rows = [*related_rows, *found]
        related.update({row.run_id: (row.workspace_id, row.workspace_owner_subject_id) for row in found})
        erased = tables.erased_runs
        already = set((await uow.session.execute(select(erased.c.run_id).where(
            *in_scope(erased, scope), erased.c.run_id.in_(missing)))).scalars())
        residue.update(run_id for run_id in missing if run_id not in related and run_id not in already)
    busy.update(row.run_id for row in related_rows if row.status not in _TERMINAL or row.lease_owner is not None)
    shared, legacy = set(), set()
    for run_id, origin in related.items():
        if origin == (None, None):
            legacy.add(run_id)  # Never attributable; kept and listed
        elif None in origin:
            residue.add(run_id)  # half-recorded origin: corrupt custody, refuse
        else:
            shared.add(run_id)  # an exact origin of this workspace would be in the closure already
    if busy or residue:
        raise RunErasureRefused(busy=sorted(busy), residue=sorted(residue), shared=sorted(shared))
    listed = shared_reference_decision(tuple(sorted(shared)))
    receipts = tuple(receipts)
    return RunCensus(closure=RunClosure(workspace=workspace, run_ids=tuple(ids)),
                     members=tuple(_member(receipt) for receipt in receipts), shared=listed,
                     residue=tuple(sorted(legacy)), _receipts=receipts)


def _manifest_members(row) -> set[ManifestMember]:
    document = row["manifest"] or {}
    return {ManifestMember.model_validate(member) for member in document.get("members", ())
            if member.get("custodian") == "runtime"}


async def _lifecycle(uow, workspace, states):
    table = tables.workspace_lifecycle
    row = (await uow.session.execute(select(table).where(table.c.client_id == workspace.client_id,
        table.c.tenant_id == workspace.tenant_id, table.c.workspace_id == workspace.workspace_id))).mappings().first()
    if row is None or row["owner_subject_id"] != workspace.subject_id or row["contract_version"] != 1:
        raise GuardViolation("workspace retirement ownership is unavailable")
    if row["state"] not in states:
        raise GuardViolation("workspace retirement is not published")
    return row


async def _stored_receipts(uow, scope, workspace) -> dict[str, dict]:
    erased = tables.erased_runs
    rows = (await uow.session.execute(select(*(erased.c[name] for name in _RECEIPT_FIELDS)).where(
        *in_scope(erased, scope), erased.c.workspace_id == workspace.workspace_id))).mappings().all()
    return {row["run_id"]: dict(row) for row in rows}


async def write_run_receipts(permit, closure: RunClosure) -> tuple[ManifestMember, ...]:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT: the identity receipts.

    The census runs again under the barrier and must give exactly this closure (runs already purged by an
    earlier committed retirement keep their receipts) and the manifest's runtime members. Replays compare."""
    if (not isinstance(permit, _RetirementPermit)
            or getattr(permit.uow, "_workspace_retirement_permit", None) is not permit
            or permit.uow.session.get_transaction() is not permit.transaction):
        raise GuardViolation("workspace retirement permit is unavailable")
    if not isinstance(closure, RunClosure) or closure.workspace != permit.workspace:
        raise GuardViolation("run erasure closure differs from the retirement")
    uow, workspace = permit.uow, closure.workspace
    scope = _check_scope(uow, workspace)
    row = await _lifecycle(uow, workspace, ("retiring",))
    census = await run_census(uow, workspace)
    stored = await _stored_receipts(uow, scope, workspace)
    expected = {receipt["run_id"]: receipt for receipt in census._receipts}
    gone = {run_id: receipt for run_id, receipt in stored.items() if run_id not in expected}
    if set(expected) | set(gone) != set(closure.run_ids):
        raise GuardViolation("run erasure closure differs from the census")
    members = {_member(receipt) for receipt in (*expected.values(), *gone.values())}
    if members != _manifest_members(row):
        raise GuardViolation("run erasure closure differs from the frozen manifest")
    erased = tables.erased_runs
    for run_id in closure.run_ids:
        if run_id in gone:
            continue
        receipt = expected[run_id]
        await uow.session.execute(pg_insert(erased).values(**receipt).on_conflict_do_nothing(
            constraint="pk_erased_runs"))
    for run_id, receipt in expected.items():
        if (stored.get(run_id) or receipt) != receipt:
            raise GuardViolation("stored run erasure receipt differs")
    return tuple(sorted(members, key=lambda member: member.identity_digest))


async def purge_run_payloads(uow, closure: RunClosure) -> RunPurge:
    """After the retirement COMMIT: delete runtime's payload rows of the closure's runs in the caller's unit.

    Refuses (deleting nothing) unless the lifecycle is `retiring`/`erased`, every closure run has its receipt,
    the workspace has no other receipt and the receipts are exactly the manifest's runtime members."""
    if not isinstance(closure, RunClosure):
        raise GuardViolation("run erasure closure is invalid")
    if (getattr(uow, "_workspace_retirement_permit", None) is not None
            or getattr(uow, "_workspace_binding", None) is not None):
        # No payload purge before the retirement COMMIT; its own transaction would see its own receipts.
        raise GuardViolation("run erasure purge must follow the retirement commit")
    workspace = closure.workspace
    scope = _check_scope(uow, workspace)
    row = await _lifecycle(uow, workspace, ("retiring", "erased"))
    stored = await _stored_receipts(uow, scope, workspace)
    if set(stored) != set(closure.run_ids):
        raise GuardViolation("run erasure receipt is missing or differs from the closure")
    if {_member(receipt) for receipt in stored.values()} != _manifest_members(row):
        raise GuardViolation("run erasure receipts differ from the frozen manifest")
    ids = list(closure.run_ids)
    counts = dict.fromkeys(("runs", "run_segments", "messages", "message_tool_calls"), 0)
    if not ids:
        return RunPurge(**counts)
    runs = tables.runs
    # Lock order: runs (sorted) before their child rows; no lifecycle, budget or event-sequence lock.
    live = (await uow.session.execute(select(runs.c.run_id, runs.c.workspace_id, runs.c.workspace_owner_subject_id,
        runs.c.status, runs.c.generation, runs.c.root_run_id, runs.c.parent_run_id, runs.c.mode, runs.c.spec_hash,
        runs.c.lease_owner).where(*in_scope(runs, scope), runs.c.run_id.in_(ids))
        .order_by(runs.c.run_id).with_for_update())).mappings().all()
    for current in live:
        receipt = stored[current["run_id"]]
        if ((current["workspace_id"], current["workspace_owner_subject_id"])
                != (workspace.workspace_id, workspace.subject_id) or current["lease_owner"] is not None
                or any(current[name] != receipt[name] for name in (
                    "status", "generation", "root_run_id", "parent_run_id", "mode", "spec_hash"))):
            raise GuardViolation("run changed after its erasure receipt")
    for name in ("message_tool_calls", "messages", "run_segments"):
        table = tables.metadata.tables[name]
        counts[name] = (await uow.session.execute(delete(table).where(
            *in_scope(table, scope), table.c.run_id.in_(ids)))).rowcount
    counts["runs"] = (await uow.session.execute(delete(runs).where(*in_scope(runs, scope), runs.c.run_id.in_(ids),
        runs.c.workspace_id == workspace.workspace_id,
        runs.c.workspace_owner_subject_id == workspace.subject_id))).rowcount
    for name in counts:
        table = tables.metadata.tables[name]
        left = await uow.session.scalar(select(func.count()).select_from(table).where(
            *in_scope(table, scope), table.c.run_id.in_(ids)))
        if left:
            raise GuardViolation("run erasure left payload rows")
    return RunPurge(**counts)


__all__ = ["MAX_RUNS", "RunCensus", "RunClosure", "RunErasureRefused", "RunPurge",
           "purge_run_payloads", "run_census", "shared_reference_decision", "write_run_receipts"]

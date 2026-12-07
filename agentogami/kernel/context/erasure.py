"""item 10 S6.3: the context custodian's deletion port (S6.1/S6.2 pattern).

Context writes `history_projections`: a compaction summary of a conversation's earlier turns (the summary text
is the owner's content) with the run, segment and session that produced it. A workspace's rows are those of its
runs, found the way every custodian finds them (S6.1 C2): the immutable 0027 origin while the `runs` rows
exist, and the `erased_runs` receipts (by `workspace_id`) once the runtime purge removed them
(`kernel/policy/erasure.py:workspace_runs`).

Rows in one of the workspace's live conversations that a run OUTSIDE the workspace produced are not erased:
another workspace's run is a shared reference (switch `SHARED_REFERENCE_POLICY`; any value but
keep_shared refuses), a run of NULL origin or none is legacy residue, kept and listed.

Three private steps for one workspace, called by the retirement coordinator (S8), never by a route:

1. `context_census(uow, workspace)`: plain scoped reads under the retirement barrier. A row of the workspace's
   runs under another subject is corrupt custody and refuses. One `run` member per erased projection.
2. `check_context_manifest(uow, census)`: in the canonical binding-owned retirement transaction, after
   `publish_retirement` and before its COMMIT; the frozen manifest is the receipt. Writes nothing.
3. `purge_context_rows(uow, workspace)`: only after that COMMIT; every row found must be a frozen member;
   deletes and verifies absence. A replay deletes nothing more. Context writes no blobs.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import delete, false, func, select, true

from agentogami.contracts import GuardViolation
from agentogami.kernel.policy.erasure import (
    CustodyRefused, erasure_scope, erasure_workspace, keeps_shared, refuse_inside_retirement, retired_lifecycle,
    workspace_runs,
)
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

MAX_MEMBERS = 10_000
_IDENTITY_DOMAIN = b"agentogami/erasure/context/projection/v1\x00"
_PROVENANCE_DOMAIN = b"agentogami/erasure/context/projection-provenance/v1\x00"


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class ContextCensus:
    workspace: object
    projection_ids: tuple[str, ...]
    members: tuple[dict, ...]
    shared: tuple[str, ...] = ()  # projections of another workspace's run, kept and listed
    unattributed: tuple[str, ...] = ()  # Projections of runs with no recorded origin, kept and listed
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        return not self.shared and not self.unattributed


@dataclass(frozen=True)
class ContextPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    history_projections: int


@dataclass
class _Rows:
    erased: dict  # projection_id -> row
    shared: set
    unattributed: set
    corrupt: set

    def members(self, scope) -> set[tuple[str, str, str]]:
        return {("run", _sha(_IDENTITY_DOMAIN, [scope.client_id, scope.tenant_id, projection_id]),
                 _sha(_PROVENANCE_DOMAIN, [projection_id, row["run_id"], row["segment_id"], row["generation"],
                                           row["source_hash"], row["session_id"]]))
                for projection_id, row in self.erased.items()}


async def _context_rows(uow, scope, workspace) -> _Rows:
    run_ids, sessions, _ = await workspace_runs(uow, scope, workspace)
    table, runs = tables.history_projections, tables.runs
    columns = [table.c[name] for name in ("projection_id", "subject_id", "session_id", "run_id", "segment_id",
                                          "generation", "source_hash")]
    rows = _Rows({}, set(), set(), set())
    found = (await uow.session.execute(select(*columns).where(*in_scope(table, scope),
        table.c.run_id.in_(sorted(run_ids)) if run_ids else false()))).mappings().all()
    for row in found:
        if row["subject_id"] != workspace.subject_id:
            rows.corrupt.add(row["projection_id"])
        rows.erased[row["projection_id"]] = dict(row)
    beside = (await uow.session.execute(select(*columns).where(*in_scope(table, scope),
        table.c.session_id.in_(sorted(sessions)),
        table.c.run_id.not_in(sorted(run_ids)) if run_ids else true()))).mappings().all()
    origin = {}
    named = sorted({row["run_id"] for row in beside})
    if named:
        origin = {row.run_id: row.workspace_id for row in (await uow.session.execute(select(
            runs.c.run_id, runs.c.workspace_id).where(*in_scope(runs, scope), runs.c.run_id.in_(named)))).all()}
    for row in beside:
        (rows.shared if origin.get(row["run_id"]) is not None else rows.unattributed).add(row["projection_id"])
    return rows


async def context_census(uow, workspace) -> ContextCensus:
    """Plain scoped reads only. Raises `CustodyRefused` (nothing written) or returns the rows to erase."""
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    rows = await _context_rows(uow, scope, workspace)
    shared = sorted(rows.shared)
    if rows.corrupt or (shared and not keeps_shared()):
        raise CustodyRefused("context", residue=sorted(rows.corrupt), shared=shared)
    members = rows.members(scope)
    if len(members) > MAX_MEMBERS:
        raise GuardViolation("workspace context rows exceed the manifest bound")
    return ContextCensus(
        workspace=workspace, projection_ids=tuple(sorted(rows.erased)),
        members=tuple({"custodian": "context", "kind": kind, "identity_digest": identity,
                       "provenance_digest": provenance}
                      for kind, identity, provenance in sorted(members, key=lambda item: item[1])),
        shared=tuple(shared), unattributed=tuple(sorted(rows.unattributed)),
        counts={"history_projections": len(rows.erased)})


def _frozen(row) -> set[tuple[str, str, str]]:
    document = row["manifest"] or {}
    return {(member["kind"], member["identity_digest"], member["provenance_digest"])
            for member in document.get("members", ()) if member.get("custodian") == "context"}


async def check_context_manifest(uow, census: ContextCensus) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT. Writes nothing."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, ContextCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = erasure_workspace(census.workspace)
    row = await retired_lifecycle(uow, workspace, ("retiring",))
    again = await context_census(uow, workspace)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != _frozen(row):
        raise GuardViolation("context erasure census differs from the frozen manifest")


async def purge_context_rows(uow, workspace) -> ContextPurge:
    """After the retirement COMMIT: delete the workspace's history projections in the caller's unit."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    row = await retired_lifecycle(uow, workspace)
    rows = await _context_rows(uow, scope, workspace)
    if rows.corrupt or (rows.shared and not keeps_shared()):
        raise GuardViolation("workspace context rows changed after the retirement")
    if not rows.members(scope) <= _frozen(row):
        raise GuardViolation("workspace context rows differ from the frozen manifest")
    ids = sorted(rows.erased)
    table = tables.history_projections
    deleted = 0
    if ids:
        deleted = (await uow.session.execute(delete(table).where(
            *in_scope(table, scope), table.c.projection_id.in_(ids)))).rowcount
        if await uow.session.scalar(select(func.count()).select_from(table).where(
                *in_scope(table, scope), table.c.projection_id.in_(ids))):
            raise GuardViolation("workspace context erasure left rows")
    return ContextPurge(history_projections=deleted)


__all__ = ["ContextCensus", "ContextPurge", "check_context_manifest", "context_census", "purge_context_rows"]

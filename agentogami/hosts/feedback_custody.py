"""05.55 / S6, the feedback custodian: erasing a workspace erases its feedback rows.

The same three private steps as dispatch's (`kernel/dispatch/erasure.py`), called by the retirement coordinator (S8), never by
a route. The coordinator is not built yet; this module has no caller until it is.

1. `feedback_census(uow, workspace)`: plain scoped reads under the retirement barrier. A feedback row is the workspace's when
   it names it by its 0027 origin pair (`workspace_id` and its owner, copied from the run when it was written) or when its run
   is one of the workspace's, live or already erased (`workspace_runs`: the runtime's `erased_runs` receipts find the runs
   after their rows are gone, S6.1 carry C2). It refuses (`CustodyRefused`, nothing written) what custody cannot prove: a row
   of a workspace run whose origin is NULL or names another workspace or owner is residue (NULL is never proof). It returns
   the manifest members, each `{custodian: "quality", kind: "feedback", identity_digest, provenance_digest}`, domain
   separated and computed from the row's own identity, for the coordinator to freeze.
2. `check_feedback_manifest(uow, census)`: in the retirement transaction, after `publish_retirement` and before its COMMIT,
   the census again; it must equal the census given and the frozen manifest's `quality`/`feedback` members. Writes nothing.
3. `purge_feedback_rows(uow, workspace)`: only after that COMMIT (`retiring` or `erased`): every row found must be a frozen
   member; then it deletes them (`feedback_rows.erase_rows`, the one DELETE; the writer map keeps it in the quality package)
   and verifies absence. A replay deletes nothing more. Run it before the runtime purge and before quality's own payload
   purge (`QualityHostStore.purge_payloads`), which keeps the workspace root as its creation fence.

**There is no receipt table.** Dispatch keeps none either: the frozen manifest is the receipt, and a late feedback write for
an erased run is refused earlier, by the runtime's `erased_runs` receipt (`Runtime.result` is a 404 for it).

**What it does not erase.** A customer chat of a delivered agent has no workspace (origin NULL, its run is not a workspace's),
so a workspace's retirement leaves it: it belongs to the deployment and goes with the deployment. A review of such an item
that a workspace's draft or case cites keeps its `draft_id`/`case_ref` as plain ids after that workspace is erased.

**The two root edits it needed, made:** `ManifestMember.kind` gained `'feedback'` (kernel/runtime/workspace_lifecycle.py; the
custodian name `'quality'` already existed), and `QualityHostStore.purge_payloads` refuses with a `GuardViolation`, deleting
nothing, while any feedback row of the workspace remains (and its replay answers "not done" for one), so a root purge never
reports success past this custodian. It never deletes feedback itself: rows outside the frozen manifest are not erased there.

Pattern from `kernel/dispatch/erasure.py` (census, frozen manifest check, purge after COMMIT) and hermes-agent@0a374d16
hermes_cli/profiles.py:delete_profile (L1779-1869: settle the identity as its own step), with changes: one table, no blobs, no
shared references (a feedback row names one run).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from agentogami.capabilities.quality import feedback_rows as rows
from agentogami.contracts import GuardViolation
from agentogami.kernel.policy.erasure import (
    CustodyRefused, erasure_scope, erasure_workspace, refuse_inside_retirement, retired_lifecycle, workspace_runs,
)

__all__ = ["CUSTODIAN", "FeedbackCensus", "FeedbackPurge", "KIND", "check_feedback_manifest", "feedback_census",
           "purge_feedback_rows"]

CUSTODIAN = "quality"
KIND = "feedback"
MAX_MEMBERS = 10_000  # the manifest's NET-NEW member bound (workspace_lifecycle.ErasureManifest)
_IDENTITY = b"agentogami/erasure/quality/feedback/v1\x00"
_PROVENANCE = b"agentogami/erasure/quality/feedback-provenance/v1\x00"


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _plain(value):
    return value.astimezone(timezone.utc).isoformat() if isinstance(value, datetime) else value


@dataclass(frozen=True)
class FeedbackCensus:
    workspace: object
    members: tuple[dict, ...]
    counts: dict = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class FeedbackPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    feedback: int
    settings: int = 0   # The workspace's own feedback switch


def _member(scope, row) -> tuple[str, str, str]:
    return (KIND, _sha(_IDENTITY, [scope.client_id, scope.tenant_id, row["feedback_id"]]),
            _sha(_PROVENANCE, [_plain(row[name]) for name in (
                "workspace_id", "workspace_owner_subject_id", "run_id", "spec_hash", "subject_id", "giver_kind", "rating",
                "state", "created_at")]))


async def _rows(uow, scope, workspace):
    run_ids, _, _ = await workspace_runs(uow, scope, workspace)
    found = await rows.custody_rows(uow.session, scope.client_id, scope.tenant_id, workspace.workspace_id, run_ids)
    mine, residue = {}, set()
    for key, row in found.items():
        origin = (row["workspace_id"], row["workspace_owner_subject_id"])
        if origin == (workspace.workspace_id, workspace.subject_id):
            mine[key] = row
        elif row["workspace_id"] == workspace.workspace_id:
            raise GuardViolation("workspace feedback origin owner differs")
        else:
            residue.add(key)  # a workspace run's feedback whose origin is NULL or another workspace's: custody unproved
    return mine, residue


def _members(scope, mine) -> set[tuple[str, str, str]]:
    return {_member(scope, row) for row in mine.values()}


def _dicts(found) -> tuple[dict, ...]:
    return tuple({"custodian": CUSTODIAN, "kind": kind, "identity_digest": identity, "provenance_digest": provenance}
                 for kind, identity, provenance in sorted(found, key=lambda item: item[1]))


async def feedback_census(uow, workspace) -> FeedbackCensus:
    """Plain scoped reads only. Raises `CustodyRefused` (nothing written) or returns the members to freeze."""
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    mine, residue = await _rows(uow, scope, workspace)
    if residue:
        raise CustodyRefused("feedback", residue=sorted(residue))
    members = _members(scope, mine)
    if len(members) > MAX_MEMBERS:
        raise GuardViolation("workspace feedback rows exceed the manifest bound")
    return FeedbackCensus(workspace=workspace, members=_dicts(members), counts={"feedback": len(mine)})


def _frozen(row) -> set[tuple[str, str, str]]:
    document = row["manifest"] or {}
    return {(member["kind"], member["identity_digest"], member["provenance_digest"])
            for member in document.get("members", ()) if member.get("custodian") == CUSTODIAN and member.get("kind") == KIND}


async def check_feedback_manifest(uow, census: FeedbackCensus) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT (dispatch's rule, same permit)."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, FeedbackCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = erasure_workspace(census.workspace)
    row = await retired_lifecycle(uow, workspace, ("retiring",))
    again = await feedback_census(uow, workspace)
    frozen = _frozen(row)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != frozen:
        raise GuardViolation("feedback erasure census differs from the frozen manifest")


async def purge_feedback_rows(uow, workspace) -> FeedbackPurge:
    """After the retirement COMMIT: delete the workspace's feedback rows in the caller's unit; see the module docstring."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    row = await retired_lifecycle(uow, workspace)
    mine, residue = await _rows(uow, scope, workspace)
    if residue:
        raise GuardViolation("workspace feedback rows changed after the retirement")
    if not _members(scope, mine) <= _frozen(row):
        raise GuardViolation("workspace feedback rows differ from the frozen manifest")
    deleted = await rows.erase_rows(uow.session, scope.client_id, scope.tenant_id, mine)
    settings = await rows.erase_workspace_setting(uow.session, scope.client_id, scope.tenant_id, workspace.workspace_id)
    left, left_residue = await _rows(uow, scope, workspace)
    if left or left_residue:
        raise GuardViolation("workspace feedback erasure left rows")
    return FeedbackPurge(feedback=deleted, settings=settings)

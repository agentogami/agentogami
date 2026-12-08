"""item 10 S6.2: policy's custodian deletion port (approvals and session grants) and the one shared-reference
decision every custodian applies (S6.1 `kernel/runtime/run_erasure.py`).

Policy writes `approvals` and `session_grants` (writers.py). A workspace's approvals are those of its runs, and
its grants are those its approvals issued (`session_grants.approval_id`). The runs are found the way every
custodian finds them (S6.1 carry C2): the immutable 0027 origin while the `runs` rows exist, and the runtime
`erased_runs` receipts (by `workspace_id`) once the runtime purge has removed them. Two private steps, called
by the retirement coordinator (S8), never by a route:

1. `policy_census(uow, workspace)`: plain scoped reads under the retirement barrier. It refuses busy authority
   (a pending approval, a live grant on one of the workspace's conversations: never cancels or ends work
   for the owner) and, by the shared-reference switch, lists or refuses an ended grant on the
   workspace's conversation that no approval of its runs issued (it belongs to an approval from outside). Policy has no manifest member (the manifest's custodians name none): its rows are fully determined
   by the runtime receipts committed with the retirement, which are themselves the frozen runtime members.
2. `purge_policy_rows(uow, workspace)`: only after the retirement COMMIT (`retiring`/`erased`): deletes the
   grants, then the approvals (before dispatch deletes their operations: `fk_approvals_op_id_operations`),
   verifies absence; a replay deletes nothing more.

`SHARED_REFERENCE_POLICY` is the single decision point for every custodian (runtime, dispatch, policy). It lives
here, in the lowest of the three layers, because dispatch and runtime may import policy but not each other.

Pattern from hermes-agent@0a374d16 hermes_cli/profiles.py:delete_profile (L1779-1869: writers stopped first,
`_purge_identity` settles the durable identity as its own delete step, L1817, before `_rmtree_with_retry`;
hermes_cli/profiles.py:_purge_identity L1470-1476 reports an unsettled identity rather than success) (L225-302: recheck in the transaction that changes
the rows; unknown outcomes refused, never retried), with changes: a durable scoped census refuses instead of
stopping work, and the purge is one database transaction that rolls back whole.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from sqlalchemy import delete, func, or_, select

from agentogami.contracts import GuardViolation, NotFound, Scope
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

# A row OUTSIDE this workspace that shares a conversation, a run tree, a
# fresh link, a stored blob or an attachment with it is kept and listed to the owner; the workspace's exclusive
# rows are erased. "refuse" (any value but "keep_shared") is the fail-closed alternative: it refuses the whole
# erasure and lists them. This constant is the only switch. Legacy rows whose workspace origin was never
# recorded (NULL) are a different case: they are never attributable, so they are always kept and
# listed as RESIDUE, whatever this switch says, and an erasure that lists residue is never complete.
SHARED_REFERENCE_POLICY = "keep_shared"


def keeps_shared() -> bool:
    return SHARED_REFERENCE_POLICY == "keep_shared"  # any other value refuses (fail closed)


# The custodians whose deletion port exists, as manifest custodian names (policy has no
# manifest member; quality and world are purged by their own `purge_payloads` and world teardown), and the ones
# not built yet. While UNBUILT_CUSTODIANS is non-empty NO erasure may be reported complete, whatever the built
# censuses say: their rows survive every purge. All thirteen are built (budget after S7, in budget's layer, which
# policy does not import; credentials, vault and composer by ). A new custodian starts in UNBUILT and moves
# to BUILT here, and into the manifest literal (`workspace_lifecycle._Custodian`), in the same change.
# "memory" (a designed agent's try-out memory, `cap_memory`; `hosts/memory_erasure.py`) joins the required set, so the
# coverage digest changes: a manifest frozen before it cannot be mistaken for one that covers it.
BUILT_CUSTODIANS = ("budget", "composer", "context", "credentials", "dispatch", "events", "exec", "knowledge", "memory",
                    "runtime", "tasks", "triggers", "vault")
UNBUILT_CUSTODIANS: tuple[str, ...] = ()  # Credentials, vault and composer are built; a new one starts here


def required_custodians() -> tuple[str, ...]:
    """Every custodian a complete erasure needs, built or not (sorted, no repeats)."""
    return tuple(sorted({*BUILT_CUSTODIANS, *UNBUILT_CUSTODIANS}))


def coverage_digest() -> str:
    """The manifest's `coverage_digest`: derived from the REQUIRED set, so an unbuilt custodian is part of what
    the digest claims to cover and a manifest cannot claim a smaller coverage than the design needs."""
    body = json.dumps(list(required_custodians()), separators=(",", ":")).encode("ascii")
    return hashlib.sha256(b"agentogami/erasure/coverage/v1\x00" + body).hexdigest()


def erasure_complete(*censuses) -> bool:
    """The one completeness answer: every given census is complete AND no required custodian is unbuilt.

    A census without a `complete` attribute is not a census: that is False, never True."""
    return not UNBUILT_CUSTODIANS and all(getattr(census, "complete", False) is True for census in censuses)


class CustodyRefused(GuardViolation):
    """A custodian refuses complete erasure of the workspace; nothing was written. Each tuple holds sorted row
    ids of the custodian's own tables: `busy` (unfinished or live authority), `residue` (custody unproved) and
    `shared` (referenced from outside the workspace)."""

    def __init__(self, custodian: str, *, busy=(), residue=(), shared=(), reason: str | None = None) -> None:
        super().__init__(f"workspace {custodian} rows cannot be erased completely"
                         + ("" if reason is None else f": {reason}"))
        self.reason = reason
        self.custodian = custodian
        self.busy, self.residue, self.shared = tuple(busy), tuple(residue), tuple(shared)


def erasure_workspace(raw) -> WorkspaceAttribution:
    """The verified human workspace attribution an erasure step takes (model_copy updates are revalidated)."""
    if not isinstance(raw, WorkspaceAttribution):
        raise GuardViolation("workspace erasure requires a verified workspace attribution")
    workspace = WorkspaceAttribution.model_validate(raw.model_dump())
    if workspace.kind != "user":
        raise GuardViolation("workspace erasure requires the workspace's human owner")
    return workspace


def erasure_scope(uow, workspace: WorkspaceAttribution) -> Scope:
    scope = uow.scope
    if (scope.client_id, scope.tenant_id) != (workspace.client_id, workspace.tenant_id):
        raise GuardViolation("workspace erasure scope differs from the workspace")
    return scope


async def workspace_runs(uow, scope: Scope, workspace: WorkspaceAttribution):
    """The workspace's runs, live or erased: `(run ids, raw session ids of live runs, session digests of erased
    runs)`. Live runs by their exact 0027 origin; erased ones by their runtime receipt. Never NULL origin."""
    runs, erased = tables.runs, tables.erased_runs
    live = (await uow.session.execute(select(runs.c.run_id, runs.c.session_id, runs.c.workspace_owner_subject_id)
        .where(*in_scope(runs, scope), runs.c.workspace_id == workspace.workspace_id))).all()
    gone = (await uow.session.execute(select(erased.c.run_id, erased.c.session_digest,
        erased.c.workspace_owner_subject_id).where(*in_scope(erased, scope),
        erased.c.workspace_id == workspace.workspace_id))).all()
    if any(row.workspace_owner_subject_id != workspace.subject_id for row in (*live, *gone)):
        raise GuardViolation("workspace run origin owner differs")
    sessions = {row.session_id for row in live} | {f"brain:{workspace.workspace_id}", f"agent:{workspace.workspace_id}"}
    return ({row.run_id for row in live} | {row.run_id for row in gone}, sessions,
            {row.session_digest for row in gone})


async def retired_lifecycle(uow, workspace: WorkspaceAttribution, states=("retiring", "erased")):
    """The workspace's lifecycle row (exact owner, contract 1) in one of `states`; a plain read, no lock."""
    table = tables.workspace_lifecycle
    row = (await uow.session.execute(select(table).where(table.c.client_id == workspace.client_id,
        table.c.tenant_id == workspace.tenant_id, table.c.workspace_id == workspace.workspace_id))).mappings().first()
    if row is None or row["owner_subject_id"] != workspace.subject_id or row["contract_version"] != 1:
        raise GuardViolation("workspace retirement ownership is unavailable")
    if row["state"] not in states:
        raise GuardViolation("workspace retirement is not published")
    return row


async def inherited_origin(uow, source) -> WorkspaceAttribution | None:
    """The recorded workspace origin of `source = (run id, owner subject)`, or None. Never a guess.

    The run's two origin columns are read exactly (`workspace_publication.read_origin`). Once the runtime purge has
    deleted the `runs` row, the run's `erased_runs` receipt holds the same two facts (`workspace_id`,
    `workspace_owner_subject_id`) and answers instead (S7 review F1): the claim fences must keep refusing for a
    workspace whose runs are gone but whose schedules, tasks and operations still wait for their own purges
    (the runtime purge may come first). A run with neither row, an unrecorded origin or an origin of
    another human than `owner` gives None. A plain read that grants nothing:
    runtime uses it to stamp task and scheduled runs, and the claim fences below to ask whether the workspace a
    claim would belong to is still active."""
    from agentogami.kernel.policy.workspace_publication import read_origin
    if source is None:
        return None
    try:
        origin = await read_origin(uow, source[0])
    except NotFound:
        origin = await _receipt_origin(uow, source[0])
    if origin is None or origin.kind != "user" or origin.subject_id != source[1]:
        return None
    return origin


async def _receipt_origin(uow, run_id: str) -> WorkspaceAttribution | None:
    """The origin recorded in the run's erasure receipt, in the unit's client and tenant; None without one."""
    erased = tables.erased_runs
    row = (await uow.session.execute(select(erased.c.client_id, erased.c.tenant_id, erased.c.workspace_id,
        erased.c.workspace_owner_subject_id).where(*in_scope(erased, uow.scope), erased.c.run_id == run_id)
        )).mappings().first()
    if row is None:
        return None
    return WorkspaceAttribution(client_id=row["client_id"], tenant_id=row["tenant_id"],
        workspace_id=row["workspace_id"], subject_id=row["workspace_owner_subject_id"], kind="user")


async def fence_claim(uow, source) -> bool:
    """May a NEW claim (task start, trigger occurrence) be written for `source`'s workspace?

    False when the workspace the claim would belong to is retiring or erased: nothing may be inserted, because a
    late `pending` claim would be refused at admission and then wedge the triggers and tasks purges. True
    otherwise, and the workspace's publication is staged in this unit so a retirement that commits between this
    read and the claim's COMMIT refuses the claim at the final guard. No origin means no workspace to fence."""
    from agentogami.kernel.policy.workspace_publication import stage_publication
    origin = await inherited_origin(uow, source)
    if origin is None:
        return True
    table = tables.workspace_lifecycle
    state = (await uow.session.execute(select(table.c.state).where(
        table.c.client_id == origin.client_id, table.c.tenant_id == origin.tenant_id,
        table.c.workspace_id == origin.workspace_id))).scalar_one_or_none()
    if state is not None and state != "active":
        return False
    stage_publication(uow, [origin])
    return True


def refuse_inside_retirement(uow) -> None:
    """No payload purge before the retirement COMMIT (its own transaction would see its own receipts)."""
    if (getattr(uow, "_workspace_retirement_permit", None) is not None
            or getattr(uow, "_workspace_binding", None) is not None):
        raise GuardViolation("workspace erasure purge must follow the retirement commit")


@dataclass(frozen=True)
class PolicyCensus:
    workspace: WorkspaceAttribution
    approval_ids: tuple[str, ...]
    grant_ids: tuple[str, ...]
    shared: tuple[str, ...] = ()  # listed, never erased; empty unless the policy keeps shared references

    @property
    def complete(self) -> bool:
        return not self.shared


@dataclass(frozen=True)
class PolicyPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    approvals: int
    session_grants: int


async def _policy_rows(uow, scope, workspace):
    run_ids, sessions, _ = await workspace_runs(uow, scope, workspace)
    approvals, grants = tables.approvals, tables.session_grants
    owned = (await uow.session.execute(select(approvals.c.approval_id, approvals.c.status).where(
        *in_scope(approvals, scope), approvals.c.run_id.in_(sorted(run_ids))))).all() if run_ids else []
    approval_ids = {row.approval_id for row in owned}
    linked = or_(grants.c.session_id.in_(sorted(sessions)), *(
        (grants.c.approval_id.in_(sorted(approval_ids)),) if approval_ids else ()))
    held = (await uow.session.execute(select(grants.c.grant_id, grants.c.approval_id, grants.c.ended_at).where(
        *in_scope(grants, scope), linked))).all()
    busy = {row.approval_id for row in owned if row.status == "pending"}
    busy |= {row.grant_id for row in held if row.ended_at is None}
    # An ended grant on the workspace's conversation that no approval of its runs issued belongs to an approval
    # from outside the workspace: a shared reference, kept and listed, never erased.
    shared = {row.grant_id for row in held if row.approval_id not in approval_ids and row.ended_at is not None}
    grant_ids = {row.grant_id for row in held if row.approval_id in approval_ids}
    return approval_ids, grant_ids, busy, shared


async def policy_census(uow, workspace) -> PolicyCensus:
    """Plain scoped reads only. Raises `CustodyRefused` (nothing written) or returns the workspace's rows."""
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    approval_ids, grant_ids, busy, shared = await _policy_rows(uow, scope, workspace)
    if busy or (shared and not keeps_shared()):
        raise CustodyRefused("policy", busy=sorted(busy), shared=sorted(shared))
    return PolicyCensus(workspace=workspace, approval_ids=tuple(sorted(approval_ids)),
                        grant_ids=tuple(sorted(grant_ids)), shared=tuple(sorted(shared)))


async def purge_policy_rows(uow, workspace) -> PolicyPurge:
    """After the retirement COMMIT: delete the workspace's grants, then its approvals, in the caller's unit."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    await retired_lifecycle(uow, workspace)
    approval_ids, grant_ids, busy, shared = await _policy_rows(uow, scope, workspace)
    if busy or (shared and not keeps_shared()):
        raise GuardViolation("workspace policy rows changed after the retirement")
    grants = tables.session_grants
    approvals = tables.approvals
    counts = {"approvals": 0, "session_grants": 0}
    if grant_ids:
        counts["session_grants"] = (await uow.session.execute(delete(grants).where(
            *in_scope(grants, scope), grants.c.grant_id.in_(sorted(grant_ids)),
            grants.c.approval_id.in_(sorted(approval_ids)), grants.c.ended_at.isnot(None)))).rowcount
    if approval_ids:
        counts["approvals"] = (await uow.session.execute(delete(approvals).where(
            *in_scope(approvals, scope), approvals.c.approval_id.in_(sorted(approval_ids)),
            approvals.c.status != "pending"))).rowcount
    left = await _policy_rows(uow, scope, workspace)
    remaining = await uow.session.scalar(select(func.count()).select_from(grants).where(
        *in_scope(grants, scope), grants.c.grant_id.in_(sorted(grant_ids)))) if grant_ids else 0
    if left[0] or left[1] or remaining:
        raise GuardViolation("workspace policy erasure left rows")
    return PolicyPurge(**counts)


__all__ = ["BUILT_CUSTODIANS", "UNBUILT_CUSTODIANS", "SHARED_REFERENCE_POLICY", "CustodyRefused",
           "coverage_digest", "erasure_complete", "fence_claim", "inherited_origin", "required_custodians", "PolicyCensus", "PolicyPurge", "keeps_shared",
           "policy_census", "purge_policy_rows"]

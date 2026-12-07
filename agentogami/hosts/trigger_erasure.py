"""item 10 S6.3: the triggers custodian's deletion port (S6.1/S6.2 pattern).

Triggers write `cap_trg.schedules`, `cap_trg.receipts` and `cap_trg.occurrences`. A schedule belongs to the
workspace through the run whose tool call created it: `schedules.creation_key` is the creating operation's id
(`action.idempotency_key` is `prepared.op_id`, `capabilities/trg/tools.py`), and that operation is one of the
workspace's (found through `kernel/policy/erasure.py:workspace_runs`, live or erased, then `operations.run_id`).
Scheduled runs admitted from now on carry the workspace origin of that run (`Runtime._claimed_run_origin`);
older ones carry none and are listed as `unattributed_runs`, never erased here.

Three private steps for one workspace, called by the retirement coordinator (S8), never by a route:

1. `triggers_census(uow, workspace)`: plain scoped reads under the retirement barrier. Candidates are the
   schedules the workspace created plus any schedule an occurrence of a workspace run came from. It refuses an
   occurrence whose claim is unresolved (`pending`, no run bound: an admission may be in flight). It keeps and
   lists a schedule of another creator or one the workspace did not create (switch
   `SHARED_REFERENCE_POLICY`; any value but keep_shared refuses instead). It returns one `schedule` member per
   erased schedule. Triggers write no blobs. Active schedules ARE erased: deleting the workspace is the owner's
   order to stop them, and the fire path is fenced by the retirement (S7).
2. `check_triggers_manifest(uow, census)`: in the canonical binding-owned retirement transaction, after
   `publish_retirement` and before its COMMIT; the frozen manifest is the receipt. Writes nothing.
3. `purge_trigger_rows(uow, workspace)`: only after that COMMIT, and BEFORE dispatch's purge (amending
   Dispatch is the last operation-keyed purge; policy, tasks, triggers and exec go before it, runtime
   anywhere). Schedules are found through the workspace's `operations` rows (`creation_key` is an op id), so a
   schedule that never fired has no other link: once dispatch removed the operations the census would be empty
   and the purge would delete nothing, silently leaving the schedule and its receipts (which hold the prompt).
   Dispatch's purge therefore refuses while any schedule still names one of its operations. Every schedule
   found must be a frozen member; the purge deletes occurrences, receipts and schedules, and verifies
   absence. A replay deletes nothing more.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import delete, false, func, select

from agentogami.contracts import GuardViolation
from agentogami.hosts.trigger_schema import occurrences, receipts, schedules
from agentogami.kernel.policy.erasure import (
    CustodyRefused, erasure_scope, erasure_workspace, keeps_shared, refuse_inside_retirement, retired_lifecycle,
    workspace_runs,
)
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

MAX_MEMBERS = 10_000
_IDENTITY_DOMAIN = b"agentogami/erasure/triggers/schedule/v1\x00"
_PROVENANCE_DOMAIN = b"agentogami/erasure/triggers/schedule-provenance/v1\x00"
_DEPENDENTS = (("occurrences", occurrences), ("receipts", receipts))


# F10 (S6.3 review): a kept schedule created by one of the workspace's operations (another subject's schedule made
# by a run of the workspace) pins that operation: dispatch's purge would refuse forever. The census refuses
# first, with this reason, instead of leaving the owner a liveness trap.
_PINNED_REASON = ("a schedule that is kept (another owner's) was created by one of the workspace's operations; "
                  "remove or hand over that schedule first")


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _in(column, values):
    return column.in_(sorted(values)) if values else false()


@dataclass(frozen=True)
class TriggersCensus:
    workspace: object
    schedule_ids: tuple[str, ...]
    members: tuple[dict, ...]
    shared: tuple[str, ...] = ()  # kept schedules, listed
    unattributed_runs: tuple[str, ...] = ()  # Scheduled runs of NULL origin, kept and listed
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        return not self.shared and not self.unattributed_runs


@dataclass(frozen=True)
class TriggersPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    schedules: int
    occurrences: int
    receipts: int


@dataclass
class _Rows:
    erased: dict  # schedule_id -> row
    shared: set
    busy: set
    unattributed: set
    blocked: set = field(default_factory=set)  # kept schedules that still name one of the workspace's operations

    def members(self, scope) -> set[tuple[str, str, str]]:
        return {("schedule", _sha(_IDENTITY_DOMAIN, [scope.client_id, scope.tenant_id, schedule_id]),
                 _sha(_PROVENANCE_DOMAIN, [schedule_id, row["creation_key"], row["fingerprint"], row["subject_id"]]))
                for schedule_id, row in self.erased.items()}


async def _trigger_rows(uow, scope, workspace) -> _Rows:
    run_ids, _, _ = await workspace_runs(uow, scope, workspace)
    ops = tables.operations
    op_ids = set((await uow.session.execute(select(ops.c.op_id).where(
        *in_scope(ops, scope), _in(ops.c.run_id, run_ids)))).scalars()) if run_ids else set()
    candidates = set((await uow.session.execute(select(schedules.c.schedule_id).where(
        *in_scope(schedules, scope), _in(schedules.c.creation_key, op_ids)))).scalars())
    candidates.update((await uow.session.execute(select(occurrences.c.schedule_id).where(
        *in_scope(occurrences, scope), _in(occurrences.c.run_id, run_ids)))).scalars())
    rows = _Rows({}, set(), set(), set())
    if not candidates:
        return rows
    ids = sorted(candidates)
    found = {row["schedule_id"]: dict(row) for row in (await uow.session.execute(select(
        schedules.c.schedule_id, schedules.c.subject_id, schedules.c.creator, schedules.c.creation_key,
        schedules.c.fingerprint).where(*in_scope(schedules, scope), schedules.c.schedule_id.in_(ids)))).mappings()}
    held: dict[str, list] = {}
    for row in (await uow.session.execute(select(occurrences.c.schedule_id, occurrences.c.run_id,
            occurrences.c.status).where(*in_scope(occurrences, scope), occurrences.c.schedule_id.in_(ids)))).all():
        held.setdefault(row.schedule_id, []).append(row)
    named = {row.run_id for rows_ in held.values() for row in rows_ if row.run_id} - run_ids
    origin: dict[str, str | None] = {}
    if named:
        runs, erased = tables.runs, tables.erased_runs
        for row in (await uow.session.execute(select(runs.c.run_id, runs.c.workspace_id).where(
                *in_scope(runs, scope), runs.c.run_id.in_(sorted(named))))).all():
            origin[row.run_id] = row.workspace_id
        for run_id in (await uow.session.execute(select(erased.c.run_id).where(
                *in_scope(erased, scope), erased.c.run_id.in_(sorted(named))))).scalars():
            origin.setdefault(run_id, "erased")  # another workspace's receipt
    legacy: dict[str, set] = {}
    for schedule_id, schedule in found.items():
        mine = schedule["creation_key"] in op_ids and (schedule["creator"] or {}).get("subject_id") == workspace.subject_id \
            and schedule["subject_id"] == workspace.subject_id
        outside = {row.run_id for row in held.get(schedule_id, ()) if row.run_id in origin}
        if any(row.status == "pending" for row in held.get(schedule_id, ())):
            rows.busy.add(schedule_id)  # a claim without its run: an admission may be in flight
        if not mine or any(origin[run] is not None for run in outside):
            rows.shared.add(schedule_id)
        legacy[schedule_id] = {run for run in outside if origin[run] is None}
        rows.erased[schedule_id] = schedule
    for schedule_id in sorted(rows.shared):
        kept = rows.erased.pop(schedule_id)
        if kept["creation_key"] in op_ids:
            rows.blocked.add(schedule_id)
    rows.unattributed = set().union(*(legacy[s] for s in rows.erased)) if rows.erased else set()
    return rows


async def triggers_census(uow, workspace) -> TriggersCensus:
    """Plain scoped reads only. Raises `CustodyRefused` (nothing written) or returns the schedules to erase."""
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    rows = await _trigger_rows(uow, scope, workspace)
    shared = sorted(rows.shared)
    if rows.busy or rows.blocked or (shared and not keeps_shared()):
        raise CustodyRefused("triggers", busy=sorted(rows.busy), residue=sorted(rows.blocked), shared=shared,
            reason=None if not rows.blocked else _PINNED_REASON)
    members = rows.members(scope)
    if len(members) > MAX_MEMBERS:
        raise GuardViolation("workspace trigger rows exceed the manifest bound")
    ids = sorted(rows.erased)
    counts = {"schedules": len(ids)}
    for name, table in _DEPENDENTS:
        counts[name] = 0 if not ids else await uow.session.scalar(select(func.count()).select_from(table).where(
            *in_scope(table, scope), table.c.schedule_id.in_(ids)))
    return TriggersCensus(
        workspace=workspace, schedule_ids=tuple(ids),
        members=tuple({"custodian": "triggers", "kind": kind, "identity_digest": identity,
                       "provenance_digest": provenance}
                      for kind, identity, provenance in sorted(members, key=lambda item: item[1])),
        shared=tuple(shared), unattributed_runs=tuple(sorted(rows.unattributed)), counts=counts)


def _frozen(row) -> set[tuple[str, str, str]]:
    document = row["manifest"] or {}
    return {(member["kind"], member["identity_digest"], member["provenance_digest"])
            for member in document.get("members", ()) if member.get("custodian") == "triggers"}


async def check_triggers_manifest(uow, census: TriggersCensus) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT. Writes nothing."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, TriggersCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = erasure_workspace(census.workspace)
    row = await retired_lifecycle(uow, workspace, ("retiring",))
    again = await triggers_census(uow, workspace)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != _frozen(row):
        raise GuardViolation("triggers erasure census differs from the frozen manifest")


async def purge_trigger_rows(uow, workspace) -> TriggersPurge:
    """After the retirement COMMIT: delete the workspace's schedules and their dependents in the caller's unit."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    row = await retired_lifecycle(uow, workspace)
    rows = await _trigger_rows(uow, scope, workspace)
    if rows.busy or rows.blocked or (rows.shared and not keeps_shared()):
        raise GuardViolation("workspace trigger rows changed after the retirement")
    if not rows.members(scope) <= _frozen(row):
        raise GuardViolation("workspace trigger rows differ from the frozen manifest")
    ids = sorted(rows.erased)
    counts = dict.fromkeys(("schedules", "occurrences", "receipts"), 0)
    if not ids:
        return TriggersPurge(**counts)
    await uow.session.execute(select(schedules.c.schedule_id).where(
        *in_scope(schedules, scope), schedules.c.schedule_id.in_(ids)).order_by(schedules.c.schedule_id).with_for_update())
    for name, table in _DEPENDENTS:
        counts[name] = (await uow.session.execute(delete(table).where(
            *in_scope(table, scope), table.c.schedule_id.in_(ids)))).rowcount
    counts["schedules"] = (await uow.session.execute(delete(schedules).where(
        *in_scope(schedules, scope), schedules.c.schedule_id.in_(ids)))).rowcount
    for table in (schedules, *(table for _, table in _DEPENDENTS)):
        if await uow.session.scalar(select(func.count()).select_from(table).where(
                *in_scope(table, scope), table.c.schedule_id.in_(ids))):
            raise GuardViolation("workspace trigger erasure left rows")
    return TriggersPurge(**counts)


__all__ = ["TriggersCensus", "TriggersPurge", "check_triggers_manifest", "purge_trigger_rows", "triggers_census"]

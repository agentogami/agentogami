"""item 10 S7+: the budget custodian's deletion port (S6 pattern).

Budget writes `reservations` (one row per paid attempt: run, root run, purpose, model, bound, held, actual) and
`budget_scopes` (counters per scope). Two kinds of scope row are run-keyed: `root_run` (key = the root run id) and
`child_run` (key = the child run id), both in the `run` period. The `deployment` and `principal` scopes are
tenant accounting that spans every workspace of the owner and every run: they hold sums, never a run's content,
and are never touched (money spent is not unspent by deleting the conversation that spent it).

The workspace's runs are decided exactly as every custodian decides them (S6.1 C2): the immutable 0027 origin
while the `runs` rows exist, the `erased_runs` receipts after the payload purge. This module sits in budget's
layer, a sibling of policy, so it reads those two facts through the events layer's helpers
(`kernel/events/erasure.py`) and has no shared-reference switch of its own: what it keeps back it keeps
because a run OUTSIDE the workspace still needs it, and the runtime census has already listed (or refused, by
the switch) that run.

Erased: the reservations of the workspace's runs and the run-keyed scope rows of the same keys, except
- PINNED scope rows: a run outside the closure (a shared run of another workspace, a legacy NULL-origin child)
  still has this key as its `root_run_id` or `parent_run_id`, and its usage reader (`root_usage`, the lineage of
  `ancestor_keys`) needs the row. The S6.1 reader tolerance depends on it. Kept and listed.
- PINNED reservations: the parent's `child-allocation:<child run id>` reservation of an outside child covers that
  child's usage. Kept and listed.

Three private steps for one workspace, called by the retirement coordinator (S8), never by a route:

1. `budget_census(uow, workspace)`: plain scoped reads under the retirement barrier. It refuses a reservation of
   the workspace's runs that is still `held`, or a run-keyed scope with `held > 0`: usage that is not settled
   (never settles or releases on the owner's behalf). One `run` member per run with budget rows freezes the
   exact reservation count, bound and actual totals and the scope's counters, so a reservation written after the
   retirement is never silently deleted.
2. `check_budget_manifest(uow, census)`: in the canonical binding-owned retirement transaction, after
   `publish_retirement` and before its COMMIT; the frozen manifest is the receipt. Writes nothing.
3. `purge_budget_rows(uow, workspace)`: only after that COMMIT; every run found must be a frozen member; it locks
   the scope rows (sorted by key, the budget lock order), deletes reservations then scopes and verifies
   absence. A replay deletes nothing more. Runtime's purge may come before or after (the rows are found through
   the receipts).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import delete, false, func, or_, select

from agentogami.contracts import BudgetScopeKind, GuardViolation, ReservationStatus
from agentogami.kernel.budget.scopes import RUN_PERIOD
from agentogami.kernel.events.erasure import (
    lifecycle_row, workspace_attribution, workspace_run_ids, workspace_scope,
)
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

MAX_MEMBERS = 10_000  # the manifest's NET-NEW member bound (workspace_lifecycle.ErasureManifest)
_IDENTITY_DOMAIN = b"agentogami/erasure/budget/run/v1\x00"
_PROVENANCE_DOMAIN = b"agentogami/erasure/budget/run-provenance/v1\x00"
_RUN_KEYED = (BudgetScopeKind.ROOT_RUN.value, BudgetScopeKind.CHILD_RUN.value)
_ALLOCATION = "child-allocation:"  # kernel/budget/children.py:allocation_id


class BudgetCustodyRefused(GuardViolation):
    """Unsettled usage of the workspace's runs: nothing was written. `busy` holds reservation attempt ids and
    run-keyed scope keys, sorted."""

    def __init__(self, *, busy=()) -> None:
        super().__init__("workspace budget rows cannot be erased completely")
        self.custodian = "budget"
        self.busy = tuple(busy)


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class BudgetCensus:
    workspace: object
    run_ids: tuple[str, ...]
    members: tuple[dict, ...]
    shared: tuple[str, ...] = ()  # pinned rows kept and listed: "scope:<kind>:<key>" and "reservation:<attempt>"
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        """False while an outside run still pins a row of the workspace's budget."""
        return not self.shared


@dataclass(frozen=True)
class BudgetPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    reservations: int
    budget_scopes: int


@dataclass
class _Rows:
    reservations: dict  # attempt_id -> row (erased)
    scopes: dict  # (kind, key) -> row (erased)
    pinned: set
    busy: set

    def members(self, scope) -> set[tuple[str, str, str]]:
        per_run: dict[str, list] = {}
        for attempt, row in sorted(self.reservations.items()):
            per_run.setdefault(row["run_id"], []).append([attempt, row["status"], row["bound"], row["held"], row["actual"]])
        for (kind, key), row in sorted(self.scopes.items()):
            per_run.setdefault(key, []).append(["scope", kind, row["settled"], row["held"], row["model_requests"],
                                                row["tool_calls"]])
        return {("run", _sha(_IDENTITY_DOMAIN, [scope.client_id, scope.tenant_id, run_id]),
                 _sha(_PROVENANCE_DOMAIN, [run_id, facts])) for run_id, facts in per_run.items()}


async def _budget_rows(uow, scope, workspace) -> _Rows:
    run_ids = await workspace_run_ids(uow, scope, workspace)
    rows = _Rows({}, {}, set(), set())
    if not run_ids:
        return rows
    ids = sorted(run_ids)
    runs, reservations, scopes = tables.runs, tables.reservations, tables.budget_scopes
    # Outside runs that still depend on a closure run's budget: children (parent link) and run trees (root link).
    outside = (await uow.session.execute(select(runs.c.run_id, runs.c.root_run_id, runs.c.parent_run_id).where(
        *in_scope(runs, scope), runs.c.run_id.not_in(ids),
        or_(runs.c.root_run_id.in_(ids), runs.c.parent_run_id.in_(ids))))).all()
    pinned_keys = {row.root_run_id for row in outside} | {row.parent_run_id for row in outside if row.parent_run_id}
    pinned_attempts = {_ALLOCATION + row.run_id for row in outside}
    for row in (await uow.session.execute(select(reservations.c.attempt_id, reservations.c.run_id,
            reservations.c.status, reservations.c.bound, reservations.c.held, reservations.c.actual).where(
            *in_scope(reservations, scope), reservations.c.run_id.in_(ids)))).mappings():
        if row["status"] != ReservationStatus.SETTLED.value:
            rows.busy.add(row["attempt_id"])
        if row["attempt_id"] in pinned_attempts:
            rows.pinned.add("reservation:" + row["attempt_id"])
        else:
            rows.reservations[row["attempt_id"]] = dict(row)
    for row in (await uow.session.execute(select(scopes.c.kind, scopes.c.key, scopes.c.settled, scopes.c.held,
            scopes.c.model_requests, scopes.c.tool_calls).where(
            *in_scope(scopes, scope), scopes.c.kind.in_(_RUN_KEYED), scopes.c.period == RUN_PERIOD,
            scopes.c.key.in_(ids)))).mappings():
        if row["held"]:
            rows.busy.add(row["key"])
        if row["key"] in pinned_keys:
            rows.pinned.add(f"scope:{row['kind']}:{row['key']}")
        else:
            rows.scopes[(row["kind"], row["key"])] = dict(row)
    return rows


async def budget_census(uow, workspace) -> BudgetCensus:
    """Plain scoped reads only. Raises `BudgetCustodyRefused` (nothing written) or returns the rows to erase."""
    workspace = workspace_attribution(workspace)
    scope = workspace_scope(uow, workspace)
    rows = await _budget_rows(uow, scope, workspace)
    if rows.busy:
        raise BudgetCustodyRefused(busy=sorted(rows.busy))
    members = rows.members(scope)
    if len(members) > MAX_MEMBERS:
        raise GuardViolation("workspace budget rows exceed the manifest bound")
    return BudgetCensus(
        workspace=workspace, run_ids=tuple(sorted({row["run_id"] for row in rows.reservations.values()}
                                                  | {key for _, key in rows.scopes})),
        members=tuple({"custodian": "budget", "kind": kind, "identity_digest": identity,
                       "provenance_digest": provenance}
                      for kind, identity, provenance in sorted(members, key=lambda item: item[1])),
        shared=tuple(sorted(rows.pinned)),
        counts={"reservations": len(rows.reservations), "budget_scopes": len(rows.scopes)})


def _frozen(row) -> set[tuple[str, str, str]]:
    document = row["manifest"] or {}
    return {(member["kind"], member["identity_digest"], member["provenance_digest"])
            for member in document.get("members", ()) if member.get("custodian") == "budget"}


async def check_budget_manifest(uow, census: BudgetCensus) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT. Writes nothing."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, BudgetCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = workspace_attribution(census.workspace)
    row = await lifecycle_row(uow, workspace, ("retiring",))
    again = await budget_census(uow, workspace)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != _frozen(row):
        raise GuardViolation("budget erasure census differs from the frozen manifest")


async def purge_budget_rows(uow, workspace) -> BudgetPurge:
    """After the retirement COMMIT: delete the workspace's reservations and run-keyed scopes in the caller's unit."""
    if (getattr(uow, "_workspace_retirement_permit", None) is not None
            or getattr(uow, "_workspace_binding", None) is not None):
        # No payload purge before the retirement COMMIT; its own transaction would see its own receipts.
        raise GuardViolation("budget erasure purge must follow the retirement commit")
    workspace = workspace_attribution(workspace)
    scope = workspace_scope(uow, workspace)
    row = await lifecycle_row(uow, workspace, ("retiring", "erased"))
    rows = await _budget_rows(uow, scope, workspace)
    if rows.busy:
        raise GuardViolation("workspace budget rows changed after the retirement")
    if not rows.members(scope) <= _frozen(row):
        raise GuardViolation("workspace budget rows differ from the frozen manifest")
    counts = dict.fromkeys(("reservations", "budget_scopes"), 0)
    attempts = sorted(rows.reservations)
    keys = sorted(rows.scopes)
    if keys:
        # Budget's lock order: scope rows by (kind, key), before anything that reads them.
        await uow.session.execute(select(tables.budget_scopes.c.key).where(
            *in_scope(tables.budget_scopes, scope), tables.budget_scopes.c.period == RUN_PERIOD,
            or_(*(((tables.budget_scopes.c.kind == kind) & (tables.budget_scopes.c.key == key)) for kind, key in keys))
        ).order_by(tables.budget_scopes.c.kind, tables.budget_scopes.c.key).with_for_update())
    if attempts:
        counts["reservations"] = (await uow.session.execute(delete(tables.reservations).where(
            *in_scope(tables.reservations, scope), tables.reservations.c.attempt_id.in_(attempts)))).rowcount
    for kind in _RUN_KEYED:
        chosen = [key for k, key in keys if k == kind]
        if chosen:
            counts["budget_scopes"] += (await uow.session.execute(delete(tables.budget_scopes).where(
                *in_scope(tables.budget_scopes, scope), tables.budget_scopes.c.kind == kind,
                tables.budget_scopes.c.period == RUN_PERIOD, tables.budget_scopes.c.key.in_(chosen)))).rowcount
    left = await _budget_rows(uow, scope, workspace)
    if left.reservations or left.scopes:
        raise GuardViolation("workspace budget erasure left rows")
    return BudgetPurge(**counts)


__all__ = ["BudgetCensus", "BudgetCustodyRefused", "BudgetPurge", "budget_census", "check_budget_manifest",
           "purge_budget_rows"]

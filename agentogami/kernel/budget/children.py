"""Private child allocation ledger (04.61; design 9.3-9.4, 10.4).

An allocation is capacity, not usage. Its remaining hold encumbers only its
immediate parent's row. Ancestors already reserved this capacity. Real attempts
record actual usage once on every ancestor; allocation closure records zero.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, insert, select, update

from agentogami.contracts import (
    BudgetScopeKey, BudgetScopeKind, EventDraft, EventType, GuardViolation, LimitReached, LimitReason,
    NotFound, ReservationPurpose, RunScope,
)
from agentogami.kernel.budget.scopes import RUN_PERIOD
from agentogami.kernel.state import tables


@dataclass(frozen=True)
class ChildAdmission:
    """Trusted policy result; runtime verifies the supplied scope against it."""

    scope: RunScope
    max_concurrent: int

    def __post_init__(self):
        if type(self.max_concurrent) is not int or self.max_concurrent < 1:
            raise ValueError("child concurrency must be a positive integer")


def allocation_id(run_id):
    return "child-allocation:" + run_id


async def ancestor_keys(uow, run):
    """Immutable lineage, root first; never trust a caller's ancestor list."""
    keys = [BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=run.root_run_id, period=RUN_PERIOD)]
    current, seen = run, set()
    while current.parent_run_id is not None:
        if current.run_id in seen or current.root_run_id != run.root_run_id:
            raise GuardViolation("invalid child budget lineage")
        seen.add(current.run_id)
        keys.append(BudgetScopeKey(kind=BudgetScopeKind.CHILD_RUN, key=current.run_id, period=RUN_PERIOD))
        current = await uow.runs.get(current.parent_run_id)
    if current.run_id != run.root_run_id or current.principal != run.principal:
        raise GuardViolation("child budget lineage differs from its root")
    return keys


async def covering_allocations(uow, run, *, lock=False, allow_closed=False):
    """Map each ancestor to the direct descendant allocation covering usage.

    Settlement locks allocation receipts in a stable order BEFORE budget rows.
    Admission only observes them AFTER locking the budget rows, so it never
    reverses that order. A concurrent settlement cannot change a covered row
    while admission owns it; uncommitted receipt changes are invisible.
    """
    chain, current = [], run
    while current.parent_run_id is not None:
        chain.append((current.parent_run_id, current.run_id))
        current = await uow.runs.get(current.parent_run_id)
    table, result = tables.reservations, {}
    for parent_id, child_id in sorted(chain, key=lambda pair: allocation_id(pair[1])):
        query = select(table).where(table.c.attempt_id == allocation_id(child_id),
            table.c.run_id == parent_id,
            table.c.client_id == run.client_id, table.c.tenant_id == run.tenant_id,
            table.c.purpose == ReservationPurpose.CHILD.value)
        if lock:
            query = query.with_for_update()
        row = (await uow.session.execute(query)).mappings().first()
        if row is None or (row["status"] == "settled" and not allow_closed) or row["root_run_id"] != run.root_run_id:
            raise GuardViolation("child has no live durable allowance")
        result[parent_id] = row
    return result



# deduct_org (171-267), with changes: lock the parent allocation row, check the
# durable cap, and publish capacity + child in the caller's one transaction.
async def allocate_child(budget, uow, parent, child, admission, segment_id):
    from agentogami.kernel.budget.brake import _scope_row
    from agentogami.kernel.state.lock_order import scope_lock_key

    if admission.scope != child.scope:
        raise GuardViolation("child scope differs from its immutable assembly ceiling")
    if type(admission.max_concurrent) is not int or admission.max_concurrent < 1:
        raise GuardViolation("child concurrency is not configured")
    keys = await ancestor_keys(uow, parent)
    rows = {}
    for key in sorted(keys, key=scope_lock_key):
        row = await budget._locked_row(uow, key, parent)
        if row is None:
            raise GuardViolation("child has no parent budget allocation")
        rows[key.key] = row
    # Parent run lock serializes siblings; budget rows serialize other spend and
    # nested allocations. A terminal but unclosed allocation still owns its slot.
    runs, reservations = tables.runs, tables.reservations
    occupied = (await uow.session.execute(select(func.count()).select_from(
        runs.join(reservations, reservations.c.attempt_id == "child-allocation:" + runs.c.run_id)
    ).where(runs.c.client_id == parent.client_id, runs.c.tenant_id == parent.tenant_id,
        runs.c.parent_run_id == parent.run_id, reservations.c.status != "settled"))).scalar_one()
    if occupied >= admission.max_concurrent:
        raise GuardViolation("child concurrency limit reached")
    row = rows[parent.run_id]
    amount = child.scope.limits.spend
    # Fixed ten percent of original allowance; integer round-up protects even a
    # one-micro-unit parent. Observational remaining is never admission authority.
    reserve = (row["allowance"] + 9) // 10
    if row["settled"] + row["held"] + amount > row["allowance"] - reserve:
        raise LimitReached(LimitReason.BUDGET)
    table = tables.budget_scopes
    parent_key = next(key for key in keys if key.key == parent.run_id)
    await uow.session.execute(update(table).where(*_scope_row(parent_key, parent.client_id, parent.tenant_id))
        .values(held=table.c.held + amount))
    await uow.session.execute(insert(table).values(client_id=child.client_id, tenant_id=child.tenant_id,
        kind=BudgetScopeKind.CHILD_RUN.value, key=child.run_id, period=RUN_PERIOD,
        currency=row["currency"], allowance=amount, settled=0, held=0,
        max_model_requests=child.scope.limits.model_requests, max_tool_calls=child.scope.limits.tool_calls,
        model_requests=0, tool_calls=0))
    # The parent admits this capacity reservation in its current segment. Keep
    # its run/generation/segment identity together; the deterministic attempt ID
    # identifies the unstarted child whose allowance it holds.
    await uow.session.execute(insert(tables.reservations).values(client_id=child.client_id, tenant_id=child.tenant_id,
        attempt_id=allocation_id(child.run_id), run_id=parent.run_id, root_run_id=parent.root_run_id,
        segment_id=segment_id, generation=parent.generation, purpose=ReservationPurpose.CHILD.value,
        role=None, model=None, currency=row["currency"], bound=amount, held=amount, actual=None,
        scopes=[key.model_dump(mode="json") for key in sorted(keys, key=scope_lock_key)], status="held"))


async def release_child(budget, uow, child_id):
    """Close capacity only after durable quiescence; caller owns this unit.

    Lock child run, then its allocation receipt, then budget rows. Settlement
    never locks a run, so waiting for an in-flight settlement cannot form a cycle.
    Children close bottom-up in separate units of work (or with all locks
    preplanned); never lock another run after this closure takes budget locks.
    A terminal status alone never releases money.
    """
    from agentogami.kernel.budget.brake import _scoped, _scope_row
    from agentogami.kernel.state.lock_order import scope_lock_key
    runs, receipts = tables.runs, tables.reservations
    child = (await uow.session.execute(select(runs).where(
        runs.c.run_id == child_id, *_scoped(runs, uow)).with_for_update())).mappings().first()
    if child is None:
        raise NotFound("no child allocation run")
    if child["parent_run_id"] is None:
        raise GuardViolation("a root has no child allocation")
    receipt = (await uow.session.execute(select(receipts).where(
        receipts.c.attempt_id == allocation_id(child_id), receipts.c.run_id == child["parent_run_id"],
        receipts.c.purpose == ReservationPurpose.CHILD.value, *_scoped(receipts, uow)
    ).with_for_update())).mappings().first()
    if receipt is None:
        raise NotFound("no child allocation receipt")
    if receipt["status"] == "settled":
        return True
    terminal = {"completed", "failed", "cancelled", "limit_reached"}
    if child["status"] not in terminal:
        return False
    tree, frontier = {child_id}, {child_id}
    while frontier:
        descendants = (await uow.session.execute(select(runs.c.run_id, runs.c.status).where(
            runs.c.parent_run_id.in_(frontier), runs.c.client_id == child["client_id"],
            runs.c.tenant_id == child["tenant_id"]))).all()
        if any(row.status not in terminal for row in descendants):
            return False
        frontier = {row.run_id for row in descendants} - tree
        tree.update(frontier)
    # Actual attempts belong to their executing run. Descendant allocations
    # belong to their admitting parent, so this also catches every unclosed
    # descendant allocation. This child's own receipt belongs outside the tree.
    if (await uow.session.execute(select(receipts.c.attempt_id).where(
        receipts.c.run_id.in_(tree), *_scoped(receipts, uow),
        receipts.c.attempt_id != receipt["attempt_id"], receipts.c.status != "settled"
    ).limit(1))).first() is not None:
        return False
    operations = tables.operations
    if (await uow.session.execute(select(operations.c.op_id).where(
        operations.c.run_id.in_(tree), *_scoped(operations, uow),
        operations.c.status.in_(("admitted", "unknown"))
    ).limit(1))).first() is not None:
        return False
    run = await uow.runs.get(child_id)
    keys = await ancestor_keys(uow, run)
    rows = {}
    for key in sorted(keys, key=scope_lock_key):
        row = await budget._locked_row(uow, key, run)
        if row is None:
            raise NotFound("child allocation has no durable budget row")
        rows[key.key] = row
    if rows[child_id]["held"] != 0:
        raise GuardViolation("quiescent child retains unmatched held usage")
    parent_key = next(key for key in keys if key.key == run.parent_run_id)
    table = tables.budget_scopes
    await uow.session.execute(update(table).where(*_scope_row(parent_key, run.client_id, run.tenant_id))
        .values(held=table.c.held - receipt["held"]))
    await uow.session.execute(update(tables.reservations).where(receipts.c.attempt_id == receipt["attempt_id"])
        .values(held=0, actual=0, status="settled"))
    budget._emit(uow, EventDraft(type=EventType.ATTEMPT_SETTLED, run_id=receipt["run_id"],
        segment_id=receipt["segment_id"], op_id=None, attempt_id=receipt["attempt_id"],
        payload={"bound": receipt["bound"], "actual": 0, "currency": receipt["currency"]}))
    return True

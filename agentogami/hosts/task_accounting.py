"""04.42/04.46: one accounting proof shared by task starts and controls."""
from sqlalchemy import exists, or_, select
from agentogami.contracts import EventType, GuardViolation
from agentogami.kernel.budget import MODEL_PURPOSES
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

TERMINAL = frozenset({"completed", "failed", "cancelled", "limit_reached"})
MODEL_VALUES = [purpose.value for purpose in MODEL_PURPOSES]


class TaskAccountingActive(GuardViolation):
    """A run of the task's tree (a root or any child) has not ended, or a claim's run is missing from it. a person's Resume
    answers this as `still_stopping`, by class, never by the message."""


class TaskUnresolvedWork(GuardViolation):
    """An operation of the tree is admitted or unknown (I7), or an unsettled hold remains that the rule in force does not count as
    spend. a person's Resume answers this as `unknown_step`."""


class TaskAccountingUnavailable(GuardViolation):
    """A root run of the tree has no ledger row (or its row cannot be proved): the usage cannot be read."""


async def quiescent_usage(uow, claims, *, lock=True, held_ok=False, model_holds_only=False, final_only=False):
    """Reuse the reviewed starter proof; settled plus held counts each root once.

    `held_ok` (an evaluation reading a terminal case run's evidence, P22; and, P25, an evaluation's case start): a
    reservation still `held` is the unknown cost of a request that was cancelled or timed out, a ledger fact that
    the attempt's usage records (settled plus held), not unfinished work. It is counted at its whole bound, which never
    releases it and never undercounts it, so one cut request leaves the remaining cases admissible within the caps instead
    of ending the evaluation (live gate 11). Only an unresolved operation, a run still active or a missing root ledger
    refuse then. The strict proof (neither flag) is for a caller that must see nothing unsettled at all.

    `model_holds_only` (a person's Resume and its continuation's admission; the critic host's claims on a build's
    host-made improvement task): `held_ok`, but only a MODEL attempt's hold is counted at its bound; an
    unsettled non-model hold (a tool's or a child's allowance) still refuses.

    `final_only` (with `model_holds_only`: every other task claim, its admission, a schedule's occurrence, a stale claim's
    retirement and the brain's move of a task to active): only a model hold the gateway recorded as final (`attempt.unsettled`,
    its settle's last word on an attempt whose usage it never learned, so no settlement follows) is counted at its bound. A hold
    with no such record may belong to a request still streaming (a cancelled run, a recovered lease, a crash before the
    record) whose late settlement can pass its bound, so it refuses until that settlement lands.

    The unlocked mode is only for control transitions holding the task admission
    barrier: terminal runs cannot resume or allocate, all receipts are immutable,
    and new task claims cannot pass that barrier. It avoids acquiring another
    root's budget lock after a tool caller's root budget.
    """
    ids = {row["run_id"] for row in claims if row["run_id"] is not None}
    if not ids:
        return 0
    roots = set((await uow.session.execute(select(tables.runs.c.root_run_id).where(
        tables.runs.c.run_id.in_(ids), *in_scope(tables.runs, uow.scope)))).scalars())
    tree = (await uow.session.execute(select(tables.runs.c.run_id, tables.runs.c.status).where(
        tables.runs.c.root_run_id.in_(roots), *in_scope(tables.runs, uow.scope)))).all()
    if not ids <= {row.run_id for row in tree} or any(row.status not in TERMINAL for row in tree):
        raise TaskAccountingActive("task predecessor accounting is still active")
    tree_ids = [row.run_id for row in tree]
    unresolved = (await uow.session.execute(select(tables.operations.c.op_id).where(
        tables.operations.c.run_id.in_(tree_ids), tables.operations.c.status.in_(["admitted", "unknown"]),
        *in_scope(tables.operations, uow.scope)).limit(1))).first()
    unsettled = select(tables.reservations.c.attempt_id).where(
        tables.reservations.c.run_id.in_(tree_ids), tables.reservations.c.status != "settled",
        *in_scope(tables.reservations, uow.scope))
    if held_ok and model_holds_only:
        refusing = tables.reservations.c.purpose.not_in(MODEL_VALUES)   # a model hold is spend at its bound
        if final_only:
            events = tables.outbox_events
            final = exists().where(events.c.type == EventType.ATTEMPT_UNSETTLED.value,
                                   events.c.attempt_id == tables.reservations.c.attempt_id,
                                   events.c.run_id == tables.reservations.c.run_id, *in_scope(events, uow.scope))
            refusing = or_(refusing, ~final)   # ...when the gateway recorded it as final
        unsettled = unsettled.where(refusing)
        held = (await uow.session.execute(unsettled.limit(1))).first()
        if held is not None:
            raise TaskUnresolvedWork("task predecessor has unresolved work or accounting")
        held = None
    else:
        held = (await uow.session.execute(unsettled.limit(1))).first()
    if unresolved is not None or (held is not None and not held_ok):
        raise TaskUnresolvedWork("task predecessor has unresolved work or accounting")
    query = select(tables.budget_scopes).where(
        tables.budget_scopes.c.kind == "root_run", tables.budget_scopes.c.key.in_(roots),
        tables.budget_scopes.c.period == "run", *in_scope(tables.budget_scopes, uow.scope))
    if lock:
        query = query.order_by(tables.budget_scopes.c.key).with_for_update()
    ledger = (await uow.session.execute(query)).mappings().all()
    if len(ledger) != len(roots) or (not held_ok and any(row["held"] != 0 for row in ledger)):
        raise TaskAccountingUnavailable("task root accounting is unavailable")
    return sum(row["settled"] + row["held"] for row in ledger)

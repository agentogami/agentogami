"""04.14 single MCP READ resend admission (design 7.3).

This is neither write recovery nor a transport retry. The caller already refreshed
the pinned discovery and strict READ hint; only this fenced commit admits a call.
"""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import func, select

from agentogami.contracts import (
    Allow, Ask, Cancelled, Cost, EffectClass, EventDraft, GuardViolation, LimitReached,
    LimitReason, OperationStatus, PolicySpec, ReservationPurpose, RunFence, StaleGeneration,
    StateUnavailable,
)
from agentogami.kernel.budget import Refused
from agentogami.kernel.dispatch.admission import AdmittedAction
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import evaluate, scope_of
from agentogami.kernel.policy.consume import PolicyRefusal, current_requester
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import OperationRepository, in_scope


async def admit_read_resend(service, deps, prepared, tool, original, check_live):
    """Commit one new READ attempt after renewed authority, scope, time and budget.

    Unlike write followups, every prior READ failed without an effect and its paid
    invocation settles at its own price. No uncertain write hold is involved.
    """
    identity = deps.identity
    if tool.effect is not EffectClass.READ:
        raise GuardViolation("MCP session resend requires reviewed READ authority")
    async with service.units(scope_of(identity.principal)) as uow:
        run = await service.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        check_live()
        if run.principal != identity.principal or run.session_id != identity.session_id:
            raise GuardViolation("MCP resend identity differs from stored run")
        operation = await OperationRepository(uow.session, uow.scope).get(original.operation.op_id)
        if (operation != original.operation or operation.status is not OperationStatus.ADMITTED
                or operation.run_id != run.run_id or operation.generation != identity.generation
                or operation.op_id != prepared.op_id or operation.digest != prepared.digest
                or operation.tool != tool.name or operation.tool_version != tool.version
                or operation.effect is not EffectClass.READ or operation.args != prepared.args
                or operation.preconditions != prepared.preconditions or operation.resource_key != prepared.resource_key):
            raise GuardViolation("MCP resend differs from admitted READ")
        from agentogami.kernel.dispatch.code_bridge import child_parent
        parent = child_parent(prepared)
        if parent is None:
            await check_frontier(uow, run.principal, prepared, tool)
        attempts = tables.outbox_events
        count = (await uow.session.execute(select(func.count()).select_from(attempts).where(
            attempts.c.op_id == operation.op_id, attempts.c.type == "operation.attempt",
            *in_scope(attempts, uow.scope)))).scalar_one()
        if count != 1:
            raise GuardViolation("MCP READ permits only one session resend")
        requester = await current_requester(service.authority, run.principal, tool)
        revision = await current_revision(uow)
        try:
            if revision is None:
                raise PolicyRefusal("no current policy revision")
            decision = evaluate(identity.model_copy(update={"principal": requester.principal,
                "policy_revision": revision.revision}), prepared, scope=run.scope, tool=tool,
                policy=PolicySpec.model_validate(revision.content))
        except StateUnavailable:
            raise
        except Exception:
            raise PolicyRefusal("current policy refused MCP READ resend") from None
        if not isinstance(decision, (Allow, Ask)) or (isinstance(decision, Ask) and operation.approval_id is None):
            raise PolicyRefusal("current policy refused MCP READ resend")
        # A paid attempt checks inside Budget.admit; do not call its guard twice.
        if tool.cost is None:
            await service.budget._check_admission(uow, run)
        left = await service.budget.remaining(uow, run.run_id)
        attempt_id = uuid4().hex
        price = None if tool.cost is None else Cost(amount=tool.cost.per_call, currency=left.cost_left.currency)
        if price is not None:
            admitted = await service.budget.admit(uow, attempt_id, service.budget.scope_keys(identity), price,
                ReservationPurpose.TOOL, fence=RunFence(run_id=run.run_id, generation=identity.generation),
                segment_id=identity.segment_id)
            if isinstance(admitted, Refused):
                raise admitted.stop()
        if parent is not None:
            # Preserve control/budget-before-task ordering for the exact live
            # bridge child; ordinary model frontier checks retain their order.
            await check_frontier(uow, run.principal, prepared, tool)
        now = service.clock()
        if run.lease_expires_at is None or now >= run.lease_expires_at:
            raise StaleGeneration("MCP READ lease expired during resend admission")
        if run.cancel_requested:
            raise Cancelled()
        if now >= run.deadline:
            raise LimitReached(LimitReason.DEADLINE)
        if run.stop_reason is not None:
            raise LimitReached(run.stop_reason)
        active = run.active_time_s + (0 if run.active_since is None else (now - run.active_since).total_seconds())
        if active >= run.scope.limits.active_time_s or left.time_left_s <= 0:
            raise LimitReached(LimitReason.ACTIVE_TIME)
        check_live()
        emit(uow, EventDraft(type="operation.attempt", run_id=run.run_id, segment_id=identity.segment_id,
            op_id=operation.op_id, attempt_id=attempt_id,
            payload={"tool": tool.name, "generation": identity.generation, "purpose": "tool", "mcp_read_resend": True}))
        result = AdmittedAction(operation, attempt_id, price, min(tool.timeout_s, left.time_left_s))
    return result

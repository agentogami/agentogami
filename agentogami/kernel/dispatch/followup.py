"""03.11 in-process F2/F3 attempts (design 8.4, 9.3).

The caller retains the per-run lock. This is one recovery cycle, not a connector
retry loop: an uncertain follow-up stays unknown for explicit reconciliation.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from dataclasses import replace
from uuid import uuid4

from sqlalchemy import select

from agentogami.contracts import (
    Allow, Ask, Cancelled, Cost, EffectClass, EventDraft, GuardViolation,
    LimitReached, LimitReason, LookupAbsent, LookupFound, LookupResumable, OperationStatus,
    OutcomeKind, PolicySpec, ReservationPurpose, RunFence, StaleGeneration, StateUnavailable, ToolOutcome,
)
from agentogami.kernel.budget import Refused
from agentogami.kernel.dispatch.admission import AdmittedAction
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.prepare import canonical_json
from agentogami.kernel.dispatch.receipt import bounded_receipt
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import evaluate, scope_of
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.consume import PolicyRefusal, current_requester
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.session_grants import usable
from agentogami.kernel.state import tables
from agentogami.kernel.state.advisory import busy, busy_retry_delay
from agentogami.kernel.state.repositories import OperationRepository, in_scope

_sleep = asyncio.sleep  # the busy backoff's wait (a test records it)


async def admit_followup(service, deps, prepared, tool, original, *, lookup, check_live):
    """Authenticate the stored operation and commit a fresh attempt before a call.

    AgentRunRepository.create_model_attempt (524-576), with changes: scoped event
    and reservation, no attempts table, policy lock held through COMMIT.
    """
    identity = deps.identity
    recovered = getattr(service, "_recovery_generation", None)
    async with service.units(scope_of(identity.principal)) as uow:
        run = await service.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if run.principal != identity.principal or run.session_id != identity.session_id:
            raise GuardViolation("follow-up identity differs from stored run")
        operation = await OperationRepository(uow.session, uow.scope).get(original.operation.op_id)
        partial = (operation.status is OperationStatus.UNKNOWN and operation.reason == "partial_operation"
                   and (lookup or getattr(service, "_partial_operation", None) == operation))
        if (operation != original.operation or (operation.status is not OperationStatus.ADMITTED and not partial)
                or operation.run_id != run.run_id
                or (operation.generation != identity.generation if recovered is None
                    else not operation.generation < recovered == identity.generation)
                or operation.op_id != prepared.op_id or operation.digest != prepared.digest
                or operation.tool != tool.name or operation.tool_version != tool.version
                or operation.effect != tool.effect or operation.args != prepared.args
                or operation.preconditions != prepared.preconditions
                or operation.resource_key != prepared.resource_key):
            raise GuardViolation("follow-up differs from the admitted operation")
        from agentogami.kernel.dispatch.code_bridge import child_parent
        parent = child_parent(prepared)
        if parent is None:
            await check_frontier(uow, run.principal, prepared, tool)
        if recovered is not None:
            events = tables.outbox_events
            prior = (await uow.session.execute(select(events.c.attempt_id).where(
                events.c.type == "operation.attempt", events.c.op_id == operation.op_id,
                events.c.payload["purpose"].as_string().is_distinct_from("lookup"),
                events.c.payload["generation"].as_integer() == recovered, *in_scope(events, uow.scope),
            ))).scalars().all()
            if not lookup and any(attempt not in service._acknowledged_recovery for attempt in prior):
                raise PolicyRefusal("previous recovery attempt has no acknowledged completion")
        now = service.clock()
        if lookup:
            if tool.effect is not EffectClass.WRITE_RECONCILABLE or tool.lookup_outcome is None:
                raise GuardViolation("operation has no declared outcome lookup")
        else:
            check_live()
            if run.cancel_requested:
                raise Cancelled()
            if now >= run.deadline:
                raise LimitReached(LimitReason.DEADLINE)
            if run.stop_reason is not None:
                raise LimitReached(run.stop_reason)
            if tool.effect is EffectClass.WRITE_IDEMPOTENT:
                if (tool.idempotency_window_s is None or
                        now >= operation.admitted_at + timedelta(seconds=tool.idempotency_window_s)):
                    raise PolicyRefusal("original idempotency window has ended")
            elif tool.effect is not EffectClass.WRITE_RECONCILABLE:
                raise GuardViolation("operation does not permit re-send")
            requester = await current_requester(service.authority, run.principal, tool)
            revision = await current_revision(uow)
            try:
                if revision is None:
                    raise PolicyRefusal("no current policy revision")
                decision = _evaluate(identity.model_copy(update={"principal": requester.principal,
                    "policy_revision": revision.revision}), prepared, scope=run.scope, tool=tool,
                    policy=PolicySpec.model_validate(revision.content),
                    conditional_default=getattr(service, "conditional_defaults", {}).get(tool.name))
            except StateUnavailable:
                raise
            except Exception:
                raise PolicyRefusal("current policy refused re-send") from None
            if not isinstance(decision, (Allow, Ask)):
                raise PolicyRefusal("current policy refused re-send")
            if operation.grant_id is not None and await usable(
                    uow, run, tool, revision, service.authority, service.clock,
                    decision if isinstance(decision, Ask) else None, expected_id=operation.grant_id) is None:
                return None  # commit the grant ending, with no attempt/hold/token
            check_live()
        # Paid ordinary resends check inside Budget.admit, before its locks.
        # Free resends need the same barrier; observation/recovery remain exempt.
        if not lookup and recovered is None and tool.cost is None:
            await service.budget._check_admission(uow, run)
        left = await service.budget.remaining(uow, run.run_id)
        if not lookup and left.time_left_s <= 0:
            raise LimitReached(LimitReason.ACTIVE_TIME)
        attempt_id = uuid4().hex
        price = None if tool.cost is None else Cost(amount=tool.cost.per_call, currency=left.cost_left.currency)
        purpose = ReservationPurpose.LOOKUP if lookup else ReservationPurpose.TOOL
        if price is not None:
            admit_budget = service.budget.admit if recovered is None else service.budget.admit_recovered
            extra = {} if recovered is None else {"fence_check": service.fence}
            admitted = await admit_budget(uow, attempt_id, service.budget.scope_keys(identity), price,
                purpose, fence=RunFence(run_id=run.run_id, generation=identity.generation),
                segment_id=identity.segment_id, **extra)
            if isinstance(admitted, Refused):
                raise admitted.stop()
        if parent is not None:
            # The live bridge proof locks its owned task. Shared control/budget
            # barriers must precede that lock, as on the initial child admission.
            await check_frontier(uow, run.principal, prepared, tool)
        # Authority, policy and budget may have waited. Time-based permission is
        # checked again at the end of the admission, under the same locks.
        now = service.clock()
        if recovered is None and (run.lease_expires_at is None or now >= run.lease_expires_at):
            raise StaleGeneration("follow-up lease expired during admission")
        if not lookup:
            if now >= run.deadline:
                raise LimitReached(LimitReason.DEADLINE)
            active = run.active_time_s + (0 if run.active_since is None else (now - run.active_since).total_seconds())
            if active >= run.scope.limits.active_time_s:
                raise LimitReached(LimitReason.ACTIVE_TIME)
            if tool.effect is EffectClass.WRITE_IDEMPOTENT and now >= operation.admitted_at + timedelta(seconds=tool.idempotency_window_s):
                raise PolicyRefusal("original idempotency window ended during admission")
        emit(uow, EventDraft(type="operation.attempt", run_id=run.run_id, segment_id=identity.segment_id,
            op_id=operation.op_id, attempt_id=attempt_id,
            payload={"tool": tool.name, "generation": identity.generation, "purpose": purpose.value}))
        if not lookup:
            check_live()
        result = AdmittedAction(operation, attempt_id, price,
            tool.timeout_s if lookup else min(tool.timeout_s, left.time_left_s))
    if recovered is not None:
        service._acknowledged_recovery.add(attempt_id)
    return result


def _resend_outcome(original, resent, *, original_absent, original_partial=False):
    """A resend's no-effect proves nothing about an unacknowledged original.

    Only the reconcilable lookup's verified absence discharges that uncertainty.
    A successful idempotent receipt still resolves the operation normally (I7).
    """
    if (original_partial and resent.kind is not OutcomeKind.SUCCESS
            or resent.kind is OutcomeKind.NO_EFFECT_FAILURE and not original_absent):
        return original
    return resent


async def _time_left_s(service, deps) -> float:
    """The run's time left (`Budget.remaining`: the lesser of its deadline and its active time), a plain read."""
    async with service.units(scope_of(deps.identity.principal)) as uow:
        return (await service.budget.remaining(uow, deps.identity.run_id)).time_left_s


async def resolve_uncertain(service, deps, prepared, tool, original, outcome, invoke, observe, check_live,
                            *, failure=None):
    """Return final evidence and each attempt's own usage; never refund an earlier unknown.

    `failure` is the original attempt's exception, if it raised one. Re-look I-1(b) of reference run 9's hang fix:
    when it was a bounded lock wait that ran out (`state.advisory.busy`), the lookup and the resend would meet the same
    held lock at once, so they wait `busy_retry_delay(1)` first (REFERENCE-PARAMETERS "retries / provider"), unless the
    run is already stopping (its own stop handling below then decides, without the wait). This is no retry loop: the
    one follow-up cycle is unchanged."""
    settlements = [(original, outcome)]
    if tool.effect not in (EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE):
        return outcome, settlements, None
    if failure is not None and busy(failure) and not deps.stop.is_set():
        # Review F5 (79158cdf): the wait never reaches the run's time left (at most half of it; the follow-up keeps the
        # rest), and a cancel that lands during it commits the UNCERTAIN outcome first (`propagated`), as a cancel does
        # during the lookup or the resend below.
        delay = min(busy_retry_delay(1), await _time_left_s(service, deps) / 2)
        if delay > 0:
            try:
                await _sleep(delay)
            except asyncio.CancelledError as error:
                return outcome, settlements, error
    absent = False
    partial = original.operation.reason == "partial_operation"
    try:
        if tool.effect is EffectClass.WRITE_RECONCILABLE:
            admitted = await admit_followup(service, deps, prepared, tool, original,
                                            lookup=True, check_live=check_live)
            answer, usage, propagated = await observe(admitted)
            settlements.append((admitted, usage))
            if propagated is not None:
                return outcome, settlements, propagated
            if isinstance(answer, LookupFound):
                receipt = answer.model_dump(mode="json")["receipt"]
                return ToolOutcome.success(receipt=receipt, model_result=receipt), settlements, None
            if isinstance(answer, LookupResumable):
                if (partial and canonical_json(
                        outcome.model_dump(mode="json")["receipt"]) != canonical_json(
                            answer.model_dump(mode="json")["receipt"])):
                    conflicting = ToolOutcome.uncertain(receipt=answer.receipt, model_result=None)
                    await service.outcome(deps, original, conflicting, bounded_receipt(conflicting),
                                          settlements=settlements)
                    return outcome, settlements, None
                outcome = ToolOutcome.uncertain(receipt=answer.receipt, model_result=None)
                checkpoint = await service.outcome(deps, original, outcome, bounded_receipt(outcome),
                                                   settlements=settlements, _continuation=True)
                if (checkpoint.status is not OperationStatus.UNKNOWN or canonical_json(
                        checkpoint.model_dump(mode="json")["receipt"]) != canonical_json(bounded_receipt(outcome))):
                    raise GuardViolation("partial checkpoint was superseded by another receipt")
                service._partial_operation = checkpoint
                original = replace(original, operation=checkpoint)
                partial = True
            elif not isinstance(answer, LookupAbsent) or partial:
                return outcome, settlements, None
            else:
                absent = True
        admitted = await admit_followup(service, deps, prepared, tool, original,
                                        lookup=False, check_live=check_live)
        if admitted is None:
            raise PolicyRefusal("session grant no longer permits re-send")
    except (PolicyRefusal, LimitReached, Cancelled):
        if absent:
            outcome = outcome.model_copy(update={"kind": OutcomeKind.NO_EFFECT_FAILURE,
                                                 "model_result": "No effect; re-send refused"})
        return outcome, settlements, None
    # A store/fence/binding failure propagates: no token/call, no fabricated no-effect.
    resent, propagated = await invoke(admitted)
    settlements.append((admitted, resent))
    if partial and resent.kind is not OutcomeKind.SUCCESS and resent.receipt is not None:
        # Preserve the new uncertain/conflicting receipt as evidence as well;
        # the single writer retains the already completed phase on the row.
        await service.outcome(deps, original, resent, bounded_receipt(resent), settlements=settlements)
    return _resend_outcome(outcome, resent, original_absent=absent, original_partial=partial), settlements, propagated

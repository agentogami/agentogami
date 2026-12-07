"""03.16 / design 8.6: authenticated receipts, including superseded workers.

"""
from sqlalchemy import literal, select

from agentogami.contracts import EffectClass, EventDraft, GuardViolation, OperationStatus, OutcomeKind, ReadAudit, RunFence
from agentogami.kernel.dispatch.operation_rows import transition_operation
from agentogami.kernel.dispatch.prepare import _same_arguments, canonical_json
from agentogami.kernel.dispatch.receipt import bounded_receipt
from agentogami.kernel.events.outbox import emit, prepare_payload
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import OperationRepository, in_scope


async def record_outcome(service, deps, admission, outcome, receipt, *, settlements=None, _continuation=False):
    operation = admission.operation
    status = {OutcomeKind.SUCCESS: "succeeded", OutcomeKind.NO_EFFECT_FAILURE: "failed",
              OutcomeKind.UNCERTAIN: "unknown"}[outcome.kind]
    if canonical_json(receipt) != canonical_json(bounded_receipt(outcome)):
        raise GuardViolation("receipt differs from its outcome")
    if _continuation and (outcome.kind is not OutcomeKind.UNCERTAIN or not outcome.receipt
                          or receipt["omitted"]):
        raise GuardViolation("partial checkpoint requires complete uncertain evidence")
    attempts = [(admission, outcome)] if settlements is None else settlements
    if (not attempts or attempts[0][0].attempt_id != admission.attempt_id
            or len({item.attempt_id for item, _ in attempts}) != len(attempts)):
        raise GuardViolation("receipt lacks its original attempt")
    async with service.units(scope_of(deps.identity.principal)) as uow:
        runs, events, ops = tables.runs, tables.outbox_events, tables.operations
        row = (await uow.session.execute(select(runs).where(
            runs.c.run_id == operation.run_id, *in_scope(runs, uow.scope),
        ).with_for_update())).mappings().one()
        from agentogami.kernel.policy.workspace_publication import stage_locked_run
        stage_locked_run(uow, row)
        current = await OperationRepository(uow.session, uow.scope).get(operation.op_id)
        # Partial observations use the same late-receipt rules as whole receipts.
        # They grant no send: followup checks the returned checkpoint and then
        # rechecks the current fence in its ordinary admission transaction.
        execution_recovered = (operation.effect is EffectClass.EXECUTE
            and getattr(service, "_execution_evidence", None) == (operation.op_id, outcome.kind, receipt))
        if execution_recovered:
            await service.fence(uow, RunFence(run_id=operation.run_id, generation=deps.identity.generation))
        immutable = ("client_id", "tenant_id", "op_id", "run_id", "tool_call_id", "tool", "tool_version",
                     "effect", "args", "resource_key", "preconditions", "digest", "idempotency_key",
                     "approval_id", "grant_id", "generation", "admitted_at")
        if (any(not _same_arguments(getattr(current, name), getattr(operation, name)) for name in immutable)
                or not _same_arguments(row["principal"], deps.identity.principal.model_dump(mode="json"))
                or any(not _same_arguments(row[name], getattr(deps.identity, name))
                       for name in ("session_id", "run_id", "root_run_id", "parent_run_id"))):
            raise GuardViolation("receipt differs from its admitted identity")
        actuals = {}
        usage_conflict = False
        unsettled_actual = False
        for attempt, evidence in attempts:
            if any(not _same_arguments(getattr(attempt.operation, name), getattr(operation, name))
                   for name in immutable):
                raise GuardViolation("settlement belongs to another operation")
            acknowledged_row = (await uow.session.execute(select(events.c.payload, events.c.segment_id).where(
                events.c.type == "operation.attempt", events.c.op_id == operation.op_id,
                events.c.run_id == operation.run_id, events.c.attempt_id == attempt.attempt_id,
                *in_scope(events, uow.scope),
            ))).mappings().one_or_none()
            acknowledged = None if acknowledged_row is None else acknowledged_row["payload"]
            recovery_original = (getattr(service, "_recovery_generation", None) == deps.identity.generation
                and acknowledged is not None and acknowledged["generation"] == operation.generation
                and (evidence.kind is OutcomeKind.UNCERTAIN or execution_recovered)
                and evidence.usage is None)
            if (acknowledged is None or acknowledged_row["segment_id"] != deps.identity.segment_id
                    or acknowledged["tool"] != operation.tool
                    or (acknowledged["generation"] != deps.identity.generation and not recovery_original)):
                raise GuardViolation("receipt has no acknowledged attempt owned by this generation")
            reservation = (await uow.session.execute(select(tables.reservations).where(
                tables.reservations.c.attempt_id == attempt.attempt_id,
                *in_scope(tables.reservations, uow.scope),
            ))).mappings().first()
            if attempt.price is None:
                if reservation is not None:
                    raise GuardViolation("receipt omits its priced attempt")
                actuals[attempt.attempt_id] = None
            else:
                if (reservation is None or reservation["run_id"] != operation.run_id
                        or reservation["generation"] != acknowledged["generation"]
                        or reservation["bound"] != attempt.price.amount
                        or reservation["currency"] != attempt.price.currency):
                    raise GuardViolation("receipt price differs from its acknowledged hold")
                actual = evidence.usage if evidence.usage is not None else (
                    None if evidence.kind is OutcomeKind.UNCERTAIN else attempt.price)
                actuals[attempt.attempt_id] = None if actual is None else actual.model_dump(mode="json")
                unsettled_actual |= reservation["status"] == "held" and actual is not None
                if (reservation["status"] == "settled" and actual is not None
                        and (reservation["actual"] != actual.amount or reservation["currency"] != actual.currency)):
                    usage_conflict = True

        final = current.status not in (OperationStatus.ADMITTED, OperationStatus.UNKNOWN)
        # D178: a later attempt's absence/uncertainty cannot erase an earlier
        # completed phase. Keep its conflicting evidence in the late receipt.
        retain_partial = (current.status is OperationStatus.UNKNOWN
                          and current.reason == "partial_operation"
                          and outcome.kind is not OutcomeKind.SUCCESS)
        late = (final or row["generation"] != deps.identity.generation
                or current.status is OperationStatus.UNKNOWN
                or (getattr(service, "_recovery_generation", None) is None and row["status"] != "running"))
        # 04.57/D182: package artifacts may become later execution inputs only
        # after the original host authority rechecks at outcome COMMIT. Reuse
        # admission's existing host callback and retained run/policy/task locks.
        # Late/recovery evidence still records physical truth, never new send
        # or artifact-use authority; its consumer independently checks scope.
        if (not late and outcome.kind is OutcomeKind.SUCCESS
                and (operation.tool == 'install_packages'
                    or operation.tool == 'run_code' and operation.args.get('installation') is not None)):
            if service._execution_check is None:
                raise GuardViolation('package result requires its current host execution authority')
            run = await service.fence(uow, RunFence(run_id=operation.run_id, generation=deps.identity.generation))
            await service._execution_check(uow, run, None, None, current)
        conflict = usage_conflict
        if retain_partial:
            conflict |= (status == "failed" or
                         canonical_json(receipt["destination"]) != canonical_json(
                             current.model_dump(mode="json")["receipt"]["destination"]))
        if final:
            if current.status is OperationStatus.RESOLVED:
                conflict |= (status != "unknown" and ((current.resolution.value == "not_applied")
                             != (status == "failed")))
            else:
                def destination(value):
                    return {"value": value["destination"], "omitted": value["omitted"].get("destination")}
                same_destination = (await uow.session.execute(select(
                    literal(destination(current.model_dump(mode="json")["receipt"]), type_=ops.c.receipt.type)
                    == literal(destination(receipt), type_=ops.c.receipt.type),
                ))).scalar_one()
                conflict |= status != "unknown" and (current.status.value != status or not same_destination)
        payload = {"status": status, "kind": outcome.kind.value, "receipt": receipt,
                   "conflict": conflict, "usage": actuals}
        if late:
            # A retried normal COMMIT is not new late evidence. JSONB's equality
            # keeps numeric retries equal while distinguishing booleans.
            if current.status.value == status and not usage_conflict and not unsettled_actual:
                same_receipt = (await uow.session.execute(select(
                    ops.c.receipt == literal(receipt, type_=ops.c.receipt.type),
                ).where(ops.c.op_id == operation.op_id, *in_scope(ops, uow.scope)))).scalar_one()
                normal = (await uow.session.execute(select(events.c.event_id).where(
                    events.c.type == "operation.outcome", events.c.op_id == operation.op_id,
                    events.c.attempt_id == attempts[-1][0].attempt_id,
                    events.c.payload == literal({"status": status, "kind": outcome.kind.value}, type_=events.c.payload.type),
                    *in_scope(events, uow.scope),
                ).limit(1))).first()
                if same_receipt and normal is not None and not _continuation:
                    if status == "unknown":
                        deps.stop.set("needs_reconciliation")
                    return
            payload = prepare_payload(EventDraft(type="operation.late_receipt", run_id=operation.run_id,
                segment_id=deps.identity.segment_id, op_id=operation.op_id,
                attempt_id=attempts[-1][0].attempt_id, payload=payload))
            duplicate = (await uow.session.execute(select(events.c.event_id).where(
                events.c.type == "operation.late_receipt", events.c.op_id == operation.op_id,
                events.c.attempt_id == attempts[-1][0].attempt_id,
                events.c.payload == literal(payload, type_=events.c.payload.type),
                *in_scope(events, uow.scope),
            ).limit(1))).first()
            if duplicate is not None and not _continuation:
                if status == "unknown":
                    deps.stop.set("needs_reconciliation")
                return
        if not final:
            kept_receipt = current.model_dump(mode="json")["receipt"] if retain_partial else receipt
            current = await transition_operation(uow, operation.op_id, (OperationStatus.ADMITTED, OperationStatus.UNKNOWN),
                status="unknown" if retain_partial else status, receipt=kept_receipt, completed_at=service.clock(),
                **({"reason": "partial_operation"} if _continuation else {}))
        for attempt, evidence in attempts:
            if attempt.price is not None:
                from agentogami.contracts import Cost
                raw = actuals[attempt.attempt_id]
                await service.budget.settle(uow, attempt.attempt_id, None if raw is None else Cost.model_validate(raw))
        emit(uow, EventDraft(type="operation.late_receipt" if late else "operation.outcome",
            run_id=operation.run_id, segment_id=deps.identity.segment_id, op_id=operation.op_id,
            attempt_id=attempts[-1][0].attempt_id,
            payload=payload if late else {"status": status, "kind": outcome.kind.value}))
        if operation.effect is EffectClass.READ and not final:
            emit(uow, EventDraft(type="tool.audited", run_id=operation.run_id,
                segment_id=deps.identity.segment_id, op_id=operation.op_id, attempt_id=admission.attempt_id,
                payload=ReadAudit(run_id=operation.run_id, tool_call_id=operation.tool_call_id,
                    tool=operation.tool, digest=operation.digest,
                    outcome=outcome.kind, artifact_ref=None).model_dump(mode="json")))
    if (status == "unknown" or retain_partial) and not _continuation:
        deps.stop.set("needs_reconciliation")
    return current

"""Operator queue (03.15; design 8.5-8.6): declarations, never destination calls.

BillingDeadLetterService.admin_resolve: bounded evidence, resolver and time; no
re-application. Unlike its mutable triage row, a resolution here is final. The
run lock serializes all operation writers; evidence, resource release and outbox
commit together. A lost COMMIT acknowledgment propagates, with no follow-up action.
Reservations are unchanged: a declaration is not measured usage.
"""

from collections.abc import Callable
from datetime import datetime
import json

from sqlalchemy import literal, select

from agentogami.contracts import (
    Conflict, ConflictKind, EffectClass, EventDraft, JsonValue, NotFound, Operation,
    OperationResolution, OperationStatus, Principal,
)
from agentogami.kernel.dispatch.operation_rows import transition_operation
from agentogami.kernel.dispatch.prepare import canonical_json
from agentogami.kernel.dispatch.receipt import MAX_RECEIPT_BYTES
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.authority import CurrentAuthority
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.repositories import OperationRepository, in_scope

# Same operator scope as runtime.inspect; dispatch does not import a sibling layer.
OPERATOR_SCOPE = "operator"
MAX_QUEUE_PAGE = 100  # Same bounded page size as policy's operator approval listing.


class OperatorQueue:
    def __init__(self, units: SqlUnitOfWorkFactory, authority: CurrentAuthority, *, clock: Callable[[], datetime]):
        self.units, self.authority, self.clock = units, authority, clock

    async def _operator(self, actor: Principal) -> None:
        try:
            current = await self.authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
            principal = None if current is None else current.principal
            if (principal is not None and OPERATOR_SCOPE in actor.scopes and OPERATOR_SCOPE in principal.scopes
                    and (principal.client_id, principal.tenant_id, principal.subject_id, principal.kind)
                    == (actor.client_id, actor.tenant_id, actor.subject_id, actor.kind)):
                return
        except Exception:
            pass
        raise NotFound("no eligible operation")

    async def list_unknown(self, actor: Principal, *, limit: int = MAX_QUEUE_PAGE, offset: int = 0) -> tuple[Operation, ...]:
        if not 1 <= limit <= MAX_QUEUE_PAGE or offset < 0:
            raise ValueError("invalid operation page")
        async with self.units(scope_of(actor)) as uow:
            await self._operator(actor)
            ops = tables.operations
            rows = (await uow.session.execute(select(ops).where(
                *in_scope(ops, uow.scope), ops.c.status == OperationStatus.UNKNOWN.value,
                ops.c.effect != EffectClass.READ.value,
            ).order_by(ops.c.created_at, ops.c.op_id).limit(limit).offset(offset))).mappings()
            return tuple(Operation.model_validate(dict(row)) for row in rows)

    async def resolve_operation(self, op_id: str, resolution: OperationResolution, evidence: JsonValue,
                                actor: Principal, *, authorize=None, digest: str | None = None) -> Operation:
        """Record what happened to an unknown write. The operator's declaration by default; `authorize(uow, operation)`
        is the host's check of a person who may act on the operation's run (it raises `NotFound`), run before and again under
        the run lock, and `digest` binds the declaration to the action that person was shown (invariant 3): another digest is
        `Conflict` and changes nothing. Either way it records evidence only: nothing is sent, and the run resumes only when
        someone asks."""
        async with self.units(scope_of(actor)) as uow:
            if authorize is None:
                await self._operator(actor)
            repo = OperationRepository(uow.session, uow.scope)
            initial = await repo.get(op_id)
            if authorize is not None:
                await authorize(uow, initial)
            await uow.session.execute(select(tables.runs.c.run_id).where(
                tables.runs.c.run_id == initial.run_id, *in_scope(tables.runs, uow.scope),
            ).with_for_update())
            # Authority and row state may change while waiting for this lock.
            if authorize is None:
                await self._operator(actor)
            operation = await repo.get(op_id)
            if authorize is not None:
                await authorize(uow, operation)
            if digest is not None and operation.digest != digest:
                raise Conflict(ConflictKind.RESOLVE_FIRST, "the operation is not the one that was shown")
            resolution = OperationResolution(resolution)
            if evidence is None:
                raise ValueError("resolution requires evidence")
            encoded = canonical_json(evidence)
            # Remove escaped backslash pairs before looking for JSON's NUL escape;
            # a literal string such as r"\u0000" is ordinary operator evidence.
            if len(encoded.encode("utf-8")) > MAX_RECEIPT_BYTES or "\\u0000" in encoded.replace("\\\\", ""):
                raise ValueError("resolution evidence exceeds the receipt bound or contains NUL")
            evidence = json.loads(encoded)  # persist the bounded snapshot, never caller-owned mutable JSON
            if operation.status is OperationStatus.RESOLVED:
                if operation.resolution is resolution and operation.resolved_by == actor.subject_id:
                    # JSONB normalizes numeric spellings. Compare in storage's
                    # domain, where booleans still remain distinct from numbers.
                    ops = tables.operations
                    same_evidence = (await uow.session.execute(select(
                        ops.c.evidence == literal(evidence, type_=ops.c.evidence.type),
                    ).where(ops.c.op_id == op_id, *in_scope(ops, uow.scope)))).scalar_one()
                    if same_evidence:
                        return operation
                raise Conflict(ConflictKind.RESOLVE_FIRST, "operation already has a different resolution")
            if operation.status is not OperationStatus.UNKNOWN or operation.effect is EffectClass.READ:
                raise Conflict(ConflictKind.RESOLVE_FIRST, "only an unknown write can be resolved")
            result = await transition_operation(uow, op_id, (OperationStatus.UNKNOWN,),
                status=OperationStatus.RESOLVED.value, resolution=resolution.value, evidence=evidence,
                resolved_by=actor.subject_id, resolved_at=self.clock())
            assert result is not None  # all operation writers hold the same run row lock
            emit(uow, EventDraft(type="operation.resolved", run_id=operation.run_id,
                segment_id=None, op_id=op_id, attempt_id=None, payload={"resolution": resolution.value}))
        return result

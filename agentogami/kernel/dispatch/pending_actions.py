"""03.08: terminal closure and checkpointed approval refusals, in the caller's UOW."""

from collections.abc import Mapping

from sqlalchemy import select

from agentogami.contracts import EventDraft, GuardViolation, OperationStatus
from agentogami.kernel.dispatch.operation_rows import transition_operation
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy.approval_lifecycle import supersede_pending
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.repositories import in_scope

RUN_ENDED = "Run ended."   # why a card that nobody decided was closed: its run ended while it waited (hosts/agent_next.py reads it)


class PendingActions:
    async def close_refused(self, uow: SqlUnitOfWork, run_id: str, refused: Mapping[str, str]) -> None:
        """Close only runtime's validated decisions whose SDK returns this unit stores.

        Runtime holds the run lock. Keep approval status/note/history intact; the
        awaiting operation and its durable refusal result advance atomically.
        """
        ops = tables.operations
        rows = (await uow.session.execute(select(ops).where(
            ops.c.run_id == run_id, ops.c.tool_call_id.in_(refused), *in_scope(ops, uow.scope),
        ).order_by(ops.c.op_id))).mappings().all()
        if {row["tool_call_id"] for row in rows} != set(refused):
            raise GuardViolation("refused approval operations do not match the checkpoint")
        for row in rows:
            reason = refused[row["tool_call_id"]]
            changed = await transition_operation(uow, row["op_id"], (OperationStatus.AWAITING_APPROVAL,),
                                                  status="rejected", reason=reason)
            if changed is None:
                raise GuardViolation("refused approval operation is no longer awaiting approval")
            emit(uow, EventDraft(type="operation.rejected", run_id=run_id, op_id=row["op_id"],
                segment_id=None, attempt_id=None, payload={"tool": row["tool"],
                "tool_call_id": row["tool_call_id"], "reason": reason}))

    async def reject_pending(self, uow: SqlUnitOfWork, run_id: str) -> None:
        # Runtime already holds the run lock. Policy owns approvals; dispatch owns
        # operations. Approved/denied/consumed decisions remain historical facts.
        await supersede_pending(uow, run_id, RUN_ENDED)
        ops = tables.operations
        rows = (await uow.session.execute(select(ops).where(
            ops.c.run_id == run_id, ops.c.status == "awaiting_approval", *in_scope(ops, uow.scope),
        ).order_by(ops.c.op_id))).mappings().all()
        for row in rows:
            changed = await transition_operation(uow, row["op_id"], (OperationStatus.AWAITING_APPROVAL,),
                                                  status="rejected", reason="Run ended before admission.")
            if changed is not None:
                emit(uow, EventDraft(type="operation.rejected", run_id=run_id, op_id=row["op_id"],
                    segment_id=None, attempt_id=None, payload={"tool": row["tool"],
                    "tool_call_id": row["tool_call_id"], "reason": "Run ended before admission."}))

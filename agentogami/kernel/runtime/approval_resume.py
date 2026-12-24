"""Stored approval reconstruction (03.05; design 7.4, 7.7; I5/I9/I11).

Read only, inside runtime's run lock. Admission/consumption remain dispatch's.
Dispatch closes refused operations atomically with their checkpointed SDK returns
(03.08); terminal PendingRejector closes any remaining pre-admission operations.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.tools import DeferredToolResults, ToolApproved, ToolDenied
from sqlalchemy import select

from agentogami.contracts import (
    Approval, ApprovalStatus, Conflict, ConflictKind, GuardViolation, LimitReason, Operation, OperationStatus,
    Principal, PrincipalKind, ReviewerRule, Run, SpecRef, StateUnavailable,
)
from agentogami.kernel.runtime.execution import unanswered_calls
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.authority import DECLINED, ONE_CALL, declined
from agentogami.kernel.policy.consume import SELF_TEST_ACTOR_PREFIX
from agentogami.kernel.policy.decisions import person_notes
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.repositories import in_scope

class ApprovalBinding(Protocol):
    async def __call__(self, spec_ref: SpecRef, principal: Principal, operation: Operation,
                       call: ToolCallPart, *, refusal_only: bool = False) -> bool: ...


_REASON_CHARS = 500  # reference mcp_approval_repo.py:failure_reason[:500]; policy.decide shares this bound.
# What a resumed call reads for a self-test's decision outside its own self-test (consume's own refusal sentence)
SELF_TEST_ONLY = "a self-test decision is valid only inside its own self-test"

# What a resumed call reads for a card a person answered with words of their own. The words are said to be the person's, and the
# call to have waited on its card: bare, "try it first" read as the tool's own refusal, and as a rule of the platform.
_ANSWERED = {"deny": "declined it", "request_changes": "asked for changes instead of approving it"}


def _said(decision) -> str | None:
    """The answer of a person who wrote a note with their decision, or None (no note, or a decision that is not a person's own)."""
    answered = _ANSWERED.get(decision["status_reason"])
    if answered is None or not decision["note"]:
        return None
    covers = f" {ONE_CALL}" if decision["status_reason"] == "deny" else ""
    return (f"This call did not run. Its approval card was shown, and the person who read it {answered}.{covers} Their own words, "
            f"not a rule of the platform: {decision['note']}")


async def answered_in_words(uow: SqlUnitOfWork, run: Run, results: DeferredToolResults) -> list[str]:
    """What the run's own person wrote on the cards these refused calls waited for (`person_notes`). The run sends them as the
    person's message beside the calls' results: a tool's result is data to the model, so a request that stood only there was
    reported back to the person who had just made it."""
    ops, approvals = tables.operations, tables.approvals
    refused = [key for key, decision in results.approvals.items() if isinstance(decision, ToolDenied)]
    return await person_notes(uow, approvals.c.run_id == run.run_id, approvals.c.op_id.in_(select(ops.c.op_id).where(
        *in_scope(ops, uow.scope), ops.c.run_id == run.run_id, ops.c.tool_call_id.in_(refused)))) if refused else []


async def _vouched(self_test, decision, operation: Operation, run: Run) -> bool:
    """Whether the trusted self-test host vouches for a decision its self-test wrote (fail closed)."""
    if self_test is None:
        return False
    try:
        approval = Approval.model_validate({name: decision[name] for name in Approval.model_fields})
        return await self_test(approval, operation, run) is True
    except Exception:  # noqa: BLE001 - an unreadable fact vouches for nothing
        return False



# _resume_after_mcp_approval_owned (6133-6158), with changes: stored decisions only,
# kernel lineage/frontier/digest binding, and no SDK metadata or argument override.
async def stored_decisions(
    uow: SqlUnitOfWork, run: Run, messages: Sequence[ModelMessage], now: datetime,
    binding: ApprovalBinding | None, *, spec_ref: SpecRef, required: bool, allow_pending: bool = False,
    self_test=None,
) -> DeferredToolResults | None:
    """Validate the bound frontier and rebuild decisions once all requests resolve.

    Finalization permits pending rows but still validates the complete request set;
    a valid unresolved set returns None. Resume/claim continue to require decisions.
    A card the self-test declined (DENIED with its actor, a case that declares "staff reject") is read as the decline
    only where the trusted self-test host vouches for it (`self_test`, as `consume` asks for an approved one); anywhere else the
    call is refused with SELF_TEST_ONLY, never read as a person's decision.
    """
    ops, approvals, frontier = tables.operations, tables.approvals, tables.message_tool_calls
    scope = scope_of(run.principal)
    operations = (await uow.session.execute(select(ops).where(
        ops.c.run_id == run.run_id, *in_scope(ops, scope),
    ))).mappings().all()
    if any(row["status"] in {"admitted", "unknown"} for row in operations):
        raise Conflict(ConflictKind.RESOLVE_FIRST, "run has unresolved operations")
    awaiting = [Operation.model_validate(dict(row)) for row in operations
                if row["status"] == OperationStatus.AWAITING_APPROVAL.value]
    if not awaiting:
        if not required:
            return None
        raise Conflict(ConflictKind.RESOLVE_FIRST, "run has no stored approval frontier")
    decisions = (await uow.session.execute(select(approvals).where(
        approvals.c.run_id == run.run_id, *in_scope(approvals, scope),
    ))).mappings().all()
    has_pending = any(row["status"] == ApprovalStatus.PENDING.value for row in decisions)
    if has_pending and not allow_pending:
        if not required:
            return None  # interrupted ask recovery re-enters dispatch's pending-request path (03.03)
        raise Conflict(ConflictKind.RESOLVE_FIRST, "run still has pending approvals")
    pending = set(unanswered_calls(messages))
    if not required and {op.tool_call_id for op in awaiting} < pending:
        # C2-01: the segment was lost before its waiting end stored the batch's other
        # results. Its calls run again; dispatch defers every ask again, and the waiting
        # end validates the whole request set before any decision is used.
        return None
    if not pending or {op.tool_call_id for op in awaiting} != pending:
        raise GuardViolation("approval decisions do not cover the stored frontier")
    calls = {call.tool_call_id: call for msg in messages if isinstance(msg, ModelResponse)
             for call in msg.tool_calls if call.tool_call_id in pending}
    positions = {call.tool_call_id: idx for idx, msg in enumerate(messages) if isinstance(msg, ModelResponse)
                 for call in msg.tool_calls if call.tool_call_id in pending}
    indexed = (await uow.session.execute(select(frontier).where(
        frontier.c.run_id == run.run_id, *in_scope(frontier, scope),
    ))).mappings().all()
    index = {row["tool_call_id"]: row for row in indexed}
    by_op = {row["op_id"]: row for row in decisions}
    results: dict[str, ToolApproved | ToolDenied] = {}
    for op in awaiting:
        decision, call, recorded = by_op.get(op.op_id), calls.get(op.tool_call_id), index.get(op.tool_call_id)
        if (decision is None or call is None or recorded is None
                or decision["approval_id"] != op.approval_id
                or decision["digest"] != op.digest or decision["tool_version"] != op.tool_version
                or decision["tool"] != op.tool or call.tool_name != op.tool or recorded["tool_name"] != op.tool
                or recorded["message_idx"] != positions[op.tool_call_id]
                or decision["requested_by"] != run.principal.subject_id
                or decision["policy_revision"] != run.policy_revision
                or decision["expires_at"] > run.deadline):
            raise GuardViolation("stored approval binding does not match its operation and frontier")
        try:
            refusal_only = (decision["status"] == ApprovalStatus.SUPERSEDED.value
                            and decision["status_reason"] == "tool_version_changed")
            valid = binding is not None and await binding(
                spec_ref.model_copy(update={"spec_hash": run.spec_hash}), run.principal, op, call,
                **({"refusal_only": True} if refusal_only else {}),
            ) is True
        except StateUnavailable:
            raise  # in particular, never turn an ambiguous COMMIT into a guessed terminal write
        except Exception:
            valid = False
        if not valid:
            raise GuardViolation("stored approval digest validation refused")
        if op.reason == "no_progress":
            requester = run.principal.subject_id
            if (run.stop_reason is not LimitReason.NO_PROGRESS or run.parent_run_id is not None
                    or run.principal.kind is not PrincipalKind.USER
                    or ReviewerRule.model_validate(decision["reviewers"]) != ReviewerRule(
                        roles=frozenset(), count=1, subject_id=requester)
                    or decision["decided_by"] not in {None, requester}):
                raise GuardViolation("no-progress decision must remain bound to its human requester")
        status = ApprovalStatus(decision["status"])
        if status is ApprovalStatus.PENDING and allow_pending:
            continue
        if status in {ApprovalStatus.APPROVED, ApprovalStatus.DENIED} and not decision["decided_by"]:
            raise GuardViolation("stored reviewer decision has no reviewer")
        if status is ApprovalStatus.APPROVED and decision["expires_at"] > now:
            results[op.tool_call_id] = ToolApproved()
        elif status in {ApprovalStatus.APPROVED, ApprovalStatus.DENIED,
                        ApprovalStatus.SUPERSEDED, ApprovalStatus.EXPIRED}:
            reason = decision["note"] or (declined(decision["decided_by"] == run.principal.subject_id) if decision["status_reason"] == "deny" else decision["status_reason"]) or (
                "Approval expired." if status in {ApprovalStatus.APPROVED, ApprovalStatus.EXPIRED} else DECLINED
            )
            if (status is ApprovalStatus.DENIED and str(decision["decided_by"]).startswith(SELF_TEST_ACTOR_PREFIX)
                    and not await _vouched(self_test, decision, op, run)):
                reason = SELF_TEST_ONLY
            if len(reason) > _REASON_CHARS or "\x00" in reason:
                raise GuardViolation("stored approval reason exceeds the policy bound")
            results[op.tool_call_id] = ToolDenied(message=(None if reason == SELF_TEST_ONLY else _said(decision)) or reason)
        else:
            raise GuardViolation("stored approval has no resumable decision")
    return None if has_pending else DeferredToolResults(approvals=results)

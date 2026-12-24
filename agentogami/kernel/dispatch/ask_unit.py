"""Atomic ask (03.03; design sections 7.3 step 4, 7.4, 7.5; I5/I9).

Injected by compose; never imported by dispatch's SDK-light package. An ask creates
no token, reservation, admission or connector effect. Unknown COMMIT propagates as
StateUnavailable from the existing unit: no retry or guessed compensating write.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from agentogami.contracts import (
    Approval, ApprovalStatus, Ask, Cancelled, EventDraft, EventType, GuardViolation,
    LimitReached, LimitReason, OperationStatus, PreparedAction, RunDeps, RunFence,
    PrincipalKind,
)
from agentogami.kernel.dispatch.artifact_spill import RunFencePort
from agentogami.kernel.dispatch.operation_rows import insert_operation
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.authority import ALREADY_DECLINED, PAUSED, Blocked
from agentogami.kernel.policy.requests import request
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository


def _now() -> datetime:
    return datetime.now(timezone.utc)


_DEFERRABLE = frozenset({ApprovalStatus.PENDING, ApprovalStatus.APPROVED, ApprovalStatus.DENIED,
                         ApprovalStatus.EXPIRED, ApprovalStatus.SUPERSEDED})


# Ported from hermes-agent@0a374d167 tools/approval.py:_pending_result with changes:
# queue before reporting pending; replace its process-local queue with reference's caller
# transaction (mcp_approval_repo.py:create_pending), sharing the operation and outbox.
@dataclass(frozen=True)
class FencedApproval:
    units: SqlUnitOfWorkFactory
    fence: RunFencePort
    clock: Callable[[], datetime] = _now

    async def request(
        self, deps: RunDeps, prepared: PreparedAction, ask: Ask, *, expires_after: str | None = None,
    ) -> Approval:
        identity = deps.identity
        async with self.units(scope_of(identity.principal)) as uow:
            run = await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            # 04.92: pending verification is unresolved evidence too. Share
            # admission's run -> policy order so trusted completion's exclusive
            # policy lock excludes new pending rows through its COMMIT.
            await current_revision(uow)
            now = self.clock()
            if (run.principal != identity.principal or run.session_id != identity.session_id
                    or run.policy_revision != identity.policy_revision or prepared.call_key[0] != run.run_id):
                raise GuardViolation("approval request identity does not match its fenced run")
            if run.cancel_requested:
                raise Cancelled()
            if now >= run.deadline:
                raise LimitReached(LimitReason.DEADLINE)
            active = run.active_time_s + (0 if run.active_since is None else max(0, (now - run.active_since).total_seconds()))
            if active >= run.scope.limits.active_time_s:
                raise LimitReached(LimitReason.ACTIVE_TIME)
            existing = await OperationRepository(uow.session, uow.scope).by_call(*prepared.call_key)
            no_progress = (ask.reason == "no_progress" and run.stop_reason is LimitReason.NO_PROGRESS
                           and run.principal.kind is PrincipalKind.USER and run.parent_run_id is None
                           and ask.reviewers.subject_id == run.principal.subject_id
                           and (deps.tally.stop_result(prepared.call_key[1]) is not None or existing is not None))
            if ask.reason == "no_progress" and not no_progress:
                raise GuardViolation("no-progress approval requires its human initiator and stopped call")
            if run.stop_reason is not None and not no_progress:
                raise LimitReached(run.stop_reason)
            if existing is not None:
                if (existing.status is not OperationStatus.AWAITING_APPROVAL or existing.approval_id is None
                        or existing.digest != prepared.digest or existing.reason != ask.reason):
                    raise GuardViolation("the logical call already has a different operation")
                approval = await ApprovalRepository(uow.session, uow.scope).get(existing.approval_id)
                # H2-02 (design 7.1, 7.4): a card decided while its run was interrupted is
                # deferred again unchanged. The waiting end and the next claim rebuild the
                # whole batch's stored decisions; only admission consumes an approval (I5).
                # A pending card past its expiry is deferred too: the sweep expires it and
                # stored decisions answer "Approval expired." (design 7.5).
                if (approval.status not in _DEFERRABLE or approval.digest != prepared.digest
                        or approval.reviewers != ask.reviewers or approval.policy_revision != identity.policy_revision
                        or approval.requested_by != identity.principal.subject_id):
                    raise GuardViolation("the logical call has no matching pending approval")
            else:
                # Admission refuses a call on a resource whose last write has no known outcome, approved or not, so a person is
                # not asked for it. Only `unknown`: a write still under way ends by itself while the card waits.
                if await OperationRepository(uow.session, uow.scope).resource_holder(
                        prepared.resource_key, prepared.op_id) == "unknown":
                    raise Blocked(PAUSED)
                # The call a person just declined, made again unchanged in the same run, opens no second card. Their next message
                # is a new run and gets one; so does a call after the requester answered with words of their own, which are read
                # as their message.
                if not no_progress and await ApprovalRepository(uow.session, uow.scope).declined_in_run(
                        run.run_id, prepared.digest, spoken_by=run.principal.subject_id):
                    raise Blocked(ALREADY_DECLINED)
                expires_at = run.deadline
                if expires_after is not None:
                    # Hermes hermes_cli/kanban.py:_parse_duration, as compose/profiles.py:_seconds:
                    # the contract permits whole digits followed by s/m/h/d only.
                    seconds = int(expires_after[:-1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[expires_after[-1]]
                    expires_at = min(expires_at, now + timedelta(seconds=seconds))
                if expires_at <= now:
                    raise LimitReached(LimitReason.DEADLINE)
                approval_id = uuid4().hex
                await insert_operation(uow, prepared, status=OperationStatus.AWAITING_APPROVAL,
                                       approval_id=approval_id, reason=ask.reason)
                approval = await request(uow, prepared, ask, identity=identity,
                                         approval_id=approval_id, expires_at=expires_at)
                emit(uow, EventDraft(
                    type=EventType.APPROVAL_REQUESTED, run_id=identity.run_id, segment_id=identity.segment_id,
                    op_id=prepared.op_id, attempt_id=None,
                    payload={"approval_id": approval_id, "tool_call_id": prepared.call_key[1],
                             "digest": prepared.digest, "reason": ask.reason,
                             "expires_at": expires_at.isoformat()},
                ))
            async def still_current():
                # Policy/event lock waits may outlive the worker lease. Keep
                # the already-held run lock, but refresh its expiry at COMMIT.
                await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            uow.before_commit(still_current)
        return approval

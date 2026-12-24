"""03.06 check 3/4: current authority and single-use approval, in the admission UOW.

Design 7.3-7.4: no commit here; the intent, hold and consumption must commit together.
"""
from __future__ import annotations

from datetime import datetime
from collections.abc import Callable

from agentogami.contracts import ApprovalStatus, Ask, EffectClass, Operation, PreparedAction, Principal, PrincipalKind, Run, ToolSpec
from agentogami.kernel.policy.approval_rows import set_approval_status
from agentogami.kernel.policy.authority import CurrentAuthority, CurrentIdentity, PolicyRefusal, narrow_requester
from agentogami.kernel.state import SqlUnitOfWork
from agentogami.kernel.state.repositories import ApprovalRepository

# WR1 (manager decision, round 2): the actor a self-test's decision records, naming the self-test and the build approval
# it decides under, never a person; a subject id a deploy file gives a person never takes this form in practice, and even
# then consume refuses it outside its own self-test.
SELF_TEST_ACTOR_PREFIX = "self-test:build-approval:"


def self_test_actor(build_approval_id: str) -> str:
    return SELF_TEST_ACTOR_PREFIX + build_approval_id


async def current_requester(authority: CurrentAuthority | None, principal: Principal, tool: ToolSpec) -> CurrentIdentity:
    try:
        current = None if authority is None else await authority.current(
            principal.client_id, principal.tenant_id, principal.subject_id)
        current = narrow_requester(principal, current)
        if current is not None:
            if tool.scopes <= current.principal.scopes:
                return current
    except Exception:
        pass
    raise PolicyRefusal("requester is not currently authorized")



# MCPApprovalRepository.claim_pending (122-149), with changes: policy's revision CAS,
# exact action binding and current trusted membership; the caller owns the transaction.
async def consume(uow: SqlUnitOfWork, operation: Operation, prepared: PreparedAction, run: Run,
                  authority: CurrentAuthority | None, clock: Callable[[], datetime], required: Ask | None,
                  self_test=None) -> str:
    if operation.approval_id is None or operation.grant_id is not None:
        raise PolicyRefusal("no single-use approval")  # session grants belong to 03.30
    approval = await ApprovalRepository(uow.session, uow.scope).get(operation.approval_id)
    if (approval.status is not ApprovalStatus.APPROVED or approval.op_id != prepared.op_id
            or approval.digest != prepared.digest or approval.tool_version != prepared.tool_version
            or approval.requested_by != run.principal.subject_id
            or approval.expires_at > run.deadline or not approval.decided_by
            or (required is not None and approval.reviewers != required.reviewers)):
        raise PolicyRefusal("approval is not valid for this action")
    if approval.decided_by.startswith(SELF_TEST_ACTOR_PREFIX):
        # WR1 (manager decision, round 2): a card the self-test decided under the client's build approval is
        # valid only where the trusted self-test host vouches for it (`self_test`, bound only in a self-test world whose
        # connector writes reach the fake of the API); anywhere else it is refused, never read as a person's decision.
        if self_test is None or await self_test(approval, operation, run) is not True:
            raise PolicyRefusal("a self-test decision is valid only inside its own self-test")
        now = clock()
        if approval.expires_at <= now:
            raise PolicyRefusal("approval expired before admission")
        changed = await set_approval_status(uow, approval.approval_id, expected_revision=approval.revision,
                                           status=ApprovalStatus.CONSUMED, consumed_at=now)
        if changed is None:
            raise PolicyRefusal("approval was already consumed")
        return approval.approval_id
    try:
        reviewer = None if authority is None else await authority.current(
            run.client_id, run.tenant_id, approval.decided_by)
    except Exception:
        reviewer = None
    rule = approval.reviewers
    if (operation.effect is EffectClass.EXECUTE or operation.preconditions.get("requires_client_staff") is True
            ) and (reviewer is None or reviewer.client_staff is not True):
        raise PolicyRefusal("reviewer is not currently authorized")
    if (reviewer is None or reviewer.principal.kind is not PrincipalKind.USER
            or (reviewer.principal.client_id, reviewer.principal.tenant_id,
                            reviewer.principal.subject_id) != (run.client_id, run.tenant_id, approval.decided_by)
            or rule.count != 1):
        raise PolicyRefusal("reviewer is not currently authorized")
    if rule.subject_id is not None:
        if (rule.subject_id != run.principal.subject_id or approval.decided_by != rule.subject_id
                or operation.reason != "no_progress" or run.parent_run_id is not None
                or run.principal.kind.value != "user" or reviewer.principal.kind != run.principal.kind):
            raise PolicyRefusal("no-progress approval requires its human requester")
    # The person's own try-out (`own_trial`) is read again: they may have lost the right since. What else the decision asked of it (a
    # Studio conversation, no helper's run, not mail: spec_routing._own_trial) is in the run's and the operation's fixed columns, and
    # only that decision can approve a row whose requester is its decider, so it is not asked twice.
    elif not (rule.roles & reviewer.roles) or (rule.not_requester and approval.decided_by == approval.requested_by
                                               and reviewer.own_trial is not True):
        raise PolicyRefusal("reviewer is not currently authorized")
    # Authority is awaited. Its completion must not admit an approval that expired
    # while the host was reading membership (7.3 check 4), even at exact equality.
    now = clock()
    if approval.expires_at <= now:
        raise PolicyRefusal("approval expired before admission")
    changed = await set_approval_status(uow, approval.approval_id, expected_revision=approval.revision,
                                       status=ApprovalStatus.CONSUMED, consumed_at=now)
    if changed is None:
        raise PolicyRefusal("approval was already consumed")
    return approval.approval_id

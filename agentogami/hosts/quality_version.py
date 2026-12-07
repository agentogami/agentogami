"""04.99 (6), Q9: the client sees the report card and the change list, and approves the version.

A person approves one exact candidate SpecRef through the ONE shared approval (hosts/spec_approval: a ledger
`user_confirmed`/`user_rejected` record under subject `spec-approval`, voided by any spec change). This module
adds only the 04.99 precondition for a CONFIRM: the improvement loop must have stopped at the threshold with this
candidate as its best kept result, its stored report card must meet every gate (a named risk applies only to the
waivable gates, never safety or completeness), and it must still be a current candidate of the committed build.
A REJECT needs none of that: a person can always say no to a version of their own workspace.

Approving promotes nothing and delivers nothing (delivery follows 05.44 and 05.52); the live version never changes
here. Nothing is written but the ledger record the shared approval writes.
"""
from pydantic import Field

from agentogami.capabilities.quality.candidate import InstructionsEdit, ModelRoleEdit
from agentogami.capabilities.quality.models import Digest, Frozen, Name, Text
from agentogami.contracts import GuardViolation, NotFound, SpecRef
from agentogami.capabilities.quality.improvement import counted
from agentogami.hosts.quality_improvement import ref_of, task_candidates
from agentogami.hosts.quality_target import candidate_of, proof_of
from agentogami.kernel.policy import scope_of


class Change(Frozen):
    kind: str
    reason: Text
    text: Text | None = None
    role: Name | None = None
    model: Text | None = None


class VersionReview(Frozen):
    """Everything the client needs to decide: the card, the changes with their reasons, and what may be done."""
    candidate: SpecRef
    candidate_id: Digest
    changes: tuple[Change, ...] = Field(max_length=32)
    card: dict | None
    approvable: bool
    why_not: Text | None
    approved: bool
    rejected: bool


def changes_of(operations):
    found = []
    for operation in operations:
        if type(operation) is InstructionsEdit:
            found.append(Change(kind='instructions', reason=operation.reason, text=operation.text))
        elif type(operation) is ModelRoleEdit:
            found.append(Change(kind='model_role', reason=operation.reason, role=operation.role,
                                model=operation.value.model))
    return tuple(found)


class QualityVersion:
    def __init__(self, improvement, evaluation):
        self.improvement, self.evaluation = improvement, evaluation

    async def _candidate(self, actor, workspace_id, task_id, candidate_id):
        scope = self.improvement._scope(actor, workspace_id)
        async with self.improvement.units(scope_of(actor)) as uow:
            for record in await task_candidates(uow.session, scope, task_id):
                if record.candidate_id == candidate_id:
                    proof = await _build(self.evaluation, actor, workspace_id)
                    current = proof is not None and await candidate_of(
                        uow.session, scope, ref_of(record), proof[0], proof_of(proof[1])) is not None
                    return record, current
        raise NotFound('no such candidate of this improvement task')

    async def review(self, actor, workspace_id, task_id, baseline_evaluation_id, candidate_id) -> VersionReview:
        record, current = await self._candidate(actor, workspace_id, task_id, candidate_id)
        ref = ref_of(record)
        rounds = await self.improvement.rounds(actor, workspace_id, task_id)
        card = next(item.card for item in rounds if item.candidate_id == candidate_id)
        inside = candidate_id in [item.candidate_id for item in counted(rounds)]
        step = await self.improvement.step(actor, workspace_id, task_id, baseline_evaluation_id)
        why = None
        if not inside:
            why = 'This version is beyond the improvement rounds the loop allows.'
        elif card is None:
            why = 'This version has not been evaluated.'
        elif not current:
            why = 'The agent changed since this version was made; make a new version.'
        elif step.kind != 'stop' or step.stop != 'threshold_met' or step.best != candidate_id:
            why = 'This version is not the improvement result that meets every gate.'
        state = await self.evaluation.approvals.state(actor, workspace_id, ref)
        return VersionReview(candidate=ref, candidate_id=candidate_id, changes=changes_of(record.request.operations),
            card=card, approvable=why is None, why_not=why, approved=state.approved, rejected=state.rejected)

    async def decide(self, actor, workspace_id, task_id, baseline_evaluation_id, candidate_id, *, decision, request_id):
        """Record the person's decision on the exact candidate; a confirm needs `approvable`."""
        if decision not in ('confirm', 'reject'):
            raise ValueError('a version decision is confirm or reject')
        review = await self.review(actor, workspace_id, task_id, baseline_evaluation_id, candidate_id)
        if decision == 'confirm' and not review.approvable:
            raise GuardViolation(review.why_not)
        await self.evaluation.approvals.decide(actor, workspace_id, review.candidate, decision=decision,
                                               request_id=request_id)
        return await self.review(actor, workspace_id, task_id, baseline_evaluation_id, candidate_id)


async def _build(evaluation, actor, workspace_id):
    import asyncio
    return await asyncio.to_thread(evaluation._build_proof, actor, workspace_id)

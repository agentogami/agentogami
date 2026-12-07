"""04.92 / brain-growth 4.7, design 8.1, 10.2: tasks-owned completion.

Ported from hermes-agent@0a374d167 hermes_cli/kanban_db.py:complete_task
with changes: exact verified evidence and scoped CAS replace prose/force.
verification_evidence.py:mark_workspace_edited's invalidation uses files_revision.
reference@bc909070 stored_content_service.py:get_owned retains all owner predicates;
agent_run_repo.py:reap_stale_run never replays uncertain work. SqlUnitOfWork
commits once and propagates uncertain outcomes; callers reread durable state.
"""
from agentogami.contracts import GuardViolation, VerificationStatus
from agentogami.hosts import task_starter_rows as rows
from agentogami.hosts.verification_evidence_reader import task_evidence
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import lock_exclusive


class TaskCompletion:
    """Private trusted host entry, never supplied to capabilities or models."""

    def __init__(self, units, *, controls, verification, spec_ref):
        self.units, self.controls, self.verification = units, controls, verification
        self.spec_ref = spec_ref

    async def _policy(self, uow, actor):
        revision = await self.controls.policy(uow)
        if ('set_task_state' in revision.content.get('approvals', {})
                or any(control.get('tool') in {'set_task_state', 'verify_task'}
                    and control.get('tenant_id') in (None, actor.tenant_id)
                    for control in revision.content.get('controls', ()))):
            raise GuardViolation('task completion is restricted by current policy')

    async def complete(self, actor, task_id, expected_revision):
        if self.verification is None:
            raise GuardViolation('task completion requires authoritative verification')
        async with self.units(scope_of(actor)) as uow:
            # No run locks below. Exclusive policy -> controls -> task matches
            # admission's run -> shared policy -> controls -> task order. The
            # brief client-wide admission pause closes unresolved-op phantoms.
            await lock_exclusive(uow)
            await self._policy(uow, actor)
            await self.controls.lock(uow)
            task = await rows.owned_task(uow, task_id, actor, lock=True)
            await self.controls.current_actor(actor)
            if type(expected_revision) is not int or task['revision'] != expected_revision:
                raise GuardViolation('task revision changed')
            if task['state'] != 'verifying':
                raise GuardViolation('task completion requires verifying state')
            evidence = await task_evidence(self.verification, uow, actor, task_id, required_spec_ref=self.spec_ref)
            if evidence.status is not VerificationStatus.PASSED or not evidence.total or evidence.passed != evidence.total:
                raise GuardViolation('task completion requires current passing verification evidence')
            result = await rows.set_state(uow, task, 'done', None)
            # Deployment authority is immutable until restart. Recheck
            # immediately before COMMIT as well, after potentially awaited I/O.
            async def still_authorized():
                # Already-published future policy can become effective while
                # evidence I/O awaits, even though publication itself is locked.
                await self._policy(uow, actor)
                await self.controls.current_actor(actor)
            uow.before_commit(still_authorized)
        return {'task_id': task_id, 'state': result['state'], 'revision': result['revision'],
                'passed': evidence.passed, 'total': evidence.total}

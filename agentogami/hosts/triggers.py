"""04.80 / D068,D077 / design8.1,10.2: trusted schedule authority; no scheduler.

Reuse TaskPreflight's admission/namespace fence (agentogami@9a33991 hosts/tasks.py)
and reference's exact scoped ownership. Only this trusted host reads current identity.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from sqlalchemy import or_, select
from agentogami.contracts import (Allow, ApprovalStatus, Ask, GuardViolation, OperationStatus,
    PolicySpec, Principal, PrincipalKind)
from agentogami.hosts.trigger_schema import schedules
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.replay import stored_action
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy.consume import PolicyRefusal, current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.session_grants import human_session
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope
from agentogami.hosts.trigger_scheduler import TriggerScheduler


@dataclass(frozen=True)
class TriggerAuthorization:
    principal: Principal
    allowed_tools: frozenset[str]


class TriggerPreflight:
    def __init__(self, *, units, fence, authority, clock=None):
        self.units, self.fence, self.authority = units, fence, authority
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def _creator(self, original):
        
        # with changes: the resulting typed principal is kind=trigger.
        current = None if self.authority is None else await self.authority.current(
            original.client_id, original.tenant_id, original.subject_id)
        if (type(current) is not CurrentIdentity or type(current.principal) is not Principal
                or original.kind is not PrincipalKind.USER or current.principal.kind is not PrincipalKind.USER
                or (current.principal.client_id,current.principal.tenant_id,current.principal.subject_id)
                   != (original.client_id,original.tenant_id,original.subject_id)):
            raise GuardViolation('schedule creator is no longer authorized')
        return original.model_copy(update={'kind': PrincipalKind.TRIGGER,
            'scopes': original.scopes & current.principal.scopes})

    async def authorize(self, snapshot, registry):
        """Readonly host port for04.81; reload the exact owned row before narrowing."""
        from agentogami.capabilities.trg.tools import instant
        original = Principal.model_validate(snapshot['creator'])
        async with self.units(scope_of(original)) as uow:
            row = (await uow.session.execute(select(schedules).where(*in_scope(schedules,uow.scope),
                schedules.c.subject_id == original.subject_id,
                schedules.c.schedule_id == snapshot['schedule_id']))).mappings().first()
        if row is None or dict(row) != dict(snapshot):
            raise GuardViolation('schedule creator snapshot changed')
        if row['state'] != 'active' or instant(row['expires_at']) <= self.clock():
            raise GuardViolation('schedule is inactive or expired')
        captured = Principal.model_validate(row['trigger_principal'])
        if (captured != original.model_copy(update={'kind': PrincipalKind.TRIGGER})):
            raise GuardViolation('schedule creator cap differs')
        current = await self._creator(original)
        tools = frozenset(name for name in row['allowed_tools'] if registry.resolve(name) is not None
                          and registry.resolve(name).scopes <= current.scopes)
        return TriggerAuthorization(current, tools)

    def mutation_fence(self, registry):
        
        # with changes: schedule scope/expiry and exact root-human approval.
        async def fence(uow, run_fence):
            from agentogami.capabilities.trg.tools import instant
            run = await self.fence(uow, run_fence)
            authority, call = namespace_context()
            action = authorized_action()
            if (authority is None or call is None or action is None or authority.capability != 'trg'
                    or action.prepared.call_key[0] != run.run_id or action.generation != run.generation):
                raise GuardViolation('schedule mutation lacks current dispatch authority')
            tool = registry.resolve(action.prepared.tool)
            op = await OperationRepository(uow.session,uow.scope).by_call(*action.prepared.call_key)
            if (tool is None or op is None or op.status is not OperationStatus.ADMITTED
                    or op.generation != run.generation or op.idempotency_key != action.idempotency_key
                    or op.approval_id != action.approval_id or op.grant_id != action.grant_id
                    or stored_action(op, authority.deps.identity, tool, action.prepared.call_key[1],
                        action.prepared.model_dump(mode='json')['args']) != action.prepared):
                raise GuardViolation('schedule mutation differs from committed admission')
            await check_frontier(uow, run.principal, action.prepared, tool)
            revision = await current_revision(uow)
            try:
                current = await current_requester(self.authority, run.principal, tool)
            except PolicyRefusal:
                raise GuardViolation('schedule creator is no longer authorized') from None
            decision = _evaluate(authority.deps.identity.model_copy(update={'principal': current.principal,
                'policy_revision': revision.revision}), action.prepared, scope=run.scope, tool=tool,
                policy=PolicySpec.model_validate(revision.content))
            if not isinstance(decision, (Allow,Ask)):
                raise GuardViolation('schedule policy refused mutation')
            if tool.name == 'create_schedule':
                if (run.parent_run_id is not None or not await human_session(uow,run)
                        or action.grant_id is not None or action.approval_id is None):
                    raise GuardViolation('schedule creation requires exact root-human approval')
                facts = action.prepared.model_dump(mode='json')['preconditions']
                if facts['creator'] != run.principal.model_dump(mode='json'):
                    raise GuardViolation('schedule creator differs from admitted principal')
                cap = Principal.model_validate(facts['trigger_principal'])
                if (cap != run.principal.model_copy(update={'kind': PrincipalKind.TRIGGER})
                        or not cap.scopes <= current.principal.scopes
                        or not set(facts['allowed_tools']) <= run.scope.allowed_tools):
                    raise GuardViolation('schedule creator scope changed')
                if any(registry.resolve(name) is None or not registry.resolve(name).scopes <= cap.scopes
                       for name in facts['allowed_tools']):
                    raise GuardViolation('schedule tool scope changed')
                args = action.prepared.args
                if instant(args['expires_at']) <= self.clock():
                    raise GuardViolation('schedule has expired')
                if args.get('task') is not None:
                    from agentogami.hosts.task_schema import tasks
                    task = (await uow.session.execute(select(tasks.c.task_id).where(*in_scope(tasks,uow.scope),
                        tasks.c.task_id == args['task'], or_(tasks.c.owner_subject_id == run.principal.subject_id,
                        tasks.c.members.contains([run.principal.subject_id]))).with_for_update())).first()
                    if task is None or 'tasks.read' not in current.principal.scopes:
                        raise GuardViolation('scheduled task is not owned')
            async def live():
                try:
                    latest = await current_requester(self.authority, run.principal, tool)
                except PolicyRefusal:
                    raise GuardViolation('schedule creator is no longer authorized') from None
                # Approval membership must remain current through destination COMMIT.
                if action.approval_id is not None:
                    approval = await ApprovalRepository(uow.session,uow.scope).get(action.approval_id)
                    reviewer = await self.authority.current(run.client_id,run.tenant_id,approval.decided_by)
                    if (approval.status is not ApprovalStatus.CONSUMED or approval.digest != op.digest
                            or approval.op_id != op.op_id or approval.requested_by != run.principal.subject_id
                            or reviewer is None or reviewer.principal.kind is not PrincipalKind.USER
                            or (reviewer.principal.client_id,reviewer.principal.tenant_id,reviewer.principal.subject_id)
                               != (run.client_id,run.tenant_id,approval.decided_by)
                            or not (reviewer.roles & approval.reviewers.roles)
                            or (approval.reviewers.not_requester and approval.decided_by == approval.requested_by)
                            or (isinstance(decision,Ask) and approval.reviewers != decision.reviewers)):
                        raise GuardViolation('schedule approval is no longer valid')
                elif isinstance(decision,Ask):
                    raise GuardViolation('schedule requires exact approval')
                now = self.clock()
                if tool.name == 'create_schedule' and (not cap.scopes <= latest.principal.scopes
                        or instant(args['expires_at']) <= now):
                    raise GuardViolation('schedule creator scope or expiry changed before commit')
                active = run.active_time_s + (0 if run.active_since is None else (now-run.active_since).total_seconds())
                if (authority.cancelled() or authority.deps.stop.is_set() or not authority.active or not call.active
                        or run.cancel_requested or run.lease_expires_at is None or now >= run.lease_expires_at
                        or now >= run.deadline or active >= run.scope.limits.active_time_s):
                    raise GuardViolation('schedule mutation is no longer live')
            await live()
            uow.before_commit(live)
            return run
        return fence

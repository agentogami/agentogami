"""04.24//154/160: owned project publication on existing native dispatch.

Hermes stage_write/evaluate_gate supplies pending-until-human semantics; here
the dispatch operation IS the pending proposal. reference claim_pending's exact
binding, current tenant/staff authority, and I7 receipts govern publication.
No extra approval endpoint, table, model flag, token, or host execution exists.
"""
import asyncio
import concurrent.futures
from dataclasses import dataclass
from urllib.parse import quote

from sqlalchemy import select

from agentogami.capabilities.skills.proposal import scan_skill
from agentogami.contracts import (ApprovalStatus, Ask, EffectClass, GuardViolation,
    OperationStatus, PolicySpec, PrincipalKind, RunFence, ToolOutcome)
from agentogami.hosts.brain import _fresh_workspace
from agentogami.hosts.skill_packages import SkillPackageStore, WorkspaceBusy
from agentogami.hosts.task_start_schema import task_for_run
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.replay import stored_action
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.consume import current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision, lock_exclusive
from agentogami.kernel.policy.session_grants import human_session
from agentogami.kernel.state.advisory import BUSY_WAIT_S, bound_lock_waits, busy
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope

# How long skill_commit's writer-holding thread waits for check(): its bounded lock waits (run fence, policy) plus one
# more bound for its statements (as brain_notes._CHECK_S).
_CHECK_S = 3 * BUSY_WAIT_S


@dataclass(frozen=True)
class _SkillContext(ClientToolContext):
    _skill_facts: object


class SkillHost:
    def __init__(self, products, *, units, fence, authority, clock, artifacts=None):
        self.products, self.units, self.fence = products, units, fence
        self.authority, self.clock = authority, clock
        self.artifacts, self.pr = artifacts, None

    def bind(self, registry, spec_ref, *, idempotency_window_s):
        return _BoundSkills(self, registry, spec_ref, idempotency_window_s)


@dataclass(frozen=True)
class _BoundSkills:
    host: object
    registry: object
    spec_ref: object
    idempotency_window_s: float

    def _live(self, action=None, *, preparation=False, observation=False):
        authority, call = namespace_context()
        if (authority is None or not authority.active or authority.capability != 'exec'
                or not observation and (authority.cancelled() or authority.deps.stop.is_set())
                or authority.deps.identity.principal.client_id != self.spec_ref.client_id):
            raise GuardViolation('skill proposal requires current dispatch authority')
        if not preparation and (call is None or not call.active or call.authority is not authority
                or call.task.done()):
            raise GuardViolation('skill proposal requires its live guarded call')
        if action is not None and (authorized_action() is not action
                or action.prepared.tool != 'propose_skill' or action.prepared.effect is not EffectClass.WRITE_IDEMPOTENT
                or action.prepared.call_key != (authority.deps.identity.run_id, authority.key[1])
                or action.generation != authority.deps.identity.generation):
            raise GuardViolation('skill proposal differs from its exact dispatch action')
        return authority, call

    async def _run(self, uow, identity):
        run = await self.host.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if (run.principal != identity.principal or run.session_id != identity.session_id
                or run.spec_hash != self.spec_ref.spec_hash or run.cancel_requested
                or not await human_session(uow, run) and await task_for_run(uow,run) is None):
            raise GuardViolation('skill proposal run or human ownership changed')
        return run

    async def _workspace(self, identity):
        wid = await _fresh_workspace(self.host.units, identity)
        store = await asyncio.to_thread(self.host.products.owned, identity.principal, wid)
        return wid, SkillPackageStore(store)

    async def _task_target(self,uow,run,*,locked=False):
        task=await task_for_run(uow,run)
        if task is None:
            return None
        if locked:
            await uow.session.execute(select(tasks.c.task_id).where(*in_scope(tasks,uow.scope),
                tasks.c.task_id==task['task_id']).with_for_update())
            task=await task_for_run(uow,run)
        if (task is None or task['state'] not in {'open','active','verifying'}
                or not task['repository'] or not task['base_revision'] or self.host.pr is None
                or self.host.artifacts is None or self.registry.resolve('open_pr') is None
                or not {'propose_skill','open_pr'}<=set(task['scope_snapshot']['allowed_tools'])):
            raise GuardViolation('shared skill requires an associated active repository task and open_pr')
        record=await asyncio.to_thread(self.host.pr.source.read)
        if (record.repository!=task['repository'] or (record.client_id,record.tenant_id)!=(run.client_id,run.tenant_id)):
            raise GuardViolation('skill task repository is not the trusted PR destination')
        return {'task_id':task['task_id'],'repository':task['repository'],'base_revision':task['base_revision'],
            'owner_subject_id':task['owner_subject_id'],'provision':record.binding}

    async def prepare(self, identity, spec, context, registry, *, args):
        authority, _ = self._live(preparation=True)
        if (registry is not self.registry or spec.name != 'propose_skill'
                or authority.deps.identity != identity):
            raise GuardViolation('skill proposal binding changed')
        async with self.host.units(scope_of(identity.principal)) as uow:
            run = await self._run(uow, identity)
            await current_requester(self.host.authority, run.principal, spec)
            package = await asyncio.to_thread(scan_skill, args['name'], args['files'])
            target=await self._task_target(uow,run)
            if target is None:
                wid, store = await self._workspace(identity)
                current = await asyncio.to_thread(store.skill_packages, wid)
                prior = next((p for p in current if p['name'] == args['name']), None)
                target={'workspace_id':wid,'owner_subject_id':identity.principal.subject_id,
                    'expected_version':None if prior is None else prior['version']}
            facts={**target,'name':args['name'],'pin':package['pin'],'requires_client_staff':True}
            self._live(preparation=True)
            await self._run(uow, identity)
        return _SkillContext(context.deps, facts)

    async def _check(self, uow, identity, action, wid):
        self._live(action)
        run = await self._run(uow, identity)
        tool = self.registry.resolve('propose_skill')
        requester = await current_requester(self.host.authority, run.principal, tool)
        revision = await current_revision(uow)
        op = await OperationRepository(uow.session, uow.scope).by_call(*action.prepared.call_key)
        if (revision is None or op is None or op.status is not OperationStatus.ADMITTED
                or op.idempotency_key != action.idempotency_key or op.approval_id != action.approval_id
                or action.approval_id is None or action.grant_id is not None or op.grant_id is not None
                or stored_action(op, identity, tool, action.prepared.call_key[1],
                    action.prepared.model_dump(mode='json')['args']) != action.prepared):
            raise GuardViolation('skill proposal is not its committed approval intent')
        decision = _evaluate(identity.model_copy(update={'principal':requester.principal,
            'policy_revision':revision.revision}), action.prepared, scope=run.scope, tool=tool,
            policy=PolicySpec.model_validate(revision.content),
            conditional_default=None)
        if not isinstance(decision, Ask):
            raise GuardViolation('skill publication requires exact current human approval')
        approval = await ApprovalRepository(uow.session, uow.scope).get(action.approval_id)
        reviewer = await self.host.authority.current(run.client_id, run.tenant_id, approval.decided_by)
        facts = action.prepared.preconditions
        if 'task_id' in facts:
            target=await self._task_target(uow,run,locked=True)
            if target is None or any(facts.get(k)!=v for k,v in target.items()):
                raise GuardViolation('skill task or repository binding changed')
            resource='skill:repository:'+quote(facts['repository'],safe='')+':'+facts['name']
        else:
            if facts['workspace_id']!=wid or facts['owner_subject_id']!=run.principal.subject_id:
                raise GuardViolation('skill project ownership changed')
            resource='skill:workspace:'+wid+':'+facts['name']
        if (facts.get('requires_client_staff') is not True
                or action.prepared.resource_key != resource
                or approval.status is not ApprovalStatus.CONSUMED or approval.op_id != op.op_id
                or approval.digest != op.digest or approval.tool_version != tool.version
                or approval.policy_revision != revision.revision or approval.expires_at <= self.host.clock()
                or approval.requested_by != run.principal.subject_id or approval.decided_by != facts['owner_subject_id']
                or reviewer is None or reviewer.principal.kind is not PrincipalKind.USER or not reviewer.client_staff
                or (reviewer.principal.client_id,reviewer.principal.tenant_id,reviewer.principal.subject_id)
                    != (run.client_id,run.tenant_id,approval.decided_by)
                or approval.reviewers != decision.reviewers or approval.reviewers.count != 1
                or approval.reviewers.subject_id is not None or not reviewer.roles & approval.reviewers.roles
                or approval.reviewers.not_requester and approval.decided_by == approval.requested_by):
            raise GuardViolation('skill publication requires the current authenticated staff owner')
        if 'task_id' not in facts:
            actual_wid, _ = await self._workspace(identity)
            if actual_wid != wid:
                raise GuardViolation('skill publication project binding changed')
        await check_frontier(uow, run.principal, action.prepared, tool)
        self._live(action)
        await self._run(uow, identity)
        return run

    async def publish(self, action):
        authority, call = self._live(action, observation=True)
        if call.task is not asyncio.current_task():
            raise GuardViolation('skill publication requires the original guarded task')
        identity = authority.deps.identity
        package = await asyncio.to_thread(scan_skill, action.prepared.args['name'], action.prepared.args['files'])
        if package['pin'] != action.prepared.preconditions['pin']:
            raise GuardViolation('skill proposal content pin changed')
        if 'task_id' in action.prepared.preconditions:
            from agentogami.hosts.skill_task import receipt, stage
            result=await receipt(self,identity,action,package)
            if result is None:
                self._live(action)
                result=await stage(self,identity,action,package)
                if isinstance(result,ToolOutcome):
                    return result  # a busy refusal before any effect (`skill_task.stage`)
            return ToolOutcome.success(receipt=result,model_result=result)
        wid, store = await self._workspace(identity)
        known = await asyncio.to_thread(store.skill_receipt, wid, package, action.idempotency_key)
        if known is not None:
            return ToolOutcome.success(receipt=known, model_result={k:v for k,v in known.items() if k != 'files'})
        self._live(action)
        checked = []  # skill_commit writes nothing before its first check() passes
        try:
            async with self.host.units(scope_of(identity.principal)) as uow:
                # reference run 9, the rule both ways: this unit holds DB locks and then waits for the writer (bounded in
                # skill_commit), and skill_commit's thread holds the writer while check() runs in this unit, so every
                # lock wait of the unit is bounded too, and the thread waits for check() at most _CHECK_S.
                await bound_lock_waits(uow.session)
                await self._run(uow, identity)
                await lock_exclusive(uow)
                await self._check(uow, identity, action, wid)
                loop = asyncio.get_running_loop()
                def check():
                    future = asyncio.run_coroutine_threadsafe(self._check(uow, identity, action, wid), loop)
                    try:
                        future.result(timeout=_CHECK_S)
                    except concurrent.futures.TimeoutError:
                        future.cancel()
                        raise WorkspaceBusy('retryable: skill publication check busy') from None
                    checked.append(True)
                result = await asyncio.to_thread(store.skill_commit, wid, package,
                    expected_version=action.prepared.preconditions['expected_version'], key=action.idempotency_key,
                    run_id=identity.run_id, approval_id=action.approval_id, check=check)
        except Exception as error:
            # reference run 9: a bounded wait that ran out before skill_commit's check passed wrote no byte and
            # rolled the unit back, so a retryable no-effect failure (design 7.6). Anything later stays uncertain.
            if checked or not (busy(error) or isinstance(error, WorkspaceBusy)):
                raise
            return ToolOutcome.no_effect_failure(model_result=f'Nothing was published ({error}). Retry shortly.')
        return ToolOutcome.success(receipt=result, model_result={k:v for k,v in result.items() if k != 'files'})

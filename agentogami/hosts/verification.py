"""04.90 / brain-growth 4.7; design 8.1,10.2: trusted evidence and publication fence.

Hermes gates precede judges (goals.py:1493-1513); verification_evidence.py:557-590
invalidates evidence after edits. Here exact scoped revisions replace timestamps.
reference get_owned/reap_stale_run precautions retain owner predicates, run-first locks
and unknown COMMIT semantics. NamespaceStore remains the sole cap_ver SQL writer.
"""
from dataclasses import dataclass
from contextlib import asynccontextmanager

from sqlalchemy import or_, select

from agentogami.capabilities.tasks.adapter import fingerprint
from agentogami.capabilities.ver.criteria import ArtifactGate, EvalGate, SandboxGate, parse_gate
from agentogami.capabilities.ver.tool import result_key
from agentogami.contracts import (Allow, ApprovalStatus, Ask, ArtifactMissing, BlobRef, GuardViolation, NotFound,
    OperationStatus, PolicySpec, PrincipalKind, SpecRef, VerificationStatus)
from agentogami.hosts.task_schema import tasks, workspaces, files
from agentogami.hosts.verification_schema import results
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.replay import stored_action
from agentogami.kernel.dispatch.receipt import receipt_parts
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.consume import PolicyRefusal, current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.session_grants import _validate_current
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope
from agentogami.kernel.state.tables import operations, spec_snapshots
from agentogami.kernel.state.namespaces import NamespaceStore, _row


@dataclass(frozen=True)
class _VerificationFence:
    _service: object
    _registry: object

    async def __call__(self,uow,run_fence):
        return await self._service._publication_fence(self._registry)(uow,run_fence)


@dataclass(frozen=True)
class _VerificationTransaction:
    _transaction: object
    _store: object
    _action: object

    def _binding(self,table,key):
        self._store._check()
        tx = self._transaction
        tx._check()
        action = authorized_action()
        if (tx._store is not self._store._namespace or not tx._fenced or action is not self._action
                or action is None or action.prepared.tool!='verify_task'
                or table!='results' or key!=result_key(action.prepared.preconditions)):
            raise GuardViolation('verification receipt lookup differs from locked current task')
        return action.prepared.preconditions

    async def get(self,table,key):
        facts = self._binding(table,key)
        uow = self._transaction._unit
        # The namespace's read fence already holds the CURRENT task ACL lock.
        # Historical result membership is immutable evidence, not today's ACL.
        row = (await uow.session.execute(select(results).where(*in_scope(results,uow.scope),
            results.c.result_id==key,results.c.task_id==facts['task_id'],
            results.c.files_revision==facts['files_revision'],
            results.c.criteria_hash==facts['criteria_hash']))).mappings().first()
        self._binding(table,key)
        if row is not None and row['gate']=='judge':
            from agentogami.hosts.verification_judge import judge_receipt_valid
            if not await judge_receipt_valid(uow,row):
                raise GuardViolation('verification judge receipt lost its counted origin')
        return None if row is None else _row(row)

    async def insert(self,table,values):
        self._binding(table,values.get('result_id'))
        return await self._transaction.insert(table,values)


@dataclass(frozen=True)
class _VerificationStore:
    _namespace: object
    _service: object
    _fence: object
    _judge: object = None

    @property
    def judge_enabled(self):
        return self._judge is not None

    async def judge(self,facts):
        from agentogami.hosts.verification_judge import judge
        return await judge(self,facts)

    def _check(self):
        if (type(self._fence) is not _VerificationFence or self._fence._service is not self._service
                or self._namespace._fence is not self._fence or not self._namespace._fence_reads):
            raise GuardViolation('verification store lost its exact host publication fence')

    @property
    def current(self):
        self._check()
        return self._namespace.current

    @asynccontextmanager
    async def transaction(self):
        self._check()
        async with self._namespace.transaction() as tx:
            self._check()
            yield _VerificationTransaction(tx,self,authorized_action())


@dataclass(frozen=True)
class _VerificationContext(ClientToolContext):
    _verification_facts: object


class VerificationService:
    def __init__(self,*,units,fence,authority,artifacts,evaluation=None):
        self.units,self.fence,self.authority,self.artifacts = units,fence,authority,artifacts
        self.evaluation = evaluation   # 04.93: QualityEvaluation, the read side of the stored 04.98 report

    def store(self,namespace,*,judge=None):
        if (type(namespace) is not NamespaceStore or namespace._capability!='ver' or not namespace._fence_reads
                or type(namespace._fence) is not _VerificationFence or namespace._fence._service is not self):
            raise GuardViolation('verification requires its host-fenced namespace')
        return _VerificationStore(namespace,self,namespace._fence,judge)

    async def snapshot(self,uow,run,task_id,*,locked=False):
        stmt = select(tasks).where(*in_scope(tasks,uow.scope),tasks.c.task_id==task_id,
            or_(tasks.c.owner_subject_id==run.principal.subject_id,
                tasks.c.members.contains([run.principal.subject_id])))
        if locked: stmt = stmt.with_for_update()
        task = (await uow.session.execute(stmt)).mappings().first()
        if task is None: raise GuardViolation('verification task is unavailable')
        state = (await uow.session.execute(select(workspaces).where(*in_scope(workspaces,uow.scope),
            workspaces.c.task_id==task_id))).mappings().first()
        return task,state

    async def build_marker(self,uow,task_id):
        """04.93: the host's marker for a build task (or None for any other task). Never a model argument."""
        from agentogami.capabilities.quality import build_task_rows
        return await build_task_rows.read(uow.session,uow.scope.client_id,uow.scope.tenant_id,task_id)

    async def facts(self,uow,run,task_id,*,locked=False):
        task,state = await self.snapshot(uow,run,task_id,locked=locked)
        evidence = []
        evals = []
        for index,criterion in enumerate(task['done_criteria']):
            gate = parse_gate(criterion)
            item = {'gate':index,'kind':'unsupported' if gate is None else gate.gate,
                    'result':'unverified','references':[]}
            if isinstance(gate,ArtifactGate):
                key = None if state is None else state['manifest'].get(gate.path)
                row = (await uow.session.execute(select(files).where(*in_scope(files,uow.scope),
                    files.c.task_id==task_id,files.c.file_id==key,files.c.path==gate.path,
                    files.c.deleted.is_(False)))).mappings().first()
                item['result'] = 'failed'
                if row is not None and row['sha256']==gate.sha256:
                    ref = BlobRef(name=row['blob_name'],sha256=row['sha256'],size=row['size'])
                    try:
                        await self.artifacts.open(ref)
                    except ArtifactMissing:
                        pass
                    else:
                        item['result'] = 'passed'
                        item['references'] = [{'file_id':row['file_id'],'blob':ref.model_dump(mode='json')}]
            elif isinstance(gate,SandboxGate):
                from agentogami.hosts.verification_execution import sandbox_evidence
                observed = await sandbox_evidence(uow,task_id,state,gate.argv,self.artifacts)
                if observed is not None:
                    item.update(observed)
            elif isinstance(gate,EvalGate):
                # 04.93: only the stored report card of the acting human, never a promotion or approval.
                from agentogami.hosts.verification_eval import eval_evidence
                item.update(await eval_evidence(self.evaluation,run.principal,gate))
                evals.append((gate,item))
            evidence.append(item)
        marker = await self.build_marker(uow,task_id)
        if marker is not None:
            # 04.93: a build task also needs the golden-set evaluation of ITS candidate on the workspace's current
            # pin and the client's approval of that exact spec, both derived here from host state.
            from agentogami.hosts.verification_build import build_evidence
            evidence.extend(await build_evidence(self.evaluation,uow,run.principal,marker,evals))
        # Ported from hermes-agent@0a374d167 hermes_cli/goals.py:evaluate_after_turn
        # with changes: stored exact criteria and deterministic evidence only; no judge.
        status = ('unverified' if not evidence or any(g['result']=='unverified' for g in evidence)
                  else 'failed' if any(g['result']=='failed' for g in evidence) else 'passed')
        return {'task_id':task_id,'task_revision':task['revision'],
            'files_revision':0 if state is None else state['files_revision'],
            'manifest_hash':fingerprint({} if state is None else state['manifest']),
            'criteria_hash':fingerprint(task['done_criteria']),
            'members':sorted(set(task['members'])|{task['owner_subject_id']}),
            'result':status,'evidence':evidence}

    async def prepare(self,identity,spec,context,registry,args):
        if spec.name!='verify_task': raise GuardViolation('verification tool binding changed')
        async with self.units(scope_of(identity.principal)) as uow:
            run = await uow.runs.get(identity.run_id)
            if (run.principal!=identity.principal or run.session_id!=identity.session_id
                    or run.generation!=identity.generation):
                raise GuardViolation('verification run identity changed')
            facts = await self.facts(uow,run,args['task'])
        return _VerificationContext(context.deps,facts)

    def prepared_key(self,identity,prepared,tool):
        return result_key(prepared.preconditions) if tool.name=='verify_task' else None

    def mutation_fence(self,registry):
        return _VerificationFence(self,registry)

    def _publication_fence(self,registry):
        async def fence(uow,run_fence):
            # Adapt the existing TaskPreflight.mutation_fence admission/policy
            # checks verbatim in order: run, operation/frontier, policy, task.
            run = await self.fence(uow,run_fence)
            authority,call = namespace_context()
            action = authorized_action()
            if (authority is None or call is None or action is None or authority.capability!='ver'
                    or action.prepared.tool!='verify_task' or action.prepared.call_key[0]!=run.run_id
                    or action.generation!=run.generation):
                raise GuardViolation('verification publication lacks current dispatch authority')
            tool = registry.resolve(action.prepared.tool)
            operation = await OperationRepository(uow.session,uow.scope).by_call(*action.prepared.call_key)
            if (tool is None or operation is None or operation.status is not OperationStatus.ADMITTED
                    or operation.generation!=run.generation or operation.idempotency_key!=action.idempotency_key
                    or operation.approval_id!=action.approval_id or operation.grant_id!=action.grant_id):
                raise GuardViolation('verification publication differs from committed admission')
            prepared = stored_action(operation,authority.deps.identity,tool,action.prepared.call_key[1],
                                     action.prepared.model_dump(mode='json')['args'])
            if prepared!=action.prepared: raise GuardViolation('verification preparation changed')
            await check_frontier(uow,run.principal,prepared,tool)
            try:
                requester = await current_requester(self.authority,run.principal,tool)
            except PolicyRefusal:
                raise GuardViolation('verification requester is no longer authorized') from None
            revision = await current_revision(uow)
            if revision is None: raise GuardViolation('verification policy unavailable')
            decision = _evaluate(authority.deps.identity.model_copy(update={'principal':requester.principal,
                'policy_revision':revision.revision}),prepared,scope=run.scope,tool=tool,
                policy=PolicySpec.model_validate(revision.content),conditional_default=None)
            # Reuse TaskPreflight's current approval/grant validation. Policy
            # may add Ask even though the tool itself requires no approval.
            if not isinstance(decision,(Allow,Ask)):
                raise GuardViolation('verification policy refused publication')
            if operation.grant_id is not None:
                grant,reason = await _validate_current(uow,run,tool,revision,self.authority,
                    decision if isinstance(decision,Ask) else None,expected_id=operation.grant_id)
                if grant is None or reason is not None:
                    raise GuardViolation('verification session approval is no longer valid')
            if operation.approval_id is not None:
                try:
                    approval = await ApprovalRepository(uow.session,uow.scope).get(operation.approval_id)
                except (NotFound,ValueError):
                    raise GuardViolation('verification approval is unavailable') from None
                reviewer = await self.authority.current(run.client_id,run.tenant_id,approval.decided_by)
                if (approval.status is not ApprovalStatus.CONSUMED or approval.op_id!=operation.op_id
                        or approval.digest!=operation.digest or approval.tool_version!=tool.version
                        or approval.policy_revision!=revision.revision
                        or approval.requested_by!=run.principal.subject_id
                        or reviewer is None or reviewer.principal.kind is not PrincipalKind.USER
                        or (reviewer.principal.client_id,reviewer.principal.tenant_id,reviewer.principal.subject_id)
                           != (run.client_id,run.tenant_id,approval.decided_by)
                        or approval.reviewers.count!=1 or approval.reviewers.subject_id is not None
                        or not (reviewer.roles & approval.reviewers.roles)
                        or (approval.reviewers.not_requester and approval.decided_by==approval.requested_by)
                        or (isinstance(decision,Ask) and approval.reviewers!=decision.reviewers)):
                    raise GuardViolation('verification approval is no longer valid')
            elif isinstance(decision,Ask) and operation.grant_id is None:
                raise GuardViolation('verification publication requires approval')
            current = await self.facts(uow,run,prepared.args['task'],locked=True)
            if current!=prepared.model_dump(mode='json')['preconditions']:
                raise GuardViolation('verification evidence or task revision changed before publication')
            # Evidence may perform artifact I/O after the initial lease check.
            # Keep the task lock and recheck generation/expiry immediately before COMMIT.
            async def still_current():
                await self.fence(uow,run_fence)
            uow.before_commit(still_current)
            return run
        return fence

    async def read(self,uow,run):
        requested = (await uow.session.execute(select(operations).where(*in_scope(operations,uow.scope),
            operations.c.run_id==run.run_id,operations.c.tool=='verify_task')
            .order_by(operations.c.created_at,operations.c.op_id))).mappings().all()
        if not requested: return VerificationStatus.NOT_REQUESTED
        spec = (await uow.session.execute(select(spec_snapshots.c.spec).where(
            spec_snapshots.c.client_id==run.client_id,spec_snapshots.c.spec_hash==run.spec_hash))).scalar_one_or_none()
        if spec is None: return VerificationStatus.UNVERIFIED
        required_spec_ref = SpecRef(client_id=run.client_id, name=spec['name'],
                                    version=spec['version'], spec_hash=run.spec_hash)
        by_task = {}
        for operation in requested:
            by_task.setdefault(operation['args']['task'],[]).append(operation)
        unavailable = set()
        # All readers acquire the unique current task ACL locks in one global
        # order, before any evidence I/O or per-task result evaluation.
        for task_id in sorted(by_task):
            try:
                await self.snapshot(uow,run,task_id,locked=True)
            except GuardViolation:
                unavailable.add(task_id)
        statuses = []
        from agentogami.hosts.verification_evidence_reader import task_evidence
        for task_id in sorted(by_task):
            if task_id in unavailable:
                statuses.append(VerificationStatus.UNVERIFIED)
                continue
            try:
                evidence = await task_evidence(self, uow, run.principal, task_id,
                    history=by_task[task_id], required_spec_ref=required_spec_ref, prelocked=True)
            except GuardViolation:
                statuses.append(VerificationStatus.UNVERIFIED)
            else:
                statuses.append(evidence.status)
        return VerificationStatus('unverified' if 'unverified' in statuses else 'failed' if 'failed' in statuses else 'passed')

    async def status(self,run_id,principal):
        async with self.units(scope_of(principal)) as uow:
            run = await uow.runs.get(run_id)
            if run.principal.subject_id!=principal.subject_id: raise NotFound('verification run is unavailable')
            return await self.read(uow,run)

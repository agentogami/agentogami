"""04.99/quality4,5; design8.1: native immutable candidate publication.

Reuse the current quality fence, TaskExecutionAuthority, committed-build proof
and Composer/check report. No registration, live binding or oracle service.
"""
import asyncio

from agentogami.contracts import AgentSpec, GuardViolation, RunFence, ToolOutcome
from agentogami.capabilities.quality import candidate_rows as rows
from agentogami.capabilities.quality.candidate import CandidateRecord, CandidateRequest, transform
from agentogami.capabilities.quality.models import QualityScope, canonical, digest
from agentogami.capabilities.quality.workspace_arg import bound_args   
from agentogami.hosts.buildspec_validation import _report_agentspec
from agentogami.hosts.check import _checked_report
from agentogami.hosts.committed_build import read_committed_build
from agentogami.hosts.task_execution import TaskExecutionAuthority
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.policy import scope_of


class QualityCandidates:
    def __init__(self, *, composer, client, routes=None):
        self.composer, self.client, self.routes = composer, client, routes

    async def guard_before_root(self, binding, uow, run, action):
        if run.mode!='work' or run.cancel_requested:
            raise GuardViolation('candidate requires current Work authority')
        request = CandidateRequest.model_validate_json(canonical(bound_args(action.prepared)))
        task = TaskExecutionAuthority(units=binding.host.units,authority=binding.host.authority,
            clock=binding.host.clock)
        await task.task(uow,run,request.task,lock=True,tool='edit_candidate')

    def _base(self, products, principal, request):
        store = products.owned(principal,request.workspace_id)
        with store.writer(request.workspace_id):
            products.owned(principal,request.workspace_id)
            _, ref, manifest = read_committed_build(store,request.workspace_id,principal,
                store.status(request.workspace_id),client_root=self.client.root,refused=GuardViolation)
            base = AgentSpec.model_validate(manifest['spec'])
            if (ref!=request.base or ref.name!=request.workspace_id or ref.name!=base.name
                    or ref.version!=base.version or ref.spec_hash!=spec_hash(base)):
                raise GuardViolation('candidate base differs from the owned committed build')
            return base, digest(manifest)

    def _validate(self, spec):
        if self.routes is None:
            raise GuardViolation('candidate deployment ceiling is unavailable')
        self.routes.bounded(spec,_preparing_target=True)
        checked = _checked_report(spec,self.client.deploy,self.composer.validate(spec),
            _client_root=self.client.root)
        report = _report_agentspec(spec,self.client.deploy,source_hash=spec_hash(spec),mapping=None,report=checked)
        if not report.report.ok:
            raise GuardViolation('candidate failed current Composer validation')

    async def publish(self, binding, action):
        authority = binding.live(action)
        identity = authority.deps.identity
        request = CandidateRequest.model_validate_json(canonical(bound_args(action.prepared)))
        base, proof = await asyncio.to_thread(self._base,binding.host.products,identity.principal,request)
        if await self.composer._snapshot(request.base)!=base:
            raise GuardViolation('candidate base differs from its immutable Composer snapshot')
        scope = QualityScope(client_id=identity.principal.client_id,tenant_id=identity.principal.tenant_id,
            workspace_id=request.workspace_id,subject_id=identity.principal.subject_id)
        fence = RunFence(run_id=identity.run_id,generation=identity.generation)
        async with binding.host.units(scope_of(identity.principal)) as uow:
            await binding.check(uow,fence)
            await rows._root(uow.session,scope)
            parent = await rows.parent(uow.session,scope,request)
            if parent is not None and parent.base_proof_sha256!=proof:
                raise GuardViolation('candidate parent base proof changed')
            changed = transform(base if parent is None else parent.spec,request.operations)
            raw = changed.model_dump(mode='json')
            raw['version'] = digest([request.base.model_dump(mode='json'),request.parent,
                request.model_dump(mode='json')['operations']])
            changed = AgentSpec.model_validate(raw)
            await asyncio.to_thread(self._validate,changed)
            record = CandidateRecord(candidate_id=digest([scope.model_dump(mode='json'),action.prepared.op_id,
                request.model_dump(mode='json'),spec_hash(changed)]),
                scope=scope,request=request,spec=changed,spec_hash=spec_hash(changed),
                operations_sha256=digest(request.model_dump(mode='json')['operations']),base_proof_sha256=proof,
                op_id=action.prepared.op_id,idempotency_key=action.idempotency_key,
                action_digest=action.prepared.digest,run_id=identity.run_id,generation=identity.generation)
            result = await rows.append(uow.session,record)
            async def current():
                # This task lock was taken before the quality root. Recheck the
                # exact immutable source and current catalog after awaited work.
                run = await binding.host.fence(uow,fence)
                await self.guard_before_root(binding,uow,run,action)
                if await asyncio.to_thread(self._base,binding.host.products,identity.principal,request)!=(base,proof):
                    raise GuardViolation('candidate base changed before publication')
                await asyncio.to_thread(self._validate,changed)
                await binding.host.fence(uow,fence)
                binding.live(action)
                # Validation/filesystem awaits can outlive the last requester
                # lookup. Reuse the entire native check and its queued final
                # authority callback after those awaits, in this same UOW.
                await binding.check(uow,fence)
            uow.before_commit(current)
        # Live round 1, row 12 (p11 turn 5): the retest names the candidate by its spec reference, whose version is a digest
        # the receipt never gave; the brain guessed the candidate_id and was refused. `agent_version` is that exact reference.
        receipt = dict(candidate_id=result.candidate_id,spec_hash=result.spec_hash,
            operations_sha256=result.operations_sha256,base=request.base.model_dump(mode='json'),parent=request.parent,
            agent_version={'client_id':request.base.client_id,'name':result.spec.name,'version':result.spec.version,
                           'spec_hash':result.spec_hash})
        return ToolOutcome.success(receipt=receipt,model_result=receipt)

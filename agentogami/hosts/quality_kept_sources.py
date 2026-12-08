"""04.96: retained taskless kept-query samples under existing READ custody.

Only private authentic captures select this path. Reuse the bound declaration,
requester policy and credential owner's checks; never synthesize a READ action,
task, approval, CodeSession or new source request from a quality WRITE.
"""
from agentogami.adapters.sql import SqlBinding
from agentogami.capabilities.quality.models import canonical, digest, plain
from agentogami.contracts import AgentSpec, EffectClass, GuardViolation, PreparedAction, RunFence, SpecRef
from agentogami.hosts import credential_rows
from agentogami.hosts.buildspec_candidate import kept_query_candidate
from agentogami.hosts.credential_sql import locked_sql_rows
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.prepare import prepare
from agentogami.kernel.runtime.workspace_reads import verified_workspace
from agentogami.kernel.state import tables
from sqlalchemy import select


class QualityKeptSources:
    def __init__(self, kept, tasks):
        self.kept, self.tasks = kept, tasks

    async def read_capture(self,uow,run,workspace_id,source):
        return (await self.read_captures(uow,run,workspace_id,(source,)))[source.source_id]

    async def _select_kept(self,uow,run,workspace_id,sources):
        kept = self.kept
        authority,call = namespace_context()
        action = authorized_action()
        identity = kept._invocation(action,authority,call)
        run = await kept.source.fence(uow,RunFence(run_id=run.run_id,generation=run.generation))
        if (action.prepared.tool!='propose_cases' or action.prepared.effect is not EffectClass.WRITE_IDEMPOTENT
                or run.principal!=identity.principal or run.cancel_requested
                or (run.client_id,run.spec_hash)!=(kept.ref.client_id,kept.ref.spec_hash)):
            raise GuardViolation('kept source requester changed')
        workspace = await verified_workspace(uow,run)
        if workspace is None or workspace.workspace_id!=workspace_id:
            raise GuardViolation('kept source workspace changed')
        selected=[]
        for source in sources:
            row=await kept.source.captures.load(uow,run,workspace_id,source)
            facts=row['metadata']
            if facts.get('producer')!='kept_query':
                raise GuardViolation('kept source producer changed')
            prepared=PreparedAction.model_validate_json(canonical(facts['prepared']))
            if prepared.tool not in kept.declarations:
                raise GuardViolation('kept source declaration unavailable')
            binding,query=kept.declarations[prepared.tool]
            candidate=kept_query_candidate(binding,query)
            origin=await uow.runs.get(facts['run_id'])
            ref=SpecRef.model_validate(facts['spec_ref'])
            snapshot=(await uow.session.execute(select(tables.spec_snapshots.c.spec).where(
                tables.spec_snapshots.c.client_id==run.client_id,
                tables.spec_snapshots.c.spec_hash==ref.spec_hash))).scalar_one_or_none()
            original=None if snapshot is None else AgentSpec.model_validate(snapshot)
            origin_workspace=await verified_workspace(uow,origin)
            original_identity=identity.model_copy(update={'principal':origin.principal,'run_id':origin.run_id})
            arguments=kept.specs[prepared.tool].input_model.model_validate_json(canonical(plain(prepared.args)))
            exact=prepare(original_identity,kept.specs[prepared.tool],tool_call_id=prepared.call_key[1],
                args=arguments.model_dump(mode='python'))
            if (original is None or spec_hash(original)!=ref.spec_hash
                    or (ref.client_id,ref.name,ref.version)!=(run.client_id,original.name,original.version)
                    or origin.spec_hash!=ref.spec_hash or 'agentogami_kept_'+candidate['version'] not in original.tools.modules
                    or origin_workspace is None or origin_workspace.workspace_id!=workspace_id
                    or origin.principal.subject_id!=run.principal.subject_id
                    or origin.principal.kind!=run.principal.kind
                    or origin.principal.model_dump(mode='json')!=facts['principal']
                    or origin.scope.model_dump(mode='json')!=facts['source_scope']
                    or (origin.session_id,origin.root_run_id,origin.parent_run_id)!=(
                        facts['session_id'],facts['root_run_id'],facts['parent_run_id'])
                    or origin.generation<facts['generation'] or exact!=prepared
                    or facts['parent_op_id']!=prepared.op_id or facts['declaration']!=candidate
                    or facts['row_cap']!=query.row_cap or not 1<=query.row_cap<=200
                    or facts['workspace_id']!=workspace_id or facts['client_id']!=run.client_id
                    or facts['tenant_id']!=run.tenant_id or facts['subject_id']!=run.principal.subject_id
                    or source.source_id!='qs_'+digest(['sql',origin.run_id,facts['generation'],
                        prepared.op_id,prepared.call_key[1]])):
                raise GuardViolation('kept source origin or declaration changed')
            query.bind(dict(prepared.args),run.tenant_id)
            current=await kept.source.authority.current(binding.client_id,binding.tenant_id,binding.subject_id)
            if current is None:
                raise GuardViolation('kept source credential owner unavailable')
            owner=current.principal
            await kept._source_scope(uow,run,identity,prepared,owner)
            selected.append((source,row,prepared,binding,owner))
        kept._invocation(action,authority,call)
        return selected

    async def read_captures(self,uow,run,workspace_id,sources):
        authority,call=namespace_context()
        self.kept._invocation(authorized_action(),authority,call)
        captures=self.kept.source.captures
        if captures is None or any(source.kind!='sql' for source in sources):
            raise GuardViolation('quality captured source is unavailable')
        groups={'kept_query':[],None:[]}
        for source in sources:
            row=await captures.load(uow,run,workspace_id,source)
            producer=row['metadata'].get('producer')
            if producer not in groups:
                raise GuardViolation('quality captured source producer changed')
            groups[producer].append(source)
        if groups[None] and self.tasks is None:
            raise GuardViolation('quality task source is unavailable')
        # Existing task scope locks MUST precede every credential, including
        # kept queries with a distinct owner or an SSH companion. Reuse the
        # task reader's exact selection, then lock the combined refs once.
        task_rows=(await self.tasks._select_captures(uow,run,workspace_id,groups[None]) if groups[None] else ())
        kept_rows=await self._select_kept(uow,run,workspace_id,groups['kept_query'])
        owners={}
        for binding,owner,service in (
                *((item[4],run.principal,self.tasks.source._credentials) for item in task_rows),
                *((item[3],item[4],self.kept.source.credentials) for item in kept_rows)):
            refs=(binding.credential.secret,)+(() if binding.ssh is None else (binding.ssh.credential.secret,))
            for ref in refs:
                prior=owners.get(ref)
                if prior is not None and prior[0].subject_id!=owner.subject_id:
                    raise GuardViolation('quality source credential owner changed')
                owners[ref]=(owner,service)
        for ref,(owner,service) in sorted(owners.items()):
            await service._authorize(uow,owner)
            await credential_rows.owned(uow,ref,owner,lock=True)
        result=(await self.tasks.read_captures(uow,run,workspace_id,groups[None]) if task_rows else {})
        # These checks acquire only the exact credential keys already held.
        # Re-read owner authority after all row waits, then the READ requester.
        for source,row,prepared,binding,owner in kept_rows:
            service=self.kept.source.credentials
            await service._authorize(uow,owner)
            if binding.ssh is not None:
                _,matches=await locked_sql_rows(service,uow,owner,binding)
            else:
                current=await credential_rows.owned(uow,binding.credential.secret,owner,lock=True)
                try:
                    matches=(current is not None and str(current['revision'])==binding.credential_version
                        and current['kind']==binding.destination.driver
                        and binding==SqlBinding.from_metadata(owner.client_id,owner.tenant_id,owner.subject_id,
                            binding.credential,current['revision'],current['destination']))
                except ValueError:
                    # A malformed stored destination is a changed credential, not a retryable tool error.
                    matches=False
            if not matches:
                raise GuardViolation('kept source credential changed')
        # Owner/reviewer awaits in95 end before this method is called again
        # at final use; the same source/requester guard is reused each time.
        authority,call=namespace_context()
        for source,row,prepared,binding,owner in kept_rows:
            await self.kept._source_scope(uow,run,authority.deps.identity,prepared,owner)
            result[source.source_id]=row
        self.kept._invocation(authorized_action(),authority,call)
        return result

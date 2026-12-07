"""04.24: exact approved skill set through the existing task workspace writer.

Reuse SandboxOutputs' private NamespaceStore adapter: the same SQL transaction
and Workspace.write_many publish immutable files, pin and receipt atomically.
There is no GitHub client here; verify_task/open_pr retain their own approval.

item 10 S4b: with the host's owned write port (a native filesystem store) each
approved file's bytes follow intent -> write -> publish. The intent commits in a
unit with this task's real authority (`_SkillTaskStore._fence`), the port writes
exactly that plan with no unit open, and the SAME intent is published in the
transaction that inserts the file's `files` row. A custom store keeps bytes-first.
"""
from contextlib import asynccontextmanager
import hashlib
import json

from sqlalchemy import select

from agentogami.capabilities.tasks.workspace import Workspace
from agentogami.contracts import CapabilityStoreContext, GuardViolation, ToolOutcome
from agentogami.hosts.task_artifacts import owned_artifact_writes, publish_owned, write_owned
from agentogami.hosts.task_schema import files, task_tables
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import lock_exclusive
from agentogami.kernel.state.advisory import busy
from agentogami.kernel.state.namespaces import NamespaceStore, _NamespaceTransaction
from agentogami.kernel.state.repositories import in_scope


def package_files(package):
    prefix = 'skills/proposals/'+package['name']+'/'+package['pin'][7:]
    result = {prefix+'/'+p:t for p,t in package['files'].items()}
    result[prefix+'.json'] = json.dumps({'path':prefix,'hash':package['pin'],'listed':True},
        sort_keys=True,separators=(',',':'))
    return result


async def receipt(bound, identity, action, package):
    """Read an immutable same-key task receipt; never invent write authority."""
    task = action.prepared.preconditions['task_id']
    key = 'skill:'+action.idempotency_key
    expected = package_files(package)
    async with bound.host.units(scope_of(identity.principal)) as uow:
        rows = (await uow.session.execute(select(files).where(*in_scope(files,uow.scope),
            files.c.task_id==task,files.c.write_key==key))).mappings().all()
    if not rows:
        return None
    if (len(rows)!=len(expected) or {r['path'] for r in rows}!=set(expected)
            or any(r['deleted'] or r['sha256']!=hashlib.sha256(expected[r['path']].encode()).hexdigest()
                or r['size']!=len(expected[r['path']].encode()) or r['receipt']!=rows[0]['receipt'] for r in rows)):
        raise GuardViolation('skill task receipt binding changed')
    return {'task_id':task,'pin':package['pin'],'repository':action.prepared.preconditions['repository'],
        **rows[0]['receipt'],'next':'verify_task, then open_pr with the exact verified task snapshot'}


async def stage(bound, identity, action, package):
    plan = package_files(package)
    store = _SkillTaskStore(bound, identity, action, plan)
    workspace = Workspace(store,artifacts=_SkillTaskArtifacts(store))
    try:
        await workspace.write_many(action.prepared.preconditions['task_id'],
            {p:{'content':t,'base_hash':None} for p,t in plan.items()},write_key='skill:'+action.idempotency_key)
    except Exception as error:
        # reference run 9: a bounded lock wait that ran out in the FIRST unit (no intent, blob or files row
        # yet; its rollback leaves nothing) is a retryable no-effect failure (design 7.6). A later unit's may follow
        # an owned intent or blob, so it stays uncertain.
        if store.fences != 1 or not busy(error):
            raise
        return ToolOutcome.no_effect_failure(model_result=f'Nothing was published ({error}). Retry shortly.')
    return await receipt(bound,identity,action,package)


class _SkillTaskStore:
    def __init__(self,bound,identity,action,plan):
        self.bound,self.identity,self.action,self.plan=bound,identity,action,plan
        # The owned port (None for a custom store) and the blobs written but not yet published.
        self.writes=owned_artifact_writes(bound.host.artifacts,getattr(bound.host,'products',None))
        self.written={}
        self.fences=0  # units opened under this publication's authority (stage: only the first one wrote nothing)
        self.base=NamespaceStore('tasks',task_tables(),units=bound.host.units,fence=self._fence,
            authority=namespace_context)

    def __getattr__(self,name):
        return getattr(self.base,name)

    def _authority(self):
        return self.bound._live(self.action)[0]

    @property
    def current(self):
        deps=self._authority().deps
        return CapabilityStoreContext(principal=deps.identity.principal,session_id=deps.identity.session_id,
            run_id=deps.identity.run_id,scope=deps.scope)

    async def _fence(self,uow,fence):
        self.fences+=1
        await self.bound._run(uow,self.identity)
        await lock_exclusive(uow)
        run=await self.bound._check(uow,self.identity,self.action,None)
        # Same retained transaction/locks as TaskPreflight.mutation_fence:
        # awaited blob/SQL work cannot move the actual COMMIT beyond the
        # current lease, owner, staff approval, task or repository authority.
        async def current():
            await self.bound._check(uow,self.identity,self.action,None)
        uow.before_commit(current)
        return run

    @asynccontextmanager
    async def transaction(self):
        authority=self._authority()
        _,call=namespace_context()
        tx=_SkillTaskTransaction(self,authority,call)
        async with self.bound.host.units(scope_of(self.identity.principal)) as uow:
            tx._unit=uow
            uow.before_commit(tx._before_commit)
            try:
                await tx._write()
                yield tx
            finally:
                tx._body_open=False
        tx._closed=True


class _SkillTaskTransaction(_NamespaceTransaction):
    async def insert(self,table,values):
        task=self._store.action.prepared.preconditions['task_id']
        if values.get('task_id')!=task:
            raise GuardViolation('skill task publication changed ownership root')
        if table=='files':
            path=values.get('path')
            content=self._store.plan.get(path)
            if (content is None or values.get('write_key')!='skill:'+self._store.action.idempotency_key
                    or values.get('deleted') is not False
                    or values.get('sha256')!=hashlib.sha256(content.encode()).hexdigest()
                    or values.get('size')!=len(content.encode())):
                raise GuardViolation('skill task file is outside its exact approved plan')
        elif table!='workspaces' or set(values.get('manifest',{}))!=set(self._store.plan):
            raise GuardViolation('skill task cannot insert unrelated capability state')
        row=await super().insert(table,values)
        if table=='files' and self._store.writes is not None:
            blob=self._store.written.pop(values.get('blob_name'),None)
            if (blob is None or blob.intent.sha256!=values['sha256'] or blob.intent.size!=values['size']
                    or blob.run_id!=self._store.identity.run_id):
                raise GuardViolation('skill task file lacks its owned write')
            await publish_owned(self._unit,blob)  # the intent turns published with the files row
        return row

    async def compare_and_set(self,table,key,*,expected_revision,values):
        if table!='workspaces' or key!=self._store.action.prepared.preconditions['task_id']:
            raise GuardViolation('skill task can change only its workspace manifest')
        prior=(await self.get(table,key))['manifest']
        actual=values.get('manifest',{})
        if (set(actual)!=set(prior)|set(self._store.plan)
                or any(actual[p]!=value for p,value in prior.items())):
            raise GuardViolation('skill task cannot overwrite existing task files')
        return await super().compare_and_set(table,key,expected_revision=expected_revision,values=values)


class _SkillTaskArtifacts:
    def __init__(self,store):
        self.store=store

    async def put(self,scope,data,media_type):
        store=self.store
        if scope!=scope_of(store.identity.principal) or data not in {t.encode() for t in store.plan.values()}:
            raise GuardViolation('skill task artifact is outside its approved plan')
        if store.writes is not None:
            async def authority(uow):
                await store._fence(uow,None)
            blob=await write_owned(store.writes,store.bound.host.units,scope,store.identity,data,authority)
            store.written[blob.ref.name]=blob
            return blob.ref
        async with store.bound.host.units(scope) as uow:
            await store._fence(uow,None)
            ref=await store.bound.host.artifacts.put(scope,data,media_type)
            await store.bound._check(uow,store.identity,store.action,None)
        return ref

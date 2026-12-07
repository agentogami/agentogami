"""04.96: one private source writer on the helper's already-owned connection.

Port95's static scoped journal/root checks. This is completion evidence only;
it never approves a case, a fixture, delivery, or another source request.
"""
import asyncio
import json

from sqlalchemy import select

from agentogami.capabilities.quality.models import canonical,digest
from agentogami.capabilities.quality.source_capture_rows import ensure_workspace,insert_capture
from agentogami.capabilities.quality.tables import source_captures,workspaces
from agentogami.contracts import EffectClass,GuardViolation
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.runtime.workspace_reads import verified_workspace
from agentogami.kernel.state.repositories import in_scope


class QualitySourceCaptures:
    def __init__(self,products):
        self.products=products

    async def record(self,uow,run,action,*,kind,metadata,payload,row_cap):
        authority,call=namespace_context()
        if (authorized_action() is not action or action.prepared.effect is not EffectClass.READ
                or authority is None or call is None or not authority.active or not call.active
                or call.authority is not authority or call.task.done() or authority.cancelled()
                or authority.deps.stop.is_set() or authority.deps.identity.run_id!=run.run_id
                or authority.deps.identity.generation!=run.generation
                or run.principal!=authority.deps.identity.principal
                or (uow.scope.client_id,uow.scope.tenant_id)!=(run.client_id,run.tenant_id)):
            raise GuardViolation('quality capture lacks its actual live source READ')
        if (kind not in {'sql','http','woocommerce'} or type(row_cap) is not int or not 1<=row_cap<=200
                or payload.get('ok') is not True or not isinstance(payload.get('rows'),(list,tuple))
                or len(payload['rows'])>row_cap):
            raise GuardViolation('quality source exceeds its effective sample bounds')
        workspace=await verified_workspace(uow,run)
        if workspace is None:
            raise GuardViolation('quality source lacks its authenticated workspace')
        wid=workspace.workspace_id
        await asyncio.to_thread(self.products.owned,run.principal,wid)
        # The caller already owns run -> policy -> task -> sorted credentials.
        # Never open a second UOW or reacquire those locks on another connection.
        await ensure_workspace(uow,client_id=run.client_id,tenant_id=run.tenant_id,workspace_id=wid,
            owner_subject_id=run.principal.subject_id)
        root=(await uow.session.execute(select(workspaces).where(*in_scope(workspaces,uow.scope),
            workspaces.c.workspace_id==wid).with_for_update())).mappings().one()
        if root['state']!='active' or root['owner_subject_id']!=run.principal.subject_id:
            raise GuardViolation('quality workspace is unavailable')
        facts=metadata
        if (facts.get('workspace_id')!=wid or facts.get('client_id')!=run.client_id
                or facts.get('tenant_id')!=run.tenant_id or facts.get('subject_id')!=run.principal.subject_id
                or facts.get('row_cap')!=row_cap):
            raise GuardViolation('quality sanitized source metadata changed')
        content=json.loads(canonical({'kind':kind,'metadata':facts,'payload':payload}))
        # NET-NEW2MiB: bound one private sample plus request/source metadata;
        # existing SQL node/string limits apply before this UTF-8 byte ceiling.
        if len(canonical(content))>2*1024*1024:
            raise GuardViolation('quality source exceeds its serialized sample bounds')
        capture_id='qs_'+digest([kind,run.run_id,run.generation,facts['parent_op_id'],action.prepared.call_key[1]])
        sha=digest(content)
        prior=(await uow.session.execute(select(source_captures).where(*in_scope(source_captures,uow.scope),
            source_captures.c.capture_id==capture_id))).mappings().first()
        if prior is not None:
            if (prior['workspace_id']!=wid or prior['owner_subject_id']!=run.principal.subject_id
                    or prior['sha256']!=sha or prior['kind']!=kind or prior['metadata']!=content['metadata']
                    or prior['payload']!=content['payload']):
                raise GuardViolation('quality immutable source completion changed')
        else:
            await insert_capture(uow,client_id=run.client_id,tenant_id=run.tenant_id,capture_id=capture_id,
                workspace_id=wid,owner_subject_id=run.principal.subject_id,kind=kind,
                metadata=content['metadata'],payload=content['payload'],sha256=sha)
        async def current_owner():
            await asyncio.to_thread(self.products.owned,run.principal,wid)
        uow.before_commit(current_owner)
        return {'kind':kind,'source_id':capture_id,'sha256':sha}

    async def load(self,uow,run,workspace_id,source):
        # No capture lock before the quality root: purge takes that root first.
        # Captures are immutable; final95 root + repeated exact hash validation
        # retain deletion safety without a capture->root deadlock inversion.
        row=(await uow.session.execute(select(source_captures).where(*in_scope(source_captures,uow.scope),
            source_captures.c.capture_id==source.source_id,source_captures.c.workspace_id==workspace_id,
            source_captures.c.owner_subject_id==run.principal.subject_id,
            source_captures.c.kind==source.kind))).mappings().first()
        if (row is None or row['sha256']!=source.sha256 or digest({'kind':row['kind'],
                'metadata':row['metadata'],'payload':row['payload']})!=source.sha256):
            raise GuardViolation('quality captured source is unavailable')
        return row

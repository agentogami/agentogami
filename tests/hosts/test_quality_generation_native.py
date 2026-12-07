"""04.96: the actual native generator shares95's draft CAS and human approval."""
import json
import hashlib
from collections import Counter

import pytest
from sqlalchemy import select, delete
from sqlalchemy.exc import DBAPIError

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who
from test_api import api_db, no_network
from test_brain_mounting_union import _serve, _turn, _results
from test_quality_native import build_call, built, configured
from agentogami.capabilities.quality.generation import GenerationRequest
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.contracts import GuardViolation
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


def test_quality_native_generation_accepts_first_creation_null_revision():
    request = GenerationRequest.model_validate({
        'workspace_id':'w','draft_id':'d','expected_revision':None,
        'sources':[],'tiles':['orders'],'settings':{'computations':[]}})
    assert request.expected_revision is None


@pytest.mark.postgres
def test_quality_native_proposal_first_cas_and_real_human_publication(brain_api_db,brain_client,tmp_path):
    settings,client,products = configured(brain_api_db,tmp_path,brain_client)
    wid = products.create(_who(settings.client_id))
    base = {'workspace_id':wid,'draft_id':'generated','sources':[],'tiles':['orders']}
    generated = {}
    async def publish(_):
        return ToolCall('approve_quality_set',{'workspace_id':wid,'draft_id':'generated',
            'expected_revision':0,'payload':generated['payload']})
    model = CensusTransport('anthropic',[build_call(products,wid),Text('Built'),
        ToolCall('propose_cases',{**base,'expected_revision':None}),Text('Drafted'),
        publish,Text('Published'),
        ToolCall('propose_cases',{**base,'tiles':['changed'],'expected_revision':7}),Text('Refused')])
    async def scenario():
        async with _serve(settings,client,products,model) as (api,kernel):
            declared,_ = kernel.composer._assembled_tools(kernel.spec_ref)
            assert 'propose_cases' in {tool.name for tool in declared}, 'native quality generation is absent'
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',headers=_headers(),json={'selected_mode':'work'})
            build = await built(api,kernel,wid,'generation-build')   # The one client card
            await _turn(api,kernel,wid,'generation-first')
            assert not any(item.get('is_error') for item in _results(model)), _results(model)
            async with kernel.host.engine.connect() as conn:
                original = dict((await conn.execute(select(drafts).where(drafts.c.workspace_id==wid,drafts.c.draft_id.notlike('%:%')))).mappings().one())
                assert original['revision']==0 and original['state']=='draft'
                assert len(original['payload']['cases'])==10
                assert all(case['tile']=='orders' and case['source']=='scenario' for case in original['payload']['cases'])
                assert not (await conn.execute(select(versions).where(versions.c.workspace_id==wid))).all()
            generated['payload'] = original['payload']
            await _turn(api,kernel,wid,'generation-publication')
            # No card; the generated set is published under the client's build approval
            assert not (await api.get('/api/approvals',headers=_headers())).json()
            async with kernel.host.engine.connect() as conn:
                rows = (await conn.execute(select(versions).where(versions.c.workspace_id==wid))).mappings().all()
            assert len([row for row in rows if row['kind']=='case'])==10
            assert len([row for row in rows if row['kind']=='set'])==1
            assert all(row['approval_id']==build['approval_id'] for row in rows)
            async with kernel.host.engine.connect() as conn:
                approved = dict((await conn.execute(select(drafts).where(drafts.c.workspace_id==wid,drafts.c.draft_id.notlike('%:%')))).mappings().one())
            # P8: a stale revision is refused by name in the draft's own transaction: no effect, and the run goes on
            stale = await _turn(api,kernel,wid,'generation-stale')
            assert 'quality draft revision changed: draft' in json.dumps(_results(model)[-1])
            assert (await kernel.runtime.result(stale,_who(settings.client_id))).status.value=='completed'
            async with kernel.host.engine.connect() as conn:
                unchanged = dict((await conn.execute(select(drafts).where(drafts.c.workspace_id==wid,drafts.c.draft_id.notlike('%:%')))).mappings().one())
                assert unchanged==approved, 'failed proposal altered its prior draft'
                assert [dict(row) for row in (await conn.execute(select(versions).where(versions.c.workspace_id==wid))).mappings()]==[dict(row) for row in rows]
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('cancel',[False,True])
def test_quality_native_generation_lost_reply_reuses_exact_draft(pg_schema,tmp_path,monkeypatch,cancel):
    from agentogami.testing.quality import native_quality_case
    from agentogami.testing.lost_response import registered_fixtures, lost_response
    composition = native_quality_case(pg_schema,tmp_path,monkeypatch)
    [fixture] = [item for item in registered_fixtures(composition) if item.spec.name=='propose_cases']
    proof = lost_response(composition,pg_schema,fixture,cancel=cancel)
    assert proof.calls==(('send',) if cancel else ('send','send'))


@pytest.mark.postgres
@pytest.mark.parametrize('unique_sources',[2,4])
def test_quality_native_generation_reads_each_upload_linearly_including_duplicates(
        brain_api_db,brain_client,tmp_path,monkeypatch,unique_sources):
    from tests.capabilities.test_quality_generation import MODEL_CASE
    settings,client,products = configured(brain_api_db,tmp_path,brain_client)
    wid = products.create(_who(settings.client_id))
    sources,reads = [],Counter()
    async def propose(_):
        return ToolCall('propose_cases',{'workspace_id':wid,'draft_id':'linear','expected_revision':None,
            'sources':[*sources,sources[0]],'tiles':[MODEL_CASE['tile']]})
    model = CensusTransport('anthropic',[propose,Text('Drafted')])
    async def scenario():
        async with _serve(settings,client,products,model) as (api,kernel):
            for index in range(unique_sources):
                raw = json.dumps([{**MODEL_CASE,'input':f'Uploaded question {index}'}]).encode('utf-8')
                response = await api.post(f'/api/sessions/brain:{wid}/attachments',headers=_headers(),
                    files=[('files',(f'questions-{index}.json',raw,'application/json'))])
                assert response.status_code==201,response.text
                [catalog] = response.json()
                sources.append(dict(kind='upload',source_id=catalog['artifact_ref'],
                    sha256=hashlib.sha256(raw).hexdigest()))
            async with kernel.host.engine.connect() as conn:
                text_names = (await conn.execute(select(tables.artifacts.c.name).where(
                    tables.artifacts.c.artifact_id.in_(select(tables.attachment_sources.c.text_artifact_id).where(
                        tables.attachment_sources.c.artifact_id.in_([source['source_id'] for source in sources])))))).scalars().all()
            assert len(text_names)==unique_sources
            original_open = kernel.host.artifacts.open
            async def counted_open(ref):
                if ref.name in text_names:
                    reads[ref.name]+=1
                return await original_open(ref)
            monkeypatch.setattr(kernel.host.artifacts,'open',counted_open)
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',headers=_headers(),json={'selected_mode':'work'})
            await _turn(api,kernel,wid,'generation-linear')
            assert not any(item.get('is_error') for item in _results(model)),_results(model)
            # Each requested entry needs one preparation read and BOTH final
            # same-UOW custody checks. Observing current authority adds no blob
            # work. The repeated entry remains bounded even though cases dedupe.
            assert sum(reads.values())==3*(unique_sources+1),dict(reads)
            assert sorted(reads.values())==[3]*(unique_sources-1)+[6],dict(reads)
            async with kernel.host.engine.connect() as conn:
                [draft] = (await conn.execute(select(drafts).where(drafts.c.workspace_id==wid,drafts.c.draft_id.notlike('%:%')))).mappings().all()
                assert draft['state']=='draft' and draft['revision']==0
                assert len([case for case in draft['payload']['cases'] if case['source']=='client'])==unique_sources
                assert not (await conn.execute(select(versions).where(versions.c.workspace_id==wid))).all()
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('custody',['ok','removed','locked'])
def test_quality_native_upload_keeps_source_custody_through_draft_commit(brain_api_db,brain_client,tmp_path,monkeypatch,custody):
    from agentogami.capabilities.quality.service import QualityService
    from agentogami.kernel.state.namespaces import _NamespaceTransaction
    from tests.capabilities.test_quality_generation import MODEL_CASE
    settings,client,products = configured(brain_api_db,tmp_path,brain_client)
    wid = products.create(_who(settings.client_id))
    source,active,observed = {},{},[]
    raw = json.dumps([MODEL_CASE]).encode('utf-8')
    async def propose(_):
        return ToolCall('propose_cases',{'workspace_id':wid,'draft_id':'upload','expected_revision':None,
            'sources':[source],'tiles':[MODEL_CASE['tile']]})
    model = CensusTransport('anthropic',[propose,Text('Drafted')])
    original_stage = QualityService.stage
    async def after_observation(service,action,**kwargs):
        if action.prepared.tool=='propose_cases' and custody=='removed':
            # Fault at the gap after generation's last successful observation.
            async with active['kernel'].host.engine.begin() as conn:
                await conn.execute(delete(tables.attachment_sources).where(
                    tables.attachment_sources.c.artifact_id==source['source_id']))
            observed.append('removed_after_observation')
        return await original_stage(service,action,**kwargs)
    monkeypatch.setattr(QualityService,'stage',after_observation)
    original_insert = _NamespaceTransaction.insert
    async def at_cas(tx,alias,value):
        if alias=='drafts' and value.get('draft_id')=='upload' and custody=='locked':
            # NOWAIT causally proves another transaction cannot revoke the
            # selected association while the draft's transaction is pending.
            with pytest.raises(DBAPIError) as denied:
                async with active['kernel'].host.engine.begin() as conn:
                    await conn.execute(select(tables.attachment_sources).where(
                        tables.attachment_sources.c.artifact_id==source['source_id']).with_for_update(nowait=True))
            assert denied.value.orig.sqlstate=='55P03'
            observed.append('locked_through_cas')
        return await original_insert(tx,alias,value)
    monkeypatch.setattr(_NamespaceTransaction,'insert',at_cas)
    async def scenario():
        async with _serve(settings,client,products,model) as (api,kernel):
            active['kernel']=kernel
            response = await api.post(f'/api/sessions/brain:{wid}/attachments',headers=_headers(),
                files=[('files',('questions.json',raw,'application/json'))])
            assert response.status_code==201,response.text
            [catalog] = response.json()
            source.update(kind='upload',source_id=catalog['artifact_ref'],sha256=hashlib.sha256(raw).hexdigest())
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',headers=_headers(),json={'selected_mode':'work'})
            if custody=='removed':
                with pytest.raises(GuardViolation,match='quality upload is unavailable'):
                    await _turn(api,kernel,wid,'generation-upload')
                assert observed==['removed_after_observation']
            else:
                await _turn(api,kernel,wid,'generation-upload')
                assert observed==(['locked_through_cas'] if custody=='locked' else [])
            async with kernel.host.engine.connect() as conn:
                rows = (await conn.execute(select(drafts).where(drafts.c.workspace_id==wid,drafts.c.draft_id.notlike('%:%')))).mappings().all()
                assert not (await conn.execute(select(versions).where(versions.c.workspace_id==wid))).all()
                ops = (await conn.execute(select(tables.operations).where(tables.operations.c.tool=='propose_cases',
                    tables.operations.c.client_id==settings.client_id,
                    tables.operations.c.args['workspace_id'].astext==wid))).mappings().all()
            # A guarded body refusal keeps the existing conservative unknown
            # outcome; this source check does not invent a no-effect receipt.
            assert len(ops)==1 and ops[0]['status']==('unknown' if custody=='removed' else 'succeeded')
            if custody=='removed':
                assert not rows,'revoked source produced a draft from its earlier observation'
            else:
                [draft]=rows
                assert draft['revision']==0 and draft['state']=='draft'
                [uploaded]=[case for case in draft['payload']['cases'] if case['source']=='client']
                assert uploaded['expected']==MODEL_CASE['expected']
                assert json.loads(uploaded['provenance'])['source_sha256']==source['sha256']
    run_async(scenario())

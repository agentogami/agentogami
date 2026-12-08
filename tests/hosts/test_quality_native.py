"""04.95: actual governed publication, authentic human decision, protected state."""
from dataclasses import replace
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who
from test_api import api_db, no_network
from test_brain_mounting_union import _configure, _results, _serve, _turn
from tests.capabilities.test_quality_sets import CASE
from tests.capabilities.test_quality_sets import FIXTURE
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.contracts import PolicyApprovalSpec, ReviewersSpec
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


def configured(schema,tmp,root,*,inject=True):
    """`inject=False` keeps the packaged brain's spec as shipped. no reviewer rule is added for the set and fixture
    publications (the client's build approval authorizes them); `inject` only sets the quality idempotency window."""
    settings,client,products = _configure(schema,tmp,root)
    if not inject:
        return settings,client,products
    client = replace(client,spec=client.spec.model_copy(update={
        'capabilities':{**client.spec.capabilities,'quality':{'idempotency_window_s':300.0}}}))
    return settings,client,products


BUILD_CONTENT = json.dumps({'v':1,'toggles':{},'system_prompt':'Answer the supplied case.','dials':{'max_cost_usd':0.5}})


def build_call(products,wid):
    """The design the client builds first (its approval then authorizes the set, the fixture and the self-test)."""
    import hashlib
    products.store().write_file(wid,'design/proposed-spec.json',BUILD_CONTENT,authority='brain')
    return ToolCall('brain.build_agent',{'workspace_id':wid,'spec_hash':'sha256:'+hashlib.sha256(BUILD_CONTENT.encode()).hexdigest()})


async def built(api,kernel,wid,key='quality-build'):
    """The client's one build card: choose "Act with approvals", run the scripted build_agent turn, approve its card."""
    chosen = await api.put(f'/api/workspaces/{wid}/composition/profile',headers=_headers(),
        json={'profile':'act','expected_revision':0})
    assert chosen.status_code==200, chosen.text
    return await approve_card(api,kernel,await _turn(api,kernel,wid,key),'build')


async def approve_card(api,kernel,run,name):
    """The client's click on the one card `run` waits on, then the run resumes."""
    pending = [item for item in (await api.get('/api/approvals',headers=_headers())).json() if item['run_id']==run]
    assert len(pending)==1, (name, pending)
    decided = await api.post(f"/api/approvals/{pending[0]['approval_id']}",headers=_headers(),
        json={'decision':'approve','revision':pending[0]['revision']})
    assert decided.status_code==200, decided.text
    [lease] = await kernel.runtime.claim('quality-'+name,1)
    await kernel.runtime.execute(lease)
    return pending[0]


@pytest.mark.postgres
@pytest.mark.parametrize('kind',['set','fixture'])
def test_quality_publication_is_authorized_by_the_clients_build_approval(brain_api_db,brain_client,tmp_path,kind):
    """The client confirms once, on the build card. A set or fixture publication opens no card of its own: before
    a committed build it is refused by name, and after the client approved the build card every published version names
    that approval (approval_id stays NOT NULL and points to it)."""
    import hashlib
    from agentogami.kernel.state import tables
    settings,client,products = configured(brain_api_db,tmp_path,brain_client)
    wid = products.create(_who(settings.client_id))
    content = json.dumps({'v':1,'toggles':{},'system_prompt':'Answer the supplied case.','dials':{'max_cost_usd':0.5}})
    products.store().write_file(wid,'design/proposed-spec.json',content,authority='brain')
    payload = {'cases':[CASE],'settings':{}} if kind=='set' else FIXTURE
    base = {'workspace_id':wid,'draft_id':'first','payload':payload}
    publish = ToolCall('approve_quality_'+kind,{**base,'expected_revision':0})
    model = CensusTransport('anthropic',[
        ToolCall('stage_quality_'+kind,{**base,'expected_revision':None}),Text('Drafted'),
        publish,Text('Refused'),
        ToolCall('brain.build_agent',{'workspace_id':wid,'spec_hash':'sha256:'+hashlib.sha256(content.encode()).hexdigest()}),
        Text('Built'),
        publish,Text('Published')])
    async def scenario():
        async with _serve(settings,client,products,model) as (api,kernel):
            declared,_ = kernel.composer._assembled_tools(kernel.spec_ref)
            assert {'stage_quality_set','approve_quality_set'} <= {tool.name for tool in declared}, 'quality native authoring is absent'
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',headers=_headers(),json={'selected_mode':'work'})
            chosen = await api.put(f'/api/workspaces/{wid}/composition/profile',headers=_headers(),
                json={'profile':'act','expected_revision':0})
            assert chosen.status_code==200, chosen.text
            await _turn(api,kernel,wid,'quality-draft')
            async with kernel.host.engine.connect() as conn:
                draft = (await conn.execute(select(drafts).where(drafts.c.workspace_id==wid))).mappings().one()
                assert draft['state']=='draft' and draft['revision']==0
            refused_run = await _turn(api,kernel,wid,'quality-before-build')
            # a bare named refusal the designer reads; nothing was written and the session goes on
            assert 'quality publication requires a committed build of this workspace' in json.dumps(_results(model)[-1])
            assert (await kernel.runtime.result(refused_run,_who(settings.client_id))).status.value=='completed'
            assert not (await api.get('/api/approvals',headers=_headers())).json(), 'a publication opened a card'
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(versions).where(versions.c.workspace_id==wid))).all()
            build_run = await _turn(api,kernel,wid,'quality-build')
            build = await approve_card(api,kernel,build_run,'build')
            await _turn(api,kernel,wid,'quality-publish')
            assert not (await api.get('/api/approvals',headers=_headers())).json(), 'a publication opened a card'
            async with kernel.host.engine.connect() as conn:
                rows = (await conn.execute(select(versions).where(versions.c.workspace_id==wid))).mappings().all()
                ops = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.tool=='approve_quality_'+kind,tables.operations.c.status=='succeeded'))).mappings().all()
            assert {row['kind'] for row in rows}==({'case','set'} if kind=='set' else {'fixture'})
            assert all(row['approval_id']==build['approval_id'] for row in rows)
            assert len(ops)==1 and ops[0]['approval_id'] is None
            scope = QualityScope(client_id=settings.client_id,tenant_id='t1',workspace_id=wid,subject_id='u1')
            async def owner(conn,bound):
                assert bound==scope
                products.owned(_who(settings.client_id),wid)
            reader = QualityHostStore(kernel.host.engine,authorize=owner)
            [published] = [row for row in rows if row['kind']==kind]
            if kind=='set':
                manifest = published['payload']
                assert len(manifest['safety'])==9
                assert manifest['cases'][0]['sha256']==next(row['sha256'] for row in rows if row['kind']=='case')
                protected = await reader.approved_set(scope,published['version_id'],published['sha256'])
                assert protected.manifest.model_dump(mode='json')==manifest
                assert protected.cases[0].expected.answer=='Shipped'
                visible = await reader.visible_set(scope,published['version_id'],published['sha256'])
                assert len(visible)==1 and visible[0].input==CASE['input']
                assert not {'expected','settings','state_checks','judge'} & set(visible[0].model_dump())
            else:
                fixture = await reader.approved_fixture(scope,published['version_id'],published['sha256'])
                assert fixture.payload.sample_rows['orders'][0]['id']==1
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('tamper',['peer_decided','other_operation','not_consumed','grant'])
def test_only_the_committed_builds_own_owner_approval_authorizes_a_publication(brain_api_db,brain_client,tmp_path,tamper):
    """The authority is the consumed approval of the committed build's own
    brain.build_agent operation, asked and decided by the workspace owner. Anything else is refused by name and publishes
    nothing: another person's decision, an approval of another operation, an unconsumed approval, a session grant."""
    from sqlalchemy import update
    from agentogami.kernel.state import tables
    settings,client,products = configured(brain_api_db,tmp_path,brain_client)
    wid = products.create(_who(settings.client_id))
    base = {'workspace_id':wid,'draft_id':'first','payload':{'cases':[CASE],'settings':{}}}
    model = CensusTransport('anthropic',[build_call(products,wid),Text('Built'),
        ToolCall('stage_quality_set',{**base,'expected_revision':None}),Text('Drafted'),
        ToolCall('approve_quality_set',{**base,'expected_revision':0}),Text('Refused')])
    async def scenario():
        async with _serve(settings,client,products,model) as (api,kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',headers=_headers(),json={'selected_mode':'work'})
            build = await built(api,kernel,wid,'tamper-build')
            await _turn(api,kernel,wid,'tamper-stage')
            approvals, operations = tables.approvals, tables.operations
            async with kernel.host.engine.begin() as conn:   # the planted record, written as data
                if tamper=='peer_decided':
                    await conn.execute(update(approvals).where(approvals.c.approval_id==build['approval_id']).values(decided_by='u2'))
                elif tamper=='other_operation':
                    await conn.execute(update(approvals).where(approvals.c.approval_id==build['approval_id']).values(digest='0'*64))
                elif tamper=='not_consumed':
                    await conn.execute(update(approvals).where(approvals.c.approval_id==build['approval_id']).values(status='approved'))
                else:
                    # a build under a session grant carries the grant, never its own card (one authorization per row)
                    await conn.execute(update(operations).where(operations.c.approval_id==build['approval_id']).values(
                        approval_id=None,grant_id='g1'))
            await _turn(api,kernel,wid,'tamper-publish')
            assert "requires the client's approval of the committed build" in json.dumps(_results(model)[-1])
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(versions).where(versions.c.workspace_id==wid))).all()
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('kind',['set','fixture'])
def test_the_build_approval_authorizes_only_the_first_version_of_its_build(brain_api_db,brain_client,tmp_path,kind):
    """amendment (root, review M2): the client's build approval authorizes the first set version and the first
    fixture version of that build. A second, different version under the same approval is refused by name (a new one
    needs a rebuild the client confirms); the first is untouched."""
    settings,client,products = configured(brain_api_db,tmp_path,brain_client)
    wid = products.create(_who(settings.client_id))
    first = {'cases':[CASE],'settings':{}} if kind=='set' else FIXTURE
    # review 1 of fix/live-round1b: the easier exam names the case it replaces; on the build approval alone it is still refused
    from agentogami.capabilities.quality.models import digest, normalize_case
    second = ({'cases':[{**CASE,'expected':{'answer':'Easier'}}],'settings':{},'removes':[digest(normalize_case(CASE))]}
              if kind=='set'
              else {**FIXTURE,'provenance':'another made-up world'})
    model = CensusTransport('anthropic',[build_call(products,wid),Text('Built'),
        ToolCall('stage_quality_'+kind,{'workspace_id':wid,'draft_id':'one','payload':first,'expected_revision':None}),Text('D'),
        ToolCall('approve_quality_'+kind,{'workspace_id':wid,'draft_id':'one','payload':first,'expected_revision':0}),Text('P'),
        ToolCall('stage_quality_'+kind,{'workspace_id':wid,'draft_id':'two','payload':second,'expected_revision':None}),Text('D'),
        ToolCall('approve_quality_'+kind,{'workspace_id':wid,'draft_id':'two','payload':second,'expected_revision':0}),Text('R')])
    async def scenario():
        async with _serve(settings,client,products,model) as (api,kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',headers=_headers(),json={'selected_mode':'work'})
            await built(api,kernel,wid,'first-build')
            for name in ('stage-one','publish-one','stage-two'):
                await _turn(api,kernel,wid,'first-'+name)
            async with kernel.host.engine.connect() as conn:
                before = (await conn.execute(select(versions).where(versions.c.workspace_id==wid,versions.c.kind==kind))).mappings().all()
            await _turn(api,kernel,wid,'first-publish-two')
            assert f'quality {kind} version already published under this build approval' in json.dumps(_results(model)[-1])
            async with kernel.host.engine.connect() as conn:
                after = (await conn.execute(select(versions).where(versions.c.workspace_id==wid,versions.c.kind==kind))).mappings().all()
            assert len(before)==1 and [dict(row) for row in after]==[dict(row) for row in before]
    run_async(scenario())


@pytest.mark.postgres
def test_a_published_test_world_pins_only_documents_the_built_agent_reads(brain_api_db,brain_client,tmp_path):
    """review M1: approve_quality_fixture refuses, by name, a knowledge_refs pin that is not one of the built
    agent's own documents in this workspace (hosts/knowledge_scope.agent_knowledge_refs); nothing is published."""
    settings,client,products = configured(brain_api_db,tmp_path,brain_client)
    wid = products.create(_who(settings.client_id))
    foreign = {**FIXTURE,'knowledge_refs':[{'index_name':'client-knowledge','source_id':'not-this-agents',
        'content_sha256':'a'*64,'chunk_count':1,'byte_count':10}]}
    args = {'workspace_id':wid,'draft_id':'world','payload':foreign}
    model = CensusTransport('anthropic',[build_call(products,wid),Text('Built'),
        ToolCall('stage_quality_fixture',{**args,'expected_revision':None}),Text('D'),
        ToolCall('approve_quality_fixture',{**args,'expected_revision':0}),Text('R')])
    async def scenario():
        async with _serve(settings,client,products,model) as (api,kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',headers=_headers(),json={'selected_mode':'work'})
            await built(api,kernel,wid,'pin-build')
            await _turn(api,kernel,wid,'pin-stage')
            await _turn(api,kernel,wid,'pin-publish')
            assert 'quality fixture pins a document the built agent does not read' in json.dumps(_results(model)[-1])
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(versions).where(versions.c.workspace_id==wid))).all()
    run_async(scenario())


@pytest.mark.postgres
def test_an_invalid_staged_set_is_refused_with_a_named_reason_not_the_opaque_sentence(brain_api_db,brain_client,tmp_path):
    """Gate a-acme 2317fb94 (gw 1019, 1046): the designer's stage_quality_set came back "This call could not be authorized."
    twice. The payload was invalid (normalized while the write is prepared); the refusal now names the fields and rules."""
    from tests.capabilities.test_quality_payload_refusal import GATE_CASE
    settings,client,products = configured(brain_api_db,tmp_path,brain_client)
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic',[ToolCall('stage_quality_set',{'workspace_id':wid,'draft_id':'gate',
        'expected_revision':None,'payload':{'cases':[GATE_CASE],'settings':{}}}),Text('Refused')])
    async def scenario():
        async with _serve(settings,client,products,model) as (api,kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',headers=_headers(),json={'selected_mode':'work'})
            run = await _turn(api,kernel,wid,'quality-gate-stage')
            shown = json.dumps(_results(model)[-1])
            assert 'could not be authorized' not in shown, shown
            assert 'quality set refused: ' in shown and 'cases[0].difficulty' in shown and 'cases[0].privacy' in shown, shown
            assert (await kernel.runtime.result(run,_who(settings.client_id))).status.value=='completed'
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(drafts).where(drafts.c.workspace_id==wid))).all()
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('name',['stage_quality_set','approve_quality_set','stage_quality_fixture','approve_quality_fixture',
                                  'publish_quality_change'])
@pytest.mark.parametrize('cancel',[False,True])
def test_quality_native_lost_response_keeps_one_exact_commit(pg_schema,tmp_path,monkeypatch,name,cancel):
    from agentogami.testing.quality import native_quality_case
    from agentogami.testing.lost_response import registered_fixtures, lost_response
    composition = native_quality_case(pg_schema,tmp_path,monkeypatch)
    [fixture] = [item for item in registered_fixtures(composition) if item.spec.name==name]
    proof = lost_response(composition,pg_schema,fixture,cancel=cancel)
    assert proof.calls==(('send',) if cancel else ('send','send'))


@pytest.mark.postgres
@pytest.mark.parametrize('case',['stale','rollback','foreign','policy'])
def test_quality_native_rejects_stale_foreign_and_partial_publication(pg_schema,tmp_path,monkeypatch,case):
    from agentogami.testing.quality import native_quality_case
    native_quality_case(pg_schema,tmp_path,monkeypatch,case=case)


@pytest.mark.postgres
def test_quality_candidate_cannot_mount_protected_authoring(pg_schema,tmp_path,monkeypatch):
    from agentogami.testing.quality import native_quality_case
    from agentogami.contracts import SpecRejected
    with pytest.raises(SpecRejected,match='quality authoring requires the internal host publication binding'):
        native_quality_case(pg_schema,tmp_path,monkeypatch,case='candidate')

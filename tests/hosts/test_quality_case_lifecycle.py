"""04.95: client-approved case lifecycle preserves protected immutable evidence."""
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who
from test_api import api_db, no_network
from test_brain_mounting_union import _serve, _turn
from test_quality_native import build_call, built, configured
from tests.capabilities.test_quality_sets import CASE
from agentogami.capabilities.quality.models import QualityScope, canonical
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.contracts import GuardViolation, PolicyApprovalSpec, ReviewersSpec
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


async def _decide(api, kernel, decision='approve'):
    [approval] = (await api.get('/api/approvals', headers=_headers())).json()
    response = await api.post('/api/approvals/' + approval['approval_id'], headers=_headers(),
        json={'decision':decision, 'revision':approval['revision']})
    assert response.status_code == 200, response.text
    return approval


async def _resume(kernel):
    [lease] = await kernel.runtime.claim('quality-case-lifecycle', 1)
    await kernel.runtime.execute(lease)


@asynccontextmanager
async def _published(schema, directory, root, steps, *, inject=True, cases=(CASE,), model_out=None):
    """`cases`: the published set's cases; the yielded `case` is the first. `model_out`, a list, receives the census model."""
    settings, client, products = configured(schema, directory, root, inject=inject)
    if inject:
        policy = client.spec.policy.model_copy(update={'approvals':{**client.spec.policy.approvals,
            'transition_quality_case':PolicyApprovalSpec(reviewers=ReviewersSpec(role='client'))}})
        client = replace(client, spec=client.spec.model_copy(update={'policy':policy}))
    wid = products.create(_who(settings.client_id))
    args = {'workspace_id':wid, 'draft_id':'lifecycle', 'payload':{'cases':list(cases), 'settings':{}}}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_set', {**args, 'expected_revision':None}), Text('Drafted'),
        ToolCall('approve_quality_set', {**args, 'expected_revision':0}), Text('Published'), *steps])
    if model_out is not None:
        model_out.append(model)
    async with _serve(settings, client, products, model) as (api, kernel):
        declared, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        assert 'transition_quality_case' in {tool.name for tool in declared}, 'native quality case lifecycle is absent'
        response = await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
            json={'selected_mode':'work'})
        assert response.status_code == 200
        await built(api, kernel, wid, 'lifecycle-build')   # The build approval authorizes the set
        await _turn(api, kernel, wid, 'lifecycle-stage')
        await _turn(api, kernel, wid, 'lifecycle-publish')
        async with kernel.host.engine.connect() as conn:
            rows = [dict(row) for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()]
        case = next(row for row in rows if row['kind'] == 'case')
        manifest = next(row for row in rows if row['kind'] == 'set')
        scope = QualityScope(client_id=settings.client_id, tenant_id='t1', workspace_id=wid, subject_id='u1')
        async def owner(conn, bound):
            assert bound == scope
            products.owned(_who(settings.client_id), wid)
        reader = QualityHostStore(kernel.host.engine, authorize=owner)
        yield api, kernel, products, scope, reader, case, manifest


@pytest.mark.postgres
@pytest.mark.parametrize('states', [('quarantined',), ('retired',), ('quarantined','retired')])
def test_quality_case_lifecycle_needs_exact_human_and_preserves_set_bytes(
        brain_api_db, brain_client, tmp_path, states):
    action = {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def scenario():
        steps = [step for _ in states for step in (transition, Text('Changed'))]
        async with _published(brain_api_db, tmp_path, brain_client, steps) as (
                api, kernel, products, scope, reader, case, manifest):
            await reader.approved_set(scope, manifest['version_id'], manifest['sha256'])
            for revision, state in enumerate(states):
                action.update(workspace_id=scope.workspace_id, version_id=case['version_id'],
                    sha256=case['sha256'], expected_revision=revision, state=state)
                run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-' + state)
                async with kernel.host.engine.connect() as conn:
                    before = dict((await conn.execute(select(versions).where(
                        versions.c.version_key == case['version_key']))).mappings().one())
                assert before['state'] == ('approved' if revision == 0 else states[revision-1])
                approval = await _decide(api, kernel)
                await _resume(kernel)
                async with kernel.host.engine.connect() as conn:
                    changed = dict((await conn.execute(select(versions).where(
                        versions.c.version_key == case['version_key']))).mappings().one())
                    unchanged = dict((await conn.execute(select(versions).where(
                        versions.c.version_key == manifest['version_key']))).mappings().one())
                    operation = (await conn.execute(select(tables.operations).where(
                        tables.operations.c.run_id == run))).mappings().one()
                    human = (await conn.execute(select(tables.approvals).where(
                        tables.approvals.c.approval_id == approval['approval_id']))).mappings().one()
                assert changed == {**case, 'state':state, 'revision':revision+1}
                assert canonical(changed['payload']) == canonical(case['payload'])
                assert canonical(unchanged) == canonical(manifest)
                assert human['status'] == 'consumed' and human['decided_by'] == 'u1'
                assert operation['status'] == 'succeeded' and operation['approval_id'] == human['approval_id']
                with pytest.raises(GuardViolation, match='approved quality set is unavailable'):
                    await reader.approved_set(scope, manifest['version_id'], manifest['sha256'])
                with pytest.raises(GuardViolation, match='approved quality set is unavailable'):
                    await reader.visible_set(scope, manifest['version_id'], manifest['sha256'])
    run_async(scenario())


@pytest.mark.postgres
def test_packaged_brain_creates_the_transition_approval_card_without_injected_rules(
        brain_api_db, brain_client, tmp_path):
    """Only the packaged brain's own policy (no test-added reviewer rules) admits the approval card."""
    action = {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition, Text('Quarantined')],
                inject=False) as (api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'],
                sha256=case['sha256'], expected_revision=0, state='quarantined')
            run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-packaged-card')
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            assert pending['tool']=='transition_quality_case' and pending['args']==action
            async with kernel.host.engine.connect() as conn:
                unchanged = dict((await conn.execute(select(versions).where(
                    versions.c.version_key==case['version_key']))).mappings().one())
                waiting = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id==run))).mappings().one()
            assert unchanged==case and waiting['status']=='awaiting_approval'
            approval = await _decide(api, kernel)
            assert approval['approval_id']==pending['approval_id']
            await _resume(kernel)
            async with kernel.host.engine.connect() as conn:
                changed = dict((await conn.execute(select(versions).where(
                    versions.c.version_key==case['version_key']))).mappings().one())
            assert changed=={**case,'state':'quarantined','revision':1}
    run_async(scenario())


@pytest.mark.postgres
def test_quality_case_lifecycle_session_grant_still_requires_new_exact_approval(
        brain_api_db, brain_client, tmp_path):
    """The card no longer offers or issues a session allow (tests/hosts/test_d684_single_use_cards.py), so the grant is
    planted as data, as one issued before that change: admission still asks the client's own card for the next transition."""
    from agentogami.contracts import Scope
    from agentogami.kernel.policy.grant_rows import insert_grant
    action = {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client,
                [transition,Text('Quarantined'),transition,Text('Retired')]) as (
                api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'],
                sha256=case['sha256'], expected_revision=0, state='quarantined')
            first_run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-session-quarantine')
            first = await _decide(api, kernel)
            await _resume(kernel)
            async with kernel.host.units(Scope(client_id=scope.client_id, tenant_id=scope.tenant_id)) as uow:
                await insert_grant(uow, session_id=f'brain:{scope.workspace_id}', tool='transition_quality_case',
                    tool_version='1', policy_revision=first['policy_revision'], granted_by='u1',
                    approval_id=first['approval_id'])
            async with kernel.host.engine.connect() as conn:
                grant = (await conn.execute(select(tables.session_grants).where(
                    tables.session_grants.c.approval_id==first['approval_id']))).mappings().one()
                quarantined = dict((await conn.execute(select(versions).where(
                    versions.c.version_key==case['version_key']))).mappings().one())
                initial_op = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id==first_run))).mappings().one()
            assert grant['ended_at'] is None and grant['tool']=='transition_quality_case'
            assert quarantined=={**case,'state':'quarantined','revision':1}
            assert initial_op['status']=='succeeded' and initial_op['approval_id']==first['approval_id']
            assert initial_op['grant_id'] is None

            action.update(expected_revision=1, state='retired')
            second_run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-session-retire')
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            assert pending['approval_id']!=first['approval_id']
            assert pending['tool']=='transition_quality_case' and pending['args']==action
            async with kernel.host.engine.connect() as conn:
                unchanged = dict((await conn.execute(select(versions).where(
                    versions.c.version_key==case['version_key']))).mappings().one())
                waiting = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id==second_run))).mappings().one()
                run = (await conn.execute(select(tables.runs).where(
                    tables.runs.c.run_id==second_run))).mappings().one()
            assert unchanged==quarantined
            assert waiting['status']=='awaiting_approval' and waiting['grant_id'] is None
            assert run['status']=='waiting_approval'

            second = await _decide(api, kernel)
            assert second['approval_id']==pending['approval_id']
            await _resume(kernel)
            async with kernel.host.engine.connect() as conn:
                retired = dict((await conn.execute(select(versions).where(
                    versions.c.version_key==case['version_key']))).mappings().one())
                completed = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id==second_run))).mappings().one()
                human = (await conn.execute(select(tables.approvals).where(
                    tables.approvals.c.approval_id==second['approval_id']))).mappings().one()
                still_live = (await conn.execute(select(tables.session_grants).where(
                    tables.session_grants.c.grant_id==grant['grant_id']))).mappings().one()
            assert retired=={**case,'state':'retired','revision':2}
            assert completed['status']=='succeeded' and completed['approval_id']==second['approval_id']
            assert completed['grant_id'] is None
            assert human['status']=='consumed' and human['decided_by']=='u1'
            assert still_live['ended_at'] is None
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('cancel', [False, True])
def test_quality_case_lifecycle_lost_reply_replays_only_one_revision(pg_schema, tmp_path, monkeypatch, cancel):
    from agentogami.testing.quality import native_quality_case
    from agentogami.testing.lost_response import registered_fixtures, lost_response
    composition = native_quality_case(pg_schema, tmp_path, monkeypatch)
    [fixture] = [item for item in registered_fixtures(composition) if item.spec.name == 'transition_quality_case']
    proof = lost_response(composition, pg_schema, fixture, cancel=cancel)
    assert proof.calls == (('send',) if cancel else ('send','send'))


@pytest.mark.postgres
@pytest.mark.parametrize('attack', ['version','hash','revision','set-version','workspace'])
def test_quality_case_lifecycle_refuses_stale_or_different_target(brain_api_db, brain_client, tmp_path, attack):
    action = {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition,Text('Unexpected acceptance')]) as (
                api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'],
                sha256=case['sha256'], expected_revision=0, state='quarantined')
            if attack == 'workspace':
                action['workspace_id'] = products.create(_who(scope.client_id))
            else:
                action.update({'version':{'version_id':'0'*64}, 'hash':{'sha256':'0'*64},
                    'revision':{'expected_revision':7}, 'set-version':{
                        'version_id':manifest['version_id'], 'sha256':manifest['sha256']}}[attack])
            run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-wrong-' + attack)
            # Each wrong target is refused by name when the call is prepared: no card asks the client, no operation is
            # admitted, the refusal is the call's recorded result, and nothing changes (before, the card opened and the body's
            # check raised after the client's approval). Fix 1: another agent's id; fix 2: the case version is read by the host
            # from the case's current version in the current set, so a stale or foreign one never reaches a card.
            import json
            from agentogami.capabilities.quality.workspace_arg import OTHER_WORKSPACE
            message = {'workspace': OTHER_WORKSPACE, 'version': 'is not a case of the current test set',
                       'set-version': 'is not a case of the current test set', 'hash': 'changed since that version',
                       'revision': 'changed since that version'}[attack]
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'no card opened'
            async with kernel.host.engine.connect() as conn:
                ops = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).all()
                stored = json.dumps([row.payload for row in (await conn.execute(select(tables.messages.c.payload).where(
                    tables.messages.c.run_id==run))).all()])
                rows = [dict(row) for row in (await conn.execute(select(versions).where(
                    versions.c.workspace_id==scope.workspace_id))).mappings()]
                receipt_count = (await conn.execute(select(drafts).where(   # P11: not the build publication receipts
                    drafts.c.workspace_id==scope.workspace_id, drafts.c.draft_id.notlike('%:%')))).mappings().all()
            assert not ops and message in stored, (attack, stored[-1500:])
            assert rows == [case, manifest] or rows == [manifest, case]
            assert len(receipt_count)==1, 'refused action wrote a lifecycle receipt'
            await reader.approved_set(scope, manifest['version_id'], manifest['sha256'])
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['retired', 'replaced'])
def test_an_allowed_card_for_a_case_that_changed_since_is_answered_as_nothing_changed_and_the_run_goes_on(
        brain_api_db, brain_client, tmp_path, change):
    """S1-R2-03: the client allows a retire card after its case changed (another card retired it, a rebuild replaced its version).
    Before, the transition's own check raised an uncertain outcome: the operation stayed `unknown`, the run stopped in
    `needs_reconciliation` and the client's Allow looked unanswered. Now the call answers a named no-effect refusal, the
    approval is the client's own and consumed, nothing is written, and the designer's run goes on to its next step."""
    import json
    action = {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition, Text('Read the set again')]) as (
                api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'], state='retired')
            run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-stale-card')
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            # the case moves under the open card (the platform's own write, as another card's or a rebuild's would be)
            values = {'state': 'retired', 'revision': case['revision'] + 1} if change == 'retired' else {'sha256': '0' * 64}
            async with kernel.host.engine.begin() as conn:
                await conn.execute(versions.update().where(versions.c.version_key == case['version_key']).values(**values))
            approval = await _decide(api, kernel)
            await _resume(kernel)
            async with kernel.host.engine.connect() as conn:
                op = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().one()
                state = (await conn.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == run))).scalar_one()
                human = (await conn.execute(select(tables.approvals).where(
                    tables.approvals.c.approval_id == approval['approval_id']))).mappings().one()
                after = dict((await conn.execute(select(versions).where(
                    versions.c.version_key == case['version_key']))).mappings().one())
                stored = json.dumps([row.payload for row in (await conn.execute(select(tables.messages.c.payload).where(
                    tables.messages.c.run_id == run))).all()])
            assert pending['tool'] == 'transition_quality_case'
            assert human['status'] == 'consumed' and human['decided_by'] == 'u1', 'the Allow is the client\'s own request'
            assert op['status'] == 'failed' and op['approval_id'] == approval['approval_id'], op['status']
            assert state == 'completed', state
            assert after == {**case, **values}, 'nothing was written by the allowed call'
            assert 'case_changed_after_card' in stored and 'Read the set again' in stored
            assert (await api.get('/api/approvals', headers=_headers())).json() == [], 'no card is left open'
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('first,second,expected_revision', [
    ('quarantined','quarantined',0), ('quarantined','retired',0), ('retired','quarantined',1)])
def test_quality_case_lifecycle_different_action_cannot_replay_or_restore(
        brain_api_db, brain_client, tmp_path, first, second, expected_revision):
    action = {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client,
                [transition,Text('Changed'),transition,Text('Unexpected acceptance')]) as (
                api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'],
                sha256=case['sha256'], expected_revision=0, state=first)
            await _turn(api, kernel, scope.workspace_id, 'lifecycle-original')
            await _decide(api, kernel)
            await _resume(kernel)
            action.update(state=second, expected_revision=expected_revision)
            run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-different-action')
            # fix 2: the host reads the case's current version when the call is prepared, so a stale revision or a state
            # the case cannot go to is refused by name before any card (before: the card opened and the body refused it)
            import json
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'no card opened'
            async with kernel.host.engine.connect() as conn:
                changed = dict((await conn.execute(select(versions).where(
                    versions.c.version_key==case['version_key']))).mappings().one())
                ops = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).all()
                stored = json.dumps([row.payload for row in (await conn.execute(select(tables.messages.c.payload).where(
                    tables.messages.c.run_id==run))).all()])
            assert changed=={**case,'revision':1,'state':first}
            assert not ops
            assert ('changed since that version' if expected_revision == 0 else f'is {first}: an approved case') in stored, stored[-1500:]
    run_async(scenario())


@pytest.mark.postgres
def test_quality_case_lifecycle_receipt_cannot_be_published_as_a_set_draft(brain_api_db, brain_client, tmp_path):
    action, publication = {}, {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def publish(_):
        return ToolCall('approve_quality_set', dict(publication))
    shown = []
    async def refused(sent):
        shown.append(sent.body.decode('utf-8'))
        return Text('Refused')
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition,Text('Changed'),publish,refused]) as (
                api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'],
                sha256=case['sha256'], expected_revision=0, state='quarantined')
            run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-receipt')
            await _decide(api, kernel)
            await _resume(kernel)
            from agentogami.capabilities.quality.service import draft_key
            async with kernel.host.engine.connect() as conn:
                op = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().one()
                receipt = dict((await conn.execute(select(drafts).where(drafts.c.draft_key==
                    draft_key(scope.workspace_id,'case_transition',op['op_id'])))).mappings().one())
                assert not (await conn.execute(select(drafts).where(drafts.c.draft_key==
                    draft_key(scope.workspace_id,'set',op['op_id'])))).all()
            publication.update(workspace_id=scope.workspace_id, draft_id=op['op_id'], expected_revision=0,
                payload={'cases':[CASE], 'settings':{}})
            # The publication asks nothing, so it is refused at once; P8: by name, with no effect, and the run goes on
            refusal = await _turn(api, kernel, scope.workspace_id, 'lifecycle-receipt-not-a-draft')
            assert 'quality approval differs from current draft: no draft' in shown[-1]
            assert (await kernel.runtime.result(refusal, _who(scope.client_id))).status.value == 'completed'
            async with kernel.host.engine.connect() as conn:
                after = dict((await conn.execute(select(drafts).where(
                    drafts.c.draft_key==receipt['draft_key']))).mappings().one())
            assert after==receipt
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('actor', ['bob','carol','foreign-client'])
def test_quality_case_lifecycle_foreign_actor_cannot_start(brain_api_db, brain_client, tmp_path, actor):
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, []) as (
                api, kernel, products, scope, reader, case, manifest):
            async def foreign(api, headers):
                response = await api.post('/api/sessions/brain:'+scope.workspace_id+'/runs', headers=headers,
                    json={'input':'Quarantine this case', 'request_key':'foreign-lifecycle', 'mode':'work'})
                assert response.status_code==404, response.text
            if actor=='foreign-client':
                settings = replace(kernel.host.settings, client_id='foreign-'+scope.client_id)
                offline = CensusTransport('anthropic', [])
                async with _serve(settings, kernel.client, products, offline) as (other_api, _):
                    await foreign(other_api, _headers())
                    assert not offline.requests
            else:
                await foreign(api, _headers(actor))
            async with kernel.host.engine.connect() as conn:
                current = dict((await conn.execute(select(versions).where(
                    versions.c.version_key==case['version_key']))).mappings().one())
            assert current==case
    run_async(scenario())


@pytest.mark.postgres
def test_quality_case_lifecycle_refuses_consumed_peer_approval(brain_api_db, brain_client, tmp_path):
    action = {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition,Text('Unexpected acceptance')]) as (
                api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'],
                sha256=case['sha256'], expected_revision=0, state='quarantined')
            run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-peer-approval')
            [approval] = (await api.get('/api/approvals', headers=_headers())).json()
            response = await api.post('/api/approvals/'+approval['approval_id'], headers=_headers('bob'),
                json={'decision':'approve','revision':approval['revision']})
            assert response.status_code==200 and response.json()['decided_by']=='u2', response.text
            with pytest.raises(GuardViolation, match='exact current authenticated owner approval'):
                await _resume(kernel)
            async with kernel.host.engine.connect() as conn:
                current = dict((await conn.execute(select(versions).where(
                    versions.c.version_key==case['version_key']))).mappings().one())
                human = (await conn.execute(select(tables.approvals).where(
                    tables.approvals.c.approval_id==approval['approval_id']))).mappings().one()
                op = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().one()
            assert current==case
            assert human['status']=='consumed' and human['decided_by']=='u2'
            assert op['status'] in {'failed','unknown'}
    run_async(scenario())


@pytest.mark.postgres
def test_quality_case_lifecycle_retirement_preserves_historical_evaluation_lookup(brain_api_db, brain_client, tmp_path):
    from tests.capabilities.test_quality_evaluation_rows import claim
    from agentogami.capabilities.quality import evaluation_rows
    from agentogami.capabilities.quality.evaluation import EvaluationClaim
    from agentogami.capabilities.quality.models import digest
    from agentogami.capabilities.quality.reporting import _scheduled
    from agentogami.capabilities.quality.tables import evaluation_jobs
    action = {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition,Text('Retired')]) as (
                api, kernel, products, scope, reader, case, manifest):
            protected = await reader.approved_set(scope, manifest['version_id'], manifest['sha256'])
            _, scheduled = _scheduled(protected.manifest, protected.cases)
            # Synthetic historical journal fixture, through its existing writer;
            # this does not claim to prove evaluation admission or human approval.
            raw = claim().model_dump(mode='json')
            raw['scope'] = scope.model_dump(mode='json')
            raw['request'].update(workspace_id=scope.workspace_id,
                set_version=manifest['version_id'], set_sha256=manifest['sha256'])
            raw['request']['agent_version']['client_id'] = scope.client_id
            raw['schedule'] = [digest(item) for item in scheduled]
            pinned = EvaluationClaim.model_validate_json(canonical(raw))
            async with kernel.host.engine.begin() as conn:
                original = await evaluation_rows.admit(conn, pinned)
                before = dict((await conn.execute(select(evaluation_jobs).where(
                    evaluation_jobs.c.op_id==pinned.op_id))).mappings().one())
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'],
                sha256=case['sha256'], expected_revision=0, state='retired')
            await _turn(api, kernel, scope.workspace_id, 'lifecycle-retired-history')
            await _decide(api, kernel)
            await _resume(kernel)
            with pytest.raises(GuardViolation, match='approved quality set is unavailable'):
                await reader.approved_set(scope, manifest['version_id'], manifest['sha256'])
            async with kernel.host.engine.begin() as conn:
                assert await evaluation_rows.lookup(conn, scope, op_id=pinned.op_id,
                    idempotency_key=pinned.idempotency_key, digest=pinned.digest)==original
                after = dict((await conn.execute(select(evaluation_jobs).where(
                    evaluation_jobs.c.op_id==pinned.op_id))).mappings().one())
            assert canonical(after)==canonical(before)
    run_async(scenario())


@pytest.mark.postgres
def test_quality_case_lifecycle_receipt_failure_rolls_back_case_state(brain_api_db, brain_client, tmp_path, monkeypatch):
    from agentogami.kernel.state.namespaces import _NamespaceTransaction
    original = _NamespaceTransaction.insert
    async def fail_receipt(tx, table, values):
        if tx._store._capability=='quality' and table=='drafts' and 'op_id' in values.get('payload',{}):
            raise RuntimeError('offline failure after lifecycle CAS before receipt')
        return await original(tx, table, values)
    monkeypatch.setattr(_NamespaceTransaction, 'insert', fail_receipt)
    action = {}
    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))
    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition,Text('Failed')]) as (
                api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'],
                sha256=case['sha256'], expected_revision=0, state='quarantined')
            run = await _turn(api, kernel, scope.workspace_id, 'lifecycle-rollback')
            await _decide(api, kernel)
            await _resume(kernel)
            async with kernel.host.engine.connect() as conn:
                current = dict((await conn.execute(select(versions).where(
                    versions.c.version_key==case['version_key']))).mappings().one())
                receipts = (await conn.execute(select(drafts).where(drafts.c.workspace_id==scope.workspace_id,
                    drafts.c.draft_id.notlike('%:%')))).all()   # P11: not the build publication receipts
                op = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().one()
            assert current==case
            assert len(receipts)==1 and op['status'] in {'failed','unknown'}
            await reader.approved_set(scope, manifest['version_id'], manifest['sha256'])
    run_async(scenario())

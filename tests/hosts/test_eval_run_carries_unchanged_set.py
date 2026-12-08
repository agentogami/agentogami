"""At prompt
p13 eval_run publishes the unchanged test set and test world it names for a new build by itself. The client's build approval covers
a build's first versions, so the restaging the brain did after every rebuild certified nothing new.

Through the packaged brain (its shipped p13 agent.yaml switches the quality capability's `carry_unchanged_for_build` on) with a
scripted model: build v1, publish the set and world, self-test; rebuild (v2); eval_run with the SAME versions is admitted with no
staging, and the build's publication receipt names the eval_run operation that carried it. By attack: a call that names a
version with another sha256 carries nothing and is refused as before, and a world of recorded real data that the client never
approved on its card is still unapproved after the carry (the carry writes no approval). The p12 refusal is
tests/hosts/test_rebuild_selftest.py's, in a p12 process. No live model.
"""
import hashlib
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_starter import _fixture
from tests.hosts.test_rebuild_selftest import CASE_LIMITS, TOTAL, _jobs, _no_deployment_judge, _versions  # noqa: F401
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.service import publication_key
from agentogami.capabilities.quality.tables import drafts
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE
from agentogami.kernel.gateway.tool_names import wire_name


@pytest.mark.postgres
def test_at_p13_eval_run_publishes_the_unchanged_set_and_world_for_the_new_build_and_never_a_changed_one(
        brain_api_db, brain_client, tmp_path):
    from brain import tool_text
    assert tool_text.PROMPT == "p13"
    from agentogami.hosts.test_world import client_approved_world, demo_fixture
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    # ships the carry switched off in p13's spec until review 1's fixes are reviewed; this test switches it on itself
    from dataclasses import replace
    client = replace(client, spec=client.spec.model_copy(update={'capabilities': {**client.spec.capabilities, 'quality': {
        **client.spec.capabilities['quality'], 'carry_unchanged_for_build': True}}}))
    first = products.store().read_file(wid, 'design/proposed-spec.json')
    second = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case, politely.',
                         'dials': {'max_cost_usd': 0.5}})
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    payloads = {'set': {'cases': [CASE], 'settings': {}}, 'fixture': fixture}

    def build(content):
        return ToolCall('brain.build_agent', {'workspace_id': wid,
            'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})

    async def rebuild(_):
        products.store().write_file(wid, 'design/proposed-spec.json', second, authority='brain')
        return build(second)

    def evaluate(*, forged=False):
        async def call(_):
            published = await _versions(shared['kernel'], wid)
            return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
                set_sha256='0' * 64 if forged else published['set']['sha256'],
                fixture_version=published['fixture']['version_id'], fixture_sha256=published['fixture']['sha256'],
                agent_version=products.store().status(wid)['spec_ref'], total_limits=TOTAL, case_limits=CASE_LIMITS))
        return call

    publish = []
    for kind in ('set', 'fixture'):
        args = dict(workspace_id=wid, draft_id='self-test', payload=payloads[kind])
        publish += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    source = CensusTransport('anthropic', [build(first), Text('Built'), *publish, evaluate(), Text('Admitted'),
        rebuild, Text('Rebuilt'), evaluate(forged=True), Text('Refused'), evaluate(), Text('Admitted'), Text('Status')])

    async def card(api, kernel, run, name):
        [pending] = (await api.get('/api/approvals', headers=_headers())).json()
        assert pending['run_id'] == run
        decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
            json={'decision': 'approve', 'revision': pending['revision']})
        assert decided.status_code == 200, decided.text
        [lease] = await kernel.runtime.claim(name, 1)
        await kernel.runtime.execute(lease)
        return pending

    async def receipts(kernel, approval_id):
        async with kernel.host.engine.connect() as conn:
            return {kind: (await conn.execute(select(drafts.c.payload).where(
                drafts.c.draft_key == publication_key(wid, kind, approval_id)))).scalar_one_or_none()
                for kind in ('set', 'fixture')}

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            await card(api, kernel, await _turn(api, kernel, wid, 'c-build'), 'c-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish', 'eval-v1'):
                await _turn(api, kernel, wid, 'c-' + name)
            assert len(await _jobs(kernel, wid)) == 1
            v2 = await card(api, kernel, await _turn(api, kernel, wid, 'c-rebuild'), 'c-rebuild')
            published = await _versions(kernel, wid)
            # the attack: another sha256 than the published version's content is never carried, and the call is refused
            await _turn(api, kernel, wid, 'c-eval-forged')
            assert await receipts(kernel, v2['approval_id']) == {'set': None, 'fixture': None}
            assert 'evaluation_id' not in json.dumps(_results(source)[-1]), _results(source)[-1]
            assert len(await _jobs(kernel, wid)) == 1
            # the same versions, named by their own content: carried for build v2 and admitted, with no staging call
            await _turn(api, kernel, wid, 'c-eval-v2')
            assert 'evaluation_id' in json.dumps(_results(source)[-1]), _results(source)[-1]
            carried = await receipts(kernel, v2['approval_id'])
            for kind in ('set', 'fixture'):
                assert carried[kind]['version_id'] == published[kind]['version_id'], carried
                assert carried[kind]['sha256'] == published[kind]['sha256'] and carried[kind]['approval_id'] == v2['approval_id']
                assert carried[kind]['carried_by'], 'the receipt names the eval_run operation that carried it'
            new = [job for job in await _jobs(kernel, wid) if job.claim.approval_id == v2['approval_id']]
            assert len(new) == 1
            after = await _versions(kernel, wid)
            assert {kind: row['approval_id'] for kind, row in after.items()} == {
                kind: row['approval_id'] for kind, row in published.items()}, 'the immutable version rows are unchanged'
            # The carry writes no client approval of a world: this world was never on the client's card
            scope = QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1', workspace_id=wid)
            async with kernel.host.units(__import__('agentogami.kernel.policy', fromlist=['scope_of']).scope_of(
                    _who(settings.client_id))) as uow:
                assert not await client_approved_world(uow.session, scope, published['fixture']['version_id'],
                                                       published['fixture']['sha256'])
            # no staging or approval call was made after the rebuild
            names = [call['name'] for body in [json.loads(source.requests[-1].body)] for message in body['messages']
                     for call in message.get('content', []) if isinstance(call, dict) and call.get('type') == 'tool_use']
            after_rebuild = names[names.index(wire_name('brain.build_agent'), 1) + 1:]   # The body holds the wire form
            assert not {'stage_quality_set', 'approve_quality_set', 'stage_quality_fixture', 'approve_quality_fixture'} & set(
                after_rebuild), after_rebuild
    run_async(scenario())

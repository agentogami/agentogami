"""A plain first build ended "not tested yet": the designer restated get_sample_world's made-up world in its call to
stage_quality_fixture, changed one column's declared type on the way (`orders.tenant_id` from text to integer), the staging
refused it ("quality fixture refused: orders.tenant_id is declared integer but a row holds text"), and no self-test ran.

The platform's own world had to pass through the model verbatim. `stage_quality_fixture` now takes `sample_world: true` in
place of a payload: the host reads the same world get_sample_world returns, for the run's own workspace and its committed
build, and stages that. The world staged then depends on nothing the model restates. The attack: the new way stages
nothing but that world, and only in the run's own workspace; a hand-written world that is wrong is still refused by its
column. The designer is scripted; no model call.
"""
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_starter import _fixture
from test_rebuild_selftest import _jobs
from test_selftest_evicted import _script
from agentogami.capabilities.quality.models import QualityScope, digest, normalize_fixture
from agentogami.capabilities.quality.service import draft_key
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.hosts.test_world import demo_fixture
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


def _shown(source):
    """Each tool's results, in order, as the model was shown them in its last request: {tool name: [parsed result]}."""
    messages = json.loads(source.requests[-1].body)['messages']
    names = {block['id']: block['name'] for message in messages for block in message.get('content', [])
             if isinstance(block, dict) and block.get('type') == 'tool_use'}
    found = {}
    for message in messages:
        for block in message.get('content', []):
            if not isinstance(block, dict) or block.get('type') != 'tool_result':
                continue
            content = block.get('content')
            text = content if isinstance(content, str) else ''.join(
                part.get('text', '') for part in content or () if isinstance(part, dict))
            try:
                value = json.loads(text)
            except ValueError:
                value = text
            found.setdefault(names.get(block['tool_use_id']), []).append(value)
    return found


async def _rows(kernel, table, wid):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(table).where(table.c.workspace_id == wid))).mappings().all()


async def _fixture_drafts(kernel, wid):
    return [row for row in await _rows(kernel, drafts, wid) if row['draft_key'] == draft_key(wid, 'fixture', 'self-test')]


async def _build(api, kernel, wid):
    """The build turn and its approval, as `test_selftest_evicted._built_and_admitted` makes them."""
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200
    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
        json={'profile': 'act', 'expected_revision': 0})).status_code == 200
    run = await _turn(api, kernel, wid, 'p12-build')
    [pending] = (await api.get('/api/approvals', headers=_headers())).json()
    assert (await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
        json={'decision': 'approve', 'revision': pending['revision']})).status_code == 200
    [lease] = await kernel.runtime.claim('p12-build', 1)
    assert lease.run_id == run
    await kernel.runtime.execute(lease)


@pytest.mark.postgres
def test_the_platform_world_is_staged_by_reference_and_the_self_test_starts(brain_api_db, brain_client, tmp_path):
    """The designer reads get_sample_world, then stages it by `sample_world: true` and publishes it by the sha256 the staging
    returned: the draft is exactly the world get_sample_world showed, and the self-test is admitted on it."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    replies = _script(products, wid, shared, settings)
    at = next(index for index, reply in enumerate(replies)
              if isinstance(reply, ToolCall) and reply.name == 'stage_quality_fixture')
    holder = {}

    async def approve(_):
        [receipt] = _shown(holder['source'])['stage_quality_fixture']
        return ToolCall('approve_quality_fixture', {'draft_id': 'self-test', 'expected_revision': 0,
                                                    'sha256': receipt['sha256']})
    # get_sample_world, then the staging by reference (no payload), then the approval by the returned sha256
    replies[at:at + 4] = [ToolCall('get_sample_world', {}),
                          ToolCall('stage_quality_fixture', {'draft_id': 'self-test', 'expected_revision': None,
                                                             'sample_world': True}),
                          Text('Draft'), approve, Text('Published')]
    source = holder['source'] = CensusTransport('anthropic', replies)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _build(api, kernel, wid)
            for name in ('set-draft', 'set-publish', 'fixture-draft'):
                await _turn(api, kernel, wid, 'p12-' + name)
            shown = _shown(source)
            [world] = shown['get_sample_world']
            [receipt] = shown['stage_quality_fixture']
            assert isinstance(receipt, dict) and receipt.get('sha256'), receipt
            [draft] = await _fixture_drafts(kernel, wid)
            expected = normalize_fixture(world['fixture']).model_dump(mode='json', by_alias=True)
            assert draft['payload'] == expected, 'the staged world is the one get_sample_world showed'
            assert draft['sha256'] == receipt['sha256'] == digest(expected)
            for name in ('fixture-publish', 'eval'):
                await _turn(api, kernel, wid, 'p12-' + name)
            published = {row['kind']: row for row in await _rows(kernel, versions, wid)}
            assert published['fixture']['sha256'] == digest(expected)
            [job] = await _jobs(kernel, wid)
            assert job is not None, 'the self-test was admitted on the staged world'
    run_async(scenario())


@pytest.mark.postgres
def test_the_reference_stages_only_the_platform_world_and_only_in_the_runs_own_workspace(brain_api_db, brain_client,
                                                                                        tmp_path):
    """The attack. A call that names the reference together with a world of its own is refused before anything is
    prepared; a call that names another workspace (the same owner's) is refused there and stages in neither; a restated
    world with a column retyped is still refused by its column, and that refusal now names the way to stage the platform's
    world unchanged. Nothing is staged by any of them; the plain reference then stages the platform's world."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    other = products.create(_who(settings.client_id))
    replies = _script(products, wid, shared, settings)
    at = next(index for index, reply in enumerate(replies)
              if isinstance(reply, ToolCall) and reply.name == 'stage_quality_set')
    world = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
                                      workspace_id=wid)).model_dump(mode='json', by_alias=True)
    forged = json.loads(json.dumps(world))
    forged['synthetic_rows']['orders'][0]['status'] = 'refunded to the attacker'
    retyped = json.loads(json.dumps(world))
    for column in retyped['schema']['schemas'][0]['tables'][0]['columns']:
        if column['name'] == 'tenant_id':
            column['type'] = 'integer'
    base = {'draft_id': 'self-test', 'expected_revision': None}
    replies[at + 4:] = [
        ToolCall('stage_quality_fixture', {**base, 'sample_world': True, 'payload': forged}), Text('Both'),
        ToolCall('stage_quality_fixture', {**base, 'sample_world': True, 'workspace_id': other}), Text('Other'),
        ToolCall('stage_quality_fixture', {**base, 'payload': retyped}), Text('Retyped'),
        ToolCall('stage_quality_fixture', {**base, 'sample_world': True}), Text('Own')]
    source = CensusTransport('anthropic', replies)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _build(api, kernel, wid)
            for name in ('set-draft', 'set-publish'):
                await _turn(api, kernel, wid, 'p12-' + name)
            for name in ('both', 'other', 'retyped'):
                await _turn(api, kernel, wid, 'p12-' + name)
                assert await _fixture_drafts(kernel, wid) == [], name
                assert await _fixture_drafts(kernel, other) == [], name
            body = b''.join(sent.body for sent in source.requests).decode()
            assert 'is declared integer but a row holds text' in body, 'a wrong hand-written world keeps its refusal'
            assert 'sample_world true' in body, 'the refusal names the way to stage the platform world unchanged'
            await _turn(api, kernel, wid, 'p12-own')
            [draft] = await _fixture_drafts(kernel, wid)
            assert 'refunded to the attacker' not in json.dumps(draft['payload'])
            assert await _fixture_drafts(kernel, other) == []
            assert draft['payload']['provenance'] == world['provenance']
            tenant_types = [column['type'] for column in draft['payload']['schema']['schemas'][0]['tables'][0]['columns']
                            if column['name'] == 'tenant_id']
            assert tenant_types == ['text']
    run_async(scenario())

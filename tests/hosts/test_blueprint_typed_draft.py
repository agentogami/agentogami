"""05.26 / the blueprint of a workspace whose design is the designer's typed draft.

A typed draft has no `design/proposed-spec.json`. The blueprint must read the draft (the design the build compiles),
so that after the build commits it shows the current approved build and the tiles the draft fills, and so that a draft
edited after the build shows "changed since the last build". The BuildSpec proposal path is unchanged (test_blueprint).
"""
import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from brain import designer_ops as ops
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.hosts.test_brain_designer_tools_native import WORDS, say, seed_source, with_designer_tool

pytestmark = pytest.mark.postgres
PAGE = 'https://cafe.example/menu'


def _with_build_scope(root):
    import yaml
    path = root / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')


def test_t0526_a_typed_draft_build_makes_the_blueprint_current_and_a_later_edit_changes_it(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    _with_build_scope(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'typed-blueprint-workspaces')
    wid = products.create(_who(settings.client_id))
    seen = {}

    async def build_request(_):
        draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
        seen['draft'] = draft
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    first = ops.first_draft_batch(WORDS, index='client-knowledge', source=PAGE)
    # 05.60: once built, a guardrail change carries its why
    later = [{'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': 1.0, 'evidence': say('Make it cheaper'),
              'why': 'The client wants it cheaper.'}]
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_agent_ops', first.model_dump(mode='json')), Text('Drafted.'), build_request, Text('Build complete'),
        ToolCall('propose_agent_ops', {'ops': later}), Text('Changed.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                await seed_source(kernel, wid, PAGE)   # The page the brain read first, in this workspace

                async def turn(key, text):
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': text, 'request_key': key})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker(key, 1)
                    await kernel.runtime.execute(lease)

                async def blueprint():
                    response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                    assert response.status_code == 200, response.text
                    data = response.json()
                    return data, {tile['key']: tile for tile in data['tiles']}, {step['key']: step for step in data['steps']}

                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    await turn('typed-design', f'{WORDS}. Please design it.')
                    seen['designed'] = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
                    # The owner chooses how much the agent may do (never the designer); this deployment admits approvals only there.
                    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                        json={'profile': 'act', 'expected_revision': 0})).status_code == 200
                    # A saved typed design, nothing built yet: the tiles it fills are filled, the build is still to do.
                    data, tiles, steps = await blueprint()
                    seen['drafted'] = {'source_hash': data['source_hash'], 'changed': data['changed_since_build'],
                                       'build': steps['build'], 'tiles': tiles}
                    await turn('typed-build', 'Build it')
                    [approval] = (await api.get('/api/approvals', headers=_headers())).json()
                    decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                        json={'decision': 'approve', 'revision': approval['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime._claim_for_worker('typed-builder', 1)
                    await kernel.runtime.execute(lease)
                    seen['built_draft'] = seen['draft']
                    data, tiles, steps = await blueprint()
                    seen['built'] = {'data': data, 'tiles': tiles, 'steps': steps}
                    seen['events'] = [item['event'] for item in products.store().hub.read(f'ws:{wid}', 0, timeout=0)[0]]
                    # The designer edits the draft after the build.
                    await turn('typed-change', 'Make it cheaper')
                    data, tiles, steps = await blueprint()
                    seen['edited'] = {'data': data, 'tiles': tiles, 'steps': steps}
                    # The engine's own record decides the knowledge tile: a listed source that is no longer ready is not read.
                    from sqlalchemy import update
                    from agentogami.capabilities.knowledge.store import sources
                    async with kernel.host.engine.begin() as connection:
                        await connection.execute(update(sources).where(sources.c.workspace_id == wid).values(status='failed'))
                    seen['unready'] = (await blueprint())[1]['knowledge']
    on_the_host(brain_client, scenario())

    # Before the build: the draft is the design, so the tiles it fills are filled and nothing is "changed" yet.
    drafted = seen['drafted']
    assert drafted['source_hash'] == 'sha256:' + seen['designed'].spec_hash
    assert drafted['changed'] is False
    assert drafted['build']['state'] == 'drafted' and drafted['build']['summary'] == 'An approved current build is required.'
    for key in ('actions', 'guardrails', 'model'):
        assert drafted['tiles'][key]['state'] == 'verified', (key, drafted['tiles'][key])
    assert (drafted['tiles']['knowledge']['state'], drafted['tiles']['knowledge']['summary']) == ('verified', f'Reads {PAGE}')

    # After the committed typed build: current, not changed, tiles filled from the draft, and the commit announced itself.
    built, tiles, steps = seen['built']['data'], seen['built']['tiles'], seen['built']['steps']
    assert built['source_hash'] == 'sha256:' + seen['built_draft'].spec_hash
    assert built['build_identity'] is not None and built['changed_since_build'] is False
    assert (steps['build']['state'], steps['build']['summary']) == ('verified', 'Current approved build.')
    assert (steps['design']['state'], steps['design']['summary']) == ('verified', 'Current composition checked.')
    for key in ('actions', 'guardrails', 'model'):
        assert tiles[key]['state'] == 'verified' and not tiles[key]['summary'].startswith('No '), (key, tiles[key])
    assert 'USD' in tiles['guardrails']['summary'] or 'model requests per run' in tiles['guardrails']['summary']
    assert (tiles['knowledge']['state'], tiles['knowledge']['summary']) == ('verified', f'Reads {PAGE}')
    assert 'This host does not yet offer' not in json.dumps(built)
    assert 'spec_current_changed' in seen['events'] and 'agent_built' in seen['events'], seen['events']

    # A draft changed after the build: the build is no longer the current design.
    edited = seen['edited']['data']
    assert edited['changed_since_build'] is True
    assert edited['build_identity'] == built['build_identity'] and edited['source_hash'] != built['source_hash']
    assert (seen['edited']['steps']['build']['state'], seen['edited']['steps']['build']['summary']) == (
        'drafted', 'An approved current build is required.')
    assert edited['fingerprint'] != built['fingerprint']
    assert (seen['unready']['state'], seen['unready']['summary']) == ('drafted', f'Not ready yet: {PAGE}')


def test_t0526_the_purpose_tile_tells_the_client_where_the_one_confirmation_is(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'typed-purpose-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    products.owned(actor, wid).write_file(wid, 'needs/user-needs.md', WORDS, authority='brain')
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                    assert response.status_code == 200, response.text
                    seen['purpose'] = response.json()['tiles'][0]
    on_the_host(brain_client, scenario())
    purpose = seen['purpose']
    assert purpose['state'] == 'drafted'
    assert 'You confirm your purpose once, together with the build, on the build card.' in purpose['explanation']
    assert 'does not yet offer' not in purpose['explanation']


def test_t0526_a_draft_without_a_purpose_is_not_a_design_and_the_proposal_path_is_unchanged(brain_api_db, brain_client, tmp_path):
    """The legacy BuildSpec proposal keeps working: a typed draft whose purpose is not set yet does not replace it."""
    from agentogami.buildspec_schema import load_archetype
    from tests.hosts.test_brain_connection_services import on_the_host
    _with_build_scope(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'typed-legacy-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    store = products.owned(actor, wid)
    content = json.dumps(load_archetype('browser'))
    store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    blank = engine.new_draft(wid, model=client.spec.models['main'].model, max_output_tokens=8192, currency='USD', per_run=1.0)
    path = store._proposal_path(wid, ops.DRAFT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ops.dumps(blank), encoding='utf-8')
    assert blank.purpose_at is None
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                        json={'profile': 'act', 'expected_revision': 0})).status_code == 200
                    response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                    assert response.status_code == 200, response.text
                    seen['data'] = response.json()
    on_the_host(brain_client, scenario())
    import hashlib
    assert seen['data']['source_hash'] == 'sha256:' + hashlib.sha256(content.encode()).hexdigest()
    tiles = {tile['key']: tile for tile in seen['data']['tiles']}
    assert all(tiles[key]['state'] == 'verified' for key in ('actions', 'guardrails', 'model'))
    assert tiles['knowledge']['state'] == 'not_started'


def test_t0526_a_draft_without_a_purpose_and_no_proposal_reads_as_not_started(brain_api_db, brain_client, tmp_path):
    """A designer draft whose purpose is not set is no design: with no BuildSpec proposal either, the blueprint is empty, not an error."""
    from tests.hosts.test_brain_connection_services import on_the_host
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'typed-blank-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    store = products.owned(actor, wid)
    blank = engine.new_draft(wid, model=client.spec.models['main'].model, max_output_tokens=8192, currency='USD', per_run=1.0)
    path = store._proposal_path(wid, ops.DRAFT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ops.dumps(blank), encoding='utf-8')
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                    seen['status'], seen['data'] = response.status_code, response.json()
    on_the_host(brain_client, scenario())
    assert seen['status'] == 200, seen['data']
    assert seen['data']['source_hash'] is None and seen['data']['changed_since_build'] is False
    assert all(tile['state'] == 'not_started' for tile in seen['data']['tiles'])

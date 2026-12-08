"""meeting a design built before it (production 2026-11-23): a small agent was designed, built, approved and self-tested
with a per-answer cap of USD 0.05 on the Opus row, before the floor existed. After the release with its blueprint read
"Design your agent." and "Drafted: The saved design needs a successful composition check." on Actions, Guardrails and Model,
while the review panel still offered Go live: the saved design's check now refuses the cap, and the blueprint shows any refusal
as the generic sentence and drops the whole composition with it.

The old release is the same code with the floor turned off at the design and build paths (`with_retry_floor`); the new release
turns it back on. The page must say the one reason in plain words, keep the rest of the composition, and say that the approved
build may go live as approved (an approved build keeps its approval; the floor applies from the next build), which Go live's
precheck agrees with (the served agent starts on compose's own report, where the floor is a warning).
"""
import re

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts import brain_designer_tools, buildspec_destination
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from brain import designer_ops as ops
from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool

pytestmark = pytest.mark.postgres
PURPOSE = 'You answer the opening hours of the cafe for its staff.'
FLOOR = re.compile(r'^The per-answer cap USD 0\.05 is below the minimum USD (\d+\.\d\d) for this model; raise it on the next build\.$')


def test_a_build_approved_below_the_floor_before_it_existed_says_why_and_may_go_live_as_approved(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    deploy_path = brain_client / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'floor-existing-workspaces')
    wid = products.create(_who(settings.client_id))
    seen = {}
    # the release before no floor at the design and build paths
    for module in (buildspec_destination, brain_designer_tools):
        monkeypatch.setattr(module, 'with_retry_floor', lambda report: report)

    async def build_request(_):
        draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    design = [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': say()},
              {'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': 0.05, 'evidence': say('a few cents')}]
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_agent_ops', {'ops': design}), Text('Drafted.'), build_request, Text('Build card shown.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    async def turn(key, text):
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                                 json={'input': text, 'request_key': key})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                    await turn('old-design', f'{WORDS}. A few cents an answer.')
                    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                          json={'profile': 'act', 'expected_revision': 0})).status_code == 200
                    await turn('old-build', 'Build it')
                    [approval] = (await api.get('/api/approvals', headers=_headers())).json()
                    decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                                             json={'decision': 'approve', 'revision': approval['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime._claim_for_worker('old-builder', 1)
                    await kernel.runtime.execute(lease)
                    assert products.store().status(wid).get('spec_ref'), 'built on the old release'
                    monkeypatch.undo()   # the new release: at the design and build paths
                    response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                    assert response.status_code == 200, response.text
                    seen['blueprint'] = response.json()
                    seen['check'] = (await api.get(f'/api/workspaces/{wid}/composition', headers=_headers())).json()
                    # Go live's precheck: the served agent starts on compose's own report of the committed spec
                    from agentogami.contracts import AgentSpec
                    from agentogami.hosts.committed_build import committed_manifest
                    store = products.owned(_who(settings.client_id), wid)
                    with store.writer(wid):
                        manifest = committed_manifest(store, wid, client_root=kernel.client.root)
                    seen['served'] = kernel.composer.validate(AgentSpec.model_validate(manifest['spec']))
                    from agentogami.hosts.buildspec_validation import cap_floor_gap
                    seen['gap'] = cap_floor_gap(kernel, store, wid)
    on_the_host(brain_client, scenario())

    tiles = {tile['key']: tile for tile in seen['blueprint']['tiles']}
    steps = {step['key']: step for step in seen['blueprint']['steps']}
    guard = tiles['guardrails']
    found = FLOOR.match(guard['summary'])
    assert guard['state'] == 'drafted' and found, guard
    least = found.group(1)
    assert float(least) > 0.05
    assert 'may go live as approved' in guard['explanation'], guard
    for key in ('actions', 'model'):
        assert tiles[key]['state'] == 'verified', (key, tiles[key])   # the rest of the composition is still checked
    assert (steps['design']['state'], steps['design']['summary']) == ('drafted', guard['summary'])
    assert (steps['build']['state'], steps['build']['summary']) == ('verified', 'Current approved build.')
    assert 'needs a successful composition check' not in str(seen['blueprint'])
    # the design check names the floor with the same minimum, so the next build card asks for it
    assert any(item['rule'] == 'budget-retry-floor' and f'at least USD {least}' in item['message']
               for item in seen['check']['report']['validation']['refusals']), seen['check']['report']['validation']
    # Go live's precheck does not refuse the approved build: the page's Go live offer is honest
    assert seen['served'].ok, seen['served'].refusals
    assert seen['gap'] is not None and seen['gap'][:2] == ('0.05', least)

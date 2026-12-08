"""end to end at the designer: the brain sets a per-answer cap of a few cents, the platform refuses it with the minimum the
agent's own first request needs (two bounds, rounded up to the cent), the brain puts that minimum on the draft, and the build card
the client approves shows it. Scripted model, the real host, dispatch and the test Postgres; no live call."""
import json
import re

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_workspace_rules_journey import _last_result
from wiring_harness import settings_for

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
PURPOSE = 'You answer the reporting questions of the shop staff from the sales figures.'
MINIMUM = re.compile(r'each answer needs a cap of at least USD (\d+\.\d\d): every model call reserves at least USD \d+\.\d\d, more as '
                     r'the conversation grows, until the provider reports its cost')


def test_a_few_cents_cap_is_refused_with_the_minimum_and_the_build_card_shows_the_minimum(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    deploy_path = brain_client / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'floor-workspaces')
    wid = products.create(_who(settings.client_id))
    seen = {}

    async def the_minimum(sent):
        refused = _last_result(sent.body)
        seen['refused'] = refused
        found = MINIMUM.search(refused)
        assert found, refused
        seen['minimum'] = found.group(1)
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_guardrail', 'setting': 'budget_per_run',
                                                       'value': float(found.group(1)), 'evidence': say('a few cents')}]})

    async def build_request(_):
        draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    design = [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': say()},
              {'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': 0.05, 'evidence': say('a few cents')}]
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_agent_ops', {'ops': [design[0]]}), ToolCall('propose_agent_ops', {'ops': [design[1]]}),
        the_minimum, Text('Drafted.'), build_request, Text('Build card shown.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': f'{WORDS}. A few cents an answer, please.', 'request_key': 'floor-design'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('floor-designer', 1)
                    await kernel.runtime.execute(lease)
                    chosen = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                        json={'profile': 'act', 'expected_revision': 0})
                    assert chosen.status_code == 200, chosen.text
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Build it', 'request_key': 'floor-build'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('floor-builder', 1)
                    await kernel.runtime.execute(lease)
                    [approval] = (await api.get('/api/approvals', headers=_headers())).json()
                    seen['card'] = json.loads(approval['description'])
    on_the_host(brain_client, scenario())
    assert 'budget-retry-floor' in seen['refused'] and 'budget.per_run' in seen['refused'], seen['refused']
    assert float(seen['minimum']) > 0.05
    budget = seen['card']['card']['per_run_budget']   # the build card the client approves (buildspec_destination.build_card)
    assert budget is not None and budget['amount'] == seen['minimum'], seen['card']

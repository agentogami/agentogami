"""05.37 / 05.18: a typed designer draft is built, approved and run as exactly its AgentSpec.

The designer proposes typed operations, the owner chooses the profile, the build is approved by a person's card, and the
registered agent answers with the draft's instructions. The BuildSpec path is covered by test_kernel_build_native."""
import json

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.contracts import AgentSpec
from brain import designer_ops as ops
from agentogami.hosts import brain_designer_ops as engine
from agentogami.kernel.compose.load import spec_hash
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool

pytestmark = pytest.mark.postgres
PURPOSE = 'You are the typed designer agent for the cafe.'


def test_a_typed_draft_is_approved_built_and_answers_as_its_own_spec(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    deploy_path = brain_client / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'typed-build-workspaces')
    wid = products.create(_who(settings.client_id))
    seen = {}

    async def build_request(_):
        draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
        seen['draft'] = draft
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    design = [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': say()},
              {'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': 0.5, 'evidence': say('Help café staff')}]
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_agent_ops', {'ops': design}), Text('Drafted.'), build_request, Text('Build complete'),
        Text('Typed answer')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                auth = await authenticator_for(kernel)
                app = create_app(kernel, auth, products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': f'{WORDS}. Please design it.', 'request_key': 'typed-design'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('typed-designer', 1)
                    await kernel.runtime.execute(lease)
                    # the owner chooses how much the agent may do (never the designer), then asks for the build
                    chosen = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                        json={'profile': 'act', 'expected_revision': 0})
                    assert chosen.status_code == 200, chosen.text
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Build it', 'request_key': 'typed-build'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('typed-builder', 1)
                    await kernel.runtime.execute(lease)
                    assert products.store().status(wid).get('spec_ref') is None, 'nothing is built before the approval'
                    [approval] = (await api.get('/api/approvals', headers=_headers())).json()
                    described = json.loads(approval['description'])
                    assert described['source_hash'] == 'sha256:' + seen['draft'].spec_hash
                    assert described['build_profile']['profile'] == 'act' and described['spec_ref']['name'] == wid
                    # The card says what the saved design does not have, read from the design the client approves
                    assert described['design_summary']['statement'] == 'Data sources: none. Connections: none.'
                    assert described['design_summary']['data_sources'] == [] and described['design_summary']['connections'] == []
                    decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                        json={'decision': 'approve', 'revision': approval['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime._claim_for_worker('typed-builder', 1)
                    await kernel.runtime.execute(lease)
                    status = products.store().status(wid)
                    ref = seen['ref'] = status['spec_ref']
                    assert ref['name'] == wid and ref['version'] == seen['draft'].spec_hash
                    designed = await api.post(f'/api/workspaces/{wid}/agent/runs', headers=_headers(),
                        json={'input': 'Answer me', 'request_key': 'typed-run'})
                    assert designed.status_code == 202, designed.text
                    [lease] = await kernel.runtime._claim_for_worker('typed-agent', 1)
                    await kernel.runtime.execute(lease)
                    done = await api.get(f"/api/workspaces/{wid}/agent/runs/{lease.run_id}", headers=_headers())
                    assert done.status_code == 200 and done.json()['status'] == 'completed', done.text
                    assert PURPOSE.encode() in model.requests[-1].body
                    # the client confirms their purpose through its own card; the phase machine then sees the typed build as
                    # built from exactly that design
                    needs = products.store().read_file(wid, 'needs/user-needs.md')
                    from brain.records import purpose_of
                    assert (await api.post(f'/api/workspaces/{wid}/purpose', headers=_headers(), json={
                        'subject_ref': purpose_of(needs.encode())[1], 'request_id': 'p1'})).status_code == 200
                    review = (await api.get(f'/api/workspaces/{wid}/designer/review', headers=_headers())).json()
                    seen['review'] = review
    on_the_host(brain_client, scenario())
    states = {item['phase']: item['status'] for item in seen['review']['phases']}
    assert states == {'understand': 'passed', 'learn': 'passed', 'design': 'passed', 'build': 'passed',
                      'self_test': 'open', 'review': 'passed', 'deliver': 'open'}   # Go live follows the approved build
    assert seen['review']['spec']['name'] == wid and seen['review']['spec']['spec_hash'] == seen['ref']['spec_hash']
    manifest = [json.loads(path.read_text(encoding='utf-8')) for path in
                (products.store()._find(wid) / 'design' / 'spec-provenance').glob('k-*.json')]
    assert len(manifest) == 1 and manifest[0]['typed'] is True and manifest[0]['spec']['profile'] == 'act'
    assert manifest[0]['spec']['instructions'] == PURPOSE and manifest[0]['spec']['budget']['per_run'] in ('0.5', 0.5, '0.500000')


def test_a_build_approved_for_one_draft_cannot_build_a_changed_one(brain_api_db, brain_client, tmp_path):
    """The approval names the draft's hash; a draft edited after the card was shown builds nothing."""
    from types import SimpleNamespace
    from brain.ext.workspace import WorkspaceError
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    from tests.hosts.test_brain_connection_services import on_the_host
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'typed-stale-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    store = products.owned(actor, wid)
    store.set_build_profile(wid, expected_revision=0, profile='act', principal={
        'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id})
    base = engine.new_draft(wid, model=client.spec.models['main'].model, max_output_tokens=8192, currency='USD', per_run=1.0)

    def save(instructions):
        raw = {**base.spec, 'instructions': instructions}
        state = base.model_copy(update={'spec': raw, 'spec_hash': spec_hash(AgentSpec.model_validate(raw)),
            'purpose_at': 'sha256:' + '1' * 64})
        path = store._proposal_path(wid, ops.DRAFT_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ops.dumps(state), encoding='utf-8')
        return state

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                destination = _KernelBuildDestination(products, kernel._spec_routes, actor, wid, client=client)
                first = save('First version of the cafe agent.')
                approved = 'sha256:' + first.spec_hash
                action = SimpleNamespace(idempotency_key='k1', approval_id='a1', grant_id=None, prepared=SimpleNamespace(
                    tool='brain.build_agent', tool_version='1', resource_key=f'brain:workspace:{wid}',
                    args={'workspace_id': wid, 'spec_hash': approved},
                    model_dump=lambda mode='json': {'preconditions': destination.preconditions(wid)}))
                receipt, captured = destination._capture(action)
                assert receipt is None and captured[0]['source_hash'] == approved
                save('A different version, edited after the card was shown.')
                with pytest.raises(WorkspaceError, match='approved'):
                    destination._capture(action)
    on_the_host(brain_client, scenario())

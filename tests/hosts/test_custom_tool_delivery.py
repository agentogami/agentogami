"""W7b (B1-01, B1-06): every delivery door carries a custom tool and runs it the same way.

- The code export (05.44) carries its generated module exactly, as it carries a connector recipe; `agentogami check` on the
  exported project composes it. Go live (the deployer) and the download (the appliance bundle) take that same export: Go
  live no longer has a reason to refuse it (it is no sandbox, it needs no credential) and the appliance keeps the module.
- A served agent (the delivered host, no brain package) runs the tool in its own process; a changed module never loads.
- The self-test world accepts an agent with custom tools and leaves them to the host's runner, as the delivered agent."""
import io
import json
import zipfile
from types import SimpleNamespace

import httpx
import pytest

from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_client_export_guards import export_inputs  # noqa: F401
from test_golive_deployer import config_of
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami import custom_tools
from agentogami.contracts import AgentSpec, EffectClass, SpecRef, SpecRejected
from agentogami.hosts.api import create_app
from agentogami.hosts.appliance import stage_bundle
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import ExportRefused, render_project
from agentogami.hosts.golive_credentials import needs_of_zip
from agentogami.hosts.golive_deployer import check_project
from agentogami.hosts.golive_spool import ServeRequest, request_id_for
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.compose.tools import gather_bindings
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    """These tests exercise the tool's own semantics, so they opt in to the local, unconfined runner by name
    (agentogami/testing/custom_tools_local.py); production has no runner unless a confined one is configured."""
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


MANIFEST = {'name': 'lookup_order', 'version': 1, 'purpose': 'The status of one order by its number',
            'side_effects': False, 'secret_refs': [], 'egress': ['api.shop.example'], 'dependencies': [], 'reads': [],
            'writes': [], 'traces_to': []}
CODE = ('def lookup_order(order_id: int) -> dict:\n'
        '    return {"id": order_id, "status": "shipped" if order_id == 42 else "unknown", "ran_as": __name__}\n')
HASH = 'sha256:' + 'f' * 64


def _tool():
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    return declaration, custom_tools.module_name(declaration), custom_tools.source_of(declaration)


def _render(inputs, tmp_path, tools):
    spec, deploy = inputs
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'tools': {'modules': sorted(tools)}})
    staging = tmp_path / 'staging-export'
    staging.mkdir(exist_ok=True)
    ref = SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    return spec, ref, render_project(spec, deploy, (), client='orders-agent', audience='customer',
        channels=('authenticated_api',), staging=staging, custom_tools=tools, spec_ref=ref)


def test_the_export_carries_the_custom_tool_and_go_live_and_the_appliance_accept_it(export_inputs, tmp_path):
    declaration, module, source = _tool()
    spec, ref, data = _render(export_inputs, tmp_path, {module: source})
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.read(f'src/{module}/__init__.py').decode() == source
        report = json.loads(archive.read('export-report.json'))
        archive.extractall(tmp_path / 'unpacked')
    assert report['structural_ok'] is True, report['check']
    assert report['inventory']['custom_tools'] == [{'module': module, 'name': 'lookup_order', 'version': 1,
        'purpose': MANIFEST['purpose'], 'egress': ['api.shop.example'], 'effect': 'read'}]
    loaded = load_client(tmp_path / 'unpacked', 'dev')
    assert loaded.spec == spec
    bindings, problems = gather_bindings(loaded.spec.tools.modules, _client_root=tmp_path / 'unpacked')
    assert not problems and [tool.spec.name for tool in bindings] == ['lookup_order']
    assert bindings[0].spec.effect is EffectClass.READ
    # Go live: no credential to carry and nothing to refuse (no sandbox capability, no MCP)
    assert needs_of_zip(data) == ()
    wid = 'ws_' + 'a' * 12
    request = ServeRequest(request_id=request_id_for(wid, 'e1'), kind='serve', reason='go_live', workspace_id=wid,
                           spec_ref=ref, order=1, audience='customer', export_sha256='0' * 64,
                           requested_at='2026-10-27T10:00:00+00:00')
    # An agent with a custom tool is served with the code-sandbox sidecar, so the server names its pinned image
    agent, deploy, needs = check_project(tmp_path / 'unpacked', request,
                                         config_of(tmp_path, sandbox_image='agentogami-code-sandbox@sha256:' + 'e' * 64))
    assert agent['tools']['modules'] == [module] and needs == ()
    # the download: the appliance image's bundle keeps the module
    stage_bundle(tmp_path / 'unpacked', tmp_path / 'bundle')
    assert (tmp_path / 'bundle' / 'src' / module / '__init__.py').read_text(encoding='utf-8') == source


@pytest.mark.parametrize('change', ['source', 'module'])
def test_the_export_refuses_a_custom_tool_module_that_is_not_its_exact_generated_source(export_inputs, tmp_path, change):
    declaration, module, source = _tool()
    tools = ({module: source.replace('shipped', 'refunded')} if change == 'source'
             else {custom_tools.PREFIX + '0' * 64: source})
    with pytest.raises(ExportRefused, match='custom tool'):
        _render(export_inputs, tmp_path, tools)


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['none', 'tampered-source'])
def test_a_served_agent_runs_the_custom_tool_in_its_own_process(api_db, tmp_path_factory, change):
    tmp_path = tmp_path_factory.mktemp('served-tool')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    declaration, module, source = _tool()
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(source.replace('shipped', 'refunded') if change == 'tampered-source' else source,
                                        encoding='utf-8', newline='\n')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('tools.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])
    model = CensusTransport('anthropic', [ToolCall('lookup_order', {'order_id': 42}), Text('Order 42 has shipped.')])
    secrets = key_secrets(**token_values())

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            if change == 'tampered-source':
                with pytest.raises(SpecRejected):
                    async with open_kernel(host, load_client(root, 'dev'), http_client=http):
                        pass
                return
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    started = await client.post('/api/sessions/orders/runs', headers=ALICE,
                        json={'input': 'Where is order 42?', 'request_key': 'order-42'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('order-42', 1)
                    await kernel.runtime.execute(lease)
                    request = json.loads(model.requests[-1].body)
                    returns = [block for message in request['messages'] for block in message.get('content', [])
                               if isinstance(block, dict) and block.get('type') == 'tool_result']
                    content = returns[-1]['content'][0]['text']
                    assert content.startswith('<untrusted_tool_result source="lookup_order">'), content[:200]
                    returned = json.loads(next(line for line in content.splitlines() if line.startswith('{')))
                    assert returned == {'result': {'id': 42, 'status': 'shipped', 'ran_as': 'agentogami_custom_tool'}}
    on_the_host(root, scenario())


def test_the_self_test_world_accepts_custom_tools_and_leaves_them_to_the_hosts_runner(tmp_path):
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.hosts.test_world import TestWorldHost
    declaration, module, source = _tool()
    root = credential_root(tmp_path)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}))
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(source, encoding='utf-8', newline='\n')
    spec = load_client(root, 'dev').spec
    scope = QualityScope(client_id='client-tool', tenant_id='t1', workspace_id='w1', subject_id='u1')
    ref = SpecRef(client_id=scope.client_id, name=spec.name, version=spec.version, spec_hash=spec_hash(spec))

    async def authorize(connection, selected):
        raise AssertionError('accepting a target reaches no database')
    world = TestWorldHost(QualityHostStore(None, authorize=authorize), scope=scope, target_ref=ref)
    world.validate_client(SimpleNamespace(spec=spec))
    [tool] = custom_tools.custom_tool(declaration)
    assert world.bind(ref, spec.tools.modules, (tool,)) == (tool,)

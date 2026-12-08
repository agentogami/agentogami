"""W7a (B1-02): the export carries a connector recipe exactly as it carries a kept query (05.44): its exact
generated module and the NAMES of its credentials, never a value; the module reloads as the same read tools, and Go live
reads the same credentials from the export (golive_credentials.needs_of)."""
import io
import json
import zipfile

import pytest

from test_client_export_guards import export_inputs  # noqa: F401
from agentogami.adapters.http import recipe, spec_import
from agentogami.contracts import AgentSpec, EffectClass, SpecRef
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import ExportRefused, render_project
from agentogami.hosts.golive_credentials import Need, needs_of_zip
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.compose.tools import gather_bindings

OWNER = {'client_id': 'client', 'tenant_id': 'tenant', 'subject_id': 'owner'}
OPENAPI = json.dumps({
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.shop.example/v1'}],
    'components': {'securitySchemes': {'oauth': {'type': 'oauth2', 'flows': {'clientCredentials': {
        'tokenUrl': 'https://login.shop.example/token', 'scopes': {}}}}}},
    'security': [{'oauth': []}],
    'paths': {'/account': {'get': {'operationId': 'getAccount'}},
              '/orders/{orderId}': {'get': {'operationId': 'getOrder', 'parameters': [
                  {'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}]}}},
})


def _connector():
    declaration = recipe.declaration_of(spec_import.from_openapi(OPENAPI), name='shop_api', owner=OWNER,
                                        probe='get_account')
    return declaration, recipe.module_name(declaration), recipe.source_of(declaration)


def _render(inputs, tmp_path, connectors):
    spec, deploy = inputs
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'tools': {'modules': sorted(connectors)}})
    staging = tmp_path / 'staging-export'
    staging.mkdir(exist_ok=True)
    return spec, render_project(spec, deploy, (), client='shop-agent', audience='customer',
        channels=('authenticated_api',), staging=staging, http_connectors=connectors,
        spec_ref=SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec)))


def test_the_export_carries_the_connector_module_and_its_refs_and_go_live_reads_them(export_inputs, tmp_path,
                                                                                      monkeypatch):
    declaration, module, source = _connector()
    spec, data = _render(export_inputs, tmp_path, {module: source})
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.read(f'src/{module}/__init__.py').decode() == source
        env = archive.read('.env.example').decode()
        assert 'AGENTOGAMI_SECRET_SHOP_API_CLIENT_ID=\n' in env and 'AGENTOGAMI_SECRET_SHOP_API_CLIENT_SECRET=\n' in env
        report = json.loads(archive.read('export-report.json'))
        assert report['structural_ok'] is True, report['check']
        assert report['inventory']['http_connectors'] == [{'module': module, 'name': 'shop_api',
            'base_url': 'https://api.shop.example/v1', 'refs': ['shop_api_client_id', 'shop_api_client_secret'],
            'client_id': 'client', 'tenant_id': 'tenant', 'subject_id': 'owner'}]
        assert {'shop_api_client_id', 'shop_api_client_secret'} <= set(report['inventory']['credential_refs'])
        archive.extractall(tmp_path / 'unpacked')
    loaded = load_client(tmp_path / 'unpacked', 'dev')
    assert loaded.spec == spec
    bindings, problems = gather_bindings(loaded.spec.tools.modules, _client_root=tmp_path / 'unpacked')
    assert not problems and {tool.spec.name for tool in bindings} == {'get_account', 'get_order'}
    assert all(tool.spec.effect is EffectClass.READ for tool in bindings)
    # Go live and the app read the same file: both refs go to the token host, and the token they buy to the API's host
    # (W7a review (2): both on the reach list), under the owner the connector names
    # (with the origin each value is bound to on its card, and the recipe version a key stored before must have passed)
    needs = needs_of_zip(data)
    origin, version = 'https://login.shop.example:443', recipe.version(json.loads(json.dumps(recipe.read_declaration(module, source))))
    assert needs == (Need('shop_api_client_id', 'http', 'connector', 'login.shop.example', owner=('client', 'tenant', 'owner'),
                          also=('api.shop.example',), origin=origin, version=version),
                     Need('shop_api_client_secret', 'http', 'connector', 'login.shop.example',
                          owner=('client', 'tenant', 'owner'), also=('api.shop.example',), origin=origin, version=version))


@pytest.mark.parametrize('change', ['source', 'module'])
def test_the_export_refuses_a_connector_module_that_is_not_its_exact_generated_source(export_inputs, tmp_path, change):
    declaration, module, source = _connector()
    if change == 'source':
        connectors = {module: source.replace('api.shop.example', 'elsewhere.example')}
    else:
        connectors = {recipe.PREFIX + '0' * 64: source}
    with pytest.raises(ExportRefused):
        _render(export_inputs, tmp_path, connectors)

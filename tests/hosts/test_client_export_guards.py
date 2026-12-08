"""05.44 renderer precautions at the pure project boundary."""
import io
import json
import zipfile

import pytest

from agentogami.contracts import AgentSpec, SpecRef
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import ExportRefused, render_project
from agentogami.hosts.new import NewError, create_client
from agentogami.kernel.compose.load import spec_hash


@pytest.fixture
def export_inputs(tmp_path):
    root = tmp_path/'source'
    create_client('source-agent', root)
    client = load_client(root, 'dev')
    raw = client.spec.model_dump(mode='json')
    raw.update(tools={'modules': []}, instructions='The exact committed instructions.')
    return AgentSpec.model_validate(raw), client.deploy


_STAGING = {}


@pytest.fixture(autouse=True)
def staging(tmp_path):
    """The caller-owned folder render_project now requires, private to each test."""
    folder = tmp_path / 'staging'
    folder.mkdir()
    _STAGING['folder'] = folder
    return folder


def render(inputs, **kwargs):
    spec, deploy = inputs
    return render_project(spec, deploy, kwargs.pop('packages', ()), client=kwargs.pop('client', 'safe-export'),
        audience=kwargs.pop('audience', spec.audience), channels=kwargs.pop('channels', ('authenticated_api',)),
        spec_ref=SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec)),
        staging=kwargs.pop('staging', None) or _STAGING['folder'], **kwargs)


@pytest.mark.parametrize('field,change,reason', [
    ('tools', {'modules': ['module_that_must_never_be_imported']}, 'tools.modules'),
    ('capabilities', {'unknown-card': {}}, 'capabilities'),
    ('capabilities', {'sql': {'queries': {'unapproved': 'select 1'}}}, 'capabilities'),
    ('instructions', 'unapproved/prompt.md', 'instructions'),
])
def test_t0544_renderer_refuses_unsupported_spec_without_importing_modules(export_inputs, field, change, reason):
    spec, deploy = export_inputs
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), field: change})
    with pytest.raises(ExportRefused, match=reason):
        render((spec, deploy))


@pytest.mark.parametrize('channel', ['customer', 'public_widget', 'anonymous_api'])
def test_t0544_internal_renderer_refuses_customer_transport(export_inputs, channel):
    spec, deploy = export_inputs
    spec = spec.model_copy(update={'audience': 'internal'})
    with pytest.raises(ExportRefused, match='customer channels'):
        render((spec, deploy), channels=(channel,))
    with pytest.raises(ExportRefused, match='customer channels'):
        render((spec, deploy.model_copy(update={'channels': (channel,)})))


def test_t0544_renderer_cannot_reclassify_committed_audience(export_inputs):
    with pytest.raises(ExportRefused, match='audience'):
        render(export_inputs, audience='internal')


@pytest.mark.parametrize('client', ['../escape', 'x/escape', 'C:\\escape', 'unsafe\r\nheader'])
def test_t0544_renderer_refuses_project_path_and_header_escape(export_inputs, client):
    with pytest.raises(NewError):
        render(export_inputs, client=client)


@pytest.mark.parametrize('audience', ['customer', 'internal'])
def test_t0544_renderer_refuses_scripted_packages_without_stripping_or_repinning(export_inputs, audience):
    from agentogami.capabilities.skills import scan_skill
    spec, deploy = export_inputs
    package = scan_skill('report', {'SKILL.md': '---\nname: report\ndescription: Report\n---\nReport steps.\n',
        'scripts/report.py': "print('approved script')\n"})
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'audience': audience,
        'skills': [{'path': 'skills/report', 'hash': package['pin'], 'listed': True}]})
    with pytest.raises(ExportRefused, match='scripts and execution'):
        render((spec, deploy), packages=(package,))


def test_t0544_renderer_keeps_explicit_internal_audience_and_empty_secret_values(export_inputs, monkeypatch):
    spec, deploy = export_inputs
    sentinel = 'PLANTED EXPORT ENVIRONMENT VALUE'
    monkeypatch.setenv('AGENTOGAMI_SECRET_ANTHROPIC_API_KEY', sentinel)
    data = render((spec.model_copy(update={'audience': 'internal'}), deploy))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert json.loads(archive.read('agent.yaml'))['audience'] == 'internal'
        assert all(sentinel.encode() not in archive.read(name) for name in archive.namelist())
        assert archive.read('.env.example') == b'AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=\nAGENTOGAMI_SECRET_POSTGRES_DSN=\n'
        report = json.loads(archive.read('export-report.json'))
        assert report['structural_ok'] is True and report['ready'] is False
        assert all(item['status'] == 'unresolvable' for item in report['check']['secrets'])


@pytest.mark.parametrize('missing', [None, 'provider', 'model', 'fallback'])
def test_t0544_export_retains_all_declared_model_routes_or_refuses(export_inputs, missing):
    from agentogami.kernel.compose.deploy import DeploySpec
    spec, deploy = export_inputs
    raw = spec.model_dump(mode='json')
    raw['models']['main']['fallback'] = ['backup:claude-opus-4-6']
    raw['models']['critic'] = {'model': 'anthropic:claude-opus-4-6', 'max_output_tokens': 1024}
    spec = AgentSpec.model_validate(raw)
    bindings = deploy.model_dump(mode='json')
    bindings['providers']['backup'] = {**bindings['providers']['anthropic'],
        'api_key': {'secret': 'required-backup-key'}}
    if missing == 'provider':
        del bindings['providers']['anthropic']
    elif missing == 'model':
        del bindings['providers']['anthropic']['models']['claude-sonnet-4-6']
    elif missing == 'fallback':
        del bindings['providers']['backup']
    deploy = DeploySpec.model_validate(bindings)
    if missing:
        with pytest.raises(ExportRefused, match='models: required provider/model binding'):
            render((spec, deploy))
        return
    with zipfile.ZipFile(io.BytesIO(render((spec, deploy)))) as archive:
        for env in ('dev', 'prod'):
            providers = json.loads(archive.read(f'deploy/{env}.yaml'))['providers']
            assert set(providers['anthropic']['models']) == {'claude-sonnet-4-6', 'claude-opus-4-6'}
            assert set(providers['backup']['models']) == {'claude-opus-4-6'}
            assert providers['backup']['api_key'] == {'secret': 'required-backup-key'}
        assert b'AGENTOGAMI_SECRET_REQUIRED_BACKUP_KEY=\n' in archive.read('.env.example')


def test_t0544_renderer_bounds_project_member_count_before_writing(export_inputs):
    from agentogami.capabilities.skills import scan_skill
    spec, deploy = export_inputs
    package = scan_skill('report', {'SKILL.md': '---\nname: report\ndescription: Report\n---\nReport steps.\n'})
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'skills': [
        {'path': 'skills/report'+str(i), 'hash': package['pin'], 'listed': True} for i in range(257)]})
    with pytest.raises(ExportRefused, match='file limit'):
        render((spec, deploy), packages=(package,))


# Unselected platform connector/index bindings: test_client_export_sources.py (they are neither exported nor a refusal).


def test_t0544_renderer_preserves_occupied_destination(export_inputs, staging):
    target = staging/'safe-export'
    target.mkdir()
    (target/'keep.txt').write_bytes(b'EXISTING OPERATOR BYTES')
    with pytest.raises(NewError, match='not empty'):
        render(export_inputs)
    assert (target/'keep.txt').read_bytes() == b'EXISTING OPERATOR BYTES'
    assert sorted(p.name for p in target.iterdir()) == ['keep.txt']


def test_t0544_renderer_enforces_existing_artifact_byte_ceiling(export_inputs, monkeypatch):
    from agentogami.hosts import client_export
    # A reduced test ceiling proves refusal without allocating a huge fixture.
    monkeypatch.setattr(client_export, 'MAX_FILE_SIZE', 1024)
    with pytest.raises(ExportRefused, match='project limit'):
        render(export_inputs)


# ---- D7: the shop connector -----------------------------------------------------------------------------------------------


def woo_inputs(export_inputs, audience='customer'):
    from agentogami.hosts.woocommerce_wiring import WooCommerceFile
    spec, deploy = export_inputs
    raw = spec.model_dump(mode='json')
    raw.update(audience=audience, capabilities={'woocommerce': {'idempotency_window_s': 60.0}},
               policy={'roles': {'client': ['woocommerce.read']},
                       'approvals': {'update_order_status': {'reviewers': {'role': 'client'}}}})
    binding = WooCommerceFile(shop='https://shop.example.com/store', account='t1', user='u1', key='woo-key', secret='woo-secret')
    return (AgentSpec.model_validate(raw), deploy), binding


@pytest.mark.parametrize('audience', ['customer', 'internal'])
def test_d7_a_woocommerce_spec_exports_its_shop_as_references_only(export_inputs, audience):
    inputs, binding = woo_inputs(export_inputs, audience)
    data = render(inputs, woocommerce=binding, audience=audience)
    archive = zipfile.ZipFile(io.BytesIO(data))
    for env in ('dev', 'prod'):
        shop = json.loads(archive.read(f'deploy/{env}.woocommerce.yaml'))
        assert shop == {'shop': 'https://shop.example.com/store', 'key': 'woo-key', 'secret': 'woo-secret',
                        'customer_facing': audience == 'customer'}, 'the address and two reference names: no account, no value'
    report = json.loads(archive.read('export-report.json'))
    assert report['inventory']['woocommerce'] == {'shop': 'https://shop.example.com/store', 'credential_refs': ['woo-key', 'woo-secret']}
    assert {'woo-key', 'woo-secret'} <= set(report['inventory']['credential_refs'])
    assert 'account and user' in report['operator_action']
    assert 'review them before assigning any role' in report['operator_action'], 'the roles and approvals the agent keeps are said to need a review'
    assert json.loads(archive.read('agent.yaml'))['capabilities'] == {'woocommerce': {'idempotency_window_s': 60.0}}
    assert '"u1"' not in archive.read('deploy/dev.woocommerce.yaml').decode() and 't1' not in archive.read('deploy/dev.woocommerce.yaml').decode()


def test_d7_the_exported_shop_file_is_checked_and_asks_for_the_operators_identity(export_inputs, tmp_path):
    from agentogami.adapters.secrets import EnvSecretResolver
    from agentogami.hosts.check import check_client
    inputs, binding = woo_inputs(export_inputs)
    archive = zipfile.ZipFile(io.BytesIO(render(inputs, woocommerce=binding)))
    root = tmp_path / 'unzipped'
    archive.extractall(root)
    findings = [item for item in check_client(root, 'dev', EnvSecretResolver({})).file_refusals if item.rule == 'woocommerce']
    assert len(findings) == 1 and 'woocommerce.yaml:account' in findings[0].message, 'the file is complete only once the operator names the owner'
    import yaml
    path = root / 'deploy' / 'dev.woocommerce.yaml'
    path.write_text(yaml.safe_dump({**json.loads(path.read_text()), 'account': 't1', 'user': 'u1'}), encoding='utf-8')
    assert [item for item in check_client(root, 'dev', EnvSecretResolver({})).file_refusals if item.rule == 'woocommerce'] == []


def test_d7_the_binding_travels_with_the_capability_and_only_with_it(export_inputs):
    inputs, binding = woo_inputs(export_inputs)
    with pytest.raises(ExportRefused, match='woocommerce'):
        render(inputs)                                       # the capability without a shop binding
    spec, deploy = export_inputs
    with pytest.raises(ExportRefused, match='woocommerce'):
        render((spec, deploy), woocommerce=binding)           # a binding without the capability


def test_d7_customer_and_internal_audience_rules_still_hold_for_the_shop(export_inputs):
    inputs, binding = woo_inputs(export_inputs, 'internal')
    for channel in ('customer', 'public_widget', 'anonymous_api'):
        with pytest.raises(ExportRefused, match='customer channels'):
            render(inputs, woocommerce=binding, audience='internal', channels=(channel,))
    with pytest.raises(ExportRefused, match='audience'):
        render(inputs, woocommerce=binding, audience='customer')

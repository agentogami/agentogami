"""E2E golden bakery D5, D7, D9, D10: the export is a clean customer artifact, at the pure project boundary.

The bakery export shipped the `agentogami new` template whole (CI, Dependabot, word-count and notes example code, a README that
described them and said `assist` while agent.yaml said `act`), the designing deployment's policy (the brain's approvals), its
internal gateway address, and named the agent by the workspace slug. Nothing here calls a model or a network.
"""
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from test_client_export_guards import export_inputs, render, staging  # noqa: F401
from agentogami.contracts import AgentSpec
from agentogami.hosts.client_export import ExportRefused, deliverable_base_url, exported_agent_name, exported_policy
from agentogami.kernel.compose.deploy import DeploySpec

BRAIN_POLICY = {
    'roles': {'client': ['tools.execute', 'credentials.write', 'woocommerce.read', 'woocommerce.write', 'tasks.write']},
    'approvals': {name: {'reviewers': {'role': 'client', 'not_requester': False}} for name in (
        'brain.build_agent', 'create_task', 'approve_scaffold_tool', 'publish_quality_change', 'update_order_status')}}
OWNER = {'create_task': 'tasks', 'publish_quality_change': 'quality', 'update_order_status': 'woocommerce'}


def members(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def faq(export_inputs, **changes):
    """A read-only agent (no tool, no capability) carrying the designing deployment's policy."""
    spec, deploy = export_inputs
    raw = spec.model_dump(mode='json')
    raw.update(instructions='You answer customers of the bakery from its page.', policy=BRAIN_POLICY, **changes)
    return AgentSpec.model_validate(raw), deploy


# --- D7: the file set -----------------------------------------------------------------------------------------------

def test_the_export_holds_the_agent_and_not_the_template(export_inputs):
    out = members(render(export_inputs, display_name='Nan-e Khoneh Bakery assistant'))
    assert set(out) == {'agent.yaml', 'deploy/dev.yaml', 'deploy/prod.yaml', '.env.example', '.gitignore', 'pyproject.toml',
                        'README.md', 'export-report.json'}
    payload = b'\n'.join(out.values()).decode()
    for template in ('word_count', 'notes.create', 'NoteStore', 'dependabot', 'bump_agentogami_pin', 'prompts/system.md'):
        assert template not in payload, template
    assert 'github' not in out['README.md'].decode().lower()
    assert 'git+https' in out['pyproject.toml'].decode(), 'the pin `agentogami package` reads stays'
    assert 'description = "Nan-e Khoneh Bakery assistant"' in out['pyproject.toml'].decode()
    assert 'dependency-groups' not in out['pyproject.toml'].decode() and 'where = ["src"]' not in out['pyproject.toml'].decode()
    assert json.loads(out['export-report.json'])['structural_ok'] is True


def test_the_readme_describes_this_agent_and_its_profile(export_inputs, tmp_path):
    (tmp_path / 'second').mkdir()
    spec, deploy = faq(export_inputs, profile='assist')
    out = members(render((spec, deploy), display_name='Nan-e Khoneh Bakery assistant', tool_owner={}))
    readme = out['README.md'].decode()
    assert readme.startswith('# Nan-e Khoneh Bakery assistant\n')
    assert 'Profile: `assist`' in readme and json.loads(out['agent.yaml'])['profile'] == 'assist'
    assert 'Tools: none' in readme and 'agentogami check --env dev' in readme and 'agentogami package' in readme
    assert 'nothing runs in CI' in readme and 'github' not in readme.lower()
    act = members(render(faq(export_inputs, profile='act'), display_name='Shop agent', tool_owner={},
                         staging=tmp_path / 'second'))
    assert 'Profile: `act`' in act['README.md'].decode() and json.loads(act['agent.yaml'])['profile'] == 'act'


def test_the_readme_has_the_knowledge_step_only_when_the_agent_has_knowledge(export_inputs, tmp_path):
    (tmp_path / 'second').mkdir()
    from test_client_export_sources import knowledge_spec, snapshot
    spec, deploy = export_inputs
    assert 'knowledge load' not in members(render((spec, deploy), display_name='A'))['README.md'].decode()
    out = members(render((knowledge_spec(spec), deploy), display_name='Bakery', knowledge={'manuals': snapshot()},
                         staging=tmp_path / 'second'))
    readme = out['README.md'].decode()
    assert '`knowledge/manuals/` (1 source(s), 2 chunk(s), texts only)' in readme
    assert 'agentogami knowledge load --env dev' in readme and 'after loading the knowledge' in readme
    assert 'Tools: search of its knowledge' in readme


# --- D5: the policy of the delivered agent --------------------------------------------------------------------------

def test_a_read_only_agent_carries_no_approval_of_the_designing_deployment(export_inputs):
    spec, deploy = faq(export_inputs)
    searching = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'capabilities': {'retrieval': {'index': 'manuals'}}})
    policy = exported_policy(searching, OWNER)
    assert policy['approvals'] == {} and policy['roles'] == {}
    shipped = json.loads(members(render((spec, deploy), tool_owner=OWNER))['agent.yaml'])['policy']
    assert shipped['approvals'] == {} and shipped['roles'] == {}
    assert 'brain.build_agent' not in json.dumps(shipped) and 'woocommerce.write' not in json.dumps(shipped)


def test_an_agent_keeps_the_rules_of_the_tools_its_capabilities_give_it(export_inputs):
    spec, _ = faq(export_inputs)
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'capabilities': {'woocommerce': {'idempotency_window_s': 60}}})
    policy = exported_policy(spec, OWNER)
    assert set(policy['approvals']) == {'update_order_status'}, 'only the rule of the shop tool; not the brain\'s'
    assert policy['roles'] == BRAIN_POLICY['roles'], 'its reviewer role stays declared'


def test_without_a_designing_deployment_to_ask_nothing_is_removed(export_inputs):
    spec, _ = faq(export_inputs)
    assert exported_policy(spec, None)['approvals'].keys() == BRAIN_POLICY['approvals'].keys()


# --- D10: no internal gateway address -------------------------------------------------------------------------------

@pytest.mark.parametrize('url', ['http://gwproxy:9000/api/anthropic', 'http://localhost:9000/x', 'http://127.0.0.1:9000/x',
                                 'http://10.0.3.4/x', 'http://192.168.1.9:8080/x', 'http://gateway.internal/x', 'http://[::1]:9/x'])
def test_an_internal_gateway_address_is_not_exported(url):
    assert deliverable_base_url('anthropic', url, 'https://api.anthropic.com') == 'https://api.anthropic.com'
    placeholder = deliverable_base_url('openrouter', url, None)
    assert placeholder.startswith('https://set-the-openrouter-gateway-address.invalid') and '9000' not in placeholder


def test_a_public_gateway_address_is_kept():
    assert deliverable_base_url('x', 'https://api.example.com/v1', 'https://other.example/') == 'https://api.example.com/v1'


def test_the_export_does_not_carry_the_designing_stacks_gateway_and_says_what_to_set(export_inputs):
    spec, deploy = export_inputs
    raw = deploy.model_dump(mode='json')
    raw['providers']['anthropic']['base_url'] = 'http://gwproxy:9000/api/anthropic'
    raw['providers']['openrouter'] = {**raw['providers']['anthropic'], 'wire': 'openai',
        'base_url': 'http://gwproxy:9000/api/openrouter/v1', 'api_key': {'secret': 'openrouter_api_key'}}
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'models': {
        **spec.model_dump(mode='json')['models'], 'embedding': {'model': 'openrouter:claude-sonnet-4-6', 'max_output_tokens': 1}}})
    out = members(render((spec, DeploySpec.model_validate(raw)), display_name='Bakery'))
    assert b'gwproxy' not in b'\n'.join(out.values())
    dev = json.loads(out['deploy/dev.yaml'])['providers']
    assert dev['anthropic']['base_url'] == 'https://api.anthropic.com'
    assert dev['openrouter']['base_url'] == 'https://set-the-openrouter-gateway-address.invalid/api/openrouter/v1'
    report = json.loads(out['export-report.json'])
    assert report['inventory']['provider_base_urls_to_set'] == ['openrouter'] and 'openrouter' in report['operator_action']
    assert '`openrouter`' in out['README.md'].decode()


# --- D9: the name ---------------------------------------------------------------------------------------------------

def test_the_agent_is_named_by_what_it_is_called_and_never_by_the_project_slug_when_a_name_exists():
    assert exported_agent_name('Nan-e Khoneh Bakery assistant', 'd-faq') == 'nan-e-khoneh-bakery-assistant'
    assert exported_agent_name('', 'd-faq') == 'd-faq', 'only with no name at all does the project name remain'


def test_the_export_title_and_name_come_from_the_display_name(export_inputs):
    out = members(render(export_inputs, client='d-faq', agent_name=exported_agent_name('Nan-e Khoneh Bakery assistant', 'd-faq'),
                         display_name='Nan-e Khoneh Bakery assistant'))
    assert json.loads(out['agent.yaml'])['name'] == 'nan-e-khoneh-bakery-assistant'
    assert out['README.md'].decode().startswith('# Nan-e Khoneh Bakery assistant\n') and '# d-faq' not in out['README.md'].decode()


@pytest.mark.parametrize('name,title', [
    ('nan-e-khoneh-bakery-assistant', 'Nan e khoneh bakery assistant'),   # the export's name, shown as words
    ('Blue Door FAQ', 'Blue Door FAQ'),                                  # a title with spaces is shown as it is
    ('agent', 'agent'), ('ws_0123456789ab', 'Assistant'),                # nothing to split; the internal id is never shown
])
def test_the_chat_and_api_title_shows_the_exported_name_as_words(name, title):
    """D9: the chat page's title comes from the spec name; the export writes it as lowercase words joined by '-', which a
    title shows as words. The model id (`/v1/models`) and the OpenAPI title (and the SDK generated from it) keep the name as it
    is (`shown_agent_name`)."""
    from agentogami.hosts.delivery import readable_title, shown_agent_name
    assert readable_title(name, 'Assistant') == title
    assert shown_agent_name('nan-e-khoneh-bakery-assistant', 'agent') == 'nan-e-khoneh-bakery-assistant'


# --- / Issue #134 (docs/refactor/specs/model-route.md §0, §5, phase 1): the export says where its model calls go ---------------------

DISCLOSURE = ("While the agent is designed and tested in agentogami Studio, your documents and test messages are processed by "
              "agentogami's own model services; the deployed agent uses the model route named below.")


def test_model_route_the_export_inventory_names_each_role_in_words_and_the_readme_discloses_the_test_service(export_inputs):
    spec, _ = export_inputs
    out = members(render(export_inputs, display_name='Bakery'))
    route = json.loads(out['export-report.json'])['inventory']['model_route']
    assert route == {'main': {'model': 'Claude Sonnet 4.6', 'kind': 'gateway', 'region': None}}, 'in words, the kind, and no region'
    assert set(route) == set(spec.models)
    readme = out['README.md'].decode()
    assert ("agentogami's test model service; served by Go live, it runs on that server's managed model services with no named region, "
            "unless the server's operator assigns it a direct provider account and region") in readme
    assert DISCLOSURE in readme
    named = readme[readme.index(DISCLOSURE):readme.index('## Run it')]
    assert 'Claude Sonnet 4.6' in named, 'the route is named below the sentence'
    payload = b'\n'.join(out.values()).decode()
    for service in ('anthropic:', 'anthropic', 'openrouter'):
        assert service not in readme and service not in json.dumps(route), f'the README and the model route name {service}'
    assert payload.count('model_route') >= 1


def test_model_route_a_sentinel_provider_key_and_its_file_are_in_no_member_of_the_export(export_inputs, monkeypatch, tmp_path):
    """Spec §7 test 7: the export (the zip, and `export-report.json` inside it) carries references, never a key or where one is kept."""
    sentinel, keyfile = 'sk-sentinel-5f1c0e9d2b7a4c58', tmp_path / 'providers.env'
    keyfile.write_text(f'KEY={sentinel}\n')
    names = members(render(export_inputs, display_name='Bakery'))['.env.example'].decode().replace('=', '').split()
    for name in (*names, 'AGENTOGAMI_PROVIDER_ENV_FILE', 'ANTHROPIC_API_KEY', 'LEGACY_ANTHROPIC_API_KEY'):
        monkeypatch.setenv(name, sentinel)
    monkeypatch.setenv('AGENTOGAMI_KEY_FILE', str(keyfile))
    (tmp_path / 'second').mkdir()
    out = members(render(export_inputs, display_name='Bakery', staging=tmp_path / 'second'))
    assert 'export-report.json' in out
    for name, data in out.items():
        assert sentinel.encode() not in data and str(keyfile).encode() not in data and b'providers.env' not in data, name

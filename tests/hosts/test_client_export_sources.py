"""05.44 delivery sources at the pure project boundary: connectors, hosted and owned knowledge, skill scripts.

Every case is a custody statement: what is written, what is only a reference, and what is refused outright.
Nothing here calls a model, a network or a provider; the planted secret values must never appear in any member.
"""
import hashlib
import io
import json
import zipfile
from uuid import uuid4

import pytest

from test_client_export_guards import export_inputs  # noqa: F401
from agentogami.capabilities.skills import scan_skill
from agentogami.contracts import AgentSpec, McpAllowEntry, SpecRef
from agentogami.hosts.client_export import ExportRefused, render_project
from agentogami.hosts.client_export_knowledge import KnowledgeExport, sources_digest
from agentogami.kernel.compose.deploy import DeploySpec
from agentogami.kernel.compose.load import spec_hash

PLANTED = 'PLANTED-CONNECTOR-VALUE-0123456789'
ALLOW = McpAllowEntry(effect='read', scopes=('crm.read',), schema='sha256:' + '1' * 64).model_dump(mode='json')


def respec(spec, **changes):
    return AgentSpec.model_validate({**spec.model_dump(mode='json'), **changes})


def redeploy(deploy, **sections):
    return DeploySpec.model_validate({**deploy.model_dump(mode='json'), **sections})


def build(inputs, tmp_path, *, audience=None, **kwargs):
    spec, deploy = inputs
    folder = tmp_path / ('staging-' + uuid4().hex[:8])
    folder.mkdir()
    return render_project(spec, deploy, kwargs.pop('packages', ()), client='source-export',
        audience=audience or spec.audience, channels=('authenticated_api',), staging=folder,
        spec_ref=SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec)), **kwargs)


def members(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def crm_binding(**extra):
    return {'crm': {'url': 'https://crm.example.test/mcp', 'auth': {'secret': 'crm-key'}},
            'other-owner': {'url': 'https://other.example.test/mcp', 'auth': {'secret': 'other-key'}}, **extra}


# --- connectors: the selected server's binding, references only ----------------------------------------------

def test_t0544_selected_connector_exports_its_binding_as_references_only(export_inputs, tmp_path, monkeypatch):
    spec, deploy = export_inputs
    monkeypatch.setenv('AGENTOGAMI_SECRET_CRM_KEY', PLANTED)
    spec = respec(spec, mcp={'crm': {'allow': {'read_order': ALLOW}}})
    out = members(build((spec, redeploy(deploy, mcp=crm_binding())), tmp_path))
    for env in ('dev', 'prod'):
        binding = json.loads(out[f'deploy/{env}.yaml'])
        assert binding['mcp'] == {'crm': {'url': 'https://crm.example.test/mcp', 'auth': {'secret': 'crm-key'}}}
    assert b'AGENTOGAMI_SECRET_CRM_KEY=\n' in out['.env.example']
    report = json.loads(out['export-report.json'])
    assert report['inventory']['connectors'] == ['crm'] and 'crm-key' in report['inventory']['credential_refs']
    assert report['structural_ok'] is True
    payload = b'\n'.join(out.values())
    for forbidden in (PLANTED.encode(), b'other-owner', b'other.example.test', b'other-key'):
        assert forbidden not in payload, 'an unselected platform connector or a secret value crossed the export'


def test_t0544_unselected_platform_bindings_are_not_exported_and_do_not_block(export_inputs, tmp_path):
    spec, deploy = export_inputs
    deploy = redeploy(deploy, mcp=crm_binding(), capabilities={'retrieval': {'indexes': {'external': {
        'scheme': 'https', 'host': 'query.invalid', 'credential': {'secret': 'query-key'}}}}})
    out = members(build((spec, deploy), tmp_path))
    for env in ('dev', 'prod'):
        binding = json.loads(out[f'deploy/{env}.yaml'])
        assert binding['mcp'] == {} and binding['capabilities'] == {}
    assert b'query.invalid' not in b'\n'.join(out.values()) and b'crm.example.test' not in b'\n'.join(out.values())


@pytest.mark.parametrize('case', ['missing', 'stdio'])
def test_t0544_connector_without_an_exportable_binding_refuses(export_inputs, tmp_path, case):
    spec, deploy = export_inputs
    spec = respec(spec, mcp={'crm': {'allow': {'read_order': ALLOW}}})
    if case == 'stdio':
        deploy = redeploy(deploy, mcp={'crm': {'stdio': {'package': 'crm-mcp==1.0.0',
            'sha256': '2' * 64, 'args': [], 'env': []}}})
    with pytest.raises(ExportRefused, match='mcp'):
        build((spec, deploy), tmp_path)


def test_t0544_compiled_connector_address_must_equal_the_exported_trusted_binding(export_inputs):
    """A BuildSpec's `mcp.servers[].url` is a report; only the deployment's binding decides where the server is."""
    from agentogami.buildspec_compile import CompileMeta, to_agentspec
    from agentogami.hosts.client_export import _supported_mapping
    spec, deploy = export_inputs
    meta = CompileMeta(name='designed', version='1', model='anthropic:claude-sonnet-5-5', max_output_tokens=1000,
                       mcp_tools={'crm': {'read_order': McpAllowEntry.model_validate(ALLOW)}})

    def manifest(url):
        draft = {'v': 1, 'system_prompt': 'Read orders.', 'toggles': {'mcp_auth': True},
                 'mcp': {'servers': [{'name': 'crm', 'url': url}]}}
        return {'mapping': to_agentspec(draft, meta)[1].model_dump(mode='json')}

    bound = redeploy(deploy, mcp=crm_binding())
    _supported_mapping(manifest('https://crm.example.test/mcp'), bound)  # equal: accepted
    for url, where in (('https://elsewhere.example.test/mcp', bound), ('https://crm.example.test/mcp', deploy)):
        with pytest.raises(ExportRefused, match='mcp'):
            _supported_mapping(manifest(url), where)
    with pytest.raises(ExportRefused, match='mcp'):
        _supported_mapping(manifest('https://crm.example.test/mcp'))  # no deployment given: nothing is waved through


def test_t0544_hosted_retrieval_index_exports_only_the_selected_binding(export_inputs, tmp_path):
    spec, deploy = export_inputs
    spec = respec(spec, capabilities={'retrieval': {'index': 'manuals'}})
    hosted = {'retrieval': {'indexes': {
        'manuals': {'scheme': 'https', 'host': 'docs.example.test', 'credential': {'secret': 'docs-key'}},
        'other-owner': {'scheme': 'https', 'host': 'private.example.test', 'credential': {'secret': 'other-key'}}}}}
    out = members(build((spec, redeploy(deploy, capabilities=hosted)), tmp_path))
    binding = json.loads(out['deploy/dev.yaml'])
    assert set(binding['capabilities']['retrieval']['indexes']) == {'manuals'}
    assert b'AGENTOGAMI_SECRET_DOCS_KEY=\n' in out['.env.example']
    payload = b'\n'.join(out.values())
    assert b'other-owner' not in payload and b'private.example.test' not in payload
    assert not [name for name in out if name.startswith('knowledge/')], 'a hosted index has no local content to export'


# --- knowledge: the owner's ingested content, never vectors, keys or a secret-shaped literal -----------------

PAGE = 'https://shop.example/returns'
SID = hashlib.sha256(('pages:' + PAGE).encode()).hexdigest()


def snapshot(index='manuals', *, texts=('Returns\nChunk 1 of 2\n\nReturn an unused item within 30 days.',
                                          'Returns\nChunk 2 of 2\n\nRefunds go to the original payment method.'),
             page=PAGE, source_id=SID):
    sources = ({'source_id': source_id, 'kind': 'page', 'source': page, 'content_sha256': '1' * 64},)
    chunks = tuple({'chunk_id': f'c{n}', 'source_id': source_id, 'position': n, 'total': len(texts), 'text': text}
                   for n, text in enumerate(texts, 1))
    return KnowledgeExport(index, 'embed-test', 1536, sources, chunks)


def knowledge_spec(spec, *extra):
    models = {**spec.model_dump(mode='json')['models'],
              'embedding': {'model': 'anthropic:claude-sonnet-4-6', 'max_output_tokens': 1}}
    caps = {'retrieval': {'index': 'manuals'}, **{name: {} for name in extra}}
    return respec(spec, capabilities=caps, models=models)


def test_t0544_knowledge_ships_owned_texts_without_vectors_and_records_the_inventory(export_inputs, tmp_path):
    spec, deploy = export_inputs
    spec = knowledge_spec(spec)
    out = members(build((spec, deploy), tmp_path, knowledge={'manuals': snapshot()}))
    manifest = json.loads(out['knowledge/manuals/manifest.json'])
    assert manifest['format'] == 'agentogami.knowledge-export/1'
    assert manifest['embedding']['vectors_included'] is False
    assert manifest['sources'] == [{'source_id': SID, 'kind': 'page', 'source': PAGE,
                                    'content_sha256': '1' * 64, 'chunks': 2}]
    lines = [json.loads(line) for line in out['knowledge/manuals/chunks.jsonl'].decode().splitlines()]
    assert [line['position'] for line in lines] == [1, 2] and set(lines[0]) == {
        'chunk_id', 'source_id', 'position', 'total', 'text'}, 'only content crosses: no vector, no embedding key'
    assert json.loads(out['export-report.json'])['inventory']['knowledge'] == [
        {'index': 'manuals', 'sources': 1, 'chunks': 2, 'embedding_vectors': False}]
    assert b'embedding' not in out['knowledge/manuals/chunks.jsonl']


def test_t0544_knowledge_search_reaches_a_customer_export_but_ingest_does_not(export_inputs, tmp_path):
    spec, deploy = export_inputs
    build((knowledge_spec(spec), deploy), tmp_path, knowledge={'manuals': snapshot()})  # search only: allowed
    with pytest.raises(ExportRefused, match=''):
        build((knowledge_spec(spec, 'knowledge'), deploy), tmp_path, knowledge={'manuals': snapshot()})
    internal = knowledge_spec(spec, 'knowledge').model_copy(update={'audience': 'internal'})
    out = members(build((internal, deploy), tmp_path, knowledge={'manuals': snapshot()}))
    assert json.loads(out['agent.yaml'])['capabilities']['knowledge'] == {}


@pytest.mark.parametrize('capabilities,audience,allowed', [
    ({'memory': {}}, 'customer', True), ({'exec': {'timeout_s': 30.0}, 'tasks': {}}, 'customer', False),
    # W: web reading and searching ship to both audiences; the key is the client's own and optional
    ({'web': {}}, 'internal', True), ({'web': {}}, 'customer', True),
    # W11b: a scheduling agent exports for an internal audience only
    ({'trg': {'idempotency_window_s': 30.0}}, 'internal', True), ({'trg': {'idempotency_window_s': 30.0}}, 'customer', False)])
def test_t0544_capability_allowlist_is_closed_and_internal_only_ones_need_an_internal_audience(
        export_inputs, tmp_path, capabilities, audience, allowed):
    spec, deploy = export_inputs
    spec = respec(spec, audience=audience, capabilities=capabilities)
    if allowed:
        assert json.loads(members(build((spec, deploy), tmp_path))['agent.yaml'])['capabilities'] == capabilities
    else:
        with pytest.raises(ExportRefused, match='capabilities'):
            build((spec, deploy), tmp_path)


def test_w_web_ships_with_secret_names_only_and_never_the_platforms_key_or_price(export_inputs, tmp_path, monkeypatch):
    """The platform's WaterCrawl key and its search price live in the platform's environment. A client's export names
    the optional key (`AGENTOGAMI_SECRET_WATERCRAWL_API_KEY`), carries no web section in its deploy files (so `agentogami check`
    does not need the key and `web_fetch` works without one) and holds no value of the platform's."""
    monkeypatch.setenv('AGENTOGAMI_SECRET_WATERCRAWL_API_KEY', PLANTED)
    monkeypatch.setenv('AGENTOGAMI_SECRET_WATERCRAWL_BASE_URL', 'https://' + PLANTED.lower() + '.example')
    monkeypatch.setenv('AGENTOGAMI_WEB_SEARCH_COST_MICRO', '10000')
    spec, deploy = export_inputs
    out = members(build((respec(spec, capabilities={'web': {}}), deploy), tmp_path))
    assert json.loads(out['agent.yaml'])['capabilities']['web'] == {}
    for env in ('dev', 'prod'):
        assert 'web' not in json.loads(out[f'deploy/{env}.yaml'])['capabilities']
    assert b'AGENTOGAMI_SECRET_WATERCRAWL_API_KEY=\n' in out['.env.example']
    assert b'WATERCRAWL_BASE_URL' not in out['.env.example'], 'the client reads pages with our own fetcher; the scraper address is not asked'
    assert b'optional' in out['README.md'].lower() and b'AGENTOGAMI_SECRET_WATERCRAWL_API_KEY' in out['README.md']
    for name, data in out.items():
        assert PLANTED.encode() not in data and PLANTED.lower().encode() not in data, name
        assert b'WEB_SEARCH_COST' not in data and b'10000' not in data, name
    plain = members(build((spec, deploy), tmp_path))
    assert b'WATERCRAWL' not in plain['.env.example'], 'an agent without the capability asks for nothing'


def test_t0544_knowledge_the_owner_did_not_ingest_is_never_assumed(export_inputs, tmp_path):
    spec, deploy = export_inputs
    with pytest.raises(ExportRefused, match='not captured'):
        build((knowledge_spec(spec), deploy), tmp_path)  # no snapshot supplied for the local index
    with pytest.raises(ExportRefused, match='not captured'):
        build((spec, deploy), tmp_path, knowledge={'manuals': snapshot()})  # a snapshot for an unselected index


def test_t0544_knowledge_with_a_secret_shaped_literal_in_its_text_exports_it_hidden(export_inputs, tmp_path):
    """It used to refuse the export (the case that moved out of the refusal list below): a key-shaped literal in knowledge text is
    hidden in place now, so an agent built over developer documentation can be delivered (test_knowledge_export_hides_keys.py)."""
    spec, deploy = export_inputs
    key = 'sk-' + 'a1' * 20
    out = members(build((knowledge_spec(spec), deploy), tmp_path,
                        knowledge={'manuals': snapshot(texts=(f'Set api_key = {key} in your config.',))}))
    assert all(key.encode() not in data for data in out.values())
    line = json.loads(out['knowledge/manuals/chunks.jsonl'])
    assert line['text'].startswith('Set api_key = «redacted»') and line['text'].endswith(' in your config.')
    assert json.loads(out['knowledge/manuals/manifest.json'])['sources'][0]['hidden_spans'] == 1


@pytest.mark.parametrize('text,page', [
    ('Fine text.', 'https://shop.example/help?token=' + 'abc123def456' * 2),
    ('Fine text.', 'https://user:hunter2pw@shop.example/help'),
])
def test_t0544_knowledge_with_a_secret_shaped_literal_refuses_without_echoing_it(export_inputs, tmp_path, text, page):
    spec, deploy = export_inputs
    with pytest.raises(ExportRefused, match='secret-shaped literal') as refused:
        build((knowledge_spec(spec), deploy), tmp_path, knowledge={'manuals': snapshot(texts=(text,), page=page)})
    assert 'sk-' not in str(refused.value) and 'hunter2' not in str(refused.value) and 'abc123' not in str(refused.value)
    assert 'source 1' in str(refused.value)


def test_t0544_knowledge_documentation_may_mention_an_environment_variable(export_inputs, tmp_path):
    spec, deploy = export_inputs
    out = members(build((knowledge_spec(spec), deploy), tmp_path,
                        knowledge={'manuals': snapshot(texts=('Run it from ${HOME}/shop.',))}))
    assert b'${HOME}' in out['knowledge/manuals/chunks.jsonl']


def test_t0544_knowledge_with_a_torn_chunk_set_refuses(export_inputs, tmp_path):
    spec, deploy = export_inputs
    torn = snapshot()
    torn = KnowledgeExport(torn.index, torn.model_id, torn.dimensions, torn.sources, torn.chunks[:1])
    with pytest.raises(ExportRefused, match='changed during export'):
        build((knowledge_spec(spec), deploy), tmp_path, knowledge={'manuals': torn})


def test_t0544_sources_digest_changes_with_content_and_label():
    base = snapshot().sources
    changed = ({**base[0], 'content_sha256': '2' * 64},)
    relabeled = ({**base[0], 'source': PAGE + '/new'},)
    assert len({sources_digest(base), sources_digest(changed), sources_digest(relabeled)}) == 3


# --- approved skill scripts: internal agents that select the execution capability only ---------------------

PACKAGE = scan_skill('report', {'SKILL.md': '---\nname: report\ndescription: Report\n---\nReport steps.\n',
                                'scripts/report.py': "print('approved script')\n"})


def scripted(spec, audience):
    return respec(spec, audience=audience, skills=[{'path': 'skills/report', 'hash': PACKAGE['pin'], 'listed': True}],
                  capabilities={'tasks': {}, 'exec': {'timeout_s': 30.0}} if audience == 'internal' else {})


def test_t0544_internal_agent_with_execution_ships_the_exact_approved_script(export_inputs, tmp_path):
    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    spec, deploy = export_inputs
    data = build((scripted(spec, 'internal'), deploy), tmp_path, packages=(PACKAGE,))
    assert members(data)['skills/report/scripts/report.py'] == b"print('approved script')\n"
    project = tmp_path / 'unpacked'
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(project)
    assert skill_tree_pin((project / 'skills/report').resolve()) == PACKAGE['pin'], 'the pin must still match the shipped bytes'


@pytest.mark.parametrize('audience,execution', [('customer', True), ('internal', False)])
def test_t0544_scripts_never_ship_without_internal_audience_and_execution(export_inputs, tmp_path, audience, execution):
    spec, deploy = export_inputs
    spec = scripted(spec, audience)
    if audience == 'internal' and not execution:
        spec = respec(spec, capabilities={})
    with pytest.raises(ExportRefused, match='scripts and execution'):
        build((spec, deploy), tmp_path, packages=(PACKAGE,))


@pytest.mark.parametrize('where', ['SKILL.md', 'scripts/report.py'])
def test_t0544_approved_skill_file_with_a_secret_shaped_literal_refuses_naming_the_path_not_the_content(
        export_inputs, tmp_path, where):
    literal = 'sk-' + 'a1' * 20
    files = {'SKILL.md': '---\nname: report\ndescription: Report\n---\nReport steps.\n', 'scripts/report.py': "print('ok')\n"}
    package = scan_skill('report', files)
    # The scanner already refuses most pasted keys at approval; a file that got through it must still not ship.
    package = {**package, 'files': {**package['files'], where: files[where] + f'\nkey = "{literal}"\n'}}
    spec, deploy = export_inputs
    spec = respec(spec, audience='internal', capabilities={'tasks': {}, 'exec': {'timeout_s': 30.0}},
                  skills=[{'path': 'skills/report', 'hash': package['pin'], 'listed': True}])
    with pytest.raises(ExportRefused, match=f'skills/report/{where}.*secret-shaped literal') as refused:
        build((spec, deploy), tmp_path, packages=(package,))
    assert literal not in str(refused.value)

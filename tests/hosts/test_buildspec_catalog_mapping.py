"""05.18: current shipped catalog and complete human-owned metadata."""
import pytest
from pathlib import Path

from agentogami.buildspec_compile import BuildSpecCompileError, CompileMeta, to_agentspec
from agentogami.contracts import AgentSpec, McpAllowEntry


def test_t0518_current_mcp_mapping_preserves_complete_approved_leaf_without_alias():
    approved = McpAllowEntry(effect='read', scopes=('crm.read',), schema='sha256:' + '1' * 64,
                             approval='always', expose=False, timeout_s=12.0, max_result_tokens=123)
    meta = CompileMeta(name='current', version='1', model='anthropic:claude-sonnet-5-5',
                       max_output_tokens=1000, mcp_tools={'crm': {'read_order': approved}})
    spec, _ = to_agentspec({'v': 1, 'system_prompt': 'Read approved orders.', 'toggles': {'mcp_auth': True},
                           'mcp': {'servers': [{'name': 'crm'}]}}, meta)
    assert dict(spec.capabilities) == {}, 'MCP pins must not create a fictitious mcp capability'
    assert spec.mcp['crm'].allow['read_order'] == approved
    assert spec.audience == 'customer' and spec.profile.value == 'assist'


def metadata(**changes):
    return CompileMeta(name='current', version='1', model='anthropic:claude-sonnet-5-5',
                       max_output_tokens=1000, **changes)


def proposal(**changes):
    return {'v': 1, 'system_prompt': 'Use only the approved configuration.', **changes}


def test_t0518_catalog_metadata_deep_freezes_nested_config_and_approved_skill_pins():
    config = {'retrieval': {'index': 'manuals', 'nested': {'values': ['original']}}}
    pin = {'path': 'skills/manual', 'hash': 'sha256:' + '2' * 64, 'listed': True}
    meta = metadata(capability_configs=config, skill_pins=[pin])
    config['retrieval']['nested']['values'].append('changed')
    pin['hash'] = 'sha256:' + '3' * 64
    assert meta.capability_configs['retrieval']['nested']['values'] == ('original',)
    assert meta.skill_pins[0].hash == 'sha256:' + '2' * 64
    with pytest.raises(TypeError):
        meta.capability_configs['retrieval']['index'] = 'other'


@pytest.mark.parametrize('card,configs,expected', [
    ('external_memory', {'memory': {}}, {'memory': {}}),
    ('rag_quality', {'memory': {}, 'retrieval': {'index': 'manuals', 'top_k': 3}},
     {'retrieval': {'index': 'manuals', 'top_k': 3}}),  # 05.18: no memory capability; the 04.84 store is the memory
    ('proactive_triggers', {'trg': {'idempotency_window_s': 37.0}},
     {'trg': {'idempotency_window_s': 37.0}}),
])
def test_t0518_current_catalog_uses_exact_trusted_configs_without_aliases(card, configs, expected):
    draft = proposal(toggles={card: True}, store_path='legacy-provenance.db')
    spec, _ = to_agentspec(draft, metadata(capability_configs=configs))
    assert spec.model_dump(mode='json')['capabilities'] == expected
    assert spec.audience == 'customer' and spec.profile.value == 'assist'
    assert spec.limits.max_depth is None
    with pytest.raises(BuildSpecCompileError, match='trusted deployment configuration'):
        to_agentspec(draft, metadata())


def test_t0518_skills_select_only_approved_pins_and_never_create_capability_or_empty_success():
    pins = [{'path': path, 'hash': 'sha256:' + '4' * 64, 'listed': listed}
            for path, listed in [('skills/manual', True), ('private/other', False)]]
    meta = metadata(skill_pins=pins)
    spec, _ = to_agentspec(proposal(toggles={'skills': True}, skills_roots=['skills']), meta)
    assert spec.model_dump(mode='json')['skills'] == [pins[0]]
    assert dict(spec.capabilities) == {}
    for roots in (['unapproved'], ['../skills'], ['/skills']):
        with pytest.raises(BuildSpecCompileError, match='approved skill'):
            to_agentspec(proposal(toggles={'skills': True}, skills_roots=roots), meta)
    with pytest.raises(BuildSpecCompileError, match='approved skill'):
        to_agentspec(proposal(toggles={'skills': True}), metadata())


@pytest.mark.parametrize('card', ['planning_tools', 'inwindow_memory'])
def test_t0518_unavailable_legacy_cards_are_explicit_refusals_without_activation(card):
    with pytest.raises(BuildSpecCompileError, match='not supported by the current catalog'):
        to_agentspec(proposal(toggles={card: True}, sandbox={'tier': 'container'}), metadata())


@pytest.mark.parametrize('card,capability', [('subagents', 'delegation'), ('code_mode', 'exec')])
def test_t0518_delegation_and_exec_need_the_deployments_trusted_configuration(card, capability):
    """No default pin, depth ceiling, timeout or backend is invented for either: the deployment's own spec gives them."""
    with pytest.raises(BuildSpecCompileError, match=f'{capability} requires trusted deployment configuration'):
        to_agentspec(proposal(toggles={card: True}, sandbox={'tier': 'container'}), metadata())


def test_t0518_host_metadata_uses_only_exact_deployment_config_pins_and_selected_servers():
    from agentogami.hosts.buildspec_candidate import _candidate_meta, _compile_candidate, _metadata_manifest
    from agentogami.kernel.compose import load_agent_spec
    deployment = load_agent_spec(Path(__file__).resolve().parents[2] / 'examples/assist_minimal/agent.yaml')
    raw = deployment.model_dump(mode='json')
    raw['capabilities'] = {'memory': {}, 'trg': {'idempotency_window_s': 37.0}}
    raw['skills'] = [{'path': 'skills/manual', 'hash': 'sha256:' + '4' * 64, 'listed': False}]
    entry = McpAllowEntry(effect='write_reconcilable', scopes=('orders.write',), schema='sha256:' + '5' * 64,
                          approval='always', expose=False, resource='order:{order_id}', lookup='find',
                          ref_arg='op_key', idempotency_window_s=90.0, timeout_s=8.0, max_result_tokens=123)
    raw['mcp'] = {name: {'allow': {'update': entry.model_dump(mode='json')}} for name in ('crm', 'unselected')}
    deployment = AgentSpec.model_validate(raw)
    draft = proposal(toggles={'mcp_auth': True, 'external_memory': True, 'skills': True},
                     mcp={'servers': [{'name': 'crm'}]})
    # Metadata supplied outside the deployment cannot replace these bindings.
    base = metadata(capability_configs={'memory': {'invented': True}},
                    skill_pins=[{'path': 'other', 'hash': 'sha256:' + '6' * 64, 'listed': True}])
    trusted = _candidate_meta(draft, base, deployment)
    spec, _ = _compile_candidate(draft, base, deployment)
    assert spec.capabilities == {'memory': {}} and spec.skills == deployment.skills
    assert spec.mcp == {'crm': deployment.mcp['crm']}
    snapshot = _metadata_manifest(trusted)
    assert snapshot['capability_configs'] == raw['capabilities']
    assert snapshot['skill_pins'] == raw['skills']
    assert snapshot['mcp_tools'] == {'crm': {'update': entry.model_dump(mode='json')}}
    assert spec.policy == deployment.policy and spec.profile.value == 'assist' and spec.audience == 'customer'


@pytest.mark.parametrize('card,configs,where', [
    ('external_memory', {'memory': {'unexpected': True}}, 'capabilities.memory'),
    ('rag_quality', {'memory': {}, 'retrieval': {}}, 'capabilities.retrieval'),
    ('proactive_triggers', {'trg': {'idempotency_window_s': 0.0}}, 'capabilities.trg'),
])
def test_t0518_malformed_trusted_config_is_still_refused_by_the_shipped_descriptor(card, configs, where):
    from agentogami.hosts.check import check_agent
    from agentogami.kernel.compose import load_deploy
    spec, _ = to_agentspec(proposal(toggles={card: True}, store_path='legacy-provenance.db'),
                           metadata(capability_configs=configs))
    report = check_agent(spec, load_deploy(Path(__file__).resolve().parents[2] /
                                          'examples/assist_minimal/deploy/dev.yaml'))
    assert not report.ok and report.composition is None
    assert any(item.rule == 'capabilities' and item.where == where for item in report.validation.refusals)


def test_t0518_trusted_skill_metadata_rejects_an_invalid_content_pin():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        metadata(skill_pins=[{'path': 'skills/manual', 'hash': 'unreviewed', 'listed': True}])


# --- 05.18: rag_quality maps onto the local 04.84 knowledge store, with the deployment's governed embedding role ----

EMBEDDING = {'model': 'embedding-test:embed-test', 'max_output_tokens': 1}


def embedding_role():
    from agentogami.contracts import ModelRoleSpec
    return ModelRoleSpec.model_validate(EMBEDDING)


def test_t0518_rag_quality_brings_the_deployments_governed_embedding_role_not_a_named_model():
    meta = metadata(capability_configs={'memory': {}, 'retrieval': {'index': 'manuals'}}, embedding=embedding_role())
    spec, report = to_agentspec(proposal(toggles={'rag_quality': True}), meta)
    assert spec.model_dump(mode='json')['models']['embedding'] == {**EMBEDDING, 'fallback': []}
    [entry] = [item for item in report.entries if item.key == 'meta.embedding']
    assert entry.to == 'agentspec:models.embedding' and entry.value == {**EMBEDDING, 'fallback': []}
    assert any(item.to == 'agentspec:capabilities.retrieval' for item in report.entries)


@pytest.mark.parametrize('toggles,embedding', [
    ({'rag_quality': False}, True),   # the card is off: no retrieval, so no embedding role
    ({'external_memory': True}, True),  # another capability does not need one
    ({'rag_quality': True}, False),   # a deployment without the role (a hosted index) keeps the earlier behaviour
])
def test_t0518_embedding_role_appears_only_with_the_local_retrieval_capability_and_a_deployment_role(toggles, embedding):
    configs = {'memory': {}, 'retrieval': {'index': 'manuals'}}
    meta = metadata(capability_configs=configs, embedding=embedding_role() if embedding else None)
    spec, report = to_agentspec(proposal(toggles=toggles), meta)
    assert 'embedding' not in spec.models
    assert all(item.key != 'meta.embedding' for item in report.entries)


def test_t0518_rag_hosted_declarations_keep_their_deploy_mapping_beside_the_local_store():
    meta = metadata(capability_configs={'memory': {}, 'retrieval': {'index': 'manuals'}}, embedding=embedding_role())
    _, report = to_agentspec(proposal(toggles={'rag_quality': True},
        rag={'hosted_url': 'https://docs.example.test/search', 'api_key': {'secret': 'DOCS_KEY'}}), meta)
    targets = {item.key: item.to for item in report.entries if item.key.startswith('rag.')}
    assert targets == {'rag.hosted_url': 'deploy:retrieval.url', 'rag.api_key': 'deploy:retrieval.api_key'}


def test_t0518_host_snapshot_takes_the_embedding_role_from_the_deployment_and_history_recompiles_equal():
    from agentogami.hosts.buildspec_candidate import _candidate_meta, _compile_candidate
    from agentogami.kernel.compose import load_agent_spec
    deployment = load_agent_spec(Path(__file__).resolve().parents[2] / 'examples/assist_minimal/agent.yaml')
    raw = deployment.model_dump(mode='json')
    raw['capabilities'] = {'memory': {}, 'retrieval': {'index': 'manuals'}}
    raw['models']['embedding'] = EMBEDDING
    deployment = AgentSpec.model_validate(raw)
    draft = proposal(toggles={'rag_quality': True})
    base = metadata(embedding=None)
    assert _candidate_meta(draft, base, deployment).embedding == deployment.models['embedding']
    compiled, _ = _compile_candidate(draft, base, deployment)
    assert compiled.models['embedding'] == deployment.models['embedding']
    # 05.10 restore re-verifies a frozen version against ITSELF as the deployment: the same spec comes back.
    again, _ = _compile_candidate(draft, base, compiled)
    assert again == compiled
    # A deployment that never had the role compiles a design without it (and a design cannot add one).
    bare = AgentSpec.model_validate({**raw, 'models': {'main': raw['models']['main']}})
    assert 'embedding' not in _compile_candidate(draft, base, bare)[0].models


def test_t0518_report_lists_the_local_index_and_the_embedding_credential_reference_by_name_only():
    from agentogami.hosts.buildspec_validation import report_agentspec
    from agentogami.kernel.compose import DeploySpec, load_deploy
    root = Path(__file__).resolve().parents[2]
    spec, _ = to_agentspec(proposal(toggles={'rag_quality': True}),
        metadata(capability_configs={'memory': {}, 'retrieval': {'index': 'manuals'}}, embedding=embedding_role()))
    deploy_raw = load_deploy(root / 'examples/assist_minimal/deploy/dev.yaml').model_dump(mode='json')
    deploy_raw['providers']['embedding-test'] = {'wire': 'openai', 'base_url': 'https://embedding.test/v1',
        'api_key': {'secret': 'embedding/test-key'}, 'models': {'embed-test': {'window': 8192, 'max_output': 1,
        'embedding_dimensions_supported': True, 'prices': {'currency': 'USD', 'input': 2_000_000, 'output': 0,
        'cache_read': 0, 'cache_write': 0}, 'price_source': 'synthetic', 'price_date': '2026-10-14'}}}
    report = report_agentspec(spec, DeploySpec.model_validate(deploy_raw), source_hash='sha256:' + '2' * 64)
    assert report.knowledge_indexes == ('manuals',)
    assert 'embedding/test-key' in report.credential_refs
    assert report.models['embedding'].model == 'embedding-test:embed-test'
    assert 'embedding.test' not in report.model_dump_json(), 'a route is named, its address is not'


def test_t0518_rag_quality_needs_no_memory_capability_but_an_explicit_memory_toggle_still_gets_one():
    configs = {'memory': {}, 'retrieval': {'index': 'manuals'}}
    spec, report = to_agentspec(proposal(toggles={'rag_quality': True}), metadata(capability_configs=configs))
    assert set(spec.capabilities) == {'retrieval'}
    [entry] = [item for item in report.entries if item.key == 'auto_enabled.external_memory']
    assert entry.to == 'report' and '04.84' in entry.note
    both, _ = to_agentspec(proposal(toggles={'rag_quality': True, 'external_memory': True}),
                           metadata(capability_configs=configs))
    assert set(both.capabilities) == {'memory', 'retrieval'}
    # Without the deployment's retrieval configuration nothing is invented, memory present or not.
    with pytest.raises(BuildSpecCompileError, match='trusted deployment configuration'):
        to_agentspec(proposal(toggles={'rag_quality': True}), metadata(capability_configs={'memory': {}}))


def test_t0518_shipped_brain_deployment_offers_designed_agents_only_what_its_own_spec_lists():
    """The host's trusted configuration is the deployment's agent.yaml (`_candidate_meta`), nothing else.

    The shipped brain deployment lists tasks, exec, quality, knowledge and retrieval, but no memory, delegation or
    approved skill pin. So the browser archetype compiles there; assistant, research and coding are refused by name
    until an operator lists what they need in the deployment's agent.yaml. No default is invented, and a deployment
    that lists them is exactly what `test_every_archetype_compiles_and_validates` validates.
    """
    from agentogami.buildspec_schema import list_archetypes, load_archetype
    from agentogami.hosts.buildspec_candidate import _compile_candidate
    from agentogami.kernel.compose import load_agent_spec

    deployment = load_agent_spec(Path(__file__).resolve().parents[2] / 'clients/brain/agent.yaml')
    assert 'memory' not in deployment.capabilities and 'delegation' not in deployment.capabilities
    outcome = {}
    for name in list_archetypes():
        try:
            _compile_candidate(load_archetype(name), metadata(), deployment)
            outcome[name] = 'compiles'
        except BuildSpecCompileError as refused:
            outcome[name] = str(refused)
    assert outcome['browser'] == 'compiles'
    for name in ('assistant', 'coding', 'research'):
        assert 'requires trusted deployment configuration' in outcome[name], outcome

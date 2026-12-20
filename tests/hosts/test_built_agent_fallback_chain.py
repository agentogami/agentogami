"""A built agent gets the deployment's fallback chain, as the brain does.

Production's live agent stopped answering when its one model's gateway said "temporarily unavailable": a built agent started
from the deployment's `client` model only (`built_agent_base.base_model`, (2) left open, "model only"). Now the
`client` role of `deploy/<env>.models.yaml` carries a `fallback` list, and a NEW build puts that chain on the agent's chat roles
(`main`, and the `summarizer` that compacts on the same model) unless the design names its own. The served agent's gateway then
switches as the brain's does (tests/kernel/gateway/test_retry_fallback.py, the built agent's chain).

The chain is the deployment's, not the design's: it is added when the design is compiled, never written into the draft, so the
draft's content hash is unchanged. An unchanged design compiles to exactly its committed spec (`fallbacks_for` reads the committed
build, as `compaction_for` does for the summarizer), so an agent built before is neither "changed since build" nor rebuilt by
"already built"; it gains the chain at its next real change. Dev has no `client` role and no models file: nothing changes there.
"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import api_db, no_network  # noqa: F401

from agentogami.buildspec_compile import to_agentspec
from agentogami.buildspec_schema import load_archetype
from agentogami.contracts import AgentSpec
from agentogami.hosts.brain_designer_ops import new_draft
from agentogami.hosts.buildspec_candidate import _compile_candidate, _metadata_manifest
from agentogami.hosts.buildspec_destination import compile_typed_draft
from agentogami.hosts.built_agent_base import base_chain, base_model, default_compile_meta, fallbacks_for
from agentogami.hosts.client import load_client
from agentogami.hosts.rollback_service import RestoreRefused, _metadata
from agentogami.kernel.compose import load_agent_spec, spec_hash, validate

ROOT = Path(__file__).resolve().parents[2]
BRAIN = ROOT / 'clients' / 'brain'
TERRA, SONNET = 'openai:gpt-5.4-mini', 'anthropic:claude-sonnet-4-6'
WID = 'ws_' + 'b' * 12


class _Store:
    def build_profile(self, wid):
        return {'profile': 'assist', 'revision': 0, 'actor': None}

    def build_audience(self, wid):
        return {'audience': 'customer', 'revision': 0, 'actor': None}


def _prod():
    return load_client(BRAIN, 'prod')


def _new_draft(model=TERRA, tokens=8192):
    """A designer's brand-new typed draft, as `designer_destination._new_state` starts it from the deployment's base model."""
    state = new_draft(WID, model=model, max_output_tokens=tokens, currency='USD', per_run=0.5)
    return SimpleNamespace(spec=state.spec, spec_hash=state.spec_hash.removeprefix('sha256:'), evidence=None)


def _roles(spec):
    return {name: (role.model, tuple(role.fallback)) for name, role in spec.models.items()}


def test_productions_client_role_names_anthropic_sonnet_as_the_fallback():
    spec = _prod().spec
    assert base_model(spec) == (TERRA, 8192)
    assert base_chain(spec) == (SONNET,)


def test_a_new_built_agent_on_production_runs_on_terra_with_anthropic_sonnet_behind_it():
    client, draft = _prod(), _new_draft()
    source = 'sha256:' + draft.spec_hash
    built, *_ = compile_typed_draft(_Store(), WID, draft, client.spec, compaction=True,
                                    fallbacks=fallbacks_for(None, source, base_chain(client.spec)))
    assert _roles(built)['main'] == (TERRA, (SONNET,))
    assert _roles(built)['summarizer'] == (TERRA, (SONNET,))
    # the draft itself is untouched: the chain is the deployment's, added by the compile
    assert 'fallback' not in draft.spec['models']['main'] or draft.spec['models']['main']['fallback'] == []
    # every link is a priced row of the production deploy file
    assert [r for r in validate(built, client.deploy).refusals if (r.where or '').startswith('models')] == []


def test_a_designers_own_chain_is_kept_and_a_chain_never_names_the_agents_own_model():
    client = _prod()
    own = _new_draft()
    own.spec['models']['main']['fallback'] = ['openai:gpt-5.4']
    built, *_ = compile_typed_draft(_Store(), WID, own, client.spec, compaction=True,
                                    fallbacks=fallbacks_for(None, 'sha256:' + own.spec_hash, base_chain(client.spec)))
    assert _roles(built)['main'] == (TERRA, ('openai:gpt-5.4',))
    on_sonnet = _new_draft(model=SONNET, tokens=4096)
    built, *_ = compile_typed_draft(_Store(), WID, on_sonnet, client.spec, compaction=True,
                                    fallbacks=fallbacks_for(None, 'sha256:' + on_sonnet.spec_hash, base_chain(client.spec)))
    assert _roles(built)['main'] == (SONNET, ())


def _committed(source, spec):
    return {'source_hash': source, 'spec': spec.model_dump(mode='json')}


def test_an_unchanged_design_built_before_compiles_to_its_committed_spec_and_an_edited_one_gets_the_chain():
    client, draft = _prod(), _new_draft()
    source = 'sha256:' + draft.spec_hash
    before, *_ = compile_typed_draft(_Store(), WID, draft, client.spec, compaction=True)   # the build of an earlier release
    assert before.models['main'].fallback == ()
    unchanged, *_ = compile_typed_draft(_Store(), WID, draft, client.spec, compaction=True,
                                        fallbacks=fallbacks_for(_committed(source, before), source, base_chain(client.spec)))
    assert spec_hash(unchanged) == spec_hash(before), 'an unchanged design would show as changed since build'
    edited, *_ = compile_typed_draft(_Store(), WID, draft, client.spec, compaction=True, fallbacks=fallbacks_for(
        _committed('sha256:' + 'cd' * 32, before), source, base_chain(client.spec)))
    assert _roles(edited)['main'] == (TERRA, (SONNET,))
    # one built with the chain keeps exactly it while its design is unchanged
    again, *_ = compile_typed_draft(_Store(), WID, draft, client.spec, compaction=True,
                                    fallbacks=fallbacks_for(_committed(source, edited), source, ()))
    assert spec_hash(again) == spec_hash(edited)


def test_fallbacks_for_a_new_design_is_the_chain_and_for_an_unchanged_one_what_was_built():
    chain = (SONNET,)
    built_with = AgentSpec.model_validate({**_new_draft().spec, 'models': {
        'main': {'model': TERRA, 'max_output_tokens': 8192, 'fallback': [SONNET]},
        'summarizer': {'model': TERRA, 'max_output_tokens': 10000}}})
    assert fallbacks_for(None, 'sha256:a', chain) == {'main': chain, 'summarizer': chain}
    assert fallbacks_for('not a manifest', 'sha256:a', chain) == {'main': chain, 'summarizer': chain}
    assert fallbacks_for(_committed('sha256:b', built_with), 'sha256:a', chain) == {'main': chain, 'summarizer': chain}
    assert fallbacks_for(_committed('sha256:a', built_with), 'sha256:a', ()) == {'main': (SONNET,), 'summarizer': ()}


def test_a_new_text_build_on_production_carries_the_chain_and_a_restore_keeps_it():
    client = _prod()
    meta = default_compile_meta(client.spec, name='agent', version='v1',
                                fallbacks=fallbacks_for(None, 'sha256:v1', base_chain(client.spec)))
    assert (meta.model, meta.fallback) == (TERRA, (SONNET,))
    assert meta.summarizer.fallback == (SONNET,)
    # the public compile and its record are unchanged (contracts 9.6.0); the host's compile adds the chain and says so
    public, _ = to_agentspec(load_archetype('browser'), meta)
    assert _roles(public)['main'] == (TERRA, ())
    candidate, mapping = _compile_candidate(load_archetype('browser'), meta, client.spec)
    assert _roles(candidate)['main'] == (TERRA, (SONNET,))
    assert _roles(candidate)['summarizer'] == (TERRA, (SONNET,))
    assert any(entry.to == 'agentspec:models.main.fallback' for entry in mapping.entries)
    record = _metadata_manifest(meta)
    assert record['fallback'] == [SONNET]
    assert _metadata(record).fallback == (SONNET,)
    # a record written before has no key: it restores model-only, as it was built
    older = {key: value for key, value in record.items() if key != 'fallback'}
    assert _metadata(older).fallback == ()
    assert 'fallback' not in _metadata_manifest(_metadata(older))
    again, _ = _compile_candidate(load_archetype('browser'), _metadata(older), client.spec)
    assert _roles(again)['main'] == (TERRA, ())
    restored, _ = _compile_candidate(load_archetype('browser'), _metadata(record), client.spec)
    assert spec_hash(restored) == spec_hash(candidate)
    for bad in ('anthropic:x', [3], [''], {'model': SONNET}):
        with pytest.raises(RestoreRefused) as refused:
            _metadata({**record, 'fallback': bad})
        assert refused.value.reason == 'record_incomplete'


def _with_chain_role(spec, name, model, fallback, tokens=4096):
    raw = spec.model_dump(mode='json')
    raw['models'][name] = {'model': model, 'max_output_tokens': tokens, 'fallback': list(fallback)}
    return type(spec).model_validate(raw)


def test_a_new_agent_on_a_model_with_its_own_chain_role_is_built_with_that_chain():
    """The owner's order (2026-12-19): an agent on Sonnet falls back to Sonnet elsewhere first, then the other model. A `client.*`
    role of the models file names the chain for its model; every other model keeps the `client` role's chain."""
    client = _prod()
    serving = _with_chain_role(client.spec, 'client.sonnet', SONNET, ('anthropic:claude-opus-4-6', TERRA))
    chain = base_chain(serving)
    assert chain == (SONNET,) and chain.by_model == {SONNET: ('anthropic:claude-opus-4-6', TERRA)}
    for model, expected in ((SONNET, ('anthropic:claude-opus-4-6', TERRA)), (TERRA, (SONNET,))):
        draft = _new_draft(model=model, tokens=4096)
        built, *_ = compile_typed_draft(_Store(), WID, draft, serving, compaction=True,
                                        fallbacks=fallbacks_for(None, 'sha256:' + draft.spec_hash, chain))
        assert _roles(built)['main'] == (model, expected)
        assert _roles(built)['summarizer'] == (model, expected)
        assert [r for r in validate(built, client.deploy).refusals if (r.where or '').startswith('models')] == []


def test_a_chain_role_is_validated_like_any_role_so_an_unserved_link_is_refused():
    client = _prod()
    serving = _with_chain_role(client.spec, 'client.sonnet', SONNET, ('anthropic:claude-nope-9',))
    assert [r for r in validate(serving, client.deploy).refusals if 'client.sonnet' in (r.where or '')] != []


def test_dev_has_no_client_chain_and_a_built_agent_there_stays_model_only():
    """Dev keeps the generated roles (no models file, no `client` role): the brain's own `main` chain is the brain's, never a
    built agent's, so a build on dev compiles as before."""
    dev = load_client(BRAIN, 'dev')
    assert dev.spec == load_agent_spec(BRAIN / 'agent.yaml')
    assert 'client' not in dev.spec.models and dev.spec.models['main'].fallback != ()
    assert base_chain(dev.spec) == ()
    draft = _new_draft(model=base_model(dev.spec)[0], tokens=base_model(dev.spec)[1])
    plain, *_ = compile_typed_draft(_Store(), WID, draft, dev.spec, compaction=True)
    chained, *_ = compile_typed_draft(_Store(), WID, draft, dev.spec, compaction=True,
                                      fallbacks=fallbacks_for(None, 'sha256:' + draft.spec_hash, base_chain(dev.spec)))
    assert spec_hash(chained) == spec_hash(plain)
    assert default_compile_meta(dev.spec, name='agent', version='v1').fallback == ()


# --- the host: the check, the Blueprint and "already built" on an agent built before -------------------------------------------

def test_the_build_the_check_and_a_try_ask_for_the_chain_the_committed_build_allows(monkeypatch):
    """Every compile of a typed draft for a build or its check asks `fallbacks_for` with the committed build (as it asks
    `compaction_for`); a try compiles as a new design does."""
    from agentogami.hosts import buildspec_destination as destination_module
    from agentogami.hosts import buildspec_validation as validation_module
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    asked = []

    def fake(store, wid, draft, deployment, *, override=None, compaction=False, fallbacks=None):
        asked.append(fallbacks)
        raise ValueError('stop here')
    monkeypatch.setattr(destination_module, 'compile_typed_draft', fake)
    monkeypatch.setattr(_KernelBuildDestination, '_compaction', lambda self, source: True)
    monkeypatch.setattr(_KernelBuildDestination, '_fallbacks', lambda self, source: ('asked', source))
    monkeypatch.setattr(validation_module, '_compaction', lambda kernel, store, ws, source: True)
    monkeypatch.setattr(validation_module, '_fallbacks', lambda kernel, store, ws, source: ('asked', source))
    built = object.__new__(_KernelBuildDestination)
    built.client, built.store, built.workspace_id = SimpleNamespace(spec=None), None, 'ws'
    draft = SimpleNamespace(spec_hash='a' * 64)
    with pytest.raises(ValueError):
        built._typed_manifest(draft)
    validation_module._typed_report(SimpleNamespace(client=SimpleNamespace(spec=None)), None, 'ws', draft)
    assert asked == [('asked', 'sha256:' + 'a' * 64)] * 2


@pytest.mark.postgres
def test_an_agent_built_before_the_chain_stays_current_until_its_design_changes(brain_api_db, brain_client, tmp_path):
    """An agent built before this release (model only) on a deployment that now names a `client` chain: (i) its untouched design
    is not "changed since build" (the check compiles exactly the committed spec), (ii) building it again is "already built" with
    no new card, (iii) after one real edit the check and the rebuild carry the chain."""
    import hashlib
    import json

    import yaml
    from clients.brain.test_asgi_brain import _headers, _who
    from test_brain_mounting_union import _results, _serve, _turn
    from test_quality_native import approve_card, build_call, built, configured

    from agentogami.hosts import built_agent_base
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    from agentogami.testing.db import run_async

    brain_roles = yaml.safe_load((brain_client / 'agent.yaml').read_text(encoding='utf-8'))['models']
    chain = 'openai:gpt-5.4'          # a row the brain's dev deploy file serves
    (brain_client / 'deploy' / 'dev.models.yaml').write_text(yaml.safe_dump({'roles': {'client': {
        'model': brain_roles['main']['model'], 'max_output_tokens': 8192, 'fallback': [chain]}}}), encoding='utf-8')
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    assert built_agent_base.base_chain(client.spec) == (chain,), 'premise: the deployment names a chain'
    wid = products.create(_who(settings.client_id))
    build = build_call(products, wid)
    changed = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case, briefly.', 'dials': {'max_cost_usd': 0.5}})
    edit = ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(changed.encode()).hexdigest()})
    model = CensusTransport('anthropic', [build, Text('Built'), build, Text('Already built'), edit, Text('Rebuilt')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            store = products.owned(_who(settings.client_id), wid)

            async def committed_spec():
                from agentogami.contracts import SpecRef
                return await kernel.composer._snapshot(SpecRef.model_validate(store.status(wid)['spec_ref']))

            async def check():
                response = await api.get(f'/api/workspaces/{wid}/composition', headers=_headers())
                assert response.status_code == 200, response.text
                return response.json()

            async def changed_since_build():
                response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                assert response.status_code == 200, response.text
                return response.json()['changed_since_build']

            with pytest.MonkeyPatch.context() as before:      # the build of an earlier release: model only
                before.setattr(built_agent_base, 'base_chain', lambda spec: ())
                await built(api, kernel, wid, 'chainless-build')
            assert (await committed_spec()).models['main'].fallback == (), 'premise: built without the chain'
            committed_hash = store.status(wid)['spec_ref']['spec_hash']
            # (i) untouched: the check compiles the committed spec
            assert (await check())['spec_hash'] == committed_hash
            assert await changed_since_build() is False
            # (ii) the same design again is "already built": no operation and no card
            await _turn(api, kernel, wid, 'chainless-again')
            assert 'this design is already the committed build of this workspace' in json.dumps(_results(model)[-1])
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'a new build card'
            # (iii) one real edit: the check and the rebuild carry the chain on main and on the summarizer
            products.store().write_file(wid, 'design/proposed-spec.json', changed, authority='brain')
            report = await check()
            assert report['spec_hash'] != committed_hash
            assert report['models']['main']['fallback'] == ['gpt-5.4']   # the check names a model by its id
            assert await changed_since_build() is True
            await approve_card(api, kernel, await _turn(api, kernel, wid, 'chain-edit'), 'edit')
            spec = await committed_spec()
            assert spec.models['main'].fallback == (chain,) and spec.models['summarizer'].fallback == (chain,)
            assert await changed_since_build() is False
    run_async(scenario())

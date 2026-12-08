"""RF-02 (review finding K10; which amends (3) "brain only"): an agent the platform builds compacts a long
conversation by default, whichever way it is built.

Compose compacts a spec that declares the governed `summarizer` role. The designer's new draft and every edit already
declared it (tests/hosts/test_designed_compaction.py). Two ways to a built agent did not: a typed draft made before W11a and
built without an edit, and a BuildSpec text build (`propose_spec`). Both get the role at the build now, on the agent's own
model (the summary is a governed gateway call on the `summarizer` role, so it is admitted, recorded and charged like any
other). A version built before keeps its spec: a restore compiles to the spec it was built as.

Only a NEW design gets the role (`built_agent_base.compaction_for`): one with no committed build, or whose source differs from the
committed build's. An agent already built without it, with its design untouched, must still compile to exactly its committed
spec: the Blueprint is not "changed since build", and building it again is P8's "already built". It gains the role at its next
real change, when the client sees a build card anyway (review of RF-02, finding 1).
"""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_native import approve_card, build_call, built, configured

from agentogami.buildspec_compile import to_agentspec
from agentogami.buildspec_schema import load_archetype
from agentogami.contracts import AgentSpec, ModelRoleSpec
from agentogami.hosts import buildspec_destination as destination_module
from agentogami.hosts import buildspec_validation as validation_module
from agentogami.hosts.buildspec_candidate import _compile_candidate, _metadata_manifest
from agentogami.hosts.buildspec_destination import _KernelBuildDestination, compile_typed_draft
from agentogami.hosts import built_agent_base
from agentogami.hosts.built_agent_base import (SUMMARIZER_MAX_OUTPUT_TOKENS, compaction_for, default_compile_meta,
                                             summarizer_role, with_compaction)
from agentogami.hosts.client import load_client
from agentogami.hosts.rollback_service import _metadata
from agentogami.kernel.compose import validate
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

ROOT = Path(__file__).resolve().parents[2]


class _Store:
    def build_profile(self, wid):
        return {'profile': 'assist', 'revision': 0, 'actor': None}

    def build_audience(self, wid):
        return {'audience': 'customer', 'revision': 0, 'actor': None}


def _brain():
    return load_client(ROOT / 'clients' / 'brain', 'dev')


def _older_draft():
    """A typed draft made before W11a and not edited since: no `summarizer` role."""
    raw = load_client(ROOT / 'examples' / 'assist_minimal', 'dev').spec.model_dump(mode='json')
    raw['models'].pop('summarizer', None)
    return SimpleNamespace(spec=raw, spec_hash='ab' * 32, evidence=None)


WID = 'ws_' + 'a' * 12


def test_an_older_typed_draft_is_built_with_the_summarizer_on_its_own_model():
    draft, deployment = _older_draft(), _brain().spec
    built, *_ = compile_typed_draft(_Store(), WID, draft, deployment, compaction=True)
    assert built.models['summarizer'] == summarizer_role(built.models['main'])
    assert built.models['summarizer'].max_output_tokens == SUMMARIZER_MAX_OUTPUT_TOKENS
    # the role is the one an edit gives (with_compaction), so the two ways to it agree
    assert with_compaction(built) is built


def test_a_designers_own_summarizer_choice_is_kept_by_the_build():
    draft = _older_draft()
    draft.spec['models']['summarizer'] = {'model': 'm:summary', 'max_output_tokens': 3000}
    built, *_ = compile_typed_draft(_Store(), WID, draft, _brain().spec, compaction=True)
    assert built.models['summarizer'].model == 'm:summary' and built.models['summarizer'].max_output_tokens == 3000


def test_the_restore_self_check_still_adds_nothing():
    """`compaction` is off unless the build or the check asks: a version built before must compile to itself."""
    draft = _older_draft()
    built, *_ = compile_typed_draft(_Store(), WID, draft, _brain().spec)
    assert 'summarizer' not in built.models


def test_the_build_and_the_composition_check_both_ask_what_the_committed_build_says(monkeypatch):
    asked = []

    def fake(store, wid, draft, deployment, *, override=None, compaction=False, fallbacks=None):
        asked.append(compaction)
        raise ValueError('stop here')       # the caller's own refusal; only the request matters
    monkeypatch.setattr(destination_module, 'compile_typed_draft', fake)
    monkeypatch.setattr(_KernelBuildDestination, '_compaction', lambda self, source: ('asked', source))
    monkeypatch.setattr(validation_module, '_compaction', lambda kernel, store, ws, source: ('asked', source))
    # The same compiles ask for the fallback chains too (tests/hosts/test_built_agent_fallback_chain.py)
    monkeypatch.setattr(_KernelBuildDestination, '_fallbacks', lambda self, source: None)
    monkeypatch.setattr(validation_module, '_fallbacks', lambda kernel, store, ws, source: None)
    built = object.__new__(_KernelBuildDestination)
    built.client, built.store, built.workspace_id = SimpleNamespace(spec=None), None, 'ws'
    draft = SimpleNamespace(spec_hash='a' * 64)
    with pytest.raises(ValueError):
        built._typed_manifest(draft)
    validation_module._typed_report(SimpleNamespace(client=SimpleNamespace(spec=None)), None, 'ws', draft)
    assert asked == [('asked', 'sha256:' + 'a' * 64)] * 2


def test_a_new_buildspec_text_build_declares_the_summarizer_and_validates_on_the_deployment():
    client = _brain()
    meta = default_compile_meta(client.spec, name='agent', version='v1')
    compiled, mapping = to_agentspec(load_archetype('browser'), meta)
    assert compiled.models['summarizer'] == summarizer_role(compiled.models['main'])
    assert any(entry.to == 'agentspec:models.summarizer' for entry in mapping.entries)
    # a candidate compiled under the deployment keeps the role, and the deployment accepts it
    candidate, _ = _compile_candidate(load_archetype('browser'), meta, client.spec)
    assert candidate.models['summarizer'].model == candidate.models['main'].model
    refusals = [r.rule for r in validate(candidate, client.deploy).refusals if 'summar' in (r.where or '') + r.rule]
    assert refusals == []


def test_a_restore_of_a_text_build_keeps_its_summarizer_and_an_older_one_stays_without():
    client = _brain()
    meta = default_compile_meta(client.spec, name='agent', version='v1')
    record = _metadata_manifest(meta)
    assert record['summarizer'] == meta.summarizer.model_dump(mode='json')
    assert _metadata(record).summarizer == meta.summarizer
    # a record written before RF-02 has no such key: it loads without one and compiles to the spec it was built as
    older = {key: value for key, value in record.items() if key != 'summarizer'}
    assert _metadata(older).summarizer is None
    again, _ = _compile_candidate(load_archetype('browser'), _metadata(older), client.spec)
    assert 'summarizer' not in again.models


# --- RF-02 round 1: an unchanged design compiles to its committed spec; the text build path is pinned ------------------------

def _committed(source, role):
    return {'source_hash': source, 'spec': {'models': {'main': {'model': 'm:main', 'max_output_tokens': 1000},
                                                       **({} if role is None else {'summarizer': role})}}}


def test_compaction_for_gives_the_default_to_a_new_design_and_the_committed_choice_to_an_unchanged_one():
    role = {'model': 'm:main', 'max_output_tokens': SUMMARIZER_MAX_OUTPUT_TOKENS}
    assert compaction_for(None, 'sha256:a') is True                                  # no committed build: a new design
    assert compaction_for(_committed('sha256:a', None), 'sha256:b') is True          # the design changed since the build
    assert compaction_for(_committed('sha256:a', None), 'sha256:a') is False         # built before: stays as built
    assert compaction_for(_committed('sha256:a', role), 'sha256:a') == ModelRoleSpec.model_validate(role)   # built after: keeps it
    assert compaction_for('not a manifest', 'sha256:a') is True


def test_an_unchanged_older_typed_design_compiles_to_what_it_was_built_as_and_an_edited_one_gets_the_role():
    draft, deployment = _older_draft(), _brain().spec
    source = 'sha256:' + draft.spec_hash
    unchanged, *_ = compile_typed_draft(_Store(), WID, draft, deployment, compaction=compaction_for(_committed(source, None), source))
    assert 'summarizer' not in unchanged.models
    kept_role = ModelRoleSpec(model=AgentSpec.model_validate(draft.spec).models['main'].model, max_output_tokens=2000)
    kept, *_ = compile_typed_draft(_Store(), WID, draft, deployment, compaction=compaction_for(
        _committed(source, kept_role.model_dump(mode='json')), source))
    assert kept.models['summarizer'] == kept_role
    edited, *_ = compile_typed_draft(_Store(), WID, draft, deployment, compaction=compaction_for(
        _committed('sha256:' + 'cd' * 32, None), source))
    assert edited.models['summarizer'] == summarizer_role(edited.models['main'])


@pytest.mark.postgres
def test_an_agent_built_without_the_role_stays_current_until_its_design_really_changes(brain_api_db, brain_client, tmp_path):
    """RF-02 review, finding 1 (decision (b)): an agent built before this release, its design untouched, (i) is not "changed
    since build" (the check's spec hash is the committed build's) and (ii) is "already built" when the brain builds it again,
    with no new card; (iii) after one real edit it is built with the role; and a brand-new design has it at once."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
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

            async def blueprint():
                response = await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())
                assert response.status_code == 200, response.text
                data = response.json()
                return data, {step['key']: step for step in data['steps']}

            with pytest.MonkeyPatch.context() as before:      # the build of an earlier release: it declared no summarizer
                before.setattr(built_agent_base, 'compaction_for', lambda committed, source: False)
                await built(api, kernel, wid, 'older-build')
            assert 'summarizer' not in (await committed_spec()).models, 'premise: built without the role'
            committed_hash = store.status(wid)['spec_ref']['spec_hash']
            # (i) the design is untouched: the check compiles the committed spec, so the Blueprint is current
            assert (await check())['spec_hash'] == committed_hash
            data, steps = await blueprint()
            assert data['changed_since_build'] is False
            assert (steps['build']['state'], steps['build']['summary']) == ('verified', 'Current approved build.')
            # (ii) building the same design again is "already built": no operation and no card
            await _turn(api, kernel, wid, 'older-again')
            assert 'this design is already the committed build of this workspace' in json.dumps(_results(model)[-1])
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'a new build card'
            # (iii) one real edit: the check and the next build carry the role, and the build card is asked for
            products.store().write_file(wid, 'design/proposed-spec.json', changed, authority='brain')
            report = await check()
            assert report['spec_hash'] != committed_hash and 'summarizer' in report['models']
            assert (await blueprint())[0]['changed_since_build'] is True
            card = await approve_card(api, kernel, await _turn(api, kernel, wid, 'older-edit'), 'edit')
            # the card says what the rebuild changes, the role included (review finding 4), in plain words
            said = {item['field']: item for item in json.loads(card['description'])['card']['changes']}
            assert (said['compaction']['from'], said['compaction']['to']) == (
                'Long conversations are not summarized', 'Long conversations are summarized')
            spec = await committed_spec()
            assert spec.models['summarizer'] == summarizer_role(spec.models['main'])
            data, steps = await blueprint()
            assert data['changed_since_build'] is False and steps['build']['state'] == 'verified'
            # (iv) a brand-new design (no committed build) is checked with the role
            fresh = products.create(_who(settings.client_id))
            products.store().write_file(fresh, 'design/proposed-spec.json', changed, authority='brain')
            report = (await api.get(f'/api/workspaces/{fresh}/composition', headers=_headers())).json()
            assert 'summarizer' in report['models']
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.usefixtures("studio_on_a_non_brain_client")   # as test_product_rollback: Studio's product layer on a client that is not the brain
def test_a_real_text_build_declares_the_summarizer_in_its_manifest_and_a_restore_keeps_it(api_db, tmp_path_factory):
    """RF-02 review, finding 2: the text path's `_manifest` itself, not `default_compile_meta` alone. If that line went back to
    a `CompileMeta` without the role, the spec, the metadata and the restored version would all lose it."""
    from test_api import ALICE, on_the_host, serving
    from test_product_rollback import restore_client, versions
    from wiring_harness import settings_for
    from agentogami.contracts import SpecRef
    from agentogami.hosts.committed_build import read_committed_build
    root = restore_client(tmp_path_factory.mktemp('c'))

    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            products, store, wid, actor, first, second, _ = await versions(api, root)
            manifest = read_committed_build(store, wid, actor, store.status(wid), client_root=root)[2]
            spec = AgentSpec.model_validate(manifest['spec'])
            wanted = summarizer_role(spec.models['main']).model_dump(mode='json')
            assert manifest['spec']['models']['summarizer'] == wanted
            assert manifest['metadata']['summarizer'] == wanted
            assert any(entry['to'] == 'agentspec:models.summarizer' for entry in manifest['mapping']['entries'])
            response = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'restore-keeps-role'})
            assert response.status_code == 200, response.text
            restored = await api.kernel.composer._snapshot(SpecRef.model_validate(store.status(wid)['spec_ref']))
            assert restored.models['summarizer'] == summarizer_role(restored.models['main'])
    on_the_host(root, scenario())


def test_a_malformed_summarizer_in_a_stored_record_is_refused_as_incomplete():
    from agentogami.hosts.rollback_service import RestoreRefused
    record = _metadata_manifest(default_compile_meta(_brain().spec, name='agent', version='v1'))
    for bad in ({'model': 'm:x'}, 'not a role', {'model': 'm:x', 'max_output_tokens': 'many'}, []):
        with pytest.raises(RestoreRefused) as refused:
            _metadata({**record, 'summarizer': bad})
        assert refused.value.reason == 'record_incomplete'


# --- RF-02 round 2 ----------------------------------------------------------------------------------------------------------

def _on_model(spec, model):
    """`spec` with its base model (the `client` role, else `main`) moved to `model`, as an operator's change of the client would."""
    models = {role: (value.model_copy(update={'model': model}) if role in ('client', 'main') else value)
              for role, value in spec.models.items()}
    return spec.model_copy(update={'models': models})


def test_an_unchanged_text_design_follows_the_base_model_when_it_moves():
    """Review 2, finding 1: the committed summarizer is kept only on the agent's own model. Built on model A, then the client's
    base model becomes B with the design untouched: the compiled summarizer is on B (as `with_compaction` follows `set_model`),
    never the old model A beside main B."""
    old = default_compile_meta(_brain().spec, name='agent', version='v1')
    committed = {'source_hash': 'sha256:v1', 'spec': {'models': {'summarizer': old.summarizer.model_dump(mode='json')}}}
    same = default_compile_meta(_brain().spec, name='agent', version='v1', compaction=compaction_for(committed, 'sha256:v1'))
    assert same.summarizer == old.summarizer              # same base model: the committed role, as option (b) says
    moved_spec = _on_model(_brain().spec, 'openai:gpt-other')
    moved = default_compile_meta(moved_spec, name='agent', version='v1', compaction=compaction_for(committed, 'sha256:v1'))
    assert moved.model == 'openai:gpt-other' and old.model != moved.model
    assert moved.summarizer == summarizer_role(ModelRoleSpec(model='openai:gpt-other', max_output_tokens=moved.max_output_tokens))
    assert moved.summarizer.model == 'openai:gpt-other'


def test_an_unchanged_typed_design_follows_its_main_model_by_the_same_rule():
    """The typed path calls the same `resolved_summarizer`: a committed role on another model than the draft's `main` is replaced
    by the default on that `main`; on the same model it is kept."""
    draft, deployment = _older_draft(), _brain().spec
    source = 'sha256:' + draft.spec_hash
    main = AgentSpec.model_validate(draft.spec).models['main']
    elsewhere = _committed(source, {'model': 'm:retired', 'max_output_tokens': 2000})
    built, *_ = compile_typed_draft(_Store(), WID, draft, deployment, compaction=compaction_for(elsewhere, source))
    assert built.models['summarizer'] == summarizer_role(main)
    kept = ModelRoleSpec(model=main.model, max_output_tokens=2000)
    built, *_ = compile_typed_draft(_Store(), WID, draft, deployment, compaction=compaction_for(
        _committed(source, kept.model_dump(mode='json')), source))
    assert built.models['summarizer'] == kept


class _Status:
    def __init__(self, status):
        self._status = status

    def status(self, wid):
        return self._status


def _status(client_id, *, owner='owner-client'):
    ref = {'client_id': client_id, 'name': 'ws', 'version': 'v1', 'spec_hash': 'sha256:' + 'a' * 64}
    return {'principal': {'client_id': owner}, 'spec_ref': ref, 'spec_current': 1, 'client_agent_id': 'a1',
            'build_keys': {'k': {'version': 1, 'agent_id': 'a1', 'spec_ref': ref, 'spec_hash': 'sha256:v1'}}}


def test_the_checks_reader_makes_the_blueprints_checks_a_foreign_spec_ref_is_no_build(monkeypatch):
    """Review 2, finding 2: a status whose `spec_ref` names another client than the workspace's owner gives no committed build to
    the check, as `read_committed_build` refuses it for the Blueprint; the owner's own id is what the check passes."""
    from agentogami.hosts import committed_build
    from agentogami.hosts.committed_build import committed_manifest, read_committed_build
    foreign = _Status(_status('another-client'))
    principal = SimpleNamespace(client_id='owner-client')
    with pytest.raises(committed_build.WorkspaceError):
        read_committed_build(foreign, 'ws', principal, foreign.status('ws'), client_root=ROOT)
    seen = []
    real = committed_build._read_committed
    monkeypatch.setattr(committed_build, '_read_committed', lambda *a, **kw: (seen.append(a[2]), real(*a, **kw))[1])
    assert committed_manifest(foreign, 'ws', client_root=ROOT) is None
    assert seen == ['owner-client']
    # the matching owner passes the client check (it then fails on the missing record, which is no build either)
    own = _Status(_status('owner-client'))
    assert committed_manifest(own, 'ws', client_root=ROOT) is None
    assert seen == ['owner-client', 'owner-client']


def test_a_damaged_status_row_is_no_build_for_the_check_and_for_the_destination():
    """Review 2, finding 3: both readers treat an unreadable record as 'no committed build' (an ordinary new build), whatever
    error the damage raises; the check used to let an AttributeError through while the destination absorbed it."""
    from agentogami.hosts.committed_build import committed_manifest
    damaged = _status('owner-client')
    damaged['build_keys'] = ['not', 'a', 'mapping']          # current_receipts calls .items(): AttributeError
    store = _Status(damaged)
    assert committed_manifest(store, 'ws', client_root=ROOT) is None
    built = object.__new__(_KernelBuildDestination)
    built.store, built.workspace_id = store, 'ws'
    built.principal, built.client = SimpleNamespace(client_id='owner-client'), SimpleNamespace(root=ROOT)
    assert built._committed_manifest(damaged) is None
    broken = _Status(None)                                    # status() answers a non-mapping
    assert committed_manifest(broken, 'ws', client_root=ROOT) is None

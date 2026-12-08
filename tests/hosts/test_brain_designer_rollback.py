"""05.37 / 05.10, N1: a typed designer build is restored as exactly what was built, from its own frozen spec.

A typed build's version snapshot is a BuildSpec-shaped stand-in (see typed_snapshot): it states the purpose and spend and never
recompiles to the typed agent (a second model role, a guardrail, knowledge, a connection...). The restore used to recompile it and
refuse whenever the result differed (HTTP 400), so the Versions tab could not return to a typed version (the lane-B rerun). It now
redeploys the frozen, hash-verified AgentSpec of that version under ASSIST, after the checks that hold for it (the record is the
stand-in of that very spec, the typed compilation reproduces the spec from itself); a record that no longer matches is refused by
name and changes nothing. Restoring an older BuildSpec version still works after a typed build."""
import hashlib
import json

import pytest
from test_api import ALICE, api_db, no_network, on_the_host, serving  # noqa: F401
from test_product_rollback import restore_client
from wiring_harness import settings_for

from agentogami.contracts import AuthorizedAction, OutcomeKind, RunIdentity, Scope, AgentSpec
from brain import designer_ops as ops
from brain.build import build_agent
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.product import ProductServices
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]


async def workspace(api, root):
    response = await api.client.post('/api/sessions/rollback-owner/runs', headers=ALICE,
        json={'input': 'owner', 'request_key': 'rollback-owner'})
    assert response.status_code == 202, response.text
    async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
        run = await uow.runs.get(response.json()['run_id'])
    await api.kernel.runtime.cancel(run.run_id, run.principal)
    products = ProductServices(root / 'workspaces')
    wid = products.create(run.principal)
    store = products.owned(run.principal, wid)
    destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid, client=api.kernel.client)
    identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
        root_run_id=run.run_id, parent_run_id=None, segment_id='rollback-fixture', generation=run.generation,
        policy_revision=run.policy_revision)

    async def build(content_hash, key):
        prepared = await prepare_write(identity, build_agent.spec, tool_call_id=key,
            args={'workspace_id': wid, 'spec_hash': content_hash}, context=ClientToolContext(destination))
        result = await destination.execute_async(AuthorizedAction(prepared=prepared, approval_id=key, reservation_id=None,
            generation=run.generation, idempotency_key=key))
        assert result.kind is OutcomeKind.SUCCESS, result
        return result.receipt

    async def buildspec(prompt, key):
        content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': prompt})
        store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
        return await build('sha256:' + hashlib.sha256(content.encode()).hexdigest(), key)

    client = api.kernel.client
    budget = client.spec.budget

    async def typed(instructions, key, *, limit=None, extra=None):
        draft = engine.new_draft(wid, model=client.spec.models['main'].model,
            max_output_tokens=client.spec.models['main'].max_output_tokens, currency=budget.currency,
            per_run=float(budget.per_run) if budget.per_run is not None else 1.0)
        raw = {**draft.spec, 'instructions': instructions, **(extra or {})}
        if limit is not None:       # a second model role: something the BuildSpec-shaped stand-in cannot reproduce
            raw['models'] = {**raw['models'], 'judge': {**raw['models']['main']}}
        state = draft.model_copy(update={'spec': raw, 'spec_hash': spec_hash(AgentSpec.model_validate(raw)),
            'purpose_at': 'sha256:' + '1' * 64})
        path = store._proposal_path(wid, ops.DRAFT_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ops.dumps(state), encoding='utf-8')
        return await build('sha256:' + state.spec_hash, key)

    return wid, store, buildspec, typed


def test_rolling_back_to_a_typed_build_restores_exactly_what_was_built(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('tr')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            from agentogami.contracts import SpecRef
            wid, store, buildspec, typed = await workspace(api, root)
            first = await typed('TYPED VERSION ONE', 'typed-one', limit=3)       # a second model role the stand-in cannot hold
            built = await api.kernel.composer._snapshot(SpecRef.model_validate(store.status(wid)['spec_ref']))
            second = await typed('TYPED VERSION TWO', 'typed-two', limit=4)
            before = store.status(wid)
            assert before['spec_current'] == 2 and before['client_agent_id'] == second['agent_id'] != first['agent_id']
            restored = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'typed-restore'})
            assert restored.status_code == 200, restored.text
            after = store.status(wid)
            assert after['spec_current'] == 1 == restored.json()['rolled_back_to'] and after['spec_ref'] != before['spec_ref']
            live = await api.kernel.composer._snapshot(SpecRef.model_validate(after['spec_ref']))
            assert live.instructions == 'TYPED VERSION ONE' and set(live.models) == set(built.models) == {'main', 'judge', 'summarizer'}  # W11a: the draft's compaction role is restored with it
            assert live.budget == built.budget and live.capabilities == built.capabilities
            assert live.profile.value == 'assist' and live.version != built.version
            replay = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'typed-restore'})
            assert replay.status_code == 200 and replay.json() == restored.json()
    on_the_host(root, scenario())


def test_a_typed_version_whose_frozen_record_changed_is_refused_by_name_and_changes_nothing(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('tr1')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid, store, buildspec, typed = await workspace(api, root)
            await typed('TYPED VERSION ONE', 'typed-one', limit=3)
            await typed('TYPED VERSION TWO', 'typed-two', limit=4)
            path = store._find(wid) / 'design' / 'spec' / 'v1.json'
            frozen = json.loads(path.read_text(encoding='utf-8'))
            frozen['system_prompt'] = 'A different agent altogether.'
            path.write_text(json.dumps(frozen), encoding='utf-8')
            before = store.status(wid)
            refused = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'typed-restore'})
            assert refused.status_code == 400, refused.text
            assert refused.headers['x-refusal-reason'] == 'snapshot_differs'
            assert 'differs from the agent that was built' in refused.json()['detail']
            after = store.status(wid)
            assert (after['spec_current'], after['client_agent_id'], after['spec_ref']) == (
                before['spec_current'], before['client_agent_id'], before['spec_ref'])
            assert after.get('build_keys') == before.get('build_keys'), 'no receipt, no new agent'
    on_the_host(root, scenario())


def test_a_typed_spec_that_no_longer_compiles_to_itself_is_refused_by_name(api_db, tmp_path_factory, monkeypatch):
    """The self-check: compiled again from its own fields, as the build compiled it, the frozen spec must come out equal
    (a compiler or deployment drift would otherwise restore a different agent than the one built)."""
    tmp_path = tmp_path_factory.mktemp('tr1b')
    root = restore_client(tmp_path)
    from agentogami.hosts.rollback_service import ProductRollback
    compiled = ProductRollback._typed_compile

    def drifting(self, store, wid, historical, deployment, *, version, profile):
        result = compiled(self, store, wid, historical, deployment, version=version, profile=profile)
        return result.model_copy(update={'instructions': 'DRIFTED'}) if deployment is historical else result
    monkeypatch.setattr(ProductRollback, '_typed_compile', drifting)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid, store, buildspec, typed = await workspace(api, root)
            await typed('TYPED VERSION ONE', 'typed-one')
            await typed('TYPED VERSION TWO', 'typed-two')
            before = store.status(wid)
            refused = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'typed-restore'})
            assert refused.status_code == 400 and refused.headers['x-refusal-reason'] == 'compilation_differs', refused.text
            assert store.status(wid) == before
    on_the_host(root, scenario())


def test_an_older_buildspec_version_still_restores_after_a_typed_build(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('tr2')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid, store, buildspec, typed = await workspace(api, root)
            await buildspec('FIRST BUILDSPEC VERSION', 'bs-one')
            await typed('A TYPED VERSION', 'typed-after', limit=3)
            await typed('ANOTHER TYPED VERSION', 'typed-latest', limit=4)
            before = store.status(wid)
            assert before['spec_current'] == 3
            typed_back = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 2, 'request_id': 'to-typed'})
            assert typed_back.status_code == 200, typed_back.text
            assert store.status(wid)['spec_current'] == 2
            restored = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'to-buildspec'})
            assert restored.status_code == 200, restored.text
            assert store.status(wid)['spec_current'] == 1 == restored.json()['rolled_back_to']
    on_the_host(root, scenario())


def test_a_plain_typed_version_that_recompiles_equal_restores_as_the_same_agent(api_db, tmp_path_factory):
    """A typed draft that is only instructions and the default spend: restored as the same agent."""
    tmp_path = tmp_path_factory.mktemp('tr3')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid, store, buildspec, typed = await workspace(api, root)
            await typed('PLAIN TYPED ONE', 'plain-one')
            await typed('PLAIN TYPED TWO', 'plain-two')
            restored = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'plain-restore'})
            assert restored.status_code == 200, restored.text
            assert store.status(wid)['spec_current'] == 1
    on_the_host(root, scenario())

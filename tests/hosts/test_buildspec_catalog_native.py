"""05.18 current catalog through the real host, approved build and Worker.

Only provider HTTP is scripted. No capability aliases, replacement descriptor,
validation proof, authority or fake API is injected.
"""
import hashlib
import json
from dataclasses import replace

import pytest
import httpx
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who
from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import edit_yaml, settings_for

from agentogami.kernel.compose.skill_pins import skill_tree_pin
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


def pinned_skill(root):
    folder = root / 'skills' / 'manual'
    folder.mkdir(parents=True)
    source = folder / 'SKILL.md'
    source.write_bytes(b'---\nname: manual\ndescription: Approved manual\n---\nPINNED_PROCEDURE: read the approved guide.\n')
    pin = {'path': 'skills/manual', 'hash': skill_tree_pin(folder), 'listed': True}
    edit_yaml(root / 'agent.yaml', lambda spec: spec.update(skills=[pin]))
    return source, pin


@pytest.mark.postgres
@pytest.mark.parametrize('changed', ['intact', 'changed', 'missing'])
@pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio on a client that is not the brain
def test_t0518_saved_skill_report_verifies_actual_files_each_time_without_registration(api_db, tmp_path, changed):
    root = api_client(tmp_path)
    source, pin = pinned_skill(root)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post('/api/workspaces', json={}, headers=ALICE)).json()['workspace_id']
            content = json.dumps({'v': 1, 'system_prompt': 'Use the approved manual.', 'toggles': {'skills': True}})
            saved = await api.client.put(f'/api/workspaces/{wid}/files/design/proposed-spec.json',
                                        json={'content': content}, headers=ALICE)
            assert saved.status_code == 200, saved.text
            path = f'/api/workspaces/{wid}/composition'
            first = await api.client.get(path, headers=ALICE)
            assert first.status_code == 200, first.text
            assert first.json()['report']['ok'], first.text
            assert first.json()['skills'] == [pin]
            assert first.json()['report']['composition']['skill_pins'] == [{'path': pin['path'], 'hash': pin['hash']}]
            if changed == 'changed':
                source.write_bytes(source.read_bytes() + b'Changed procedure.\n')
            elif changed == 'missing':
                source.unlink()
            checked = await api.client.get(path, headers=ALICE)
            assert checked.status_code == 200, checked.text
            result = checked.json()
            assert result['registered'] is False and result['spec_ref'] is None
            assert result['report']['ok'] is (changed == 'intact'), checked.text
            if changed != 'intact':
                assert result['report']['composition'] is None
                assert any(item['rule'] == 'skills' for item in result['report']['validation']['refusals'])
            assert 'spec_ref' not in (await api.client.get(f'/api/workspaces/{wid}/status', headers=ALICE)).json()

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('kind', ['skills', 'proactive_triggers'])
def test_t0518_native_configured_catalog_approval_build_and_designed_read(
        brain_api_db, brain_client, tmp_path_factory, kind):
    """Existing native build harness, using ordinary trusted deployment metadata.

    Human ACT choice and consumed kernel approval precede registration/CAS.
    The designed agent then executes the shipped READ through its real Worker.
    """
    root = brain_client
    tmp_path = tmp_path_factory.mktemp('catalog')
    edit_yaml(root / 'deploy/dev.yaml', lambda deploy: deploy['identity']['tokens'][0]['scopes'].extend(
        ['workspace.build', 'schedules.read']))
    if kind == 'skills':
        _, pin = pinned_skill(root)
        call = ToolCall('invoke_skill', {'name': 'manual'})
    else:
        edit_yaml(root / 'agent.yaml', lambda spec: spec.update(capabilities={'trg': {'idempotency_window_s': 37.0}}))
        # Fixture authority is declared in the deployment before host startup.
        edit_yaml(root / 'agent.yaml', lambda spec: spec['policy']['roles']['client'].append('schedules.read'))
        # The designed trigger agent keeps the brain's policy, which has no reviewer rule for
        # `create_schedule`; without one it is refused by name at design time. This fixture adds the rule.
        edit_yaml(root / 'agent.yaml', lambda spec: spec['policy']['approvals'].update(
            create_schedule={'reviewers': {'role': 'client', 'not_requester': True}}))
        call = ToolCall('list_schedules', {})
    settings = settings_for(brain_api_db, tmp_path, root)
    client = load_client(root, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(_who(settings.client_id))
    content = json.dumps({'v': 1, 'system_prompt': 'Use the selected approved catalog feature.',
                          'toggles': {kind: True}, 'store_path': 'legacy-provenance.db'})
    products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    model = CensusTransport('anthropic', [ToolCall('brain.build_agent', {
        'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}),
        Text('Build complete'), call, Text('Configured designed read complete')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    choice = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                           json={'profile': 'act', 'expected_revision': 0})
                    assert choice.status_code == 200, choice.text
                    report = await api.get(f'/api/workspaces/{wid}/composition', headers=_headers())
                    if kind == 'skills':
                        # A built agent carries only skills its own workspace kept by pin (the designer's
                        # add_skill). The client's staff-approved 04.24 pin that a hand-written design names is not one of
                        # them, so the composer fails closed on it, and no build is offered. The designer's own path (kept
                        # skill, build, invoke_skill) is proved in test_brain_designer_skills_native.py.
                        assert report.status_code == 200 and not report.json()['report']['ok'], report.text
                        assert [r['rule'] for r in report.json()['report']['validation']['refusals']] == ['skills'], report.text
                        assert report.json()['report']['composition'] is None
                        return
                    assert report.status_code == 200 and report.json()['report']['ok'], report.text
                    manifest = _KernelBuildDestination(products, kernel._spec_routes, _who(settings.client_id), wid,
                                                       client=client).preconditions(wid)['build_manifest']
                    assert report.json()['spec_hash'] == manifest['spec_ref']['spec_hash']
                    assert manifest['metadata']['capability_configs'] == client.spec.model_dump(mode='json')['capabilities']
                    assert manifest['metadata']['skill_pins'] == client.spec.model_dump(mode='json')['skills']
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Build the reviewed feature', 'request_key': 'catalog-build'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('catalog-builder', 1)
                    await kernel.runtime.execute(lease)
                    [approval] = (await api.get('/api/approvals', headers=_headers())).json()
                    decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                        json={'decision': 'approve', 'revision': approval['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime._claim_for_worker('catalog-builder', 1)
                    await kernel.runtime.execute(lease)
                    built = await api.get(f"/api/runs/{started.json()['run_id']}", headers=_headers())
                    assert built.json()['status'] == 'completed', built.text
                    binding = products.store().status(wid)['spec_ref']
                    assert binding == manifest['spec_ref']
                    designed = await api.post(f'/api/workspaces/{wid}/agent/runs', headers=_headers(),
                        json={'input': 'Read the selected feature', 'request_key': 'catalog-designed'})
                    assert designed.status_code == 202, designed.text
                    [lease] = await kernel.runtime._claim_for_worker('catalog-designed', 1)
                    await kernel.runtime.execute(lease)
                    result = await api.get(f'/api/workspaces/{wid}/agent/runs/{lease.run_id}', headers=_headers())
                    assert result.json()['status'] == 'completed', result.text
                    assert result.json()['output'] == 'Configured designed read complete'
                    assert len(products.store().status(wid)['build_keys']) == 1
                    from sqlalchemy import select
                    from agentogami.contracts import SpecRef
                    from agentogami.kernel.state import tables
                    async with host.units(lease.scope) as uow:
                        status = (await uow.session.execute(select(tables.approvals.c.status).where(
                            tables.approvals.c.approval_id == approval['approval_id']))).scalar_one()
                        payloads = (await uow.session.execute(select(tables.messages.c.payload).where(
                            tables.messages.c.run_id == lease.run_id).order_by(tables.messages.c.idx))).scalars().all()
                    assert status == 'consumed'
                    returned = [part['content'] for payload in payloads for part in payload.get('parts', [])
                                if part.get('part_kind') == 'tool-return' and part.get('tool_name') == call.name]
                    assert len(returned) == 1, payloads
                    snapshot = await kernel.composer._snapshot(SpecRef.model_validate(binding))
                    assert snapshot.audience == 'customer' and snapshot.profile.value == 'act'
                    assert snapshot.limits.max_depth is None
                    if kind == 'skills':
                        assert snapshot.model_dump(mode='json')['skills'] == [pin]
                        assert dict(snapshot.capabilities) == {}
                        assert 'PINNED_PROCEDURE' in json.dumps(returned[0])
                    else:
                        assert snapshot.capabilities == {'trg': {'idempotency_window_s': 37.0}}
                        assert returned == [[]], 'READ must return the actual empty scoped schedule list, not a refusal'
                    assert len(model.requests) == 4

    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('field', ['capability_configs', 'skill_pins'])
@pytest.mark.parametrize('window', ['before-register', 'after-register'])
def test_t0518_new_trusted_metadata_recaptured_before_and_after_awaited_register(
        api_db, tmp_path, monkeypatch, field, window):
    """Existing durable boundary only; explicit AuthorizedAction isolates CAS windows.

    Consumed approval is proved above, not fabricated by this race fixture.
    Even a metadata-only config change must invalidate the full manifest.
    """
    from agentogami.contracts import AgentSpec, AuthorizedAction, OutcomeKind, PreparedAction, RunIdentity, Scope
    from brain.build import build_agent
    from agentogami.kernel.dispatch.prepare import prepare_write
    from agentogami.kernel.dispatch.tool_context import ClientToolContext
    root = api_client(tmp_path)
    source, pin = pinned_skill(root)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            started = await api.client.post('/api/sessions/catalog-capture/runs', headers=ALICE,
                json={'input': 'capture', 'request_key': 'catalog-capture'})
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                run = await uow.runs.get(started.json()['run_id'])
            await api.kernel.runtime.cancel(run.run_id, run.principal)
            products = ProductServices(tmp_path / 'capture-workspaces')
            wid = products.create(run.principal)
            content = json.dumps({'v': 1, 'system_prompt': 'Use only the approved guide.', 'toggles': {'skills': True}})
            products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
            destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid,
                                                   client=api.kernel.client)
            identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                run_id=run.run_id, root_run_id=run.run_id, parent_run_id=None, segment_id='catalog-capture',
                generation=run.generation, policy_revision=run.policy_revision)
            prepared = await prepare_write(identity, build_agent.spec, tool_call_id='catalog-capture',
                args={'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
                context=ClientToolContext(destination))
            prepared = PreparedAction.model_validate_json(prepared.model_dump_json())
            approved = prepared.model_dump(mode='json')['preconditions']['build_manifest']
            assert approved['metadata']['capability_configs'] == {}
            assert approved['metadata']['skill_pins'] == [pin]
            registrations = []
            register = api.kernel._spec_routes.register

            def mutate():
                raw = destination.client.spec.model_dump(mode='json')
                if field == 'capability_configs':
                    raw['capabilities'] = {'trg': {'idempotency_window_s': 19.0}}
                else:
                    source.write_bytes(source.read_bytes() + b'New approved content.\n')
                    raw['skills'][0]['hash'] = skill_tree_pin(source.parent)
                destination.client = replace(destination.client, spec=AgentSpec.model_validate(raw))
                new = destination._manifest(content)[0]
                assert new['metadata'][field] != approved['metadata'][field]
                if field == 'capability_configs':
                    assert new['spec'] == approved['spec'], 'full metadata, not only compiled output, is sealed'

            async def observed(spec):
                registrations.append(spec)
                ref = await register(spec)
                if window == 'after-register':
                    mutate()
                return ref

            monkeypatch.setattr(api.kernel._spec_routes, 'register', observed)
            if window == 'before-register':
                mutate()
            result = await destination.execute_async(AuthorizedAction(prepared=prepared,
                approval_id='existing-boundary-catalog-race', reservation_id=None,
                generation=run.generation, idempotency_key='catalog-capture'))
            assert result.kind is (OutcomeKind.NO_EFFECT_FAILURE if window == 'before-register' else OutcomeKind.UNCERTAIN), result
            assert len(registrations) == (0 if window == 'before-register' else 1)
            assert products.store().status(wid).get('spec_ref') is None
            assert products.store().status(wid).get('build_keys', {}) == {}

    on_the_host(root, scenario())

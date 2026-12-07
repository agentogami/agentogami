"""04.88(5): fixed declarations travel through the existing durable build."""
import hashlib
import io
import json
import zipfile
from dataclasses import replace

import pytest

from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for
from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination
from agentogami.contracts import AgentSpec, AuthorizedAction, OutcomeKind, RunIdentity, Scope, SecretRef
from brain.build import build_agent
from agentogami.hosts.buildspec_candidate import stage_kept_query
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts import client_export
from agentogami.hosts.client_export import ClientExport
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.product import ProductServices
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.testing.build_trials import try_draft_parts


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


@pytest.mark.postgres
def test_kept_query_composition_checks_selected_candidate_without_activation(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('kc')
    root = api_client(tmp_path)
    (root / 'src').mkdir()

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post('/api/workspaces', json={}, headers=ALICE)).json()['workspace_id']
            authority = await authenticator_for(api.kernel)
            actor = (await authority.current(api.kernel.spec_ref.client_id, 't1', 'u1')).principal
            products = ProductServices(root / 'workspaces')
            binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id,
                SecretRef(secret='orders_db'), '0', SqlDestination('db.test', 5432, 'orders', 'public'))
            query = NamedQuery('orders', 'SELECT tenant_id,total FROM orders WHERE label=%(label)s',
                {'label': str}, True, 'tenant_id', 100, 1000)
            stage_kept_query(products, actor, wid, root, binding, query, version=1)
            store = products.owned(actor, wid)
            store.write_file(wid, 'design/proposed-spec.json', json.dumps({'v': 1, 'toggles': {},
                'system_prompt': 'Read the approved orders.',
                'registered_tools': [{'name': 'orders', 'version': 1}]}), authority='brain')
            before = store.status(wid)
            response = await api.client.get(f'/api/workspaces/{wid}/composition', headers=ALICE)
            assert response.status_code == 200, response.text
            report = response.json()
            assert report['report']['ok'], report
            assert report['spec_ref'] is None and report['registered'] is False
            assert 'orders_db' in report['credential_refs']
            assert store.status(wid) == before
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('fault', ['none', 'registered', 'after-cas', 'changed-sql', 'changed-type',
    'changed-predicate', 'changed-cap', 'changed-timeout', 'changed-destination', 'changed-revision', 'changed-ssh',
    'export-snapshot', 'export-render', 'export-after-render', 'export-final'])
def test_kept_query_build_recovers_exact_version_after_lost_ack(api_db, tmp_path_factory, monkeypatch, fault):
    tmp_path = tmp_path_factory.mktemp('k')
    root = api_client(tmp_path)
    (root / 'src').mkdir()
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving(settings, root) as api:
            started = await api.client.post('/api/sessions/kept-owner/runs', headers=ALICE,
                json={'input': 'design', 'request_key': 'kept-owner'})
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                run = await uow.runs.get(started.json()['run_id'])
            products = ProductServices(root / 'workspaces')
            wid = products.create(run.principal)
            store = products.owned(run.principal, wid)
            binding = SqlBinding(run.client_id, run.tenant_id, run.principal.subject_id,
                SecretRef(secret='orders_db'), '0', SqlDestination('db.test', 5432, 'orders', 'public'))
            query = NamedQuery('orders', 'SELECT tenant_id,total FROM orders WHERE label=%(label)s',
                {'label': str}, True, 'tenant_id', 100, 1000)
            candidate = stage_kept_query(products, run.principal, wid, root, binding, query, version=1)
            content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Read approved orders.',
                'registered_tools': [{'name': 'orders', 'version': 1}]})
            store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
            destination = _KernelBuildDestination(products, api.kernel._spec_routes,
                run.principal, wid, client=api.kernel.client)
            await try_draft_parts(destination)   # The query is tried before it is built
            identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                run_id=run.run_id, root_run_id=run.root_run_id, parent_run_id=None,
                segment_id='kept-build', generation=run.generation, policy_revision=run.policy_revision)
            prepared = await prepare_write(identity, build_agent.spec, tool_call_id='kept-build',
                args={'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
                context=ClientToolContext(destination))
            manifest = prepared.model_dump(mode='json')['preconditions']['build_manifest']
            assert manifest['kept_queries'] == [candidate]
            assert manifest['spec']['tools']['modules'] == [candidate['module']]
            assert not manifest['spec']['capabilities']
            assert AgentSpec.model_validate(manifest['spec']).audience == 'customer'
            action = AuthorizedAction(prepared=prepared, approval_id='existing-build-approval-boundary',
                reservation_id=None, generation=run.generation, idempotency_key='kept-build')
            register, commit = api.kernel._spec_routes.register, destination._commit
            armed = True
            async def lost_register(spec):
                nonlocal armed
                ref = await register(spec)
                if fault == 'registered' and armed:
                    armed = False
                    raise OSError('lost registration acknowledgement')
                if fault.startswith('changed-'):
                    from agentogami.adapters.sql import SqlSshRoute
                    from agentogami.hosts.kept_queries import _candidate_path
                    import base64
                    altered_binding, altered_query = binding, query
                    if fault == 'changed-sql':
                        altered_query = replace(query, sql=query.sql + ' ORDER BY total')
                    elif fault == 'changed-type':
                        altered_query = replace(query, parameters={'label': int})
                    elif fault == 'changed-predicate':
                        altered_query = replace(query, tenant_column='account_id')
                    elif fault == 'changed-cap':
                        altered_query = replace(query, row_cap=1)
                    elif fault == 'changed-timeout':
                        altered_query = replace(query, timeout_ms=500)
                    elif fault == 'changed-destination':
                        altered_binding = replace(binding, destination=replace(binding.destination, port=5433))
                    elif fault == 'changed-revision':
                        altered_binding = replace(binding, credential_version='1')
                    else:
                        key = 'ssh-ed25519 ' + base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + b'x' * 32).decode()
                        altered_binding = replace(binding, ssh=SqlSshRoute(SecretRef(secret='ssh'), '0',
                            'bastion.test', 22, key, '10.1.2.3'))
                    changed = stage_kept_query(products, run.principal, wid, root,
                        altered_binding, altered_query, version=2)
                    changed['registered_version'] = 1
                    path = _candidate_path(store, wid, query.name, 1)
                    # Simulate replacement of the captured candidate bytes at
                    # the await, without the unrelated narrative snapshot path.
                    with store.writer(wid):
                        path.write_text(json.dumps(changed), encoding='utf-8')
                return ref
            def lost_commit(*args):
                nonlocal armed
                receipt = commit(*args)
                if fault == 'after-cas' and armed:
                    armed = False
                    raise OSError('lost binding acknowledgement')
                return receipt
            mutation_errors = []
            async def observed_register(spec):
                try:
                    return await lost_register(spec)
                except Exception as error:
                    if fault.startswith('changed-'):
                        mutation_errors.append(repr(error))
                    raise
            monkeypatch.setattr(api.kernel._spec_routes, 'register', observed_register)
            monkeypatch.setattr(destination, '_commit', lost_commit)
            outcome = await destination.execute_async(action)
            assert outcome.kind is (OutcomeKind.SUCCESS if fault == 'none' or fault.startswith('export-') else OutcomeKind.UNCERTAIN)
            if fault.startswith('changed-'):
                assert not mutation_errors, mutation_errors
                assert store.status(wid).get('spec_ref') is None
                retry = await destination.execute_async(action)
                assert retry.kind is OutcomeKind.NO_EFFECT_FAILURE
                assert 'manifest changed' in str(retry.model_result)
                return
        # A fresh host/destination uses the same immutable candidate and receipt.
        async with serving(settings, root) as restarted:
            destination = _KernelBuildDestination(products, restarted.kernel._spec_routes,
                run.principal, wid, client=restarted.kernel.client)
            outcome = await destination.execute_async(action)
            assert outcome.kind is OutcomeKind.SUCCESS, outcome
            status = store.status(wid)
            assert len(status['build_keys']) == 1
            assert outcome.receipt['spec_ref'] == dict(manifest['spec_ref'])
            assert status['spec_current'] == 1
            assert destination.preconditions(wid)['build_manifest']['kept_queries'] == [candidate]
            if fault == 'none' or fault.startswith('export-'):
                if fault.startswith('export-'):
                    # S1 removed the artifacts.put/open round trip. Boundaries now: snapshot, render
                    # (verified under the owned writer; a change after render_project returns is caught by
                    # the final recheck, test_client_export.py), and a change after every check has passed.
                    boundary = fault.removeprefix('export-')
                    changed = lambda: (root / 'src' / candidate['module'] / '__init__.py').write_text(
                        candidate['source'] + '# unapproved source change\n', encoding='utf-8')
                    if boundary == 'snapshot':
                        obj, name = restarted.kernel.composer, '_snapshot'
                        original = getattr(obj, name)
                        async def changed_source(*args, **kwargs):
                            result = await original(*args, **kwargs)
                            changed()
                            return result
                    elif boundary == 'render':
                        obj, name = ClientExport, '_render'
                        original = getattr(obj, name)
                        def changed_source(self, *args, **kwargs):
                            changed()  # before the render verifies the approved source
                            return original(self, *args, **kwargs)
                    elif boundary == 'after-render':
                        obj, name = client_export, 'render_project'
                        original = getattr(obj, name)
                        def changed_source(*args, **kwargs):
                            result = original(*args, **kwargs)  # render thread: after the bytes, before the final recheck
                            changed()
                            return result
                    else:
                        obj, name, calls = ClientExport, '_current', []
                        original = getattr(obj, name)
                        def changed_source(self, *args, **kwargs):
                            result = original(self, *args, **kwargs)
                            calls.append(None)
                            if len(calls) == 2:  # the final recheck has already passed: nothing can check later
                                changed()
                            return result
                    monkeypatch.setattr(obj, name, changed_source)
                response = await restarted.client.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                    json={'client': 'kept-orders', 'audience': 'customer'})
                assert response.status_code == (200 if fault in {'none', 'export-final'} else 409), response.text[:200]
                if fault == 'export-final':
                    assert len(calls) == 2 and (root / 'src' / candidate['module'] / '__init__.py').read_text(
                        encoding='utf-8').endswith('# unapproved source change\n'), 'the late change was not applied'
                if fault in {'none', 'export-final'}:  # the rendered bytes stay the exact approved source
                    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                        assert archive.read('src/' + candidate['module'] + '/__init__.py').decode() == candidate['source']
                        assert json.loads(archive.read('export-report.json'))['spec_ref'] == status['spec_ref']
    on_the_host(root, scenario())

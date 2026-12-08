"""Approved lower profiles retain exact owned build authority under OPERATOR."""
import hashlib
import json
import asyncio
from decimal import Decimal

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who
from test_brain_mounting_union import _configure, _serve, _turn
from test_api import api_db, no_network

from agentogami.contracts import SpecRef, SpecRejected
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.mark.parametrize('profile', ['assist', 'act'])
def test_designed_target_exact_task_context_preserves_all_bounds(profile):
    from contextvars import ContextVar
    from types import SimpleNamespace
    from agentogami.contracts import Profile
    from agentogami.hosts.spec_routing import _SpecRoutes
    from agentogami.kernel.compose.load import spec_hash
    from agentogami.testing.tasks import fixture_client
    deployment = fixture_client().spec.model_copy(update={'profile': Profile.OPERATOR})
    candidate = deployment.model_copy(update={'name': 'approved-target', 'profile': Profile(profile), 'capabilities': {}})
    ref = SpecRef(client_id='target-test', name=candidate.name, version=candidate.version, spec_hash=spec_hash(candidate))
    routes = object.__new__(_SpecRoutes)
    routes.spec, routes._research_plan = deployment, None
    routes.default = SimpleNamespace(_spec_ref=ref)
    routes._approved_target = ContextVar('test_approved_target', default=None)

    async def scenario():
        with pytest.raises(SpecRejected, match='task controls'):
            routes.bounded(candidate)
        routes.bounded(candidate, _preparing_target=True)
        with routes._approved(ref):
            routes.bounded(candidate)
            with pytest.raises(SpecRejected, match='task controls'):
                routes.bounded(candidate.model_copy(update={'name': 'different-ref'}))
            async def copied():
                with pytest.raises(SpecRejected, match='task controls'):
                    routes.bounded(candidate)
            await asyncio.create_task(copied())
            for field, value in [('profile', Profile.OPERATOR), ('capabilities', {
                    'tasks': {'idempotency_window_s': 1, 'max_active_tasks_per_principal': 1,
                              'max_task_runs_per_deployment': 1}})]:
                altered = candidate.model_copy(update={field: value})
                other = ref.model_copy(update={'spec_hash': spec_hash(altered)})
                with routes._approved(other), pytest.raises(SpecRejected, match='task controls'):
                    routes.bounded(altered)
        with pytest.raises(SpecRejected, match='task controls'):
            routes.bounded(candidate)
        # Cancellation raised through the scoped await resets even in the same task.
        with pytest.raises(asyncio.CancelledError):
            with routes._approved(ref):
                raise asyncio.CancelledError
        with pytest.raises(SpecRejected, match='task controls'):
            routes.bounded(candidate)
        too_large = candidate.model_copy(update={'budget': candidate.budget.model_copy(update={'per_run': Decimal('999')})})
        with pytest.raises(SpecRejected, match='ceiling'):
            routes.bounded(too_large, _preparing_target=True)
        wrong_currency = candidate.model_copy(update={'budget': candidate.budget.model_copy(update={'currency': 'EUR'})})
        with pytest.raises(SpecRejected, match='ceiling'):
            routes.bounded(wrong_currency, _preparing_target=True)
        routes._research_plan = SimpleNamespace(parent=deployment, inputs=SimpleNamespace(specs={}), deployment_max_depth=99)
        with routes._approved(ref), pytest.raises(SpecRejected, match='pinned research'):
            routes.bounded(candidate)
    run_async(scenario())


@pytest.mark.postgres
def test_designed_target_consumed_approval_and_restart_keep_taskless_act(brain_api_db, brain_client, tmp_path):
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    principal = _who(settings.client_id)
    wid = products.create(principal)
    store = products.owned(principal, wid)
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Approved target answers',
                         'dials': {'max_cost_usd': 0.5}})
    store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    build = CensusTransport('anthropic', [ToolCall('brain.build_agent', {
        'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}),
        Text('Built'), Text('Target answer')])

    async def scenario():
        async with _serve(settings, client, products, build) as (api, kernel):
            selected = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})
            assert selected.status_code == 200, selected.text
            await _turn(api, kernel, wid, 'build-target')
            pending = (await api.get('/api/approvals', headers=_headers())).json()
            assert len(pending) == 1, pending
            [approval] = pending
            assert store.status(wid).get('spec_ref') is None
            decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                json={'decision': 'approve', 'revision': approval['revision']})
            assert decided.status_code == 200, decided.text
            [lease] = await kernel.runtime.claim('build-target', 1)
            await kernel.runtime.execute(lease)
            ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
            spec = await kernel.composer._snapshot(ref)
            assert spec.profile.value == 'act' and 'tasks' not in spec.capabilities
            with pytest.raises(SpecRejected, match='task controls'):
                await kernel.runtime.register(spec)
            with pytest.raises(SpecRejected, match='task controls'):
                await kernel.runtime.runtime_for(ref)
            response = await api.post(f'/api/workspaces/{wid}/agent/runs', headers=_headers(),
                json={'input': 'Answer', 'request_key': 'target-before-restart'})
            assert response.status_code == 202, response.text
            queued = response.json()['run_id']
            changed = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'assist', 'expected_revision': 1})
            assert changed.status_code == 200, changed.text
        # New proposal/profile edits cannot revoke the already committed build.
        store.write_file(wid, 'design/proposed-spec.json', '{}', authority='brain')
        restart = CensusTransport('anthropic', [Text('Retained answer'), Text('Fresh answer')])
        from dataclasses import replace
        upgraded = replace(client, spec=client.spec.model_copy(update={'version': client.spec.version + '-upgrade'}))
        async with _serve(settings, upgraded, products, restart) as (api, kernel):
            runtime = await kernel.runtime._for_run(queued)
            assert runtime._spec_ref == ref and runtime._task_starts is None
            tools, _ = kernel.composer._assembled_tools(ref)
            assert not {'create_task', 'run_in_sandbox', 'test_scaffold'} & {t.name for t in tools}
            [lease] = await kernel.runtime.claim('target-restart', 1)
            assert lease.run_id == queued
            await kernel.runtime.execute(lease)
            response = await api.post(f'/api/workspaces/{wid}/agent/runs', headers=_headers(),
                json={'input': 'Answer again', 'request_key': 'target-after-restart'})
            assert response.status_code == 202, response.text
            [lease] = await kernel.runtime.claim('target-restart', 1)
            await kernel.runtime.execute(lease)
            assert (await kernel.runtime.result(lease.run_id, principal)).status.value == 'completed'
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('damage', ['receipt-missing', 'receipt-mismatch', 'provenance-missing',
    'provenance-digest', 'source-hash', 'ambiguous', 'pointer-elsewhere', 'snapshot', 'invalid-json'])
@pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio on a client that is not the brain
def test_designed_target_admission_requires_current_committed_proof(api_db, tmp_path, damage):
    from test_api import ALICE, api_client, on_the_host, serving
    from test_client_export import committed
    from wiring_harness import settings_for
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            _, store, wid, principal = await committed(api)
            status = store.status(wid)
            if damage == 'receipt-missing':
                status['build_keys'] = {}
            elif damage == 'receipt-mismatch':
                next(iter(status['build_keys'].values()))['agent_id'] = 'another-agent'
            elif damage == 'ambiguous':
                # review HIGH-2: a binding that names its manifest reads only that one; a legacy binding (no pointer)
                # keeps the unique-match rule, so a second matching proof is still refused there
                status.pop('spec_manifest')
                for receipt in status['build_keys'].values():
                    receipt.pop('manifest_sha256')
            store._write_status(wid, status)
            directory = store._find(wid) / 'design/spec-provenance'
            [path] = directory.glob('k-*.json')
            if damage == 'provenance-missing':
                path.unlink()
            elif damage == 'provenance-digest':
                path.write_text('{}', encoding='utf-8')
            elif damage in ('source-hash', 'ambiguous', 'pointer-elsewhere', 'snapshot', 'invalid-json'):
                value = json.loads(path.read_bytes())
                if damage == 'source-hash':
                    value['source_hash'] = 'sha256:' + '0' * 64
                elif damage == 'snapshot':
                    value['spec']['instructions'] = 'Changed after immutable registration'
                else:
                    value['extra'] = 'second matching proof'
                raw = b'{' if damage == 'invalid-json' else json.dumps(value).encode()
                replacement = directory / ('k-' + hashlib.sha256(raw).hexdigest()[:16] + '.json')
                replacement.write_bytes(raw)
                if damage == 'pointer-elsewhere':
                    # the binding names a manifest its receipts never committed: no proof
                    status = store.status(wid)
                    status['spec_manifest'] = 'sha256:' + hashlib.sha256(raw).hexdigest()
                    store._write_status(wid, status)
                if damage not in ('ambiguous', 'pointer-elsewhere'):
                    path.unlink()
            response = await api.client.post(f'/api/workspaces/{wid}/agent/runs', headers=ALICE,
                json={'input': 'Must refuse', 'request_key': 'damaged-target'})
            # WorkspaceError uses the host's existing fixed 400 product refusal.
            assert response.status_code == 400, response.text
            from sqlalchemy import select
            from agentogami.kernel.state import tables
            async with api.host.engine.connect() as conn:
                assert not (await conn.execute(select(tables.runs.c.run_id).where(
                    tables.runs.c.session_id == f'agent:{wid}'))).all()
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['owner', 'binding'])
@pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio on a client that is not the brain
def test_designed_target_rechecks_owner_and_binding_after_assembly(api_db, tmp_path, monkeypatch, change):
    from test_api import ALICE, api_client, on_the_host, serving
    from test_client_export import committed
    from wiring_harness import settings_for
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            _, store, wid, _ = await committed(api)
            routes = api.kernel._spec_routes
            original = routes.runtime_for
            async def changed(ref):
                result = await original(ref)
                status = store.status(wid)
                if change == 'owner':
                    status['principal']['subject_id'] = 'changed-owner'
                else:
                    status['spec_current'] += 1
                store._write_status(wid, status)
                return result
            monkeypatch.setattr(routes, 'runtime_for', changed)
            response = await api.client.post(f'/api/workspaces/{wid}/agent/runs', headers=ALICE,
                json={'input': 'Must refuse', 'request_key': 'changed-target'})
            assert response.status_code == (404 if change == 'owner' else 400), response.text
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_designed_target_persisted_assist_executes_after_operator_upgrade(pg_schema, tmp_path, monkeypatch):
    from dataclasses import replace
    from agentogami.contracts import Profile
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.contracts import ExecLimits
    from agentogami.testing.tasks import fixture_client
    from agentogami.testing.reference.harness import ReferenceKernel
    import agentogami.testing.reference.harness as reference
    deployment = fixture_client()
    old = deployment.spec.model_copy(update={'profile': Profile.ASSIST, 'capabilities': {}})
    harness = ReferenceKernel(pg_schema, client=replace(deployment, spec=old))
    digest = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
    sandbox = TaskSandboxHost(image_digest=digest, image='python@' + digest, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
            wall_time_s=20.0, output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    opened = reference.open_kernel
    monkeypatch.setattr(reference, 'open_kernel', lambda *a, **kw: opened(*a, **kw, _task_sandbox=sandbox))
    async def queued(kernel):
        rid = await kernel.runtime._start_authenticated(harness.principal, 'assist-history', 'answer', 'assist-history')
        harness._scripts[rid] = ()
        return rid, kernel.spec_ref
    rid, ref = harness._drive(queued)
    harness._client = replace(deployment, spec=deployment.spec.model_copy(update={'profile': Profile.OPERATOR}))
    async def upgraded(kernel):
        runtime = await kernel.runtime._for_run(rid)
        assert runtime._task_starts is None and runtime._spec_ref == ref
        with pytest.raises(SpecRejected, match='task controls'):
            await kernel.runtime.runtime_for(ref)
        tools, _ = kernel.composer._assembled_tools(ref)
        assert not {'create_task', 'run_in_sandbox', 'test_scaffold'} & {t.name for t in tools}
        [lease] = await kernel.runtime.claim('assist-upgrade', 1)
        assert lease.run_id == rid
        await kernel.runtime.execute(lease)
        assert (await kernel.runtime.result(rid, harness.principal)).status.value == 'completed'
    harness._drive(upgraded)

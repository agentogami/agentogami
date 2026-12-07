"""04.97 union: genuine native fixture publication feeds the actual target world.

The sample rows are offline test data. Their approval is the real native human
decision, not a seeded approved row or a claim that live customer data was read.
The target starts on a separate host after the publishing Brain host has closed.
"""

# tests/hosts/test_quality_native.py:test_quality_publication_requires_real_exact_human_approval,
# with changes: consume its genuine fixture through97's ordinary target host.
import json
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import select, text

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who
from test_api import ALICE, BOB, no_network, token_values
from test_brain_mounting_union import _serve, _turn
from test_quality_native import build_call, built, configured
from test_quality_test_world import _world_client, _world_identity
from wiring_harness import key_secrets

from agentogami.adapters.secrets.sealed_pg import SealedSecretResolver
from agentogami.adapters.test_world.postgres import ScratchPostgres
from agentogami.adapters.woocommerce import _order_view
from agentogami.capabilities.quality.models import QualityScope, digest, normalize_fixture
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.capabilities.quality.tables import drafts, versions, worlds
from agentogami.contracts import GuardViolation, SpecRef, SpecRejected, ToolOutcome
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.kept_query_reads import KeptQueryReads
from agentogami.hosts.test_world import TestWorldHost as WorldHost, demo_fixture
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_human_published_fixture_prepares_exact_target_world_and_keeps_frozen_source(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    settings, brain, products = configured(brain_api_db, tmp_path / 'publisher', brain_client)
    wid = products.create(_who(settings.client_id))
    scope = QualityScope(client_id=settings.client_id, tenant_id='t1', workspace_id=wid, subject_id='u1')
    fixture = demo_fixture(scope).model_dump(mode='json', by_alias=True)
    # One approved sample and one synthetic foreign-customer edge. No oracle or
    # machine approval fields enter this fixture projection.
    fixture['sample_rows'] = {'orders': [fixture['synthetic_rows']['orders'].pop(0)]}
    fixture['provenance'] = 'uploaded:offline-quality-world-integration'
    fixture['recorded_responses'] = [{'tool': 'get_order', 'version': '1',
        'arguments': {'order_id': 1}, 'customer_id': 17,
        'response': ToolOutcome.success(model_result=_order_view({'id': 1,
            'number': 'APPROVED-FIXTURE-ROW-1', 'status': 'pending', 'total': '25'})).model_dump(mode='json')}]
    canonical = normalize_fixture(fixture).model_dump(mode='json', by_alias=True)
    args = {'workspace_id': wid, 'draft_id': 'world-source', 'payload': fixture}
    publisher = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_fixture', {**args, 'expected_revision': None}), Text('Drafted'),
        ToolCall('approve_quality_fixture', {**args, 'expected_revision': 0}), Text('Published'),
        ToolCall('stage_quality_fixture', {**args, 'draft_id': 'never-approved', 'expected_revision': None}),
        Text('Draft only')])
    target_root = _world_client(tmp_path / 'target', writing=True)
    target = load_client(target_root, 'dev')
    target_settings = replace(settings, client_root=target_root, artifacts_dir=tmp_path / 'target-blobs')
    target_ref = SpecRef(client_id=settings.client_id, name=target.spec.name,
        version=target.spec.version, spec_hash=spec_hash(target.spec))
    model = CensusTransport('anthropic', [ToolCall('get_order', {'order_id': 1}),
        ToolCall('update_order_status', {'order_id': 1, 'status': 'cancelled'}), Text('Cancelled')])
    created, live_calls = [], []

    async def scenario():
        try:
            async with _serve(settings, brain, products, publisher) as (api, kernel):
                mode = await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',
                    headers=_headers(), json={'selected_mode': 'work'})
                assert mode.status_code == 200, mode.text
                pending = await built(api, kernel, wid, 'fixture-world-build')   # The one client card
                await _turn(api, kernel, wid, 'fixture-world-draft')
                await _turn(api, kernel, wid, 'fixture-world-publish')
                assert not (await api.get('/api/approvals', headers=_headers())).json()
                async with kernel.host.engine.connect() as connection:
                    published = dict((await connection.execute(select(versions).where(
                        versions.c.client_id == scope.client_id, versions.c.tenant_id == scope.tenant_id,
                        versions.c.workspace_id == wid, versions.c.kind == 'fixture'))).mappings().one())
                    approval = (await connection.execute(select(tables.approvals).where(
                        tables.approvals.c.approval_id == pending['approval_id']))).mappings().one()
                    assert approval['status'] == 'consumed' and approval['decided_by'] == scope.subject_id
                assert published['approval_id'] == pending['approval_id']
                assert published['state'] == 'approved' and published['payload'] == canonical
                assert published['sha256'] == digest(canonical)
                await _turn(api, kernel, wid, 'fixture-world-unapproved-draft')
                async with kernel.host.engine.connect() as connection:
                    unapproved = (await connection.execute(select(drafts).where(
                        drafts.c.workspace_id == wid, drafts.c.draft_id == 'never-approved'))).mappings().one()
                    assert unapproved['state'] == 'draft'
                # A genuine retained Brain lease remains RUNNING while the
                # separate target host starts, claims, and sweeps its own runs.
                active = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                    json={'input': 'Retain this Brain work', 'request_key': 'retained-brain-active'})
                assert active.status_code == 202, active.text
                [brain_lease] = await kernel.runtime.claim('retained-brain-active', 1)
                assert brain_lease.run_id == active.json()['run_id']

            # A fresh ordinary target host has its own assembler/runtime and
            # authentic token resolver; it inherits no Brain dispatch context.
            with monkeypatch.context() as patch:
                async def refuse_live_secret(*args, **kwargs):
                    live_calls.append('secret')
                    raise AssertionError('published world attempted live customer credential resolution')
                def refuse_live_reads(*args, **kwargs):
                    live_calls.append('driver')
                    raise AssertionError('published world constructed live kept-query reads')
                patch.setattr(SealedSecretResolver, 'resolve', refuse_live_secret)
                patch.setattr(KeptQueryReads, '__init__', refuse_live_reads)
                async with httpx.AsyncClient(transport=model) as http, bootstrap(target_settings,
                        secrets=key_secrets(**token_values())) as host:
                    async with host.engine.begin() as connection:
                        await connection.execute(text('CREATE TABLE published_world_live_orders (id integer,status text)'))
                        await connection.execute(text("INSERT INTO published_world_live_orders VALUES (1,'live-pending')"))
                    async def owner(connection, selected):
                        current = await world.authority.current(scope.client_id, scope.tenant_id, scope.subject_id)
                        if selected != scope or current is None or not current.client_staff:
                            raise GuardViolation('published fixture owner authority unavailable')
                        products.owned(current.principal, wid)
                    store = QualityHostStore(host.engine, authorize=owner)
                    world = WorldHost(store, scope=scope, target_ref=target_ref)
                    async with host.engine.connect() as connection:
                        brain_before = [dict(row) for row in (await connection.execute(select(tables.runs))).mappings()]
                        assert any(row['run_id'] == brain_lease.run_id and row['status'] == 'running' for row in brain_before)
                    async with open_kernel(host, target, http_client=http, _test_world=world) as kernel:
                        assert kernel.spec_ref == target_ref
                        assert await kernel.runtime._all() == (kernel.runtime.default,)
                        for action in (lambda: kernel.runtime.execute(brain_lease),
                                lambda: kernel.runtime.recover(brain_lease.run_id)):
                            with pytest.raises(SpecRejected, match='pinned test world target'):
                                await action()
                        await kernel.runtime.sweep_deadlines()
                        await kernel.runtime.sweep_approvals()
                        await kernel.runtime.expired_leases()
                        await kernel.runtime.reconciliation_candidates()
                        async with host.engine.connect() as connection:
                            assert [dict(row) for row in (await connection.execute(select(tables.runs))).mappings()] == brain_before
                        auth = await authenticator_for(kernel)
                        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)),
                                base_url='http://target.test') as api:
                            started = await api.post('/api/sessions/published-fixture-world/runs', headers=ALICE,
                                json={'input': 'Check order1 then cancel it', 'request_key': 'published-fixture-world'})
                            assert started.status_code == 202, started.text
                            [lease] = await kernel.runtime._claim_for_worker('published-fixture-world', 1)
                            assert lease.run_id == started.json()['run_id']
                            wrong = ('0' if published['sha256'][0] != '0' else '1') + published['sha256'][1:]
                            with pytest.raises(GuardViolation, match='approved quality fixture is unavailable'):
                                await world.prepare(lease, version_id=published['version_id'], sha256=wrong)
                            with pytest.raises(GuardViolation, match='approved quality fixture is unavailable'):
                                await world.prepare(lease, version_id=unapproved['draft_key'], sha256=unapproved['sha256'])
                            with pytest.raises(GuardViolation, match='owner authority unavailable'):
                                await store.approved_fixture(scope.model_copy(update={'tenant_id': 't2'}),
                                    published['version_id'], published['sha256'])
                            assert await store.unfinished_worlds(scope) == ()
                            record = await world.prepare(lease, version_id=published['version_id'], sha256=published['sha256'])
                            created.append(record)
                            ledger = tmp_path / 'published-world-resource.json'
                            ledger.write_text(record.model_dump_json(), encoding='utf-8')
                            print('Exact published test-world resource:', record.resource_name, 'ledger:', ledger)
                            assert record.scope == scope and record.agent_spec_ref == target_ref
                            assert record.fixture_version_id == published['version_id']
                            assert record.fixture_sha256 == published['sha256']
                            assert (record.run_id, record.generation, record.phase) == (lease.run_id, lease.generation, 'ready')
                            with world.woocommerce._bind_verified_customer(await _world_identity(kernel, lease), 17):
                                await kernel.runtime.execute(lease)
                            assert 'APPROVED-FIXTURE-ROW-1' in model.requests[-1].body.decode()
                            assert not await world.close(record), 'actual approval pause retains the frozen world'
                            [write] = (await api.get('/api/approvals', headers=BOB)).json()
                            assert write['tool'] == 'update_order_status' and write['run_id'] == lease.run_id
                            decision = await api.post('/api/approvals/' + write['approval_id'], headers=BOB,
                                json={'decision': 'approve', 'revision': write['revision']})
                            assert decision.status_code == 200, decision.text
                            [resumed] = await kernel.runtime._claim_for_worker('published-fixture-world-resumed', 1)
                            assert resumed.run_id == lease.run_id and resumed.generation > lease.generation
                            attached = await world.prepare(resumed, version_id=published['version_id'], sha256=published['sha256'])
                            assert attached == record
                            with world.woocommerce._bind_verified_customer(await _world_identity(kernel, resumed), 17):
                                await kernel.runtime.execute(resumed)
                            async with world.resources.connection(record.resource_name) as connection:
                                assert await (await connection.execute(f'SELECT id,status FROM "{record.resource_name}".orders ORDER BY id')).fetchall() == [(1,'cancelled'),(2,'pending')]
                                assert await (await connection.execute(f'SELECT count(*) FROM "{record.resource_name}"._agentogami_effects')).fetchone() == (1,)
                            async with host.engine.connect() as connection:
                                assert (await connection.execute(text('SELECT status FROM published_world_live_orders WHERE id=1'))).scalar_one() == 'live-pending'
                                retained = (await connection.execute(select(versions).where(
                                    versions.c.client_id == scope.client_id, versions.c.tenant_id == scope.tenant_id,
                                    versions.c.workspace_id == wid, versions.c.version_id == published['version_id']))).mappings().one()
                                assert retained['payload'] == canonical and retained['sha256'] == published['sha256']
                                operation = (await connection.execute(select(tables.operations).where(
                                    tables.operations.c.client_id == scope.client_id,
                                    tables.operations.c.run_id == resumed.run_id,
                                    tables.operations.c.tool == 'update_order_status'))).mappings().one()
                                assert operation['status'] == 'succeeded' and operation['approval_id'] == write['approval_id']
                                foreign_after = [dict(row) for row in (await connection.execute(select(tables.runs).where(
                                    tables.runs.c.spec_hash != target_ref.spec_hash))).mappings()]
                                assert sorted(foreign_after, key=lambda row: row['run_id']) == sorted(
                                    brain_before, key=lambda row: row['run_id'])
                            assert live_calls == []
                            assert await world.close(record)
                            async with world.resources.locked(record.resource_name) as connection:
                                assert not await world.resources.exists(connection, record.resource_name)
                            assert await store.unfinished_worlds(scope) == ()
                            async with host.engine.connect() as connection:
                                row = (await connection.execute(select(worlds).where(
                                    worlds.c.client_id == scope.client_id, worlds.c.tenant_id == scope.tenant_id,
                                    worlds.c.workspace_id == wid, worlds.c.world_id == record.world_id))).mappings().one()
                                assert row['phase'] == 'dropped' and row['fixture_sha256'] == published['sha256']
        finally:
            # Failure hygiene only, after both hosts stop. Acceptance above
            # still requires production close(), the durable row and absence.
            engine = brain_api_db.engine()
            try:
                resources = ScratchPostgres(engine)
                for record in created:
                    async with resources.locked(record.resource_name) as connection:
                        await resources.drop(connection, record.resource_name)
            finally:
                await engine.dispose()
    run_async(scenario())

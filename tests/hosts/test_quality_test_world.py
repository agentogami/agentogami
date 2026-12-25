"""04.97 trusted world lifecycle on the real delivered host and durable state."""
from importlib import import_module, util
import inspect
from uuid import uuid4

import pytest
import httpx
from sqlalchemy import select, text

from test_api import ALICE, Hanging, api_db, no_network, on_the_host
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from test_api import token_values

from agentogami.contracts import GuardViolation, SpecRef
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.api import create_app
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Error, Text


def world_host():
    assert util.find_spec('agentogami.hosts.test_world') is not None, '04.97 trusted test-world host is missing'
    return import_module('agentogami.hosts.test_world')


@pytest.fixture
def owned_world_resources(api_db, tmp_path, monkeypatch, request):
    """Record exact test-created resources and remove them after stopped hosts.

    This fixture teardown is never acceptance evidence for production close().
    It prevents a failed assertion from orphaning resources after api_db erases
    the test's own journal; it neither selects by prefix nor deletes foreign data.
    """
    import json
    from agentogami.adapters.test_world.postgres import ScratchPostgres
    from agentogami.testing.db import run_async
    created, ledger = [], tmp_path / 'world-resource-identities.json'
    original = ScratchPostgres.create
    async def record_creation(self, connection, name, snapshot):
        item = {'test': request.node.nodeid, 'resource_name': name,
            'marker': 'agentogami-world:' + name, 'phase': 'create_entered'}
        created.append(item)
        ledger.write_text(json.dumps(created, indent=2), encoding='utf-8')
        print('Exact synthetic world creation ledger:', ledger)
        print('Exact synthetic world resource:', name)
        result = await original(self, connection, name, snapshot)
        item['phase'] = 'create_returned'
        ledger.write_text(json.dumps(created, indent=2), encoding='utf-8')
        return result
    monkeypatch.setattr(ScratchPostgres, 'create', record_creation)
    yield
    async def teardown():
        engine = api_db.engine()
        try:
            resources = ScratchPostgres(engine)
            for item in created:
                async with resources.locked(item['resource_name']) as connection:
                    await resources.drop(connection, item['resource_name'])
        finally:
            await engine.dispose()
    run_async(teardown())


def test_sensitive_case_judge_provider_policy():
    host = world_host()
    calls = []
    with pytest.raises(ValueError, match='judge_provider_not_allowed'):
        host.require_judge_provider('sensitive', ('local-approved',), 'external-unapproved')
        calls.append('external-unapproved')
    assert calls == []
    host.require_judge_provider('sensitive', ('local-approved',), 'local-approved')
    calls.append('local-approved')
    assert calls == ['local-approved']
    with pytest.raises(ValueError, match='judge_provider_not_allowed'):
        host.require_judge_provider('sensitive', (), 'local-approved')


def test_test_world_requires_explicit_host_and_readonly_retriever_forwarding():
    from agentogami.hosts.wiring import open_kernel, kernel_factory
    from agentogami.kernel.compose.composer import Composer
    from agentogami.kernel.compose.capabilities import CapabilityBuildContext
    assert '_test_world' in inspect.signature(open_kernel).parameters, '04.97 trusted world host port is missing'
    assert '_test_world' in inspect.signature(kernel_factory).parameters
    assert '_retrieval' in inspect.signature(Composer).parameters, '04.97 readonly Retriever forwarding is missing'
    assert '_retrieval' in inspect.signature(CapabilityBuildContext).parameters


@pytest.mark.postgres
@pytest.mark.parametrize('finish', ['complete', 'error', 'unsettled_error', 'unknown_op', 'admitted_op', 'cancel', 'restart', 'partial', 'drop_retry'])
def test_world_dropped_after_run(api_db, tmp_path, monkeypatch, owned_world_resources, finish):
    module = world_host()
    assert hasattr(module, 'TestWorldHost'), '04.97 durable test-world lifecycle is missing'
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    root = credential_root(tmp_path)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': []}))
    def staff(raw):
        raw['identity']['tokens'][0]['client_staff'] = True
    edit_yaml(root / 'deploy/dev.yaml', staff)
    settings = settings_for(api_db, tmp_path, root)
    client_files = load_client(root, 'dev')
    ref = SpecRef(client_id=settings.client_id, name=client_files.spec.name,
        version=client_files.spec.version, spec_hash=spec_hash(client_files.spec))
    scope = QualityScope(client_id=settings.client_id, tenant_id='t1', workspace_id=uuid4().hex, subject_id='u1')
    model = CensusTransport('anthropic',
        [Error(status=400)] if finish == 'unsettled_error' else [Text('Finished the case')])
    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async def authorize(conn, selected):
                current = await world.authority.current(scope.client_id, scope.tenant_id, scope.subject_id)
                if selected != scope or current is None or not current.client_staff:
                    raise GuardViolation('test world owner authority unavailable')
            store = QualityHostStore(host.engine, authorize=authorize)
            world = module.TestWorldHost(store, scope=scope, target_ref=ref)
            async with open_kernel(host, client_files, http_client=http, _test_world=world) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    response = await api.post('/api/sessions/world-cleanup/runs', headers=ALICE,
                        json={'input': 'Run the synthetic case', 'request_key': 'demo-world'})
                    assert response.status_code == 202, response.text
                    [lease] = await kernel.runtime._claim_for_worker('world-cleanup', 1)
                    if finish == 'partial':
                        payload = module.demo_fixture(scope)
                        raw = payload.model_dump(mode='json', by_alias=True)
                        raw['synthetic_rows']['orders'].append(dict(raw['synthetic_rows']['orders'][0]))
                        from agentogami.capabilities.quality.models import normalize_fixture
                        with pytest.raises(ValueError, match='world_provision_failed'):
                            await world.prepare_demo(lease, payload=normalize_fixture(raw))
                        assert await store.unfinished_worlds(scope) == ()
                    else:
                        record = await world.prepare_demo(lease)
                        async with world.resources.locked(record.resource_name) as conn:
                            assert await world.resources.exists(conn, record.resource_name)
                        if finish == 'unsettled_error':
                            # R2 (98-W review): a terminal run whose provider request died keeps an
                            # unsettled reservation; the ledger keeps that hold and the world is NOT retained.
                            from agentogami.kernel.gateway.errors import Fatal
                            with pytest.raises(Fatal, match='bad_request'):
                                await kernel.runtime.execute(lease)
                            async with host.units(lease.scope) as unit:
                                assert (await unit.runs.get(lease.run_id)).status.value in {'failed', 'cancelled'}
                                held = (await unit.session.execute(select(tables.reservations.c.status).where(
                                    tables.reservations.c.run_id == lease.run_id))).scalars().all()
                                assert held and 'settled' not in held, held
                            assert await world.close(record)
                            async with world.resources.locked(record.resource_name) as conn:
                                assert not await world.resources.exists(conn, record.resource_name)
                            assert await store.unfinished_worlds(scope) == ()
                            return
                        if finish in {'unknown_op', 'admitted_op'}:
                            # R2: an admitted or unknown operation on a terminal run is unresolved work.
                            await kernel.runtime.execute(lease)
                            status = finish.split('_')[0]
                            from datetime import datetime, timezone
                            host_now = datetime.now(timezone.utc)
                            async with host.engine.begin() as conn:
                                await conn.execute(tables.operations.insert().values(
                                    client_id=lease.client_id, tenant_id=lease.tenant_id, op_id='r2-' + finish,
                                    run_id=lease.run_id, tool_call_id='call-r2', tool='update_order_status',
                                    tool_version='1', effect='write_idempotent', args={}, preconditions={},
                                    description='r2', digest='d' * 64, status=status, generation=lease.generation,
                                    resource_key='woocommerce:r2:order:1', idempotency_key='r2-key', admitted_at=host_now))
                            dropped = []
                            drop = world.resources.drop
                            async def observe_drop(*args, **kwargs):
                                dropped.append(args[1])
                                return await drop(*args, **kwargs)
                            monkeypatch.setattr(world.resources, 'drop', observe_drop)
                            with pytest.raises(GuardViolation, match='unresolved operations'):
                                async with world._guard(record, mode='cleanup'):
                                    pytest.fail('an unresolved operation granted cleanup authority')
                            assert not await world.close(record) and dropped == []
                            [retained] = await store.unfinished_worlds(scope)
                            assert retained.phase == 'ready'
                            async with host.engine.begin() as conn:
                                await conn.execute(tables.operations.update().where(
                                    tables.operations.c.op_id == 'r2-' + finish).values(status='failed'))
                            assert await world.close(record)
                            async with world.resources.locked(record.resource_name) as conn:
                                assert not await world.resources.exists(conn, record.resource_name)
                            assert await store.unfinished_worlds(scope) == ()
                            return
                        if finish in {'complete', 'error', 'drop_retry'}:
                            if finish == 'error':
                                await _accounted_terminal(kernel, lease, monkeypatch, fail=True)
                                with pytest.raises(RuntimeError, match='synthetic post-accounting failure'):
                                    await kernel.runtime.execute(lease)
                                async with host.units(lease.scope) as unit:
                                    assert (await unit.runs.get(lease.run_id)).status.value == 'failed'
                            else:
                                await kernel.runtime.execute(lease)
                            if finish == 'drop_retry':
                                drop = world.resources.drop
                                async def uncertain_drop(connection, name):
                                    await drop(connection, name)
                                    raise ValueError('simulated drop transaction lost before commit')
                                monkeypatch.setattr(world.resources, 'drop', uncertain_drop)
                                assert not await world.close(record)
                                [pending] = await store.unfinished_worlds(scope)
                                assert pending.phase == 'cleanup_pending'
                                monkeypatch.setattr(world.resources, 'drop', drop)
                                assert await world.recover() == 1
                            else:
                                assert await world.close(record)
                        else:
                            # Start actual gateway work, then cancel and await
                            # the real worker's accounting/terminal transition.
                            import asyncio
                            reached = await _accounted_terminal(kernel, lease, monkeypatch)
                            worker = asyncio.create_task(kernel.runtime.execute(lease))
                            await asyncio.wait_for(reached.wait(), 3)
                            assert not await world.close(record), 'running worker must retain its world'
                            actor = (await authority.current(scope.client_id, scope.tenant_id, 'u1')).principal
                            await kernel.runtime.cancel(lease.run_id, actor)
                            with pytest.raises(asyncio.CancelledError):
                                await worker
                            async with host.units(lease.scope) as unit:
                                assert (await unit.runs.get(lease.run_id)).status.value == 'cancelled'
                            if finish == 'restart':
                                restarted = module.TestWorldHost(store, scope=scope, target_ref=ref)
                                await restarted.bind_host(host, client_files, authority=kernel.composer._authority,
                                    fence=world.fence, clock=kernel.clock)
                                assert await store.unfinished_worlds(scope) == ()
                            else:
                                assert await world.close(record)
                        async with world.resources.locked(record.resource_name) as conn:
                            assert not await world.resources.exists(conn, record.resource_name)
                        assert await store.unfinished_worlds(scope) == ()
    on_the_host(root, scenario())


def _world_client(tmp_path, *, writing=False, owner_staff=True):
    root = credential_root(tmp_path)
    def spec(raw):
        raw.update(tools={'modules': []})
        if writing:
            raw.update(profile='act', capabilities={'woocommerce': {'idempotency_window_s': 60.0}})
            raw['policy'] = {'approvals': {'update_order_status': {'reviewers': {'role': 'supervisor', 'not_requester': True}}}}
    edit_yaml(root / 'agent.yaml', spec)
    def deploy(raw):
        owner, reviewer = raw['identity']['tokens'][:2]
        owner['client_staff'] = owner_staff    # Issue #112: the test world belongs to the workspace's owner, staff or not
        if writing:
            owner['scopes'] = ['woocommerce.read', 'woocommerce.write']
            reviewer.update(roles=['supervisor'], client_staff=True)
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    return root


async def _accounted_terminal(kernel, lease, monkeypatch, *, fail=False):
    """Gate the first completion after real usage settles, before terminal COMMIT.

    Plain text bypasses _frontier. Allow _fail/_cancelled's subsequent _end to
    commit normally; the injected fault must not prevent the real terminal state.
    """
    import asyncio
    from sqlalchemy import select
    from agentogami.contracts import RunStatus
    from agentogami.kernel.state import tables
    reached = asyncio.Event()
    # The host facade delegates execution to the persisted run's Runtime.
    # Assigning _end on the facade would shadow __getattr__ without gating it.
    runtime = await kernel.runtime._for_run(lease.run_id, lease.scope)
    original = runtime._end
    armed = True
    async def hold(step, status, result, **kwargs):
        nonlocal armed
        if not armed or status is not RunStatus.COMPLETED:
            return await original(step, status, result, **kwargs)
        armed = False
        lease = step.lease
        async with kernel.host.units(lease.scope) as unit:
            assert (await unit.runs.get(lease.run_id)).status is RunStatus.RUNNING
            attempts = (await unit.session.execute(select(tables.reservations).where(
                tables.reservations.c.client_id == lease.client_id,
                tables.reservations.c.tenant_id == lease.tenant_id,
                tables.reservations.c.run_id == lease.run_id))).mappings().all()
            assert attempts and all(row['status'] == 'settled' and row['held'] == 0
                and row['actual'] is not None for row in attempts)
            held = (await unit.session.execute(select(tables.budget_scopes.c.held).where(
                tables.budget_scopes.c.client_id == lease.client_id,
                tables.budget_scopes.c.kind == 'root_run',
                tables.budget_scopes.c.key == lease.run_id))).scalars().all()
            assert held == [0]
        if fail:
            raise RuntimeError('synthetic post-accounting failure')
        reached.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(runtime, '_end', hold)
    return reached


def _world_parts(host, client, *, staff_only=True):
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    scope = QualityScope(client_id=host.settings.client_id, tenant_id='t1',
        workspace_id=uuid4().hex, subject_id='u1')
    ref = SpecRef(client_id=scope.client_id, name=client.spec.name,
        version=client.spec.version, spec_hash=spec_hash(client.spec))
    async def authorize(connection, selected):
        owner = await world.authority.current(scope.client_id, scope.tenant_id, scope.subject_id)
        if selected != scope or owner is None or (staff_only and not owner.client_staff):
            raise GuardViolation('test world owner authority unavailable')
    store = QualityHostStore(host.engine, authorize=authorize)
    world = world_host().TestWorldHost(store, scope=scope, target_ref=ref)
    return world, store


async def _world_identity(kernel, lease):
    from agentogami.contracts import RunIdentity
    async with kernel.host.units(lease.scope) as unit:
        run = await unit.runs.get(lease.run_id)
    return RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
        run_id=run.run_id, segment_id=lease.segment_id, root_run_id=run.root_run_id,
        parent_run_id=run.parent_run_id, policy_revision=run.policy_revision, generation=lease.generation)


@pytest.mark.postgres
@pytest.mark.parametrize('owner_staff', [True, False], ids=['staff-owner', 'customer-owner'])
def test_test_run_writes_only_to_test_world(api_db, tmp_path, monkeypatch, owned_world_resources, owner_staff):
    """Same target, actual model/dispatch/approval, real world effect; no live secret. Issue #112: with `customer-owner` this proves only
    that the test world BINDS for an owner who is not staff; the write here is still reviewed by staff (BOB), and it is not a
    customer's write path, which does not exist (a customer holds no woocommerce scope and approves no such card)."""
    from sqlalchemy import select
    from test_api import BOB
    from agentogami.adapters.secrets.sealed_pg import SealedSecretResolver
    from agentogami.hosts.kept_query_reads import KeptQueryReads
    from agentogami.kernel.state import tables
    from agentogami.testing.census.models import ToolCall
    root = _world_client(tmp_path, writing=True, owner_staff=owner_staff)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    model = CensusTransport('anthropic', [ToolCall('update_order_status', {'order_id': 1, 'status': 'cancelled'}),
        Text('The synthetic order is cancelled')])
    live_calls = []
    async def no_live_secret(*args, **kwargs):
        live_calls.append('secret')
        raise AssertionError('test world attempted live credential resolution')
    def no_live_reads(*args, **kwargs):
        live_calls.append('driver')
        raise AssertionError('test world constructed live kept-query reads')
    monkeypatch.setattr(SealedSecretResolver, 'resolve', no_live_secret)
    monkeypatch.setattr(KeptQueryReads, '__init__', no_live_reads)
    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with host.engine.begin() as connection:
                await connection.execute(text('DROP TABLE IF EXISTS live_world_orders'))
                await connection.execute(text('CREATE TABLE live_world_orders (id integer,status text)'))
                await connection.execute(text("INSERT INTO live_world_orders VALUES (1,'live-pending')"))
            world, store = _world_parts(host, client, staff_only=owner_staff)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                assert kernel.spec_ref == world.target_ref
                assert world.woocommerce._owner is not None, 'the world knows its owner, staff or not (Issue #112)'
                auth = await authenticator_for(kernel)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)), base_url='http://test') as api:
                    started = await api.post('/api/sessions/world-write/runs', headers=ALICE,
                        json={'input': 'Cancel my synthetic order1', 'request_key': 'world-write'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('world-write', 1)
                    record = await world.prepare_demo(lease)
                    with world.woocommerce._bind_verified_customer(await _world_identity(kernel, lease), 17):
                        await kernel.runtime.execute(lease)
                    # No effect before the real authenticated human choice.
                    async with world.resources.connection(record.resource_name) as connection:
                        assert await (await connection.execute(f'SELECT status FROM "{record.resource_name}".orders WHERE id=1')).fetchone() == ('pending',)
                    assert not await world.close(record), 'approval pause must retain world state'
                    [pending] = (await api.get('/api/approvals', headers=BOB)).json()
                    assert pending['tool'] == 'update_order_status'
                    approved = await api.post('/api/approvals/' + pending['approval_id'], headers=BOB,
                        json={'decision': 'approve', 'revision': pending['revision']})
                    assert approved.status_code == 200, approved.text
                    [resumed] = await kernel.runtime._claim_for_worker('world-write-resumed', 1)
                    assert resumed.run_id == lease.run_id and resumed.generation > lease.generation
                    attached = await world.prepare_demo(resumed)
                    assert attached == record, 'new live lease reattaches frozen world without rebuilding'
                    with world.woocommerce._bind_verified_customer(await _world_identity(kernel, resumed), 17):
                        await kernel.runtime.execute(resumed)
                    async with world.resources.connection(record.resource_name) as connection:
                        assert await (await connection.execute(f'SELECT id,status FROM "{record.resource_name}".orders ORDER BY id')).fetchall() == [(1,'cancelled'),(2,'pending')]
                        assert await (await connection.execute(f'SELECT count(*) FROM "{record.resource_name}"._agentogami_effects')).fetchone() == (1,)
                    async with host.engine.connect() as connection:
                        assert (await connection.execute(text('SELECT status FROM live_world_orders WHERE id=1'))).scalar_one() == 'live-pending'
                        operation = (await connection.execute(select(tables.operations).where(
                            tables.operations.c.client_id == settings.client_id,
                            tables.operations.c.run_id == resumed.run_id))).mappings().one()
                        approval = (await connection.execute(select(tables.approvals).where(
                            tables.approvals.c.approval_id == pending['approval_id']))).mappings().one()
                        assert operation['status'] == 'succeeded' and operation['approval_id'] == pending['approval_id']
                        assert approval['status'] == 'consumed' and approval['digest'] == operation['digest']
                    assert live_calls == []
                    assert await world.close(record)
                    assert await store.unfinished_worlds(world.scope) == ()
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_test_world_store_transaction_holds_run_and_policy_until_commit(api_db, tmp_path, monkeypatch, owned_world_resources):
    """A real cancellation/publication cannot acknowledge through world mutation."""
    import asyncio
    from agentogami.contracts import PolicySpec
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.revisions import record_revision
    root, model = _world_client(tmp_path), CensusTransport('anthropic', [Text('Accounted response')])
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, store = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                owner = (await world.authority.current(world.scope.client_id, 't1', 'u1')).principal
                run_id = await kernel.runtime._start_authenticated(owner, 'world-locks', 'Check the world locks', 'world-locks')
                [lease] = await kernel.runtime._claim_for_worker('world-locks', 1)
                record = await world.prepare_demo(lease)
                reached = await _accounted_terminal(kernel, lease, monkeypatch)
                worker = asyncio.create_task(kernel.runtime.execute(lease))
                await asyncio.wait_for(reached.wait(), 3)
                pids = []
                original = store._authorize
                async def observe_connection(connection, selected):
                    await original(connection, selected)
                    pids.append((await connection.execute(text('SELECT pg_backend_pid()'))).scalar_one())
                store._authorize = observe_connection
                async def revoke():
                    async with host.units(scope_of(owner)) as unit:
                        await record_revision(unit, owner.client_id, PolicySpec(roles={'no_world': []}),
                            author='test-world-revoke', effective_at=kernel.clock())
                async with world._guard(record, mode='live', generation=lease.generation, worker=lease.worker_id):
                    assert pids
                    cancelled = asyncio.create_task(kernel.runtime.cancel(run_id, owner))
                    revoked = asyncio.create_task(revoke())
                    try:
                        async with host.engine.connect() as connection:
                            for _ in range(150):
                                cached = (await connection.execute(text('SELECT count(*) FROM pg_stat_activity '
                                    'WHERE :pid=ANY(pg_blocking_pids(pid))'), {'pid': pids[-1]})).scalar_one()
                                # pg_stat_activity caches the backend list in
                                # this observer transaction; a newly opened
                                # writer may be absent. pg_locks is live.
                                blocked = (await connection.execute(text('SELECT count(DISTINCT pid) FROM pg_locks '
                                    'WHERE :pid=ANY(pg_blocking_pids(pid))'), {'pid': pids[-1]})).scalar_one()
                                if blocked >= 2:
                                    break
                                await asyncio.sleep(.01)
                            print('World transaction blocker counts: cached activity=', cached, 'live locks=', blocked)
                            assert blocked >= 2, 'both cancellation and policy publication must wait on this quality transaction'
                        assert not cancelled.done() and not revoked.done()
                    finally:
                        # Context exit performs95's final callback and COMMIT;
                        # only then may either real writer acknowledge.
                        pass
                await cancelled
                await revoked
                with pytest.raises(asyncio.CancelledError):
                    await worker
                with pytest.raises(GuardViolation, match='target lease expired'):
                    await world.prepare_demo(lease)
                assert await world.close(record), 'settled cancelled run can now clean up under server authority'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_test_world_cancelled_creator_drains_late_ddl_before_owned_cleanup(api_db, tmp_path, monkeypatch, owned_world_resources):
    import asyncio
    root = _world_client(tmp_path)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    model = CensusTransport('anthropic', [])
    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, store = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                actor = (await world.authority.current(world.scope.client_id, 't1', 'u1')).principal
                await kernel.runtime._start_authenticated(actor, 'world-create-cancel', 'Prepare synthetic case', 'world-create-cancel')
                [lease] = await kernel.runtime._claim_for_worker('world-create-cancel', 1)
                created, release, twice = asyncio.Event(), asyncio.Event(), asyncio.Event()
                names, count = [], [0]
                original = world.resources.create
                async def late_create(connection, name, snapshot):
                    await original(connection, name, snapshot)
                    names.append(name)
                    created.set()
                    while not release.is_set():
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            count[0] += 1
                            if count[0] == 2:
                                twice.set()
                    if count[0]:
                        raise asyncio.CancelledError
                monkeypatch.setattr(world.resources, 'create', late_create)
                preparing = asyncio.create_task(world.prepare_demo(lease))
                await asyncio.wait_for(created.wait(), 3)
                preparing.cancel()
                # Wait for the first cancel to be observed before sending the
                # second; avoid depending on scheduling/sleep timing.
                for _ in range(150):
                    if count[0]:
                        break
                    await asyncio.sleep(.01)
                assert count[0] == 1
                preparing.cancel()
                await asyncio.wait_for(twice.wait(), 3)
                assert not preparing.done(), 'late resource I/O still owns its transaction'
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await preparing
                assert names and await store.unfinished_worlds(world.scope) == ()
                for name in names:
                    async with world.resources.locked(name) as connection:
                        assert not await world.resources.exists(connection, name)
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_world_fresh_host_reattaches_genuine_lease_and_can_read_then_write(api_db, tmp_path):
    """A new engine/host has no old process password; approval resumes the same world."""
    from test_api import BOB
    from agentogami.adapters.sql import NamedQuery
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.testing.census.models import ToolCall
    root = _world_client(tmp_path, writing=True)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    created = []
    async def scenario():
        model = CensusTransport('anthropic', [ToolCall('update_order_status', {'order_id': 1, 'status': 'cancelled'})])
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, store = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                auth = await authenticator_for(kernel)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)), base_url='http://test') as api:
                    started = await api.post('/api/sessions/world-reattach/runs', headers=ALICE,
                        json={'input': 'Cancel synthetic order1', 'request_key': 'world-reattach'})
                    assert started.status_code == 202, started.text
                    [old_lease] = await kernel.runtime._claim_for_worker('old-world-host', 1)
                    record = await world.prepare_demo(old_lease)
                    created.append(record)
                    scope, target = world.scope, world.target_ref
                    with world.woocommerce._bind_verified_customer(await _world_identity(kernel, old_lease), 17):
                        await kernel.runtime.execute(old_lease)
                    [pending] = (await api.get('/api/approvals', headers=BOB)).json()
                    assert not await world.close(record)
        # Actual bootstrap exit disposed the first engine. No old host/resources
        # or fabricated lease is passed to the second host.
        model = CensusTransport('anthropic', [Text('The synthetic order is cancelled')])
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as fresh:
            async def authorize(connection, selected):
                owner = await restarted.authority.current(scope.client_id, scope.tenant_id, scope.subject_id)
                if selected != scope or owner is None or not owner.client_staff:
                    raise GuardViolation('test world owner authority unavailable')
            store = QualityHostStore(fresh.engine, authorize=authorize)
            restarted = world_host().TestWorldHost(store, scope=scope, target_ref=target)
            async with open_kernel(fresh, client, http_client=http, _test_world=restarted) as kernel:
                assert restarted.resources._passwords == {}
                auth = await authenticator_for(kernel)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)), base_url='http://test') as api:
                    answer = await api.post('/api/approvals/' + pending['approval_id'], headers=BOB,
                        json={'decision': 'approve', 'revision': pending['revision']})
                    assert answer.status_code == 200, answer.text
                    [lease] = await kernel.runtime._claim_for_worker('fresh-world-host', 1)
                    assert lease.run_id == old_lease.run_id and lease.generation > old_lease.generation
                    assert await restarted.prepare_demo(lease) == record
                    with pytest.raises(GuardViolation, match='target lease expired'):
                        await restarted.prepare_demo(old_lease)
                    query = NamedQuery('world_status', 'SELECT tenant_id,status FROM demo.orders WHERE id=%(order_id)s',
                        {'order_id': int}, True, 'tenant_id', 2, 5000)
                    async with restarted.resources.locked(record.resource_name):
                        result = await restarted.resources.read(record.resource_name, query, {'order_id': 1}, 't1',
                            source_schema='demo', tables={'orders'})
                    assert result.ok and result.rows == ({'tenant_id': 't1', 'status': 'pending'},)
                    with restarted.woocommerce._bind_verified_customer(await _world_identity(kernel, lease), 17):
                        await kernel.runtime.execute(lease)
                    async with restarted.resources.connection(record.resource_name) as connection:
                        assert await (await connection.execute(f'SELECT id,status FROM "{record.resource_name}".orders ORDER BY id')).fetchall() == [(1, 'cancelled'), (2, 'pending')]
                        assert await (await connection.execute(f'SELECT count(*) FROM "{record.resource_name}"._agentogami_effects')).fetchone() == (1,)
                    assert await restarted.close(record)
                    assert await store.unfinished_worlds(scope) == ()
    try:
        on_the_host(root, scenario())
    finally:
        # Test-only teardown after bootstrap and its worker loop have stopped.
        # Preserve the actual created record; never select resources by prefix.
        # Assertions above, including production close(), remain mandatory.
        from agentogami.adapters.test_world.postgres import ScratchPostgres
        from agentogami.testing.db import run_async
        async def teardown():
            engine = api_db.engine()
            try:
                resources = ScratchPostgres(engine)
                for item in created:
                    async with resources.locked(item.resource_name) as connection:
                        await resources.drop(connection, item.resource_name)
            finally:
                await engine.dispose()
        run_async(teardown())


@pytest.mark.postgres
def test_world_actual_recovery_binding_observes_lost_reply_without_another_send(api_db, tmp_path, monkeypatch):
    """Committed effect, lost reply, unacknowledged operation, real recovery binding."""
    from datetime import timedelta
    from sqlalchemy import select
    from test_api import BOB, Clock
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.dispatch.capability import KernelToolCapability
    from agentogami.kernel.state import tables
    from agentogami.testing.census.models import ToolCall
    root = _world_client(tmp_path, writing=True)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    clock = Clock()
    model = CensusTransport('anthropic', [ToolCall('update_order_status', {'order_id': 1, 'status': 'cancelled'})])
    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, store = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, clock=clock, _test_world=world) as kernel:
                auth = await authenticator_for(kernel)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)), base_url='http://test') as api:
                    response = await api.post('/api/sessions/world-observe/runs', headers=ALICE,
                        json={'input': 'Cancel synthetic order1', 'request_key': 'world-observe'})
                    assert response.status_code == 202, response.text
                    [lease] = await kernel.runtime._claim_for_worker('world-before-approval', 1)
                    record = await world.prepare_demo(lease)
                    with world.woocommerce._bind_verified_customer(await _world_identity(kernel, lease), 17):
                        await kernel.runtime.execute(lease)
                    [pending] = (await api.get('/api/approvals', headers=BOB)).json()
                    answer = await api.post('/api/approvals/' + pending['approval_id'], headers=BOB,
                        json={'decision': 'approve', 'revision': pending['revision']})
                    assert answer.status_code == 200, answer.text
                    [lease] = await kernel.runtime._claim_for_worker('world-before-crash', 1)
                    await world.prepare_demo(lease)
                    sends, observations = [], []
                    write, observe = world.resources.write_status, world.resources.observe_status
                    invoke = KernelToolCapability._invoke_attempt
                    async def lost_reply(*args, **kwargs):
                        sends.append(args[0])
                        return await write(*args, **dict(kwargs, lose_response=True))
                    async def observe_reply(*args, **kwargs):
                        observations.append(args[0])
                        return await observe(*args, **kwargs)
                    async def lose_checkpoint(self, *args, **kwargs):
                        result = await invoke(self, *args, **kwargs)
                        raise StateUnavailable(commit_unknown=True)
                    with monkeypatch.context() as patch:
                        patch.setattr(world.resources, 'write_status', lost_reply)
                        patch.setattr(KernelToolCapability, '_invoke_attempt', lose_checkpoint)
                        with world.woocommerce._bind_verified_customer(await _world_identity(kernel, lease), 17):
                            with pytest.raises(StateUnavailable):
                                await kernel.runtime.execute(lease)
                    async with host.engine.connect() as connection:
                        operation = (await connection.execute(select(tables.operations).where(
                            tables.operations.c.client_id == settings.client_id, tables.operations.c.run_id == lease.run_id))).mappings().one()
                    assert operation['status'] == 'admitted' and len(sends) == 1
                    # The ordinary recovery CAS invalidates the genuine old lease,
                    # ends its segment and supplies the new recovery generation.
                    clock.now += timedelta(seconds=settings.lease_s + 1)
                    assert (await kernel.runtime.recover(lease.run_id)).value == 'interrupted'
                    async with host.units(lease.scope) as unit:
                        run = await unit.runs.get(lease.run_id)
                    assert run.generation > lease.generation and run.lease_owner is None and run.lease_expires_at is None
                    identity = kernel.recovery.deps(run, lease.segment_id).identity
                    async def no_send(*args, **kwargs):
                        pytest.fail('recovered observation attempted SEND')
                    monkeypatch.setattr(world.resources, 'write_status', no_send)
                    monkeypatch.setattr(world.resources, 'observe_status', observe_reply)
                    with world.woocommerce._bind_verified_customer(identity, 17):
                        assert await kernel.recovery.reconcile_admitted(lease.run_id) == ()
                    assert observations == [record.resource_name] and len(sends) == 1
                    async with world.resources.connection(record.resource_name) as connection:
                        assert await (await connection.execute(f'SELECT id,status FROM "{record.resource_name}".orders ORDER BY id')).fetchall() == [(1, 'cancelled'), (2, 'pending')]
                        assert await (await connection.execute(f'SELECT count(*) FROM "{record.resource_name}"._agentogami_effects')).fetchone() == (1,)
                    async with host.engine.connect() as connection:
                        settled = (await connection.execute(select(tables.operations).where(tables.operations.c.op_id == operation['op_id']))).mappings().one()
                        assert settled['status'] == 'succeeded'
                    assert not await world.close(record), 'interrupted run is retained until actual terminal accounting'
                    actor = (await auth.current(world.scope.client_id, 't1', 'u1')).principal
                    await kernel.runtime.cancel(lease.run_id, actor)
                    assert await world.close(record)
                    assert await store.unfinished_worlds(world.scope) == ()
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_world_actual_build_context_receives_only_retrieval_facade(api_db, tmp_path, monkeypatch):
    from datetime import date
    from agentogami.kernel.compose.capabilities import CapabilityBuildContext
    seen = []
    initialize = CapabilityBuildContext.__init__
    def capture(self, *args, **kwargs):
        initialize(self, *args, **kwargs)
        if self._retrieval is not None:
            seen.append(self._retrieval)
    monkeypatch.setattr(CapabilityBuildContext, '__init__', capture)
    root = _world_client(tmp_path)
    def retrieval_spec(raw):
        raw['capabilities'] = {'retrieval': {'index': 'manuals'}}
        raw['models']['embedding'] = {'model': 'world-embedding:embed-test', 'max_output_tokens': 1}
    def retrieval_deploy(raw):
        # Existing test_embedding_role.embedding_composition fixture pattern:
        # declared OpenAI wire/prices and the already synthetic key resolver.
        raw['providers']['world-embedding'] = {'wire': 'openai', 'base_url': 'https://embedding.test/v1',
            'api_key': {'secret': 'assist-minimal/dev/anthropic'}, 'models': {'embed-test': {
                'window': 8192, 'max_output': 1, 'prices': {'currency': 'USD', 'input': 2_000_000,
                    'output': 0, 'cache_read': 0, 'cache_write': 0},
                'price_source': 'synthetic embedding fixture', 'price_date': date(2026, 10, 14)}}}
        raw['capabilities'] = {'retrieval': {'indexes': {'manuals': {
            'scheme': 'https', 'host': 'retrieval.test', 'credential': {'secret': 'world/retrieval-unused'}}}}}
    edit_yaml(root / 'agent.yaml', retrieval_spec)
    edit_yaml(root / 'deploy/dev.yaml', retrieval_deploy)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    async def scenario():
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, _ = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world):
                assert seen, 'inspect the actual object forwarded during ordinary composition'
                for port in seen:
                    assert port is not world and not isinstance(port, world_host().TestWorldHost)
                    # `library` is the card hook production's port has too (the world's own pinned copy, read for a run's
                    # identity); it is no host or lifecycle selector, and the world's catalog reader stays private. `pinned` is the
                    # same kind of hook (the agent's pinned documents from the world's own copy, for a run's identity)
                    assert {name for name in dir(port) if not name.startswith('_')} == {'for_index', 'library', 'pinned'}
                    assert not hasattr(port, '__dict__')
                    for name in ('host', 'engine', 'store', 'scope', 'owner', 'client', 'resources',
                            'authority', 'prepare', 'prepare_demo', 'close', 'recover', 'bind_host', 'knowledge_access',
                            'library_catalog'):
                        assert not hasattr(port, name), name
                    with pytest.raises(GuardViolation, match='knowledge index undeclared'):
                        port.for_index('not-declared', embedder=object())
    on_the_host(root, scenario())


async def _locks_free(host, lease):
    """Whether another transaction could take, now, the run's row and the client's policy lock (exclusively, as a publication does)."""
    from sqlalchemy.exc import DBAPIError
    from agentogami.kernel.policy.revisions import lock_name
    from agentogami.kernel.state.advisory import advisory_key
    async with host.engine.connect() as connection:
        policy = (await connection.execute(text('SELECT pg_try_advisory_xact_lock(CAST(:key AS bigint))'),
            {'key': advisory_key(lock_name(lease.client_id))})).scalar_one()
        try:
            await connection.execute(select(tables.runs.c.run_id).where(tables.runs.c.run_id == lease.run_id).with_for_update(nowait=True))
        except DBAPIError:
            return False
        return policy


@pytest.mark.postgres
def test_a_world_is_filled_holding_no_lock_of_the_client_and_a_run_cancelled_meanwhile_gets_none(api_db, tmp_path, monkeypatch,
        owned_world_resources):
    """The tables and the client's sample were written while the run, policy and quality locks were held: the larger the sample, the longer
    everything else of the client waited. They are written first now, and committed only under those locks."""
    root, model = _world_client(tmp_path), CensusTransport('anthropic', [])
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, store = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                owner = (await world.authority.current(world.scope.client_id, 't1', 'u1')).principal
                create, free, names, cancel = world.resources.create, [], [], []

                async def creating(connection, name, snapshot):
                    await create(connection, name, snapshot)
                    names.append(name)
                    free.append(await _locks_free(host, lease))
                    for run_id in cancel:
                        await kernel.runtime.cancel(run_id, owner)
                monkeypatch.setattr(world.resources, 'create', creating)
                await kernel.runtime._start_authenticated(owner, 'world-fill', 'Prepare the case', 'world-fill')
                [lease] = await kernel.runtime._claim_for_worker('world-fill', 1)
                record = await world.prepare_demo(lease)
                assert free == [True] and record.phase == 'ready'

                # the attack: the person cancels while the world is being written; nothing of it is committed
                cancel.append(await kernel.runtime._start_authenticated(owner, 'world-fill-2', 'Prepare the case', 'world-fill-2'))
                [lease] = await kernel.runtime._claim_for_worker('world-fill', 1)
                with pytest.raises(GuardViolation, match='target lease expired'):
                    await world.prepare_demo(lease)
                assert await store.unfinished_worlds(world.scope) == (record,)
                async with world.resources.locked(names[-1]) as connection:
                    assert not await world.resources.exists(connection, names[-1])
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('cancelled', [False, True], ids=['read', 'cancelled-during-the-read'])
def test_a_read_of_the_world_holds_no_lock_of_the_client_and_gives_no_result_once_its_run_is_cancelled(api_db, tmp_path, monkeypatch,
        owned_world_resources, cancelled):
    """A query or a knowledge search of a self-test (with its embedding request over the network) ran while the run, policy and quality
    locks were held. It runs between two proofs of the same authority now. A write still keeps them to its end."""
    from contextlib import asynccontextmanager
    from agentogami.testing.census.models import ToolCall
    root = _world_client(tmp_path, writing=True)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    model = CensusTransport('anthropic', [ToolCall('search_products', {'query': 'shoe'}), Text('None found')])
    seen = []

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, _ = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                owner = (await world.authority.current(world.scope.client_id, 't1', 'u1')).principal
                access = world.access

                @asynccontextmanager
                async def reading(action):
                    async with access(action):
                        seen.append(('kept', await _locks_free(host, lease)))
                    try:
                        async with access(action, reading=True) as found:
                            seen.append(('reading', await _locks_free(host, lease)))
                            if cancelled:
                                # as another host of the deployment records it: no word of it reaches this process's task
                                async with host.engine.begin() as connection:
                                    await connection.execute(tables.runs.update().where(
                                        tables.runs.c.run_id == lease.run_id).values(cancel_requested=True))
                            yield found
                        seen.append('given')
                    except GuardViolation as refused:
                        seen.append(str(refused))
                        raise
                monkeypatch.setattr(world, 'access', reading)
                await kernel.runtime._start_authenticated(owner, 'world-read', 'Which shoes are there?', 'world-read')
                [lease] = await kernel.runtime._claim_for_worker('world-read', 1)
                await world.prepare_demo(lease)
                import asyncio
                from contextlib import suppress
                with suppress(asyncio.CancelledError):
                    await kernel.runtime.execute(lease)
                assert seen[:2] == [('kept', False), ('reading', True)], seen
                assert len(seen) == 3 and (seen[2] == 'given') is not cancelled, seen
    on_the_host(root, scenario())

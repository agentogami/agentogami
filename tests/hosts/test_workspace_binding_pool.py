"""F05.10: binding waits must never exhaust the pool needed by their holders."""
import asyncio
import json
from contextlib import AsyncExitStack

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from test_api import api_client, api_db, no_network, on_the_host
from wiring_harness import settings_for
from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts import bootstrap as bootstrap_module
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.advisory import advisory_key
from agentogami.kernel.state.namespace_schemas import configure_test_namespaces


@pytest.mark.postgres
@pytest.mark.parametrize('capacity', [1, 2])
def test_f0510_binding_holders_progress_with_finite_pool_and_cross_host_waiter(api_db, tmp_path, monkeypatch, capacity):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    made = []

    def finite_engine(url, **_pool_sizing):
        # Preserve real schema configuration. Both pools are finite with no overflow;
        # the separate observer never takes a connection from either host pool.
        # Production sizes the operational pool from the claim limit (H1-06, `pool_for`) and passes it here; this
        # test pins its own finite sizes instead, so that sizing is ignored on purpose.
        pool_size = 2 if len(made) % 2 else capacity  # Each host's lock pool also allows two independent holders.
        engine = create_async_engine(url, pool_size=pool_size, max_overflow=0, pool_timeout=0.5,
            pool_pre_ping=True, isolation_level='READ COMMITTED')
        engine = configure_test_namespaces(engine, url)
        made.append(engine)
        return engine

    monkeypatch.setattr(bootstrap_module, 'make_engine', finite_engine)
    actor = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        kind=PrincipalKind.USER, scopes=frozenset({'workspace.build'}))

    async def scenario():
        observer = api_db.engine()
        try:
            async with bootstrap_module.bootstrap(settings) as host, bootstrap_module.bootstrap(settings) as other:
                entered = asyncio.Event()
                async def contender():
                    async with binding_guard(other.units, actor, 'finite-workspace-0'):
                        entered.set()
                async def waiting(task):
                    key = advisory_key('workspace-binding:' + json.dumps(
                        [actor.client_id, actor.tenant_id, 'finite-workspace-0'], separators=(',', ':'))) % (1 << 64)
                    async with observer.connect() as connection:
                        while not task.done():
                            if await connection.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_locks '
                                "WHERE locktype='advisory' AND NOT granted AND classid=:high AND objid=:low)"),
                                    {'high': key >> 32, 'low': key & 0xffffffff}):
                                return True
                    return False

                async with AsyncExitStack() as holders:
                    # Two unrelated workspace holders expose the same cycle even if
                    # contenders were changed to try-lock/release on the shared pool.
                    for number in range(2):
                        await holders.enter_async_context(binding_guard(host.units, actor, f'finite-workspace-{number}'))
                    pending = asyncio.create_task(contender())
                    try:
                        assert await asyncio.wait_for(waiting(pending), 10), 'positive cross-host PG lock waiter required'
                        assert not entered.is_set()
                        async def nested():
                            async with host.units(scope_of(actor)) as uow:
                                return await uow.session.scalar(text('SELECT 1'))
                        assert await asyncio.gather(nested(), nested()) == [1, 1]
                    finally:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                    assert not entered.is_set(), 'cancelled waiter must never enter'
                    pending = asyncio.create_task(contender())
                    try:
                        assert await asyncio.wait_for(waiting(pending), 10)
                        assert not entered.is_set()
                    except BaseException:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                        raise
                await asyncio.wait_for(pending, 10)
                assert entered.is_set(), 'same key must become available after holder release'
                assert all(engine.pool.checkedout() == 0 for engine in made)
            assert all(engine.pool.checkedin() == 0 for engine in made), 'host shutdown must dispose both pools'
        finally:
            await observer.dispose()

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('failure', ['lock-factory', 'store', 'body', 'cancel', 'none'])
def test_f0510_binding_pool_owned_by_bootstrap_on_every_exit(api_db, tmp_path, monkeypatch, failure):
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    make = bootstrap_module.make_engine
    engines, disposed = [], []
    def tracked(url, **pool_sizing):
        from test_bootstrap import RecordingEngine
        original = make(url, **pool_sizing)
        engine = RecordingEngine(original.sync_engine)
        engine.events = disposed
        engines.append(engine)
        return engine
    monkeypatch.setattr(bootstrap_module, 'make_engine', tracked)
    factories = 0
    def factory(engine):
        nonlocal factories
        factories += 1
        if failure == 'lock-factory' and factories == 2:
            raise RuntimeError('lock factory failed')
        return SqlUnitOfWorkFactory(engine)
    monkeypatch.setattr(bootstrap_module, 'SqlUnitOfWorkFactory', factory)
    if failure == 'store':
        def broken_store(*args, **kwargs):
            raise RuntimeError('store failed')
        monkeypatch.setattr(bootstrap_module, 'FilesystemArtifactStore', broken_store)

    async def scenario():
        async with bootstrap_module.bootstrap(settings) as host:
            assert len(engines) == 2, 'one operational pool and one private lock-only pool per host'
            assert host.units._binding_units.sessionmaker.kw['bind'] is engines[1]
            assert engines[0].url == engines[1].url
            assert engines[0].pool is not engines[1].pool
            if failure == 'body':
                raise RuntimeError('body failed')
            if failure == 'cancel':
                raise asyncio.CancelledError
    if failure == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            on_the_host(root, scenario())
    elif failure == 'none':
        on_the_host(root, scenario())
    else:
        with pytest.raises(RuntimeError, match='failed'):
            on_the_host(root, scenario())
    built = 1 if failure == 'store' else 2  # The store fails before the lock-only pool is constructed.
    assert len(engines) == built
    assert disposed == ['engine.dispose'] * built
    assert all(engine.pool.checkedout() == engine.pool.checkedin() == 0 for engine in engines)

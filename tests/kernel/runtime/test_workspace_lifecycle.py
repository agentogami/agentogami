"""D263/D272 publication primitives against the canonical forward migrations."""
import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update

from agentogami.contracts import GuardViolation, Principal, PrincipalKind, Scope, StateUnavailable
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import run_async


def _workspace(**changes):
    return WorkspaceAttribution(workspace_id='ws_' + uuid4().hex[:12], client_id='d272-client',
        tenant_id='tenant', subject_id='owner', kind='user').model_copy(update=changes)


@pytest.mark.postgres
def test_d272_lifecycle_registration_is_exact_and_missing_origin_is_refused(pg_schema):
    table = getattr(tables, 'workspace_lifecycle', None)
    assert table is not None, 'workspace lifecycle has no durable ownership/publication root'
    from agentogami.kernel.runtime.workspace_lifecycle import register_workspace, require_publication

    async def scenario():
        engine = pg_schema.engine()
        units = SqlUnitOfWorkFactory(engine)
        workspace = _workspace()
        scope = Scope(client_id=workspace.client_id, tenant_id=workspace.tenant_id)
        try:
            await upgrade(engine, contract=True)
            async with units(scope) as uow:
                with pytest.raises(GuardViolation, match='unavailable'):
                    await require_publication(uow, [workspace])
            async with units(scope) as uow:
                await register_workspace(uow, workspace)
            async with units(scope) as uow:
                await register_workspace(uow, workspace)
                await require_publication(uow, [workspace])
                await require_publication(uow, [workspace])
            with pytest.raises(GuardViolation, match='owner'):
                async with units(scope) as uow:
                    await register_workspace(uow, workspace.model_copy(update={'subject_id': 'foreign'}))
            with pytest.raises(GuardViolation, match='owner'):
                async with units(scope) as uow:
                    await require_publication(uow, [workspace.model_copy(update={'subject_id': 'foreign'})])
            for field in ('client_id', 'tenant_id'):
                with pytest.raises(GuardViolation, match='scope'):
                    async with units(scope) as uow:
                        await register_workspace(uow, workspace.model_copy(update={field: 'foreign'}))
            with pytest.raises(GuardViolation, match='human'):
                async with units(scope) as uow:
                    await register_workspace(uow, _workspace(kind='service'))
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
def test_d272_service_binding_cannot_grant_human_retirement_permit(pg_schema):
    from agentogami.kernel.runtime import workspace_lifecycle as lifecycle

    async def scenario():
        engine = pg_schema.engine()
        units = SqlUnitOfWorkFactory(engine)
        units._binding_units = SqlUnitOfWorkFactory(engine)
        workspace = _workspace()
        scope = Scope(client_id=workspace.client_id, tenant_id=workspace.tenant_id)
        actor = Principal(client_id=workspace.client_id, tenant_id=workspace.tenant_id,
            subject_id=workspace.subject_id, kind=PrincipalKind.SERVICE, scopes=frozenset())
        try:
            await upgrade(engine, contract=True)
            async with units(scope) as uow:
                await lifecycle.register_workspace(uow, workspace)
            with pytest.raises(GuardViolation, match='binding'):
                async with binding_guard(units, actor, workspace.workspace_id) as decision:
                    await lifecycle.lock_retirement(decision, workspace)
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
def test_d272_unknown_lifecycle_contract_refuses_publication(pg_schema):
    from agentogami.kernel.runtime import workspace_lifecycle as lifecycle

    async def scenario():
        engine = pg_schema.engine()
        units = SqlUnitOfWorkFactory(engine)
        workspace = _workspace()
        scope = Scope(client_id=workspace.client_id, tenant_id=workspace.tenant_id)
        try:
            await upgrade(engine, contract=True)
            async with units(scope) as uow:
                await lifecycle.register_workspace(uow, workspace)
            async with engine.begin() as conn:
                await conn.execute(update(tables.workspace_lifecycle).where(
                    tables.workspace_lifecycle.c.workspace_id == workspace.workspace_id).values(contract_version=2))
            with pytest.raises(GuardViolation, match='contract'):
                async with units(scope) as uow:
                    await lifecycle.require_publication(uow, [workspace])
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('outcome', ['rollback', 'lost_ack'])
def test_d272_preparation_recovery_follows_resolved_binding_transaction(pg_schema, tmp_path, monkeypatch, outcome):
    from brain.ext.workspace import WorkspaceError, WorkspaceStore
    from agentogami.kernel.runtime import workspace_lifecycle as lifecycle

    async def scenario():
        store = WorkspaceStore(tmp_path / 'workspaces')
        owner = dict(client_id='d272-client', tenant_id='tenant', subject_id='owner')
        workspace = _workspace(workspace_id=store.create('owner', principal=tuple(owner.values())))
        actor = Principal(**owner, kind=PrincipalKind.USER, scopes=frozenset())
        scope = Scope(client_id=workspace.client_id, tenant_id=workspace.tenant_id)
        engine = pg_schema.engine()
        units = SqlUnitOfWorkFactory(engine)
        units._binding_units = SqlUnitOfWorkFactory(engine)
        manifest = lifecycle.ErasureManifest(workspace=workspace, coverage_digest='a' * 64,
            custodians=('workspace',), members=())
        nonce = uuid4().hex
        try:
            await upgrade(engine, contract=True)
            async with units(scope) as uow:
                await lifecycle.register_workspace(uow, workspace)
            expected = StateUnavailable if outcome == 'lost_ack' else RuntimeError
            with pytest.raises(expected) as failure:
                async with binding_guard(units, actor, workspace.workspace_id) as decision:
                    permit = await lifecycle.lock_retirement(decision, workspace)
                    store._prepare_retirement(workspace.workspace_id, principal=owner, retirement_id=nonce)
                    await lifecycle.publish_retirement(permit, retirement_id=nonce, manifest=manifest)
                    if outcome == 'rollback':
                        raise RuntimeError('synthetic refusal before COMMIT')
                    original = decision.session.commit
                    async def lost_ack():
                        await original()  # Real COMMIT lands; only its acknowledgement is lost.
                        raise OSError('synthetic lost COMMIT acknowledgement')
                    monkeypatch.setattr(decision.session, 'commit', lost_ack)
            if outcome == 'lost_ack':
                assert failure.value.commit_unknown
            marker = store.root / '.platform/workspace-ids' / workspace.workspace_id / 'preparing.json'
            assert marker.exists(), 'a local database exception must never clear preparation'
            with pytest.raises(WorkspaceError, match='prepar'):
                store.write_resource(workspace.workspace_id, 'resources/late.txt', 'refused')
            # Explicit recovery is allowed only after reacquiring the SAME
            # canonical transaction lock and observing its resolved outcome.
            async with binding_guard(units, actor, workspace.workspace_id) as recovered:
                row = (await recovered.session.execute(select(tables.workspace_lifecycle).where(
                    tables.workspace_lifecycle.c.client_id == workspace.client_id,
                    tables.workspace_lifecycle.c.tenant_id == workspace.tenant_id,
                    tables.workspace_lifecycle.c.workspace_id == workspace.workspace_id))).mappings().one()
                if outcome == 'rollback':
                    assert row['state'] == 'active' and row['manifest'] is None
                    store._clear_retirement_preparation(workspace.workspace_id, principal=owner, retirement_id=nonce)
                else:
                    assert row['state'] == 'retiring' and row['retirement_id'] == nonce
                    assert row['manifest'] == manifest.model_dump(mode='json')
                    store._promote_retirement_preparation(workspace.workspace_id, principal=owner, retirement_id=nonce)
            if outcome == 'rollback':
                store.write_resource(workspace.workspace_id, 'resources/recovered.txt', 'allowed')
            else:
                with pytest.raises(WorkspaceError, match='retiring'):
                    store.write_resource(workspace.workspace_id, 'resources/recovered.txt', 'refused')
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
def test_d272_failed_partial_publication_cannot_expand_held_lock_set(pg_schema):
    from agentogami.kernel.runtime import workspace_lifecycle as lifecycle

    async def scenario():
        engine = pg_schema.engine()
        units = SqlUnitOfWorkFactory(engine)
        first = _workspace(workspace_id='ws_' + 'b' * 12)
        missing = _workspace(workspace_id='ws_' + 'f' * 12)
        earlier = _workspace(workspace_id='ws_' + 'a' * 12)
        scope = Scope(client_id=first.client_id, tenant_id=first.tenant_id)
        try:
            await upgrade(engine, contract=True)
            for workspace in (first, earlier):
                async with units(scope) as uow:
                    await lifecycle.register_workspace(uow, workspace)
            async with units(scope) as uow:
                with pytest.raises(GuardViolation, match='unavailable'):
                    await lifecycle.require_publication(uow, [missing, first])
                # The first KEY SHARE is retained even when a later row is
                # absent. Catching that refusal cannot reopen lock acquisition.
                with pytest.raises(GuardViolation, match='expanded'):
                    await lifecycle.require_publication(uow, [earlier])
        finally:
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
def test_d272_retirement_wins_over_late_business_writer_without_reverse_lock(pg_schema):
    from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
    lock = getattr(lifecycle, 'lock_retirement', None)
    publish = getattr(lifecycle, 'publish_retirement', None)
    assert callable(lock) and callable(publish), 'lifecycle has no same-UOW retirement publication'

    async def scenario():
        workspace = _workspace()
        actor = Principal(client_id=workspace.client_id, tenant_id=workspace.tenant_id,
            subject_id=workspace.subject_id, kind=PrincipalKind.USER, scopes=frozenset())
        scope = Scope(client_id=workspace.client_id, tenant_id=workspace.tenant_id)
        engine, observer = pg_schema.engine(), pg_schema.engine()
        units = SqlUnitOfWorkFactory(engine)
        units._binding_units = SqlUnitOfWorkFactory(engine)
        pending = None
        try:
            await upgrade(engine, contract=True)
            async with engine.begin() as conn:
                await conn.execute(text('CREATE TABLE IF NOT EXISTS d272_payloads '
                    '(workspace_id text PRIMARY KEY, payload text NOT NULL)'))
                await conn.execute(text('INSERT INTO d272_payloads VALUES (:wid,:payload)'),
                    {'wid': workspace.workspace_id, 'payload': 'before retirement'})
            async with units(scope) as uow:
                await lifecycle.register_workspace(uow, workspace)
            pid = asyncio.get_running_loop().create_future()

            async def late_writer():
                async with units(scope) as uow:
                    # This owned synthetic row represents an existing business
                    # lock. A deletion that takes it after lifecycle would hang.
                    await uow.session.execute(text('UPDATE d272_payloads SET payload=:payload WHERE workspace_id=:wid'),
                        {'wid': workspace.workspace_id, 'payload': 'late forbidden payload'})
                    pid.set_result(await uow.session.scalar(text('SELECT pg_backend_pid()')))
                    async def final_guard():
                        await lifecycle.require_publication(uow, [workspace])
                    uow.before_commit(final_guard)

            async def waiting(backend):
                async with observer.connect() as conn:
                    while pending is not None and not pending.done():
                        if await conn.scalar(text('SELECT cardinality(pg_blocking_pids(:pid)) > 0'),
                            {'pid': backend}):
                            return
                raise AssertionError('late publisher did not wait at lifecycle')

            manifest = lifecycle.ErasureManifest(workspace=workspace, coverage_digest='a' * 64,
                custodians=('workspace',), members=())
            nonce = uuid4().hex
            async with binding_guard(units, actor, workspace.workspace_id) as decision:
                permit = await lock(decision, workspace)
                pending = asyncio.create_task(late_writer())
                backend = await asyncio.wait_for(pid, 10)
                await asyncio.wait_for(waiting(backend), 10)
                assert await decision.session.scalar(text('SELECT payload FROM d272_payloads WHERE workspace_id=:wid'),
                    {'wid': workspace.workspace_id}) == 'before retirement'
                await publish(permit, retirement_id=nonce, manifest=manifest)
            with pytest.raises(GuardViolation, match='retiring'):
                await asyncio.wait_for(pending, 10)
            async with observer.connect() as conn:
                assert await conn.scalar(text('SELECT payload FROM d272_payloads WHERE workspace_id=:wid'),
                    {'wid': workspace.workspace_id}) == 'before retirement'
            async with binding_guard(units, actor, workspace.workspace_id) as decision:
                permit = await lock(decision, workspace)
                await publish(permit, retirement_id=nonce, manifest=manifest)
                with pytest.raises(GuardViolation, match='identity'):
                    await publish(permit, retirement_id=uuid4().hex, manifest=manifest)
            with pytest.raises(GuardViolation, match='retiring'):
                async with units(scope) as uow:
                    await lifecycle.register_workspace(uow, workspace)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await engine.dispose()
            await observer.dispose()

    run_async(scenario())

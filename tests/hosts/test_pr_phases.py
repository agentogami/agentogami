"""04.54 private phase SQL: no remote request is authorized by these tests."""
import importlib.util
import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from agentogami.testing.db import run_async

# Every per-test schema `phase_schema` made in this session, read by the guard at the end of this file.
_PER_TEST_SCHEMAS: list[str] = []


@pytest.fixture
def phase_schema(pg_schema):
    """A schema of its own for one test. The journal's tables are made by hand here (`create_all`), so they must not be left in
    the session's `pg_schema`: a later test that migrates that schema runs 0021, which creates `pr_phases`, and finds it there
    (`DuplicateTable`, seen in the full suite when a shard ran this file before `test_template_v2` and `test_workspace_lifecycle`).
    The schema, and the namespace schema beside it, are dropped when the test ends."""
    from agentogami.testing.db import isolated_schema
    with isolated_schema(pg_schema.url) as schema:
        _PER_TEST_SCHEMAS.append(schema.name)
        yield schema


@asynccontextmanager
async def phase_store(phase_schema):
    from sqlalchemy.schema import CreateSchema
    from agentogami.hosts.pr_phases import PrPhases, phases
    from agentogami.contracts import Scope
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    engine = phase_schema.engine()
    try:
        async with engine.begin() as conn:
            await conn.execute(CreateSchema(phase_schema.name + '_cap_exec', if_not_exists=True))
            await conn.run_sync(phases.metadata.create_all)
        yield PrPhases(), SqlUnitOfWorkFactory(engine), Scope(client_id='client', tenant_id=uuid4().hex)
    finally:
        await engine.dispose()


@pytest.mark.postgres
@pytest.mark.parametrize('field', ['request', 'receipt'])
def test_pr_phase_preserves_json_boolean_number_distinction(phase_schema, field):
    async def check():
        from agentogami.contracts import GuardViolation
        async with phase_store(phase_schema) as (store, units, scope):
            async with units(scope) as uow:
                await store.claim(uow, 'op', 'digest', 'pr', {'value': False})
                if field == 'receipt':
                    await store.finish(uow, 'op', 'digest', 'pr', {'value': False})
            with pytest.raises(GuardViolation):
                async with units(scope) as uow:
                    method = store.claim if field == 'request' else store.finish
                    await method(uow, 'op', 'digest', 'pr', {'value': 0})
    run_async(check())


@pytest.mark.postgres
def test_pr_phase_records_one_immutable_receipt_and_keeps_next_step_unsent(phase_schema):
    async def check():
        async with phase_store(phase_schema) as (store, units, scope):
            async with units(scope) as uow:
                assert await store.claim(uow, 'op', 'digest', 'branch', {'ref': 'brain/task/op'})
            finish = getattr(store, 'finish', None)
            assert finish is not None, 'PR recovery needs a durable exact branch receipt before creating the PR'
            async with units(scope) as uow:
                await finish(uow, 'op', 'digest', 'branch', {'sha': 'b'*40})
            async with units(scope) as uow:
                assert await store.read(uow, 'op', 'digest', 'branch') == ('finished', {'sha': 'b'*40})
                assert await store.read(uow, 'op', 'digest', 'pr') is None
            from agentogami.contracts import GuardViolation
            with pytest.raises(GuardViolation, match='different terminal'):
                async with units(scope) as uow:
                    await finish(uow, 'op', 'digest', 'branch', {'sha': 'c'*40})
    run_async(check())


@pytest.mark.postgres
def test_pr_phase_concurrent_claim_and_tenant_isolation(phase_schema):
    async def check():
        async with phase_store(phase_schema) as (store, units, scope):
            async def claim():
                async with units(scope) as uow:
                    return await store.claim(uow, 'op', 'digest', 'pr', {'head': 'brain/task/op'})
            assert sorted(await asyncio.gather(claim(), claim())) == [False, True]
            async with units(scope.model_copy(update={'tenant_id': 'other'})) as uow:
                assert await store.read(uow, 'op', 'digest', 'pr') is None
    run_async(check())


@pytest.mark.postgres
@pytest.mark.parametrize('changed', ['digest', 'request'])
def test_pr_phase_rejects_plan_rebinding_after_restart(phase_schema, changed):
    async def check():
        async with phase_store(phase_schema) as (store, units, scope):
            async with units(scope) as uow:
                await store.claim(uow, 'op', 'digest', 'branch', {'ref': 'brain/task/op'})
            from agentogami.contracts import GuardViolation
            with pytest.raises(GuardViolation, match='immutable approved plan'):
                async with units(scope) as uow:
                    await store.claim(uow, 'op', 'other' if changed == 'digest' else 'digest', 'branch',
                        {'ref': 'brain/task/other' if changed == 'request' else 'brain/task/op'})
    run_async(check())


@pytest.mark.postgres
def test_pr_phase_claim_is_durable_and_never_grants_a_second_send(phase_schema):
    async def check():
        assert importlib.util.find_spec('agentogami.hosts.pr_phases'), 'PR needs durable pre-send phases'
        from agentogami.hosts.pr_phases import PrPhases, phases
        from agentogami.contracts import Scope
        from agentogami.kernel.state import SqlUnitOfWorkFactory
        engine = phase_schema.engine()
        try:
            async with engine.begin() as conn:
                from sqlalchemy.schema import CreateSchema
                await conn.execute(CreateSchema(phase_schema.name + '_cap_exec', if_not_exists=True))
                await conn.run_sync(phases.metadata.create_all)
            units = SqlUnitOfWorkFactory(engine)
            scope = Scope(client_id='client', tenant_id=uuid4().hex)
            store = PrPhases()
            async with units(scope) as uow:
                assert await store.claim(uow, 'op', 'digest', 'branch', {'ref': 'brain/task/op'})
            async with units(scope) as uow:
                assert not await PrPhases().claim(uow, 'op', 'digest', 'branch', {'ref': 'brain/task/op'})
                assert await store.read(uow, 'op', 'digest', 'branch') == ('begun', None)
        finally:
            await engine.dispose()
    run_async(check())


@pytest.mark.postgres
def test_the_phase_schemas_are_dropped_with_their_companions(pg_schema):
    """Runs last in this file. Each per-test schema the `phase_schema` fixture made, and its `_cap_exec` companion, is gone once
    its test has ended. This test also makes one schema through the same `phase_store` path and checks it after the drop, so the
    check holds when the test runs alone. The session schema is not checked for `pr_phases`: a migration legitimately creates it there."""
    from agentogami.testing.db import isolated_schema
    made = []
    with isolated_schema(pg_schema.url) as schema:
        async def build():
            async with phase_store(schema):
                pass
        run_async(build())
        made.append(schema.name)
    names = [part for name in (*_PER_TEST_SCHEMAS, *made) for part in (name, name + '_cap_exec')]

    async def left_behind():
        from sqlalchemy import text
        engine = pg_schema.engine()
        try:
            async with engine.connect() as conn:
                rows = await conn.execute(text('SELECT nspname FROM pg_namespace WHERE nspname = ANY(:names)'), {'names': names})
                return sorted(rows.scalars())
        finally:
            await engine.dispose()
    assert run_async(left_behind()) == [], 'a per-test schema or its _cap_exec companion was left in the database'

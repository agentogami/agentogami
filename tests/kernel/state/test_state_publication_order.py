"""D272 fixed publication phase; private hooks, actual SQL and no fake fence."""
from uuid import uuid4

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, Text, text
from sqlalchemy.orm import registry

from agentogami.contracts import GuardViolation, Scope
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_d272_eventless_write_flushes_business_before_final_publication(pg_schema):
    async def scenario():
        engine = pg_schema.engine()
        units = SqlUnitOfWorkFactory(engine)
        seen = []
        mapper = registry()
        table = Table('d272_pending_' + uuid4().hex[:8], MetaData(),
            Column('id', Integer, primary_key=True), Column('payload', Text, nullable=False))
        class Pending:
            pass
        mapper.map_imperatively(Pending, table)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(table.create)
            with pytest.raises(GuardViolation, match='synthetic publication refusal'):
                async with units(Scope(client_id='client', tenant_id='tenant')) as uow:
                    register = getattr(uow, '_set_publication_guard', None)
                    assert callable(register), 'UOW has no final publication guard for eventless writes'
                    pending = Pending()
                    pending.id, pending.payload = 1, 'must roll back'
                    uow.session.add(pending)
                    async def guard():
                        assert not uow.session.new, 'business flush happened after publication barrier'
                        # Core text does not implicitly autoflush the ORM write.
                        assert await uow.session.scalar(text('SELECT payload FROM ' + table.name)) == 'must roll back'
                        seen.append('guard')
                        raise GuardViolation('synthetic publication refusal')
                    register(guard)
            async with engine.connect() as conn:
                assert await conn.scalar(text('SELECT count(*) FROM ' + table.name)) == 0
            assert seen == ['guard']
        finally:
            mapper.dispose()
            await engine.dispose()

    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('phase', ['guard', 'events'])
def test_d272_final_callbacks_cannot_defer_new_business_write_until_commit(pg_schema, phase):
    async def scenario():
        engine = pg_schema.engine()
        mapper = registry()
        table = Table('d272_late_' + uuid4().hex[:8], MetaData(),
            Column('id', Integer, primary_key=True), Column('payload', Text, nullable=False))
        class Pending:
            pass
        mapper.map_imperatively(Pending, table)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(table.create)
            with pytest.raises(RuntimeError, match='business write after publication'):
                async with SqlUnitOfWorkFactory(engine)(Scope(client_id='client', tenant_id='tenant')) as uow:
                    async def callback():
                        pending = Pending()
                        pending.id, pending.payload = 1, 'late ORM flush would acquire a business lock'
                        uow.session.add(pending)
                    register = uow._set_publication_guard if phase == 'guard' else uow._set_event_flush
                    register(callback)
            async with engine.connect() as conn:
                assert await conn.scalar(text('SELECT count(*) FROM ' + table.name)) == 0
        finally:
            mapper.dispose()
            await engine.dispose()
    run_async(scenario())

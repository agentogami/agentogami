"""D272 session publishers retain every affected run's immutable custody."""
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update

from agentogami.contracts import GuardViolation
from agentogami.kernel.state import tables
from runtime_harness import Clock, Ports, make_runtime, principal
from test_workspace_origin import origin_db, register, workspace


@pytest.mark.postgres
def test_d272_unbound_supersede_cannot_publish_for_retired_attributed_run(origin_db):
    binding = workspace()
    session = 'brain:' + binding.workspace_id
    async def scenario(engine):
        await register(engine, binding)
        clock = Clock()
        runtime = make_runtime(engine, Ports(), clock=clock)
        old_id = await runtime._start_authenticated(principal(), session,
            'owned admission', uuid4().hex, _workspace=binding)
        [lease] = await runtime.claim('d272-superseded', 1)
        assert lease.run_id == old_id
        clock.advance(31)
        await runtime.recover(old_id)
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"),
                {'w': binding.workspace_id})
            before = dict((await conn.execute(text('SELECT * FROM runs WHERE run_id=:r'), {'r': old_id})).mappings().one())
            events = await conn.scalar(text('SELECT count(*) FROM outbox_events WHERE session_id=:s'), {'s': session})
        with pytest.raises(GuardViolation, match='retiring'):
            await runtime._start_authenticated(principal(), session, 'late unbound payload', uuid4().hex, supersede=True)
        async with engine.connect() as conn:
            assert dict((await conn.execute(text('SELECT * FROM runs WHERE run_id=:r'), {'r': old_id})).mappings().one()) == before
            assert await conn.scalar(text('SELECT count(*) FROM runs WHERE session_id=:s'), {'s': session}) == 1
            assert await conn.scalar(text('SELECT count(*) FROM outbox_events WHERE session_id=:s'), {'s': session}) == events
    origin_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['active', 'retired', 'legacy_null', 'malformed', 'ambiguous'])
def test_d272_session_end_verifies_provenance_before_tombstone_and_event(origin_db, case):
    binding = workspace()
    session = 'brain:' + binding.workspace_id
    async def scenario(engine):
        await register(engine, binding)
        runtime = make_runtime(engine, Ports())
        first = await runtime._start_authenticated(principal(), session,
            'session payload', uuid4().hex, _workspace=binding)
        if case == 'ambiguous':
            async with engine.begin() as conn:
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == first).values(status='completed'))
            second = await runtime._start_authenticated(principal(), session,
                'second payload', uuid4().hex, _workspace=binding)
        async with engine.begin() as conn:
            if case in ('retired', 'legacy_null'):
                await conn.execute(text("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w"),
                    {'w': binding.workspace_id})
            if case == 'legacy_null':
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == first)
                    .values(workspace_id=None, workspace_owner_subject_id=None))
            if case in ('malformed', 'ambiguous'):
                events = tables.outbox_events
                predicate = (events.c.run_id == (second if case == 'ambiguous' else first)) & (events.c.type == 'run.admitted')
                payload = dict((await conn.execute(select(events.c.payload).where(predicate))).scalar_one())
                payload['workspace'] = None if case == 'ambiguous' else {'broken': True}
                await conn.execute(update(events).where(predicate).values(payload=payload))
            before = [dict(row) for row in (await conn.execute(select(tables.session_grants))).mappings()]
            count = await conn.scalar(text('SELECT count(*) FROM outbox_events WHERE session_id=:s'), {'s': session})
        if case == 'active':
            await runtime._end_session(principal(), session)
            await runtime._end_session(principal(), session)
        else:
            with pytest.raises(GuardViolation, match='retiring|malformed|ambiguous'):
                await runtime._end_session(principal(), session)
        async with engine.connect() as conn:
            after = [dict(row) for row in (await conn.execute(select(tables.session_grants))).mappings()]
            if case != 'active':
                assert after == before
            assert await conn.scalar(text('SELECT count(*) FROM outbox_events WHERE session_id=:s'), {'s': session}) == count + (1 if case == 'active' else 0)
    origin_db.run(scenario)

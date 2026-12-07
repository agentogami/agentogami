"""D263/D272: a retirement decision cannot outlive its binding-lock backend."""
import asyncio
import json
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory
from agentogami.kernel.state.advisory import advisory_key
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize('commit', [True, False])
def test_d272_binding_decision_and_lock_share_commit_or_rollback(pg_schema, commit):
    actor = Principal(client_id='d272-client', tenant_id='tenant', subject_id='owner',
        kind=PrincipalKind.USER, scopes=frozenset())
    workspace_id = 'ws_' + uuid4().hex[:12]

    async def scenario():
        engine = pg_schema.engine()
        observer = pg_schema.engine()
        units = SqlUnitOfWorkFactory(engine)
        units._binding_units = SqlUnitOfWorkFactory(engine)
        try:
            async with observer.begin() as connection:
                await connection.execute(text('CREATE TABLE IF NOT EXISTS d272_decisions '
                    '(workspace_id text PRIMARY KEY, retirement_id text NOT NULL)'))
            entered = asyncio.Event()
            observed = []

            async def successor():
                async with binding_guard(units, actor, workspace_id) as successor_uow:
                    entered.set()
                    observed.append(await successor_uow.session.scalar(text(
                        'SELECT retirement_id FROM d272_decisions WHERE workspace_id=:wid'),
                        {'wid': workspace_id}))

            async def waiting(task):
                key = advisory_key('workspace-binding:' + json.dumps(
                    [actor.client_id, actor.tenant_id, workspace_id], separators=(',', ':'))) % (1 << 64)
                async with observer.connect() as connection:
                    while not task.done():
                        found = await connection.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_locks '
                            "WHERE locktype='advisory' AND NOT granted AND classid=:hi AND objid=:lo)"),
                            {'hi': key >> 32, 'lo': key & 0xffffffff})
                        if found:
                            return
                raise AssertionError('successor did not wait for the real binding lock')

            pending = None
            try:
                async with binding_guard(units, actor, workspace_id) as decision:
                    assert isinstance(decision, SqlUnitOfWork), 'binding guard hides its decision-owning transaction'
                    key = advisory_key('workspace-binding:' + json.dumps(
                        [actor.client_id, actor.tenant_id, workspace_id], separators=(',', ':'))) % (1 << 64)
                    assert await decision.session.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_locks '
                        "WHERE locktype='advisory' AND granted AND pid=pg_backend_pid() "
                        'AND classid=:hi AND objid=:lo)'),
                        {'hi': key >> 32, 'lo': key & 0xffffffff}), 'decision backend does not own canonical lock'
                    await decision.session.execute(text('INSERT INTO d272_decisions VALUES (:wid,:nonce)'),
                        {'wid': workspace_id, 'nonce': 'opaque-retirement'})
                    pending = asyncio.create_task(successor())
                    await asyncio.wait_for(waiting(pending), 10)
                    assert not entered.is_set()

                    async def before_commit():
                        # The lock remains held through actual UOW hooks, not merely
                        # until the caller's body finishes.
                        assert not entered.is_set()
                        await asyncio.wait_for(waiting(pending), 10)
                    decision.before_commit(before_commit)
                    if not commit:
                        raise RuntimeError('synthetic decision refusal')
            except RuntimeError as error:
                assert not commit and str(error) == 'synthetic decision refusal'
            finally:
                if pending is not None:
                    try:
                        await asyncio.wait_for(pending, 10)
                    finally:
                        if not pending.done():
                            pending.cancel()
                            await asyncio.gather(pending, return_exceptions=True)
            assert observed == ['opaque-retirement' if commit else None]
        finally:
            await engine.dispose()
            await observer.dispose()

    run_async(scenario())

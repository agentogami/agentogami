"""W2 canonical 0041: the evaluation journal accepts confirmation-trial slots (retry 0-5); forward-only, atomic, nothing rewritten.

Pins what the database itself guarantees: from the 0040 head the check of 0031 (`retry IN (0,1)`) becomes `retry` 0 to 5 under the
same name, an existing row is untouched, out-of-range values are still refused, the unique slot key still holds each trial's
attempt once, and a failure inside the revision leaves the old check and the 0040 stamp. Plants: edit 0031 instead of adding a
revision (the head test fails), drop the check without adding the new one (6 and -1 are accepted), or add it in a second
revision step (the rollback leaves no check at all).
"""
from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.namespace_schemas import namespace_translation
from agentogami.testing.db import run_async

CHECK = 'evaluation_attempt_states_retry_check'


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True], ids=['upgrade', 'rollback-retry'])
def test_the_journal_check_accepts_three_trials_and_rerun_and_refuses_out_of_range(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision('0041')
    assert scripts.get_heads() == ['0066'] and revision.down_revision == '0040', 'one head: a new revision on the old head'
    assert revision.module.migration_kind == 'expand' and not hasattr(revision.module, 'downgrade')

    async def scenario():
        engine = fresh_schema.engine()
        physical = namespace_translation(fresh_schema.url)['cap_quality']

        def upgrade(connection, version):
            config = migrate.alembic_config()
            config.attributes['connection'] = connection
            command.upgrade(config, version)

        def after_drop(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith('ALTER TABLE') and 'DROP CONSTRAINT ' + CHECK in statement:
                connection.exec_driver_sql('SELECT 1/0')   # a real error after the drop, inside the revision's transaction

        async def check(conn):
            return (await conn.execute(text("SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c JOIN pg_namespace n "
                "ON n.oid = c.connamespace WHERE n.nspname = :s AND c.conname = :c"), {'s': physical, 'c': CHECK})).scalars().all()

        async def version(conn):
            return (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one()

        state = (f"INSERT INTO {physical}.evaluation_attempt_states (client_id,tenant_id,attempt_id,op_id,workspace_id,"
                 "evaluation_id,case_index,role,retry,phase,run_id) VALUES ('c1','t1',{a},'op1','w1','ev1',0,'case',{r},'started',{n})")
        reservation = (f'INSERT INTO {physical}.evaluation_attempts (client_id,tenant_id,attempt_id,op_id,workspace_id,'
                       "evaluation_id,job_sha256,job_revision,claim,claim_sha256,session_id,request_key,phase) "
                       "VALUES ('c1','t1',{a},'op1','w1','ev1','j',0,'{{}}'::jsonb,'s',{a},{a},'pending')")
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, '0040')
            async with engine.begin() as conn:
                assert await check(conn) == ['CHECK ((retry = ANY (ARRAY[0, 1])))']
                await conn.execute(text(f'INSERT INTO {physical}.workspaces (client_id,tenant_id,workspace_id,'
                    "owner_subject_id,revision,state) VALUES ('c1','t1','w1','u1',0,'active')"))
                await conn.execute(text(f'INSERT INTO {physical}.evaluation_jobs (client_id,tenant_id,op_id,workspace_id,'
                    "evaluation_id,idempotency_key,digest,claim,claim_sha256,revision,phase) VALUES "
                    "('c1','t1','op1','w1','ev1','k1','d','{}'::jsonb,'s',0,'running')"))
                for number in range(9):
                    await conn.execute(text(reservation.format(a=f"'a{number}'")))
                await conn.execute(text(state.format(a="'a0'", r=0, n="'r0'")))
                await conn.execute(text(state.format(a="'a1'", r=1, n="'r1'")))
                before = (await conn.execute(text(f'SELECT * FROM {physical}.evaluation_attempt_states ORDER BY attempt_id'))).all()
            if fail:
                event.listen(engine.sync_engine, 'after_cursor_execute', after_drop)
                try:
                    with pytest.raises(Exception, match='division by zero'):
                        await migrate.upgrade(engine)   # 0041 is an expand step: the routine path applies it
                finally:
                    event.remove(engine.sync_engine, 'after_cursor_execute', after_drop)
                async with engine.connect() as conn:
                    assert await version(conn) == '0040'
                    assert await check(conn) == ['CHECK ((retry = ANY (ARRAY[0, 1])))'], 'a failed revision keeps the old check'
            await migrate.upgrade(engine)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert await version(conn) == '0066'
                assert await check(conn) == ['CHECK (((retry >= 0) AND (retry <= 5)))']
                after = (await conn.execute(text(f'SELECT * FROM {physical}.evaluation_attempt_states ORDER BY attempt_id'))).all()
                assert after == before, 'no stored row is read, moved or rewritten'

            async def refuses(sql):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(text(sql))
                except IntegrityError:
                    return True
                return False
            for retry in (2, 3, 4, 5):   # trials 2 and 3, each attempt and its rerun
                async with engine.begin() as conn:
                    await conn.execute(text(state.format(a=f"'a{retry}'", r=retry, n=f"'r{retry}'")))
            assert await refuses(state.format(a="'a6'", r=6, n="'r6'")), 'a fourth trial is refused'
            assert await refuses(state.format(a="'a7'", r=-1, n="'r7'")), 'a negative retry is refused'
            assert await refuses(state.format(a="'a8'", r=4, n="'r8'")), 'one row per (case, role, retry) slot'
        finally:
            await engine.dispose()
    run_async(scenario())

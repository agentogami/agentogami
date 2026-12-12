"""D272 canonical 0030: digest-only request keys; empty erased-run receipts and write intents.

The definition (b272-0030, sealed R2/D263/D272): every stored key becomes the domain-separated SHA-256
of its exact UTF-8, in bounded batches through a temporary column, with collision and malformed-key
refusal, then the same-named primary key over the same column tuple. Fingerprints, run pointers and
times are untouched. A raw key that already looks like a digest, or that equals another row's digest,
is hashed like any other. The failure precaution is 0028/0029's: a real database error after the
actual DDL, inside the revision's transaction, then a retry and a reopen.
"""
from datetime import datetime, timedelta, timezone
import hashlib

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import event, insert, select, text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate, request_keys, tables
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.testing.db import run_async

SCOPE = ('client_id', 'tenant_id', 'subject_id')
# More rows than one backfill batch, so keyset paging crosses batch boundaries.
BULK = 1203


def test_request_key_digest_is_frozen_domain_separated_and_never_trusts_a_digest_shape():
    assert request_key_digest('k-1') == 'f10db3a59f812291b17119a993a0c58e46cc5b90fcaa8110bd0daf4eb77d4e68'
    assert request_key_digest('é') == '42b9b1d6154d051d4809ad750f4b2510b7bf899f65e59b43a84c16d6fb378a48'
    # Exact UTF-8: canonically equivalent text is another key, never normalized.
    assert request_key_digest('é') != request_key_digest('é')
    assert request_key_digest('k-1') != hashlib.sha256(b'k-1').hexdigest(), 'domain separated'
    digest = request_key_digest('k-1')
    assert request_key_digest(digest) != digest, 'a 64-hex input is hashed, never assumed hashed'
    assert request_key_digest('f' * 64) != 'f' * 64
    for value in (None, b'k-1', 1):
        with pytest.raises(TypeError):
            request_key_digest(value)
    with pytest.raises(UnicodeEncodeError):
        request_key_digest('\ud800')


def _upgrade_to(connection, version):
    config = migrate.alembic_config()
    config.attributes['connection'] = connection
    command.upgrade(config, version)


def _legacy_rows():
    """Release-N rows (raw keys) chosen to break an in-place PK UPDATE and any digest-shape shortcut."""
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    alias = request_key_digest('k1')  # a raw key equal to another row's converted key
    rows = [
        dict(client_id='c1', tenant_id='t1', subject_id='u1', request_key='k1', fingerprint='1' * 64, run_id='run-plain'),
        dict(client_id='c1', tenant_id='t1', subject_id='u1', request_key=alias, fingerprint='2' * 64, run_id='run-alias'),
        dict(client_id='c1', tenant_id='t1', subject_id='u1', request_key='f' * 64, fingerprint='3' * 64, run_id='run-hexlike'),
        dict(client_id='c1', tenant_id='t1', subject_id='u2', request_key='k1', fingerprint='4' * 64, run_id='run-subject'),
        dict(client_id='c2', tenant_id='t1', subject_id='u1', request_key='k1', fingerprint='5' * 64, run_id='run-client'),
        dict(client_id='c1', tenant_id='t2', subject_id='u1', request_key='k1', fingerprint='6' * 64, run_id='run-tenant'),
        dict(client_id='c1', tenant_id='t1', subject_id='u1', request_key='question:run-x é', fingerprint='7' * 64, run_id='run-text'),
    ]
    rows += [dict(client_id='c3', tenant_id='t1', subject_id='u1', request_key=f'bulk-{index:05d}',
                  fingerprint=f'{index:064x}', run_id=f'run-bulk-{index}') for index in range(BULK)]
    for index, row in enumerate(rows):
        row['created_at'] = at + timedelta(seconds=index)
    return rows


async def _rows(conn):
    return {row['run_id']: dict(row) for row in (await conn.execute(text('SELECT * FROM run_requests'))).mappings()}


async def _catalog(conn):
    columns = dict((await conn.execute(text(
        "SELECT column_name, data_type || ':' || is_nullable FROM information_schema.columns "
        "WHERE table_schema=current_schema() AND table_name='run_requests'"))).all())
    constraints = dict((await conn.execute(text(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = to_regclass('run_requests')"))).all())
    return columns, constraints


async def _new_tables(conn):
    return {name: (await conn.execute(text('SELECT to_regclass(:n)'), {'n': name})).scalar_one() is not None
            for name in ('erased_runs', 'artifact_write_intents')}


async def _expand_stops_before_0030(engine):
    """The routine (expand) path never runs the 0030 contract step."""
    await migrate.upgrade(engine)
    async with engine.connect() as conn:
        return await _version(conn) == '0029' and await _new_tables(conn) == {
            'erased_runs': False, 'artifact_write_intents': False}


async def _version(conn):
    return (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one()


@pytest.mark.postgres
@pytest.mark.parametrize('fail', [False, True], ids=['upgrade', 'rollback-retry'])
def test_d272_0030_converts_keys_to_digests_atomically_and_retries(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert scripts.get_heads() == ['0072'], 'canonical 0031, 0032 and 0033 follow contract 0030 (0030 is no longer the head)'
    revision = scripts.get_revision('0030')
    assert revision.down_revision == '0029' and revision.module.migration_kind == 'contract'
    assert not hasattr(revision.module, 'downgrade')
    legacy = _legacy_rows()

    def post_pk_failure(connection, cursor, statement, parameters, context, executemany):
        if 'ADD CONSTRAINT pk_run_requests PRIMARY KEY' in statement:
            # Real database error after the backfill, the key replacement and the new PK, in the
            # revision's own transaction. No shipped revision or product source is planted.
            connection.exec_driver_sql('SELECT 1/0')

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(_upgrade_to, '0029')
            async with engine.begin() as conn:
                await conn.execute(insert(tables.run_requests), legacy)
                before = await _rows(conn)
                catalog = await _catalog(conn)
                assert await _new_tables(conn) == {'erased_runs': False, 'artifact_write_intents': False}
            assert catalog[1] == {'pk_run_requests': 'PRIMARY KEY (client_id, tenant_id, subject_id, request_key)'}
            if fail:
                event.listen(engine.sync_engine, 'after_cursor_execute', post_pk_failure)
                try:
                    with pytest.raises(Exception, match='division by zero'):
                        await migrate.upgrade(engine, contract=True)
                finally:
                    event.remove(engine.sync_engine, 'after_cursor_execute', post_pk_failure)
                async with engine.connect() as conn:
                    assert await _version(conn) == '0029'
                    assert await _rows(conn) == before, 'a failed revision keeps every raw key and row'
                    assert await _catalog(conn) == catalog, 'no temporary column or PK change survives'
                    assert await _new_tables(conn) == {'erased_runs': False, 'artifact_write_intents': False}
            assert await _expand_stops_before_0030(engine)
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)  # reopen: Alembic's no-op, never a second conversion
            async with engine.connect() as conn:
                assert await _version(conn) == '0072'
                after = await _rows(conn)
                assert await _catalog(conn) == catalog, 'same column name, text type and PK tuple/name'
                assert await _new_tables(conn) == {'erased_runs': True, 'artifact_write_intents': True}
                assert (await conn.execute(text('SELECT count(*) FROM erased_runs'))).scalar_one() == 0
                assert (await conn.execute(text('SELECT count(*) FROM artifact_write_intents'))).scalar_one() == 0
            assert set(after) == set(before)
            for run_id, row in before.items():
                converted = after[run_id]
                assert converted['request_key'] == request_key_digest(row['request_key']), run_id
                assert {k: v for k, v in converted.items() if k != 'request_key'} == \
                    {k: v for k, v in row.items() if k != 'request_key'}, 'fingerprint, run and time unchanged'
            raw = {row['request_key'] for row in legacy}
            stored = {row['request_key'] for row in after.values()}
            assert raw.isdisjoint(stored - {request_key_digest('k1')}), 'no raw key remains'
            # The aliasing raw key (= digest of 'k1') and the plain 'k1' still name different runs.
            alias, plain = after['run-alias']['request_key'], after['run-plain']['request_key']
            assert plain == request_key_digest('k1') and alias == request_key_digest(request_key_digest('k1'))
            async with engine.connect() as conn:
                def lookup(scope, raw_key):
                    return conn.execute(select(tables.run_requests.c.run_id).where(
                        *(getattr(tables.run_requests.c, name) == value for name, value in zip(SCOPE, scope)),
                        tables.run_requests.c.request_key == request_key_digest(raw_key)))
                for scope, raw_key, run_id in ((('c1', 't1', 'u1'), 'k1', 'run-plain'),
                        (('c1', 't1', 'u1'), request_key_digest('k1'), 'run-alias'),
                        (('c1', 't1', 'u1'), 'f' * 64, 'run-hexlike'), (('c1', 't1', 'u2'), 'k1', 'run-subject'),
                        (('c2', 't1', 'u1'), 'k1', 'run-client'), (('c1', 't2', 'u1'), 'k1', 'run-tenant')):
                    assert (await lookup(scope, raw_key)).scalars().all() == [run_id], (scope, raw_key)
                assert (await lookup(('c9', 't1', 'u1'), 'k1')).scalars().all() == [], 'foreign scope sees nothing'
            with pytest.raises(IntegrityError) as caught:
                async with engine.begin() as conn:
                    await conn.execute(insert(tables.run_requests).values(
                        client_id='c1', tenant_id='t1', subject_id='u1', request_key=request_key_digest('k1'),
                        fingerprint='9' * 64, run_id='run-dup'))
            assert caught.value.orig.diag.constraint_name == tables.REQUEST_KEY_CONSTRAINT
        finally:
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['collision', 'malformed', 'unencodable'])
def test_d272_0030_refuses_collisions_and_malformed_keys_without_partial_effects(fresh_schema, monkeypatch, case):
    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(_upgrade_to, '0029')
            rows = [dict(client_id='c1', tenant_id='t1', subject_id='u1', request_key=key,
                         fingerprint='a' * 64, run_id='run-' + key.strip() + str(index))
                    for index, key in enumerate(('k1', 'k2', ' \t' if case == 'malformed' else 'k3'))]
            async with engine.begin() as conn:
                await conn.execute(insert(tables.run_requests), rows)
                before = await _rows(conn)
                catalog = await _catalog(conn)
            if case == 'collision':
                # A SHA-256 collision cannot be produced; substitute the encoding the migration imports.
                monkeypatch.setattr(request_keys, 'request_key_digest', lambda raw: 'same')
            if case == 'unencodable':
                monkeypatch.setattr(request_keys, 'request_key_digest',
                                    lambda raw: request_key_digest('\ud800' if raw == 'k3' else raw))
            with pytest.raises(migrate.MigrationRefused, match='0030 refused') as caught:
                await migrate.upgrade(engine, contract=True)
            assert 'k1' not in str(caught.value) and 'k3' not in str(caught.value), 'no stored key in diagnostics'
            async with engine.connect() as conn:
                assert await _version(conn) == '0029'
                assert await _rows(conn) == before
                assert await _catalog(conn) == catalog
                assert await _new_tables(conn) == {'erased_runs': False, 'artifact_write_intents': False}
        finally:
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
def test_d272_0030_receipt_and_intent_tables_are_exact_empty_and_constrained(state_db):
    def columns(table):
        return {name: (kind, nullable == 'YES') for name, kind, nullable in state_db.execute(
            'SELECT column_name, data_type, is_nullable FROM information_schema.columns '
            'WHERE table_schema = current_schema() AND table_name = :t', {'t': table})}
    text_ = 'text'
    stamp = 'timestamp with time zone'
    assert columns('erased_runs') == {
        'client_id': (text_, False), 'tenant_id': (text_, False), 'run_id': (text_, False),
        'workspace_id': (text_, False), 'workspace_owner_subject_id': (text_, False),
        'root_run_id': (text_, False), 'parent_run_id': (text_, True),
        'principal_kind': (text_, False), 'principal_subject_digest': (text_, False),
        'session_digest': (text_, False), 'status': (text_, False), 'mode': (text_, False),
        'generation': ('integer', False), 'spec_hash': (text_, False), 'request_fingerprint': (text_, False),
        'provenance_digest': (text_, False), 'run_created_at': (stamp, False), 'created_at': (stamp, False)}
    assert columns('artifact_write_intents') == {
        'client_id': (text_, False), 'tenant_id': (text_, False), 'intent_id': (text_, False),
        'owner_subject_id': (text_, False), 'workspace_id': (text_, True),
        'workspace_owner_subject_id': (text_, True), 'run_id': (text_, True), 'session_digest': (text_, True),
        'blob_name': (text_, False), 'temporary_name': (text_, False), 'sha256': (text_, False),
        'size': ('bigint', False), 'state': (text_, False), 'created_at': (stamp, False),
        'published_at': (stamp, True)}
    assert state_db.execute('SELECT count(*) FROM erased_runs') == [(0,)]
    assert state_db.execute('SELECT count(*) FROM artifact_write_intents') == [(0,)]
    # No foreign key may require a deleted payload row.
    assert state_db.execute("SELECT count(*) FROM pg_constraint WHERE contype='f' AND conrelid IN "
                            "(to_regclass('erased_runs'), to_regclass('artifact_write_intents'))") == [(0,)]

    def receipt(**overrides):
        row = dict(client_id='c1', tenant_id='t1', run_id=state_db.new_id('run'), workspace_id='w1',
                   workspace_owner_subject_id='u1', root_run_id='r1', parent_run_id=None,
                   principal_kind='user', principal_subject_digest='d' * 64, session_digest='s' * 64,
                   status='completed', mode='work', generation=0, spec_hash='h' * 64,
                   request_fingerprint='f' * 64, provenance_digest='p' * 64,
                   run_created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
        row.update(overrides)
        return row

    def intent(**overrides):
        row = dict(client_id='c1', tenant_id='t1', intent_id=state_db.new_id('intent'), owner_subject_id='u1',
                   workspace_id=None, workspace_owner_subject_id=None, run_id=None, session_digest=None,
                   blob_name=state_db.new_id('blob'), temporary_name=state_db.new_id('tmp'),
                   sha256='0' * 64, size=0, state='pending', published_at=None)
        row.update(overrides)
        return row

    def refused(table, row, constraint):
        with pytest.raises(IntegrityError) as caught:
            state_db.execute(insert(table).values(**row))
        assert caught.value.orig.diag.constraint_name == constraint, caught.value

    erased, intents = tables.erased_runs, tables.artifact_write_intents
    try:
        first = receipt()
        state_db.execute(insert(erased).values(**first))
        refused(erased, {**first, 'workspace_id': 'w2'}, 'pk_erased_runs')
        refused(erased, receipt(status='running'), 'ck_erased_runs_status')
        refused(erased, receipt(mode='other'), 'ck_erased_runs_mode')
        refused(erased, receipt(principal_kind='admin'), 'ck_erased_runs_principal_kind')
        state_db.execute(insert(erased).values(**{**first, 'client_id': 'c2'}))  # another client's receipt
        made = intent(workspace_id='w1', workspace_owner_subject_id='u1')
        state_db.execute(insert(intents).values(**made))
        refused(intents, {**made, 'blob_name': 'other'}, 'pk_artifact_write_intents')
        refused(intents, intent(blob_name=made['blob_name']), 'uq_artifact_write_intents_blob_name')
        refused(intents, intent(temporary_name=made['temporary_name']), 'uq_artifact_write_intents_temporary_name')
        refused(intents, intent(size=-1), 'ck_artifact_write_intents_size')
        refused(intents, intent(state='abandoned'), 'ck_artifact_write_intents_state')
        refused(intents, intent(workspace_id='w1'), 'ck_artifact_write_intents_origin')
        refused(intents, intent(workspace_owner_subject_id='u1'), 'ck_artifact_write_intents_origin')
        # Names are unique per exact client; another client's store is a separate namespace.
        state_db.execute(insert(intents).values(**intent(client_id='c2', blob_name=made['blob_name'],
                                                         temporary_name=made['temporary_name'])))
        state_db.execute(insert(intents).values(**intent(state='published',
                                                         published_at=datetime(2026, 1, 2, tzinfo=timezone.utc))))
    finally:
        state_db.execute('DELETE FROM erased_runs')
        state_db.execute('DELETE FROM artifact_write_intents')

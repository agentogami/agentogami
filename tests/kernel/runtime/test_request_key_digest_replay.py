"""D272 0030 on the real runtime: release-N raw keys keep deduplicating after conversion.

`Runtime._reserve` hashes the caller's key before its one INSERT ON CONFLICT and its stored-fingerprint
comparison. Rows written before 0030 hold raw keys (release N's encoding); after 0030 the same raw key,
same body, replays the original run, another body is `request_key_reused`, and a key that merely looks
like a digest (or equals another row's digest) is its own key. Other subjects and tenants never alias.
"""
from __future__ import annotations

import pytest
from alembic import command
from runtime_harness import RuntimeDb, principal

from agentogami.contracts import Conflict, ConflictKind
from agentogami.kernel.state import migrate
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.testing.db import isolated_schema, run_async


def _to(schema, version):
    async def go():
        engine = schema.engine()
        try:
            async with engine.connect() as conn:
                def apply(connection):
                    config = migrate.alembic_config()
                    config.attributes['connection'] = connection
                    command.upgrade(config, version)
                await conn.run_sync(apply)
        finally:
            await engine.dispose()
    run_async(go())


def _legacy_erased_runs(schema, present):
    """Release N had no `erased_runs`; the current admission guard (S7) reads it, so the 0029 schema carries an empty
    stand-in while runs are started, and loses it again before 0030 creates the real one."""
    from agentogami.kernel.state import tables

    async def go():
        engine = schema.engine()
        try:
            async with engine.begin() as conn:
                await conn.run_sync((tables.erased_runs.create if present else tables.erased_runs.drop))
        finally:
            await engine.dispose()
    run_async(go())


def _replays(db, who, session_id, input, key, expected):
    assert db.start(who, session_id, input, key) == expected, key
    with pytest.raises(Conflict) as reused:
        db.start(who, session_id, input + ' changed', key)
    assert reused.value.kind is ConflictKind.REQUEST_KEY_REUSED, key


@pytest.mark.postgres
def test_d272_raw_release_n_keys_replay_identically_after_0030(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        _to(schema, '0029')
        _legacy_erased_runs(schema, True)
        db = RuntimeDb(schema)
        who, other, foreign = principal('u1'), principal('u2'), principal('u1', tenant_id='t2')
        keys = {'plain': 'k-legacy', 'hexlike': 'f' * 64, 'alias': request_key_digest('k-legacy')}
        runs = {name: db.start(who, 'session-' + name, 'hello', key) for name, key in keys.items()}
        # Release N stored the exact caller key. Rewrite each row to that encoding (plain first: its
        # current digest is the alias row's raw key), keeping the runtime-written fingerprint and time.
        for name in ('plain', 'hexlike', 'alias'):
            db.execute('UPDATE run_requests SET request_key=:raw WHERE run_id=:r', {'raw': keys[name], 'r': runs[name]})
        before = {row['run_id']: row for row in db.requests(who.subject_id)}
        assert {row['request_key'] for row in before.values()} == set(keys.values())
        # Release N's own lookup: raw equality finds each run.
        for name, key in keys.items():
            assert db.execute('SELECT run_id FROM run_requests WHERE subject_id=:s AND request_key=:k',
                              {'s': who.subject_id, 'k': key}) == [(runs[name],)]

        _legacy_erased_runs(schema, False)
        _to(schema, 'head')
        after = {row['run_id']: row for row in db.requests(who.subject_id)}
        assert set(after) == set(before)
        for run_id, row in before.items():
            assert after[run_id] == {**row, 'request_key': request_key_digest(row['request_key'])}
        for name, key in keys.items():
            _replays(db, who, 'session-' + name, 'hello', key, runs[name])
        # A digest-looking key is never taken as already hashed: it is a fresh, distinct request.
        fresh = db.start(who, 'session-fresh', 'hello', request_key_digest('f' * 64))
        assert fresh not in runs.values()
        # Same raw key for another subject or tenant is another request, before and after.
        assert db.start(other, 'session-other', 'hello', 'k-legacy') not in runs.values()
        assert db.start(foreign, 'session-foreign', 'hello', 'k-legacy') not in runs.values()
        # New admissions after 0030 replay the same way.
        new = db.start(who, 'session-new', 'hello', 'k-new')
        _replays(db, who, 'session-new', 'hello', 'k-new', new)
        assert db.execute('SELECT request_key FROM run_requests WHERE run_id=:r', {'r': new}) == [(request_key_digest('k-new'),)]
        assert db.execute("SELECT count(*) FROM run_requests WHERE request_key IN ('k-legacy', 'k-new')") == [(0,)]

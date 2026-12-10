"""migration 0046: `agent_addresses`, `developer_keys`, `developer_key_days`. Forward-only, one head, additive (new tables
nothing older reads), and the tables enforce what the routes and the gateway rely on: the client-wide tenant `*`, a slug that fits a
URL path and is unique across the platform, a 12-hex key id and a sha256 digest (unique) that cannot be a key, a name and a hint of
fixed size, a revocation that has both its time and its person, and counts that cannot go negative. Policy is the one writer."""
from datetime import date, datetime, timezone

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentogami.kernel.state import migrate
from agentogami.kernel.state.writers import WRITERS
from agentogami.testing.db import run_async

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
TABLES = ("agent_addresses", "developer_keys", "developer_key_days")
ADDRESS = text("INSERT INTO agent_addresses (client_id, tenant_id, workspace_id, slug) VALUES (:c, :t, :w, :s)")
KEY = text("INSERT INTO developer_keys (client_id, tenant_id, key_id, workspace_id, name, hint, secret_sha256, created_by, revoked_at, "
           "revoked_by, requests_total) VALUES (:c, :t, :k, 'ws_1', :n, :h, :d, 'u1', :ra, :rb, :r)")
DAY = text("INSERT INTO developer_key_days (client_id, tenant_id, key_id, day, requests, rate_limited) VALUES (:c, :t, :k, :d, :a, :b)")


def test_the_revision_is_the_one_head_forward_only_and_policy_writes_all_three():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0046")
    assert scripts.get_heads() == ["0066"] and revision.down_revision == "0045"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    assert {name: WRITERS[name] for name in TABLES} == {name: "policy" for name in TABLES}


@pytest.mark.postgres
def test_the_tables_arrive_on_top_of_0045_and_refuse_what_the_writer_never_writes(fresh_schema):
    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0045")
            async with engine.connect() as conn:
                assert [(await conn.execute(text(f"SELECT to_regclass('{name}')"))).scalar_one() for name in TABLES] == [None] * 3
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0065"

            async def run(statement, **params):
                try:
                    async with engine.begin() as conn:
                        await conn.execute(statement, params)
                except IntegrityError:
                    return False
                return True

            def addr(**more):
                return {"c": "c1", "t": "*", "w": "ws_1", "s": "bakery-abc234", **more}

            digest = "a" * 64

            def key(**more):
                return {"c": "c1", "t": "*", "k": "0123456789ab", "n": "my key", "h": "wxyz", "d": digest, "ra": None, "rb": None,
                        "r": 0, **more}

            assert await run(ADDRESS, **addr())
            assert not await run(ADDRESS, **addr(s="other-abc234")), "one address per workspace"
            assert not await run(ADDRESS, **addr(w="ws_2")), "a slug is never two workspaces' (and never reused)"
            assert await run(ADDRESS, **addr(c="c2", w="ws_3", s="other-abc234"))
            assert not await run(ADDRESS, **addr(c="c3", w="ws_4", s="other-abc234")), "unique across the platform, not per client"
            for tenant, slug in (("t1", "ok-abc234"), ("*", "Upper-abc234"), ("*", "-lead-abc234"), ("*", "has space"), ("*", ""),
                                 ("*", "x" * 64), ("*", "a/b"), ("*", "a_b")):
                assert not await run(ADDRESS, **addr(c="c9", w="ws_9", t=tenant, s=slug)), (tenant, slug)
            assert not await run(ADDRESS, **addr(c="c9", w="", s="ok-abc234")), "a workspace is named"

            assert await run(KEY, **key())
            assert not await run(KEY, **key(d="b" * 64)), "a key id is the client's, once"
            assert not await run(KEY, **key(k="ba9876543210")), "a digest is the platform's, once: one key, one secret"
            for case, more in (("tenant", {"t": "t1"}), ("id upper", {"k": "0123456789AB"}), ("id short", {"k": "0123456789a"}),
                               ("id long", {"k": "0123456789abc"}), ("digest short", {"d": "a" * 63}), ("digest upper", {"d": "A" * 64}),
                               ("a key as digest", {"d": "alk_" + "a" * 46}), ("name empty", {"n": ""}),
                               ("name long", {"n": "x" * 61}), ("hint short", {"h": "abc"}), ("hint long", {"h": "abcde"}),
                               ("revoked without person", {"ra": NOW}), ("person without revocation", {"rb": "u1"}),
                               ("negative total", {"r": -1})):
                assert not await run(KEY, **key(**{"k": "aaaaaaaaaaaa", "d": "c" * 64, **more})), case
            assert await run(KEY, **key(k="bbbbbbbbbbbb", d="d" * 64, ra=NOW, rb="u1", n="x" * 60))

            def day(**more):
                return {"c": "c1", "t": "*", "k": "0123456789ab", "d": date(2026, 10, 29), "a": 1, "b": 0, **more}

            assert await run(DAY, **day())
            assert not await run(DAY, **day()), "one row per key and day (the gateway adds to it)"
            assert not await run(DAY, **day(d=date(2026, 10, 28), t="t1"))
            assert not await run(DAY, **day(d=date(2026, 10, 28), a=-1))
            assert not await run(DAY, **day(d=date(2026, 10, 28), b=-1))
            async with engine.connect() as conn:
                counts = [(await conn.execute(text(f"SELECT count(*) FROM {name}"))).scalar_one() for name in TABLES]
            assert counts == [2, 2, 1]
        finally:
            await engine.dispose()

    run_async(scenario())

"""Migration 0072: a never-admitted task claim may also be retired because the host's start gate refused its run (`start_refused`).

Forward-only, one head, an expand step on 0071: `ck_task_start_retirement` is replaced under its own name by one that accepts every
row the old one did, plus the new reason. The writer (`task_starter_rows.retire_claim`) names only the reasons the check allows."""
import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import text

from agentogami.contracts import GuardViolation
from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


def test_the_revision_is_the_one_head_forward_only_and_an_expand_on_0071():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0072")
    assert scripts.get_heads() == ["0072"] and revision.down_revision == "0071"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    assert revision.module.REASONS == ("stale_task_revision", "start_refused")


def test_the_writer_refuses_a_reason_the_check_does_not_name():
    from types import SimpleNamespace
    from agentogami.hosts.task_starter_rows import retire_claim
    claim = SimpleNamespace(task_id="t1", seq=1, fingerprint="f")
    with pytest.raises(GuardViolation):
        run_async(retire_claim(None, claim, SimpleNamespace(subject_id="u1"), None, reason="out_of_credits"))


@pytest.mark.postgres
def test_the_check_takes_both_reasons_after_the_upgrade(fresh_schema):
    async def scenario():
        engine = fresh_schema.engine()
        try:
            await migrate.upgrade(engine, contract=True)
            await migrate.upgrade(engine, contract=True)   # the same head is safe to reopen
            async with engine.connect() as conn:
                # this test's own schemas only (the shared test server holds other runs' schemas)
                found = (await conn.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                                                 "WHERE conname = 'ck_task_start_retirement' "
                                                 "AND connamespace::regnamespace::text LIKE :mine"),
                                            {"mine": fresh_schema.name + "%"})).scalars().all()
        finally:
            await engine.dispose()
        assert found and all("'stale_task_revision'" in item and "'start_refused'" in item for item in found), found
    run_async(scenario())

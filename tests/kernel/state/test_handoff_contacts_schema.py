"""migration 0061: `handoff_contacts`, how a visitor handed to a person can be reached. Forward-only, one head, an expand
step (a new table nothing older reads); the table is the host's (`hosts/handoff_contacts.py` writes it), not the kernel's."""
from alembic.script import ScriptDirectory

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import PRIVATE_TABLE_WRITERS, WRITERS


def test_the_revision_is_the_one_head_forward_only_and_an_expand():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0061")
    assert scripts.get_heads() == ["0068"] and revision.down_revision == "0060"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_table_is_the_hosts_with_one_writer():
    assert "handoff_contacts" not in tables.metadata.tables and "handoff_contacts" not in WRITERS
    assert PRIVATE_TABLE_WRITERS["handoff_contacts"] == "agentogami/hosts/handoff_contacts.py"


import pytest  # noqa: E402
from alembic import command  # noqa: E402

from agentogami.testing.db import run_async  # noqa: E402


@pytest.mark.postgres
def test_an_agent_database_from_before_0061_erases_no_contact_and_does_not_fail(fresh_schema):
    """(review C1-9): `memory forget` against an agent database that has no `handoff_contacts` yet counts 0 contacts; it
    is no error, so the memory part of the same unit still commits."""
    from sqlalchemy import text
    from agentogami.hosts.handoff_contacts import forget_subject

    def upgrade(connection, version):
        config = migrate.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, version)

    async def scenario():
        engine = fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                await conn.run_sync(upgrade, "0060")
                await conn.commit()
            async with engine.begin() as conn:
                from sqlalchemy.ext.asyncio import AsyncSession
                async with AsyncSession(bind=conn) as session:
                    erased = await forget_subject(session, "c1", "t1", "widget-user:7")
                    still = (await session.execute(text("SELECT 1"))).scalar_one()
            return erased, still
        finally:
            await engine.dispose()

    assert run_async(scenario()) == (0, 1), "nothing to erase, and the transaction is still usable"

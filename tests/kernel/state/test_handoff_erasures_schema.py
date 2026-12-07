"""migration 0063: `handoff_erasures`, the hand-off cards whose visitor an end user's erasure removed. Forward-only, one
head, an expand step (a new table nothing older reads); the table is the host's (`hosts/handoff_contacts.py` writes it)."""
from alembic.script import ScriptDirectory

from agentogami.hosts.erasure_registry import TABLES
from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import PRIVATE_TABLE_WRITERS, WRITERS


def test_the_revision_is_the_one_head_forward_only_and_an_expand():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0063")
    assert scripts.get_heads() == ["0065"] and revision.down_revision == "0062"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_table_is_the_hosts_with_one_writer_and_goes_with_a_served_agents_database():
    assert "handoff_erasures" not in tables.metadata.tables and "handoff_erasures" not in WRITERS
    assert PRIVATE_TABLE_WRITERS["handoff_erasures"] == "agentogami/hosts/handoff_contacts.py"
    assert TABLES["handoff_erasures"].step == "golive"

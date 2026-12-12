"""migration 0062: `answer_checkins`, the visitor's own "Did you get your answer?". Forward-only, one head, an expand step
(a new table nothing older reads); the table is the host's (`hosts/checkins.py` writes it), not the kernel's."""
from alembic.script import ScriptDirectory

from agentogami.kernel.state import migrate, tables
from agentogami.kernel.state.writers import PRIVATE_TABLE_WRITERS, WRITERS


def test_the_revision_is_the_one_head_forward_only_and_an_expand():
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0062")
    assert scripts.get_heads() == ["0072"] and revision.down_revision == "0061"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")


def test_the_table_is_the_hosts_with_one_writer_and_holds_no_text_or_identity():
    from agentogami.hosts.checkins import answer_checkins
    assert "answer_checkins" not in tables.metadata.tables and "answer_checkins" not in WRITERS
    assert PRIVATE_TABLE_WRITERS["answer_checkins"] == "agentogami/hosts/checkins.py"
    assert set(answer_checkins.c.keys()) == {"client_id", "tenant_id", "run_id", "answer", "created_at", "updated_at"}

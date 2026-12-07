"""SK-A2 (docs/use-cases/SKILLS-DESIGN.md 3.2; owner decisions Q1 and Q7, 2026-11-14; amends 's "No runtime uploads in
v1" for the brain's overlay): the skills the owner adds to the brain from the admin panel.

Two host tables, client-wide (`tenant_id = '*'`, as 0053), written only by `hosts/brain_skill_store.py` (`PRIVATE_TABLE_WRITERS`);
like `agent_copies` they are the host's, not in the kernel's metadata or `WRITERS`.

- `brain_skill_revisions`: one row per kept version of a skill, keyed by its content pin ('s tree pin over its files): the
  name, the description, the files (a JSON object, path -> text), the scan's caution findings (ids, file and line, never matched
  text) and who saved it. INSERT-ONLY for its content: an UPDATE is refused by a trigger, so an edit is always a new row with a
  new pin; a DELETE is the store's retention prune, of a version no set and no unfinished run names.
- `brain_skill_sets`: one row per client: the switched-on pins, the built-in playbooks switched off, the earlier sets (for a
  roll back), a `revision` a save names (a stale one is refused) and who saved it. No history table ('s pattern, as
  `budget_caps`): the record is the revisions plus the set's `updated_by` and its bounded `history`.

No foreign keys (a parent-row lock would sit outside `state/lock_order.py`). Forward-only and an expand step: new tables
nothing older reads.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0056'
down_revision = '0055'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'brain_skill_revisions',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('pin', sa.Text(), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('files', JSONB(), nullable=False),
        sa.Column('cautions', JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'pin', name='pk_brain_skill_revisions'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_brain_skill_revisions_client_wide'),
        sa.CheckConstraint("pin ~ '^sha256:[0-9a-f]{64}$'", name='ck_brain_skill_revisions_pin'),
        sa.CheckConstraint("name ~ '^[a-z0-9][a-z0-9._-]{0,63}$'", name='ck_brain_skill_revisions_name'),
        sa.CheckConstraint("jsonb_typeof(files) = 'object'", name='ck_brain_skill_revisions_files'),
        sa.CheckConstraint("jsonb_typeof(cautions) = 'array'", name='ck_brain_skill_revisions_cautions'),
        sa.CheckConstraint("created_by <> ''", name='ck_brain_skill_revisions_created_by'),
    )
    op.create_index('ix_brain_skill_revisions_name', 'brain_skill_revisions', ['client_id', 'name', sa.text('created_at DESC')])
    op.execute(
        "CREATE FUNCTION brain_skill_revisions_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION USING MESSAGE = 'brain skill revisions are immutable: ' || TG_OP || ' refused'; END $$")
    op.execute("CREATE TRIGGER brain_skill_revisions_immutable BEFORE UPDATE ON brain_skill_revisions "
               "FOR EACH ROW EXECUTE FUNCTION brain_skill_revisions_immutable()")
    op.create_table(
        'brain_skill_sets',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('pins', JSONB(), nullable=False),
        sa.Column('disabled', JSONB(), nullable=False),
        sa.Column('history', JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('updated_by', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', name='pk_brain_skill_sets'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_brain_skill_sets_client_wide'),
        sa.CheckConstraint("jsonb_typeof(pins) = 'array'", name='ck_brain_skill_sets_pins'),
        sa.CheckConstraint("jsonb_typeof(disabled) = 'array'", name='ck_brain_skill_sets_disabled'),
        sa.CheckConstraint("jsonb_typeof(history) = 'array'", name='ck_brain_skill_sets_history'),
        sa.CheckConstraint('revision > 0', name='ck_brain_skill_sets_revision'),
        sa.CheckConstraint("updated_by <> ''", name='ck_brain_skill_sets_updated_by'),
    )

"""migration 0068: `operator_audit`, the Operator area's list of changes: who set, put back or removed which provider key
(and, later, who saved or restored which model route), and when.

One host table, client-wide (`tenant_id = '*'`, as `brain_skill_sets`), written only by `hosts/operator_audit.py`
(`PRIVATE_TABLE_WRITERS`); like the brain skills tables it is not in the kernel's metadata or `WRITERS`.

- A row names the action (a closed list), the target (a key's reference, or `routes`) and the actor's subject id. Its
  `detail` is a JSON object that may hold only `hint` (a key's last four characters), `revision` and `note`: a key's value
  has no column or key to land in.
- INSERT-ONLY: an UPDATE or a DELETE is refused by a trigger. The list is the record of what the operator did.
- Read newest first per client (`ix_operator_audit_client_created`).

No foreign keys. Forward-only and an expand step: a new table nothing older reads.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = '0068'
down_revision = '0067'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'operator_audit',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('audit_id', UUID(as_uuid=False), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('actor', sa.Text(), nullable=False),
        sa.Column('action', sa.Text(), nullable=False),
        sa.Column('target', sa.Text(), nullable=False),
        sa.Column('detail', JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.PrimaryKeyConstraint('client_id', 'audit_id', name='pk_operator_audit'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_operator_audit_client_wide'),
        sa.CheckConstraint("action IN ('key_set', 'key_restored', 'key_removed', 'route_saved', 'route_restored')",
                           name='ck_operator_audit_action'),
        sa.CheckConstraint("actor <> ''", name='ck_operator_audit_actor'),
        sa.CheckConstraint("target <> ''", name='ck_operator_audit_target'),
        sa.CheckConstraint("jsonb_typeof(detail) = 'object' AND detail - 'hint' - 'revision' - 'note' = '{}'::jsonb",
                           name='ck_operator_audit_detail'),
    )
    op.create_index('ix_operator_audit_client_created', 'operator_audit', ['client_id', sa.text('created_at DESC')])
    op.execute(
        "CREATE FUNCTION operator_audit_insert_only() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION USING MESSAGE = 'operator audit rows are insert-only: ' || TG_OP || ' refused'; END $$")
    op.execute("CREATE TRIGGER operator_audit_insert_only BEFORE UPDATE OR DELETE ON operator_audit "
               "FOR EACH ROW EXECUTE FUNCTION operator_audit_insert_only()")

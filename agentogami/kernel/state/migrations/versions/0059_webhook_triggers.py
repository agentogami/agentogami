"""migration 0059: webhook triggers of live agents and their deliveries (platform app tables).

Two host tables, client-wide (`tenant_id = '*'`, as 0046 and 0053), written only by `hosts/webhook_rows.py`
(`PRIVATE_TABLE_WRITERS`); like `agent_copies` they are the host's, not in the kernel's metadata or `WRITERS`.

- `webhook_triggers`: the trigger (workspace, name, instruction, the body fields given to the agent, on or off) and its signing
  secret sealed with the credential vault's key and AEAD (key id, nonce, ciphertext; never a plain value), with its generation.
- `webhook_deliveries`: one row per call that reached a known trigger (`accepted`, `failed`, `refused` and why, the run). The
  partial unique index over `accepted` rows is the replay guard: one delivery id of one trigger starts work once.

No foreign keys (0056's rule). Forward-only and an expand step: new tables nothing older reads.

Numbered 0059 on 0058 (`0058_approval_rules`, which merged first; re-chained by the integrator of batch 4 to keep one head).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0059'
down_revision = '0058'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'webhook_triggers',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('trigger_id', sa.Text(), nullable=False),
        sa.Column('workspace_id', sa.Text(), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('instruction', sa.Text(), nullable=False),
        sa.Column('fields', JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('key_id', sa.Text(), nullable=False),
        sa.Column('nonce', sa.LargeBinary(), nullable=False),
        sa.Column('ciphertext', sa.LargeBinary(), nullable=False),
        sa.Column('secret_generation', sa.Integer(), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'trigger_id', name='pk_webhook_triggers'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_webhook_triggers_client_wide'),
        sa.CheckConstraint("trigger_id ~ '^wh_[0-9a-f]{32}$'", name='ck_webhook_triggers_id'),
        sa.CheckConstraint("jsonb_typeof(fields) = 'array'", name='ck_webhook_triggers_fields'),
        sa.CheckConstraint('octet_length(nonce) = 12', name='ck_webhook_triggers_nonce'),
        sa.CheckConstraint('secret_generation >= 0 AND revision >= 0', name='ck_webhook_triggers_counts'),
        sa.CheckConstraint("created_by <> '' AND name <> '' AND instruction <> ''", name='ck_webhook_triggers_text'),
    )
    op.create_index('ix_webhook_triggers_workspace', 'webhook_triggers', ['client_id', 'workspace_id'])
    op.create_table(
        'webhook_deliveries',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('record_id', sa.Text(), nullable=False),
        sa.Column('trigger_id', sa.Text(), nullable=False),
        sa.Column('delivery_id', sa.Text()),
        sa.Column('outcome', sa.Text(), nullable=False),
        sa.Column('reason', sa.Text()),
        sa.Column('run_id', sa.Text()),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'record_id', name='pk_webhook_deliveries'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_webhook_deliveries_client_wide'),
        sa.CheckConstraint("outcome IN ('accepted', 'failed', 'refused')", name='ck_webhook_deliveries_outcome'),
        sa.CheckConstraint("outcome <> 'accepted' OR delivery_id IS NOT NULL", name='ck_webhook_deliveries_accepted_id'),
    )
    op.create_index('ix_webhook_deliveries_trigger', 'webhook_deliveries', ['client_id', 'trigger_id', sa.text('created_at DESC')])
    op.create_index('uq_webhook_deliveries_accepted', 'webhook_deliveries', ['client_id', 'trigger_id', 'delivery_id'],
                    unique=True, postgresql_where=sa.text("outcome = 'accepted'"))

"""Issue #111 / `agent_copies`, the audit record of a built agent copied to a new workspace (spec copy-agent §4).

One host table, client-wide (`tenant_id = '*'`, as 0044 and 0046), one row per copy, written only by `hosts/agent_copy.py`; readers use
`hosts/agent_copy_origins.py`. It names source and target by id and hash only: no document text, no email. It is the host's, like
`billing_agent_cursors` (0047) and `home_generations` (0049): not in the kernel's metadata or `WRITERS`, and `PRIVATE_TABLE_WRITERS` names its writer. No foreign keys: a parent-row
lock would sit outside the lock order (`state/lock_order.py`), and the row is kept after either workspace is erased. Forward-only and an
expand step: a new table nothing older reads.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0053'
down_revision = '0052'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'agent_copies',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('copy_id', sa.Text(), nullable=False),
        sa.Column('state', sa.Text(), nullable=False),
        sa.Column('attempt', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('lease_owner', sa.Text(), nullable=True),
        sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('request_key_sha256', sa.Text(), nullable=False),
        sa.Column('actor_subject_id', sa.Text(), nullable=False),
        sa.Column('actor_role', sa.Text(), nullable=False),
        sa.Column('source_tenant_id', sa.Text(), nullable=False),
        sa.Column('source_subject_id', sa.Text(), nullable=False),
        sa.Column('source_workspace_id', sa.Text(), nullable=False),
        sa.Column('source_spec_hash', sa.Text(), nullable=False),
        sa.Column('source_sources_digest', sa.Text(), nullable=False),
        sa.Column('target_tenant_id', sa.Text(), nullable=False),
        sa.Column('target_subject_id', sa.Text(), nullable=False),
        sa.Column('target_workspace_id', sa.Text(), nullable=False),
        sa.Column('target_spec_hash', sa.Text(), nullable=True),
        sa.Column('travel_digest', sa.Text(), nullable=False),
        sa.Column('job_run_id', sa.Text(), nullable=False),
        sa.Column('quality_op_id', sa.Text(), nullable=False),
        sa.Column('report_sha256', sa.Text(), nullable=False),
        sa.Column('counts', JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column('refusal_code', sa.Text(), nullable=True),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('sender_consent_version', sa.Text(), nullable=False),
        sa.Column('sender_consent_sha256', sa.Text(), nullable=False),
        sa.Column('sender_consented_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('recipient_consent_version', sa.Text(), nullable=True),
        sa.Column('recipient_consent_sha256', sa.Text(), nullable=True),
        sa.Column('recipient_consented_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'copy_id', name='pk_agent_copies'),
        sa.UniqueConstraint('client_id', 'actor_subject_id', 'request_key_sha256', name='uq_agent_copies_request'),
        sa.UniqueConstraint('client_id', 'target_workspace_id', name='uq_agent_copies_target'),
        sa.UniqueConstraint('client_id', 'job_run_id', name='uq_agent_copies_job_run'),
        sa.UniqueConstraint('client_id', 'quality_op_id', name='uq_agent_copies_quality_op'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_agent_copies_client_wide'),
        sa.CheckConstraint("state IN ('writing', 'committed', 'published', 'failed')", name='ck_agent_copies_state'),
        sa.CheckConstraint('attempt >= 0', name='ck_agent_copies_attempt'),
    )
    op.create_index('ix_agent_copies_target', 'agent_copies', ['client_id', 'target_tenant_id', 'target_subject_id',
                                                                'target_workspace_id', 'state'])
    op.create_index('ix_agent_copies_recent', 'agent_copies', ['client_id', sa.text('created_at DESC')])

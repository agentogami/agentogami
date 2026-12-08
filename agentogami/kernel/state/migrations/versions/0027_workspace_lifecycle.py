"""D272: private workspace publication root and immutable run provenance.

Additive only: legacy origins remain NULL/unproved. No payload is deleted and
no lifecycle row or ownership is inferred from a caller-controlled identifier.
Use the existing reference per-revision transaction (state/migrations/env.py).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0027'
down_revision = '0026'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.add_column('runs', sa.Column('workspace_id', sa.Text, nullable=True))
    op.add_column('runs', sa.Column('workspace_owner_subject_id', sa.Text, nullable=True))
    op.create_table('workspace_lifecycle',
        sa.Column('client_id', sa.Text, nullable=False),
        sa.Column('tenant_id', sa.Text, nullable=False),
        sa.Column('workspace_id', sa.Text, nullable=False),
        sa.Column('owner_subject_id', sa.Text, nullable=False),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('state', sa.Text, nullable=False),
        sa.Column('contract_version', sa.Integer, nullable=False),
        sa.Column('retirement_id', sa.Text, nullable=True),
        sa.Column('manifest_digest', sa.Text, nullable=True),
        sa.Column('manifest', JSONB(none_as_null=True), nullable=True),
        sa.Column('custodian_receipts', JSONB, nullable=False),
        sa.Column('retiring_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('erased_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'workspace_id', name='pk_workspace_lifecycle'))

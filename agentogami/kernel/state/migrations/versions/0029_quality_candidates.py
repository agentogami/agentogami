"""04.99: private immutable candidate specs under the quality workspace root.

Additive and forward-only. Rows are appended only by the candidate host under
the locked workspace root; no existing quality row is read, moved or rewritten.
Same CREATE TABLE shape as 0026's source_captures (SQLAlchemy applies the test
schema map to create_table; ALTER-style DDL would need 0023's lookup).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0029'
down_revision = '0028'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table('candidates',
        sa.Column('client_id', sa.Text, primary_key=True),
        sa.Column('tenant_id', sa.Text, primary_key=True),
        sa.Column('candidate_id', sa.Text, primary_key=True),
        sa.Column('workspace_id', sa.Text, nullable=False),
        sa.Column('parent_id', sa.Text),
        sa.Column('op_id', sa.Text, nullable=False),
        sa.Column('idempotency_key', sa.Text, nullable=False),
        sa.Column('payload', JSONB, nullable=False),
        sa.Column('sha256', sa.Text, nullable=False),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'workspace_id'],
            ['cap_quality.workspaces.client_id', 'cap_quality.workspaces.tenant_id',
             'cap_quality.workspaces.workspace_id']),
        sa.UniqueConstraint('client_id', 'tenant_id', 'op_id'),
        sa.UniqueConstraint('client_id', 'tenant_id', 'idempotency_key'),
        sa.UniqueConstraint('client_id', 'tenant_id', 'workspace_id', 'candidate_id'),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'workspace_id', 'parent_id'],
            ['cap_quality.candidates.client_id', 'cap_quality.candidates.tenant_id',
             'cap_quality.candidates.workspace_id', 'cap_quality.candidates.candidate_id']),
        schema='cap_quality')

"""04.93: private build-task markers under the quality workspace root.

Additive and forward-only, like 0026/0029/0031. One empty table: the host marks a task as a build task once,
binding it to a workspace and the candidate SpecRef whose done needs the golden-set evaluation and the client's
approval of that exact spec. No existing row is read, moved or rewritten; the table is not registered in the
public NamespaceStore. Same create_table shape as 0029 (SQLAlchemy applies the test schema map to create_table).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0033'
down_revision = '0032'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table('build_tasks',
        sa.Column('client_id', sa.Text, primary_key=True),
        sa.Column('tenant_id', sa.Text, primary_key=True),
        sa.Column('task_id', sa.Text, primary_key=True),
        sa.Column('workspace_id', sa.Text, nullable=False),
        sa.Column('candidate', JSONB, nullable=False),
        sa.Column('sha256', sa.Text, nullable=False),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'workspace_id'],
            ['cap_quality.workspaces.client_id', 'cap_quality.workspaces.tenant_id',
             'cap_quality.workspaces.workspace_id']),
        schema='cap_quality')

"""04.96: private immutable witnesses of actual sanitized source READs."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision='0026'
down_revision='0025'
branch_labels=None
depends_on=None
migration_kind='expand'


def upgrade():
    op.create_table('source_captures',
        sa.Column('client_id',sa.Text,primary_key=True),sa.Column('tenant_id',sa.Text,primary_key=True),
        sa.Column('capture_id',sa.Text,primary_key=True),sa.Column('workspace_id',sa.Text,nullable=False),
        sa.Column('owner_subject_id',sa.Text,nullable=False),sa.Column('kind',sa.Text,nullable=False),
        sa.Column('metadata',JSONB,nullable=False),sa.Column('payload',JSONB,nullable=False),
        sa.Column('sha256',sa.Text,nullable=False),
        sa.ForeignKeyConstraint(['client_id','tenant_id','workspace_id'],
            ['cap_quality.workspaces.client_id','cap_quality.workspaces.tenant_id','cap_quality.workspaces.workspace_id']),
        sa.CheckConstraint("kind IN ('sql','http','woocommerce')"),schema='cap_quality')

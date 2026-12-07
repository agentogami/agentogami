"""04.98: private immutable evaluation admission journal."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision='0025'
down_revision='0024'
branch_labels=None
depends_on=None
migration_kind='expand'


def upgrade():
    op.create_table('evaluation_jobs',
        sa.Column('client_id',sa.Text,primary_key=True),
        sa.Column('tenant_id',sa.Text,primary_key=True),
        sa.Column('op_id',sa.Text,primary_key=True),
        sa.Column('workspace_id',sa.Text,nullable=False),
        sa.Column('evaluation_id',sa.Text,nullable=False),
        sa.Column('idempotency_key',sa.Text,nullable=False),
        sa.Column('digest',sa.Text,nullable=False),sa.Column('claim',JSONB,nullable=False),
        sa.Column('claim_sha256',sa.Text,nullable=False),sa.Column('revision',sa.Integer,nullable=False),
        sa.Column('phase',sa.Text,nullable=False),
        sa.ForeignKeyConstraint(['client_id','tenant_id','workspace_id'],
            ['cap_quality.workspaces.client_id','cap_quality.workspaces.tenant_id','cap_quality.workspaces.workspace_id']),
        sa.UniqueConstraint('client_id','tenant_id','idempotency_key'),sa.UniqueConstraint('evaluation_id'),
        sa.CheckConstraint('revision >= 0'),
        sa.CheckConstraint("phase IN ('admitted','running','incomplete','completed')"),schema='cap_quality')
    op.create_table('evaluation_attempts',
        sa.Column('client_id',sa.Text,primary_key=True),sa.Column('tenant_id',sa.Text,primary_key=True),
        sa.Column('attempt_id',sa.Text,primary_key=True),sa.Column('op_id',sa.Text,nullable=False),
        sa.Column('workspace_id',sa.Text,nullable=False),sa.Column('evaluation_id',sa.Text,nullable=False),
        sa.Column('job_sha256',sa.Text,nullable=False),sa.Column('job_revision',sa.Integer,nullable=False),
        sa.Column('claim',JSONB,nullable=False),sa.Column('claim_sha256',sa.Text,nullable=False),
        sa.Column('session_id',sa.Text,nullable=False),sa.Column('request_key',sa.Text,nullable=False),
        sa.Column('phase',sa.Text,nullable=False),
        sa.ForeignKeyConstraint(['client_id','tenant_id','workspace_id'],
            ['cap_quality.workspaces.client_id','cap_quality.workspaces.tenant_id','cap_quality.workspaces.workspace_id']),
        sa.ForeignKeyConstraint(['client_id','tenant_id','op_id'],
            ['cap_quality.evaluation_jobs.client_id','cap_quality.evaluation_jobs.tenant_id','cap_quality.evaluation_jobs.op_id']),
        sa.UniqueConstraint('client_id','tenant_id','session_id'),
        sa.UniqueConstraint('client_id','tenant_id','request_key'),
        sa.CheckConstraint('job_revision >= 0'),sa.CheckConstraint("phase = 'pending'"),schema='cap_quality')

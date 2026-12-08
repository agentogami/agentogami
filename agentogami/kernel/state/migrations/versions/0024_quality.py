"""04.95 / quality4 / protected data and the scoped world journal."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0024'
down_revision = '0023'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def scope_columns():
    return [sa.Column('client_id',sa.Text,primary_key=True),sa.Column('tenant_id',sa.Text,primary_key=True)]


def root_fk():
    return sa.ForeignKeyConstraint(['client_id','tenant_id','workspace_id'],
        ['cap_quality.workspaces.client_id','cap_quality.workspaces.tenant_id','cap_quality.workspaces.workspace_id'])


def upgrade():
    op.execute('CREATE SCHEMA IF NOT EXISTS cap_quality')
    op.create_table('workspaces',*scope_columns(),sa.Column('workspace_id',sa.Text,primary_key=True),
        sa.Column('owner_subject_id',sa.Text,nullable=False),sa.Column('revision',sa.Integer,nullable=False),
        sa.Column('state',sa.Text,nullable=False),sa.CheckConstraint("state IN ('active','deleting')"),
        sa.CheckConstraint('revision >= 0'),schema='cap_quality')
    op.create_table('drafts',*scope_columns(),sa.Column('draft_key',sa.Text,primary_key=True),
        sa.Column('workspace_id',sa.Text,nullable=False),sa.Column('draft_id',sa.Text,nullable=False),
        sa.Column('revision',sa.Integer,nullable=False),sa.Column('payload',JSONB,nullable=False),
        sa.Column('sha256',sa.Text,nullable=False),sa.Column('state',sa.Text,nullable=False),root_fk(),
        sa.CheckConstraint('revision >= 0'),sa.CheckConstraint("state IN ('draft','approved','quarantined','retired')"),
        schema='cap_quality')
    op.create_table('versions',*scope_columns(),sa.Column('version_key',sa.Text,primary_key=True),
        sa.Column('workspace_id',sa.Text,nullable=False),sa.Column('version_id',sa.Text,nullable=False),
        sa.Column('revision',sa.Integer,nullable=False),sa.Column('kind',sa.Text,nullable=False),
        sa.Column('payload',JSONB,nullable=False),sa.Column('sha256',sa.Text,nullable=False),
        sa.Column('approval_id',sa.Text,nullable=False),sa.Column('op_id',sa.Text,nullable=False),
        sa.Column('state',sa.Text,nullable=False),root_fk(),sa.CheckConstraint('revision >= 0'),
        sa.CheckConstraint("kind IN ('case','set','fixture')"),
        sa.CheckConstraint("state IN ('approved','quarantined','retired')"),schema='cap_quality')
    op.create_table('worlds',*scope_columns(),sa.Column('world_id',sa.Text,primary_key=True),
        sa.Column('workspace_id',sa.Text,nullable=False),sa.Column('revision',sa.Integer,nullable=False),
        sa.Column('agent_spec_ref',JSONB,nullable=False),sa.Column('run_id',sa.Text,nullable=False),
        sa.Column('generation',sa.Integer,nullable=False),sa.Column('fixture_version_id',sa.Text,nullable=False),
        sa.Column('fixture_sha256',sa.Text,nullable=False),sa.Column('resource_name',sa.Text,nullable=False),
        sa.Column('phase',sa.Text,nullable=False),root_fk(),sa.UniqueConstraint('resource_name'),
        sa.CheckConstraint('revision >= 0 AND generation >= 0'),
        sa.CheckConstraint("phase IN ('reserved','ready','cleanup_pending','dropped')"),schema='cap_quality')

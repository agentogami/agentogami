"""04.90 / brain-growth 4.7: durable deterministic results, forward only."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table('results',
        *(sa.Column(k,sa.Text,nullable=False) for k in ('client_id','tenant_id','result_id','owner_subject_id',
            'task_id','run_id','op_id','criteria_hash','gate','result')),
        *(sa.Column(k,sa.Integer,nullable=False) for k in ('revision','task_revision','files_revision')),
        sa.Column('members',JSONB,nullable=False), sa.Column('evidence',JSONB,nullable=False),
        sa.Column('receipt',JSONB,nullable=False), sa.Column('judge_attempt',sa.Text),
        sa.PrimaryKeyConstraint('client_id','tenant_id','result_id',name='pk_ver_results'),
        sa.CheckConstraint("result IN ('unverified','failed','passed')",name='ck_ver_result'),
        sa.CheckConstraint('revision >= 0 AND task_revision >= 0 AND files_revision >= 0',name='ck_ver_revisions'),
        schema='cap_ver')

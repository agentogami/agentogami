"""04.80 / brain-growth4.6: scoped schedules, durable receipts and occurrences.

Forward-only expansion after the execution egress and verification revisions.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def common():
    return [sa.Column('client_id',sa.Text,nullable=False), sa.Column('tenant_id',sa.Text,nullable=False),
            sa.Column('revision',sa.Integer,nullable=False)]


def upgrade():
    op.create_table('schedules',*common(), sa.Column('schedule_id',sa.Text,nullable=False),
        sa.Column('subject_id',sa.Text,nullable=False), sa.Column('creator',JSONB,nullable=False),
        sa.Column('trigger_principal',JSONB,nullable=False), sa.Column('cadence',JSONB,nullable=False),
        sa.Column('timezone',sa.Text,nullable=False), sa.Column('task',sa.Text), sa.Column('prompt',sa.Text),
        sa.Column('allowed_tools',JSONB,nullable=False), sa.Column('missed_policy',sa.Text,nullable=False),
        sa.Column('expires_at',sa.Text,nullable=False), sa.Column('state',sa.Text,nullable=False),
        sa.Column('creation_key',sa.Text,nullable=False), sa.Column('fingerprint',sa.Text,nullable=False),
        sa.PrimaryKeyConstraint('client_id','tenant_id','schedule_id',name='pk_trg_schedules'),
        sa.UniqueConstraint('client_id','tenant_id','creation_key',name='uq_trg_creation'),
        sa.CheckConstraint("revision >= 0 AND state IN ('active','paused','cancelled') AND missed_policy IN ('skip','run_once')",name='ck_trg_state'),
        sa.CheckConstraint('(task IS NULL) <> (prompt IS NULL)',name='ck_trg_target'),schema='cap_trg')
    op.create_table('receipts',*common(), sa.Column('receipt_id',sa.Text,nullable=False),
        sa.Column('schedule_id',sa.Text,nullable=False), sa.Column('tool',sa.Text,nullable=False),
        sa.Column('mutation_key',sa.Text,nullable=False), sa.Column('fingerprint',sa.Text,nullable=False),
        sa.Column('result',JSONB,nullable=False),
        sa.PrimaryKeyConstraint('client_id','tenant_id','receipt_id',name='pk_trg_receipts'),
        sa.UniqueConstraint('client_id','tenant_id','schedule_id','tool','mutation_key',name='uq_trg_receipt_key'),
        sa.ForeignKeyConstraint(['client_id','tenant_id','schedule_id'],
            ['cap_trg.schedules.client_id','cap_trg.schedules.tenant_id','cap_trg.schedules.schedule_id'],name='fk_trg_receipt_schedule'),
        sa.CheckConstraint('revision >= 0',name='ck_trg_receipt_revision'),schema='cap_trg')
    op.create_table('occurrences',*common(), sa.Column('occurrence_id',sa.Text,nullable=False),
        sa.Column('schedule_id',sa.Text,nullable=False), sa.Column('scheduled_for',sa.Text,nullable=False),
        sa.Column('request_key',sa.Text,nullable=False), sa.Column('run_id',sa.Text),
        sa.Column('status',sa.Text,nullable=False), sa.Column('delivery_status',sa.Text,nullable=False),
        sa.PrimaryKeyConstraint('client_id','tenant_id','occurrence_id',name='pk_trg_occurrences'),
        sa.UniqueConstraint('client_id','tenant_id','schedule_id','scheduled_for',name='uq_trg_occurrence_slot'),
        sa.UniqueConstraint('client_id','tenant_id','request_key',name='uq_trg_request_key'),
        sa.ForeignKeyConstraint(['client_id','tenant_id','schedule_id'],
            ['cap_trg.schedules.client_id','cap_trg.schedules.tenant_id','cap_trg.schedules.schedule_id'],name='fk_trg_occurrence_schedule'),
        sa.CheckConstraint('revision >= 0',name='ck_trg_occurrence_revision'),schema='cap_trg')

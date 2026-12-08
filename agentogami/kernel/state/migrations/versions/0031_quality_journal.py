"""04.98-J: private evaluation journal v2 (progress of each attempt; one terminal report per job).

Additive and forward-only, like 0026/0029. 0025's evaluation_jobs and evaluation_attempts are neither
altered nor backfilled (an attempt reservation stays an immutable pending row). Progress of each attempt
(started with run id, finished with outcome) and the one terminal report per job live in two new empty
tables under the same workspace root.

evaluation_attempts.phase stays 'pending' forever: it is only a reservation marker; an attempt's real
phase is derived from its evaluation_attempt_states row (none = pending).

An expand step that follows contract 0030: routine `agentogami migrate` stops at 0029 (it never crosses a
contract boundary to reach a later expand, migrate._apply), and `agentogami migrate --contract` applies 0030
and then this revision in its one outer transaction. Same create_table shape as 0026/0029 (SQLAlchemy
applies the test schema map to create_table).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0031'
down_revision = '0030'
branch_labels = None
depends_on = None
migration_kind = 'expand'

_ROOT = (['client_id', 'tenant_id', 'workspace_id'],
         ['cap_quality.workspaces.client_id', 'cap_quality.workspaces.tenant_id',
          'cap_quality.workspaces.workspace_id'])
_JOB = (['client_id', 'tenant_id', 'op_id'],
        ['cap_quality.evaluation_jobs.client_id', 'cap_quality.evaluation_jobs.tenant_id',
         'cap_quality.evaluation_jobs.op_id'])


def upgrade():
    op.create_table('evaluation_attempt_states',
        sa.Column('client_id', sa.Text, primary_key=True),
        sa.Column('tenant_id', sa.Text, primary_key=True),
        sa.Column('attempt_id', sa.Text, primary_key=True),
        sa.Column('op_id', sa.Text, nullable=False),
        sa.Column('workspace_id', sa.Text, nullable=False),
        sa.Column('evaluation_id', sa.Text, nullable=False),
        sa.Column('case_index', sa.Integer, nullable=False),
        sa.Column('role', sa.Text, nullable=False),
        sa.Column('retry', sa.Integer, nullable=False),
        sa.Column('phase', sa.Text, nullable=False),
        sa.Column('run_id', sa.Text),
        sa.Column('outcome', JSONB),
        sa.Column('outcome_sha256', sa.Text),
        sa.Column('usage', JSONB),
        sa.Column('active_time_s', sa.Float),
        sa.ForeignKeyConstraint(*_ROOT),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'attempt_id'],
            ['cap_quality.evaluation_attempts.client_id', 'cap_quality.evaluation_attempts.tenant_id',
             'cap_quality.evaluation_attempts.attempt_id']),
        sa.ForeignKeyConstraint(*_JOB),
        sa.UniqueConstraint('client_id', 'tenant_id', 'op_id', 'case_index', 'role', 'retry'),
        sa.UniqueConstraint('client_id', 'tenant_id', 'run_id'),
        sa.CheckConstraint('case_index >= 0'),
        sa.CheckConstraint("role IN ('case','judge')"),
        sa.CheckConstraint('retry IN (0,1)'),
        sa.CheckConstraint("phase IN ('started','finished')"),
        sa.CheckConstraint("phase <> 'started' OR (run_id IS NOT NULL AND outcome IS NULL)"),
        sa.CheckConstraint("phase <> 'finished' OR (outcome IS NOT NULL AND outcome_sha256 IS NOT NULL "
            "AND usage IS NOT NULL AND active_time_s IS NOT NULL)"),
        schema='cap_quality')
    op.create_table('evaluation_reports',
        sa.Column('client_id', sa.Text, primary_key=True),
        sa.Column('tenant_id', sa.Text, primary_key=True),
        sa.Column('op_id', sa.Text, primary_key=True),
        sa.Column('workspace_id', sa.Text, nullable=False),
        sa.Column('evaluation_id', sa.Text, nullable=False),
        sa.Column('phase', sa.Text, nullable=False),
        sa.Column('report', JSONB, nullable=False),
        sa.Column('report_sha256', sa.Text, nullable=False),
        sa.ForeignKeyConstraint(*_ROOT),
        sa.ForeignKeyConstraint(*_JOB),
        sa.UniqueConstraint('evaluation_id'),
        sa.CheckConstraint("phase IN ('completed','incomplete')"),
        schema='cap_quality')


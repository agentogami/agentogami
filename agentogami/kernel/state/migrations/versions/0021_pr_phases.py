"""04.54 / design 8.3: private publication intents and receipts, forward only."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0021'
down_revision = '0020'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # Same pre-effect intent discipline as 0013_execution_journal. Dispatch
    # remains sole writer of operation/approval/budget/reconciliation outcomes.
    op.create_table('pr_phases',
        *(sa.Column(name, sa.Text, nullable=False) for name in
            ('client_id', 'tenant_id', 'op_id', 'digest', 'step', 'state')),
        sa.Column('request', JSONB, nullable=False), sa.Column('receipt', JSONB),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'op_id', 'step', name='pk_pr_phases'),
        sa.CheckConstraint("state IN ('begun','finished')", name='ck_pr_phase_state'),
        sa.CheckConstraint("(state = 'begun') = (receipt IS NULL)", name='ck_pr_phase_receipt'),
        schema='cap_exec')

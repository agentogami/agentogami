"""The money caps the operator sets in the admin panel (`budget_caps`, one row per client; design sections 8.1, 9.1, 9.2).

The files give the starting caps (`budget.per_deployment_day` in the spec, `budget.principal_day` in the deploy file, the paid plan
in `deploy/<env>.plans.yaml`). Once an operator saves, this row's amounts replace them at run time, with no restart: the platform's
day cap, the trial and the paid per-client day caps, in integer micro-units of the deployment's currency, and the accounts on the
paid plan. A NULL amount is a scope the files turn off (or no paid plan). Every cap stays finite and above zero (design 9.1).
`revision` counts the saves (a stale save is refused, `kernel/budget/caps.py`); `updated_by` and `updated_at` say who and when.

The row is the client's, with the reserved tenant `*` (state-events.md section 4, Client-wide rows). Its one writer is budget
(`state/writers.py`). Forward-only and an expand step: a new table nothing older reads, so an older binary keeps the file caps.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0043'
down_revision = '0042'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'budget_caps',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('currency', sa.Text(), nullable=False),
        sa.Column('platform_day', sa.BigInteger(), nullable=True),
        sa.Column('trial_day', sa.BigInteger(), nullable=True),
        sa.Column('paid_day', sa.BigInteger(), nullable=True),
        sa.Column('paid_accounts', JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('updated_by', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', name='pk_budget_caps'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_budget_caps_client_wide'),
        sa.CheckConstraint('platform_day IS NULL OR platform_day > 0', name='ck_budget_caps_platform_day'),
        sa.CheckConstraint('trial_day IS NULL OR trial_day > 0', name='ck_budget_caps_trial_day'),
        sa.CheckConstraint('paid_day IS NULL OR paid_day > 0', name='ck_budget_caps_paid_day'),
        sa.CheckConstraint("jsonb_typeof(paid_accounts) = 'array'", name='ck_budget_caps_paid_accounts'),
        sa.CheckConstraint('revision >= 1', name='ck_budget_caps_revision'),
    )

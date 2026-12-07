"""migration 0058: `approval_rules`, the rules the client's staff set so dispatch approves matching writes by code.

One row per rule of a live agent's deployment (its own database), in the tenant of the deployment's staff identity, which is
the tenant of its visitors' runs (consume compares the two). The row names the exact tool and version, the conditions (JSON, the
closed set of `kernel/policy/approval_rules.py`), the daily count limit (required: `max_per_day >= 1`), an optional amount
limit (its argument and daily sum, together), an optional expiry, who set it (the Studio member) and through which staff
identity, its state (`on` or `off`) and a revision that every change bumps. A deleted rule's row is removed; the approvals it
decided keep its id, revision and setter in their own decider and note.

The limits are counted from existing rows, never kept here: the approvals a rule decided (`approvals.decided_by` =
`rule:<rule_id>`, in the window) and their operations' arguments. Admission locks this row (`FOR UPDATE`) before it counts, so two
calls racing for a rule's last unit are serialized (lock order: after the run, before budget scope rows).

Its one writer is policy (`state/writers.py`; `kernel/policy/approval_rule_rows.py`). Forward-only and an expand step: a new
table nothing older reads, so an older binary runs on this schema unchanged.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0058'
down_revision = '0057'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'approval_rules',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('rule_id', sa.Text(), nullable=False),
        sa.Column('tool', sa.Text(), nullable=False),
        sa.Column('tool_version', sa.Text(), nullable=False),
        sa.Column('conditions', postgresql.JSONB(), nullable=False),
        sa.Column('max_per_day', sa.Integer(), nullable=False),
        sa.Column('amount_arg', sa.Text(), nullable=True),
        sa.Column('max_amount_per_day', sa.Double(), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('set_by', sa.Text(), nullable=False),
        sa.Column('staff_subject', sa.Text(), nullable=False),
        sa.Column('state', sa.Text(), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('rule_id', name='pk_approval_rules'),
        sa.CheckConstraint("tenant_id <> '*'", name='ck_approval_rules_tenant'),
        sa.CheckConstraint("tool <> '' AND tool_version <> '' AND set_by <> '' AND staff_subject <> ''",
                           name='ck_approval_rules_names'),
        sa.CheckConstraint('max_per_day >= 1', name='ck_approval_rules_count_limit'),
        sa.CheckConstraint('(amount_arg IS NULL) = (max_amount_per_day IS NULL) AND '
                           '(max_amount_per_day IS NULL OR max_amount_per_day > 0)', name='ck_approval_rules_amount_limit'),
        sa.CheckConstraint("state IN ('on', 'off')", name='ck_approval_rules_state'),
        sa.CheckConstraint('revision >= 0', name='ck_approval_rules_revision'),
    )
    op.create_index('ix_approval_rules_tool', 'approval_rules', ['client_id', 'tenant_id', 'tool'])

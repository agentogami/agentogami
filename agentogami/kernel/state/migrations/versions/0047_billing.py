"""Plans, credits, top-ups and affiliates (spec docs/refactor/specs/billing-credits-affiliates.md B2, B5; design section 8.1).

Three things, all additive (an expand step: nothing older reads them, so an older binary keeps working):

- the billing library's own tables, `bk_*` (billingkit 0.2.0, an optional external billing plugin (`billingkit`)): accounts,
  subscriptions, credit grants and holds, usage, the ledger, the webhook log, and the promotion and affiliate tables. They are written
  here as explicit DDL from `billingkit.db.metadata` (never `create_all` at run time); `tests/hosts/test_billing_migration.py` makes
  the migrated schema equal that metadata, so a library change that is not carried into a revision fails there. Their only writer is
  billingkit, called from `hosts/billing.py` and the modules it hands the service to; they are not in `kernel/state/tables.py`, and the
  kernel never imports billingkit (import-linter). No foreign key reaches a kernel table, so no lock order is added (state/lock_order.py);
- `budget_caps.subscribed_accounts` (JSONB list, default `[]`): the accounts whose subscription is active on a paid plan. They have the
  paid day cap beside the hand-marked `paid_accounts`. Its only writer is `kernel/budget/caps.py` (`set_subscribed`);
- `google_invites.removed_at` (nullable): the admin removed this person. The row is kept so that open sign-up (B9) does not make them again; the
  admin re-adding them clears it. Its only writer stays `kernel/policy/google_invites.py`;
- `billing_agent_cursors` (B5): one row per live agent, the cursor up to which the platform has pulled the agent's usage report.
  Its only writer is `hosts/billing_agents.py`. A host table, so it carries no tenancy columns and is not in `state/writers.py`.

Forward-only: no downgrade.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0047'
down_revision = '0046'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.add_column('google_invites', sa.Column('removed_at', sa.DateTime(timezone=True), nullable=True))   # review round 1: a removal is a mark
    op.add_column('budget_caps', sa.Column('subscribed_accounts', JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")))
    op.create_check_constraint('ck_budget_caps_subscribed_accounts', 'budget_caps', "jsonb_typeof(subscribed_accounts) = 'array'")
    op.create_table(
        'billing_agent_cursors',
        sa.Column('workspace_id', sa.Text(), nullable=False),
        sa.Column('cursor', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('workspace_id', name='pk_billing_agent_cursors'),
        sa.CheckConstraint("workspace_id <> ''", name='ck_billing_agent_cursors_workspace'),
    )
    op.create_table(
        'bk_accounts',
        sa.Column('id', sa.String(128), primary_key=True),
        sa.Column('email', sa.String(320)),
        sa.Column('stripe_customer_id', sa.String(255)),
        sa.Column('cycle_anchor', sa.DateTime(timezone=True), nullable=False),
        sa.Column('trial_used', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
        sa.Column('meta', JSONB()),
        sa.UniqueConstraint('stripe_customer_id'),
    )
    op.create_table(
        'bk_affiliates',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('code', sa.String(64), nullable=False),
        sa.Column('name', sa.String(200), nullable=False),
        sa.Column('email', sa.String(320)),
        sa.Column('account_id', sa.String(128)),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('terms', JSONB()),
        sa.Column('payout_method', sa.String(32)),
        sa.Column('payout_details', JSONB()),
        sa.Column('clicks', sa.BigInteger(), nullable=False),
        sa.Column('notes', sa.String(2000)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('account_id'),
        sa.UniqueConstraint('code'),
    )
    op.create_table(
        'bk_campaigns',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('name', sa.String(200), nullable=False),
        sa.Column('description', sa.String(500)),
        sa.Column('discount', JSONB(), nullable=False),
        sa.Column('plans', JSONB()),
        sa.Column('starts_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('ends_at', sa.DateTime(timezone=True)),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('redemptions', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
    )
    op.create_table(
        'bk_settings',
        sa.Column('key', sa.String(64), primary_key=True),
        sa.Column('value', JSONB(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        'bk_webhook_events',
        sa.Column('id', sa.String(255), primary_key=True),
        sa.Column('type', sa.String(128), nullable=False),
        sa.Column('result', sa.String(32), nullable=False),
        sa.Column('processed_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        'bk_commissions',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('affiliate_id', sa.String(32), sa.ForeignKey('bk_affiliates.id', ondelete='CASCADE'), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('gross_amount', sa.BigInteger(), nullable=False),
        sa.Column('amount', sa.BigInteger(), nullable=False),
        sa.Column('reversed_amount', sa.BigInteger(), nullable=False),
        sa.Column('base_amount', sa.BigInteger(), nullable=False),
        sa.Column('rate', sa.String(16)),
        sa.Column('referral_id', sa.String(32)),
        sa.Column('account_id', sa.String(128)),
        sa.Column('invoice_id', sa.String(255)),
        sa.Column('payment_ref', sa.String(255)),
        sa.Column('subscription_id', sa.String(255)),
        sa.Column('plan_key', sa.String(64)),
        sa.Column('interval', sa.String(16)),
        sa.Column('payout_id', sa.String(32)),
        sa.Column('note', sa.String(255)),
        sa.Column('available_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
        sa.Column('meta', JSONB()),
        sa.UniqueConstraint('invoice_id'),
    )
    op.create_index('ix_bk_commissions_affiliate_status', 'bk_commissions', ['affiliate_id', 'status'])
    op.create_index('ix_bk_commissions_payment_ref', 'bk_commissions', ['payment_ref'])
    op.create_index('ix_bk_commissions_payout_id', 'bk_commissions', ['payout_id'])
    op.create_index('ix_bk_commissions_status_available', 'bk_commissions', ['status', 'available_at'])
    op.create_table(
        'bk_grants',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('account_id', sa.String(128), sa.ForeignKey('bk_accounts.id', ondelete='CASCADE'), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('plan_key', sa.String(64)),
        sa.Column('amount', sa.BigInteger(), nullable=False),
        sa.Column('remaining', sa.BigInteger(), nullable=False),
        sa.Column('revoked', sa.BigInteger(), nullable=False),
        sa.Column('priority', sa.Integer(), nullable=False),
        sa.Column('window_start', sa.DateTime(timezone=True)),
        sa.Column('expires_at', sa.DateTime(timezone=True)),
        sa.Column('voided_at', sa.DateTime(timezone=True)),
        sa.Column('source', sa.String(32)),
        sa.Column('source_id', sa.String(255)),
        sa.Column('external_ref', sa.String(255)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('meta', JSONB()),
        sa.UniqueConstraint('account_id', 'kind', 'source_id', name='uq_bk_grants_source'),
    )
    op.create_index('ix_bk_grants_account_live', 'bk_grants', ['account_id', 'voided_at', 'expires_at'])
    op.create_index('ix_bk_grants_external_ref', 'bk_grants', ['external_ref'])
    op.create_table(
        'bk_holds',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('account_id', sa.String(128), sa.ForeignKey('bk_accounts.id', ondelete='CASCADE'), nullable=False),
        sa.Column('amount', sa.BigInteger(), nullable=False),
        sa.Column('action', sa.String(128)),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('meta', JSONB()),
    )
    op.create_index('ix_bk_holds_account_id', 'bk_holds', ['account_id'])
    op.create_table(
        'bk_ledger',
        sa.Column('id', sa.BigInteger(), primary_key=True),
        sa.Column('account_id', sa.String(128), sa.ForeignKey('bk_accounts.id', ondelete='CASCADE'), nullable=False),
        sa.Column('entry_type', sa.String(16), nullable=False),
        sa.Column('delta', sa.BigInteger(), nullable=False),
        sa.Column('grant_id', sa.String(32)),
        sa.Column('usage_id', sa.String(32)),
        sa.Column('note', sa.String(255)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_bk_ledger_account_created', 'bk_ledger', ['account_id', 'created_at'])
    op.create_table(
        'bk_payouts',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('affiliate_id', sa.String(32), sa.ForeignKey('bk_affiliates.id', ondelete='CASCADE'), nullable=False),
        sa.Column('amount', sa.BigInteger(), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('method', sa.String(32)),
        sa.Column('details', JSONB()),
        sa.Column('reference', sa.String(255)),
        sa.Column('note', sa.String(255)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('paid_at', sa.DateTime(timezone=True)),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
    )
    op.create_index('ix_bk_payouts_affiliate_id', 'bk_payouts', ['affiliate_id'])
    op.create_table(
        'bk_referrals',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('affiliate_id', sa.String(32), sa.ForeignKey('bk_affiliates.id', ondelete='CASCADE'), nullable=False),
        sa.Column('account_id', sa.String(128), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('source', sa.String(32)),
        sa.Column('attached_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('converted_at', sa.DateTime(timezone=True)),
        sa.Column('subscription_id', sa.String(255)),
        sa.UniqueConstraint('account_id'),
    )
    op.create_index('ix_bk_referrals_affiliate_id', 'bk_referrals', ['affiliate_id'])
    op.create_table(
        'bk_subscriptions',
        sa.Column('id', sa.String(255), primary_key=True),
        sa.Column('account_id', sa.String(128), sa.ForeignKey('bk_accounts.id', ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(32), nullable=False),
        sa.Column('plan_key', sa.String(64)),
        sa.Column('interval', sa.String(16)),
        sa.Column('price_id', sa.String(255)),
        sa.Column('item_id', sa.String(255)),
        sa.Column('billing_cycle_anchor', sa.DateTime(timezone=True)),
        sa.Column('current_period_start', sa.DateTime(timezone=True)),
        sa.Column('current_period_end', sa.DateTime(timezone=True)),
        sa.Column('cancel_at_period_end', sa.Boolean(), nullable=False),
        sa.Column('cancel_at', sa.DateTime(timezone=True)),
        sa.Column('canceled_at', sa.DateTime(timezone=True)),
        sa.Column('ended_at', sa.DateTime(timezone=True)),
        sa.Column('trial_start', sa.DateTime(timezone=True)),
        sa.Column('trial_end', sa.DateTime(timezone=True)),
        sa.Column('past_due_since', sa.DateTime(timezone=True)),
        sa.Column('schedule_id', sa.String(255)),
        sa.Column('pending_plan_key', sa.String(64)),
        sa.Column('pending_interval', sa.String(16)),
        sa.Column('pending_effective_at', sa.DateTime(timezone=True)),
        sa.Column('stripe_created', sa.DateTime(timezone=True)),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
    )
    op.create_index('ix_bk_subscriptions_account_id', 'bk_subscriptions', ['account_id'])
    op.create_table(
        'bk_usage',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('account_id', sa.String(128), sa.ForeignKey('bk_accounts.id', ondelete='CASCADE'), nullable=False),
        sa.Column('action', sa.String(128)),
        sa.Column('requested', sa.BigInteger(), nullable=False),
        sa.Column('amount', sa.BigInteger(), nullable=False),
        sa.Column('shortfall', sa.BigInteger(), nullable=False),
        sa.Column('idempotency_key', sa.String(255)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('meta', JSONB()),
        sa.UniqueConstraint('account_id', 'idempotency_key', name='uq_bk_usage_idem'),
    )
    op.create_index('ix_bk_usage_account_created', 'bk_usage', ['account_id', 'created_at'])

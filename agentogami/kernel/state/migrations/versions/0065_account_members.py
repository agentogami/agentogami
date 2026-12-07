"""migration 0065: `account_members`, the people the owner of an account invites into it (team invites, part 1).

One row per (client, team account, email): the verified Google `email` (ASCII, lowercase), the `member` id made from it
(`invite_account(email)`, never the email), who invited and when, `expires_at` (a pending invitation lasts 14 days), `accepted_at`
(the person's own Join or first sign-in), `removed_at` and `removed_by` (both or neither: the owner's removal or cancellation, or the
person leaving) and `revision` (each change adds one). The account is the row's `tenant_id` and is a real account, never the
client-wide `*`. A partial unique index allows ONE live accepted membership per email per client: one account at a time, so two Joins
at once give one membership. Nothing secret.

Its one writer is policy (`state/writers.py`; `kernel/policy/account_members.py`). Forward-only and an expand step: a new table
nothing older reads, no backfill; an older binary ignores it, and members then sign in to their own account or are refused.
"""
from alembic import op
import sqlalchemy as sa

revision = '0065'
down_revision = '0064'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'account_members',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('email', sa.Text(), nullable=False),
        sa.Column('member', sa.Text(), nullable=False),
        sa.Column('invited_by', sa.Text(), nullable=False),
        sa.Column('invited_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('accepted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('removed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('removed_by', sa.Text(), nullable=True),
        sa.Column('revision', sa.Integer(), nullable=False, server_default=sa.text('1')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'email', name='pk_account_members'),
        sa.CheckConstraint("tenant_id <> '' AND tenant_id <> '*'", name='ck_account_members_account'),
        sa.CheckConstraint("member <> '' AND member <> '*' AND member <> tenant_id", name='ck_account_members_member'),
        sa.CheckConstraint("email = lower(email) AND email ~ '^[ -~]+$' AND email <> ''", name='ck_account_members_email'),
        sa.CheckConstraint('(removed_at IS NULL) = (removed_by IS NULL)', name='ck_account_members_removal'),
        sa.CheckConstraint('expires_at > invited_at', name='ck_account_members_expiry'),
        sa.CheckConstraint('revision >= 1', name='ck_account_members_revision'),
    )
    op.create_index('uq_account_members_one_account', 'account_members', ['client_id', 'email'], unique=True,
                    postgresql_where=sa.text('accepted_at IS NOT NULL AND removed_at IS NULL'))

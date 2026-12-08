"""The people the admin invites from the panel to sign in with Google (`google_invites`; design section 8.1).

The deploy file's `identity.google.allow` lists the people who may sign in; the admin panel adds more without a file edit or a
restart. One row per invited person: the verified Google `email` (ASCII, lowercase), the `account` made from it (a deterministic
id, never the email itself), whether the person is an `admin`, who invited them and when. Nothing secret. The grant
every such person gets is `identity.google.invite_grant` in the deploy file, not this row.

The row is the client's, with the reserved tenant `*` (state-events.md section 4, Client-wide rows). Its one writer is policy
(`state/writers.py`; `kernel/policy/google_invites.py`). Forward-only and an expand step: a new table nothing older reads.
"""
from alembic import op
import sqlalchemy as sa

revision = '0044'
down_revision = '0043'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'google_invites',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('email', sa.Text(), nullable=False),
        sa.Column('account', sa.Text(), nullable=False),
        sa.Column('admin', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('invited_by', sa.Text(), nullable=False),
        sa.Column('invited_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'email', name='pk_google_invites'),
        sa.UniqueConstraint('client_id', 'account', name='uq_google_invites_account'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_google_invites_client_wide'),
        sa.CheckConstraint("email = lower(email) AND email ~ '^[ -~]+$' AND email <> ''", name='ck_google_invites_email'),
        sa.CheckConstraint("account <> '' AND account <> '*'", name='ck_google_invites_account'),
    )

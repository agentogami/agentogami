"""Public agent addresses and developer keys (`agent_addresses`, `developer_keys`, `developer_key_days`; design section 8.1).

A live agent gets one public address on the platform, `https://<platform>/agents/<slug>/v1`, and its owner can make API keys
for it. Three client-wide tables (the reserved tenant `*`, state-events.md section 4, Client-wide rows; as 0044):

- `agent_addresses`: one row per workspace, the `slug` its public address uses (never reused, unique across the platform), and
  `retired_at`, set when the workspace is retired (its keys are revoked at the same time; the row stays so the slug is never reused);
- `developer_keys`: one row per key, the `alk_` key held only as its `secret_sha256` (never the key), a 12-hex `key_id` that
  names the key everywhere else (the agent's principal is `developer-key:<key_id>`), a name and a hint (the last four characters),
  who made it and when, when it last served a request, how many requests it has served and when it was revoked;
- `developer_key_days`: the requests a key served and the requests refused for its limits, per UTC day, for the Connect panel's
  30-day counts. The platform's gateway counts in memory and flushes every few seconds.

No foreign keys: a parent-row lock would sit outside the lock order (`state/lock_order.py`). The single writer of all three is
policy (`state/writers.py`; `kernel/policy/developer_keys.py`). Forward-only and an expand step: new tables nothing older reads.
"""
from alembic import op
import sqlalchemy as sa

revision = '0046'
down_revision = '0045'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'agent_addresses',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('workspace_id', sa.Text(), nullable=False),
        sa.Column('slug', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('retired_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('client_id', 'workspace_id', name='pk_agent_addresses'),
        sa.UniqueConstraint('slug', name='uq_agent_addresses_slug'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_agent_addresses_client_wide'),
        sa.CheckConstraint("workspace_id <> ''", name='ck_agent_addresses_workspace'),
        sa.CheckConstraint("slug ~ '^[a-z0-9][a-z0-9-]{0,62}$'", name='ck_agent_addresses_slug'),
    )
    op.create_table(
        'developer_keys',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('key_id', sa.Text(), nullable=False),
        sa.Column('workspace_id', sa.Text(), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('hint', sa.Text(), nullable=False),
        sa.Column('secret_sha256', sa.Text(), nullable=False),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('requests_total', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_by', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('client_id', 'key_id', name='pk_developer_keys'),
        sa.UniqueConstraint('secret_sha256', name='uq_developer_keys_secret'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_developer_keys_client_wide'),
        sa.CheckConstraint("key_id ~ '^[0-9a-f]{12}$'", name='ck_developer_keys_key_id'),
        sa.CheckConstraint("secret_sha256 ~ '^[0-9a-f]{64}$'", name='ck_developer_keys_digest'),
        sa.CheckConstraint("name <> '' AND char_length(name) <= 60", name='ck_developer_keys_name'),
        sa.CheckConstraint("char_length(hint) = 4", name='ck_developer_keys_hint'),
        sa.CheckConstraint("(revoked_at IS NULL) = (revoked_by IS NULL)", name='ck_developer_keys_revoked'),
        sa.CheckConstraint("requests_total >= 0", name='ck_developer_keys_requests'),
    )
    op.create_index('ix_developer_keys_workspace', 'developer_keys', ['client_id', 'workspace_id'])
    op.create_table(
        'developer_key_days',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('key_id', sa.Text(), nullable=False),
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('requests', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('rate_limited', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'key_id', 'day', name='pk_developer_key_days'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_developer_key_days_client_wide'),
        sa.CheckConstraint("requests >= 0 AND rate_limited >= 0", name='ck_developer_key_days_counts'),
    )

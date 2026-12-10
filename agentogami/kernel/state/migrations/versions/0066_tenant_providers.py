"""migration 0066: `tenant_provider_credentials`, `workspace_model_defaults`, and `usage_daily_rollups` (WP3 F9).

Forward-only expand migration (no `downgrade()`, older binaries run untouched):
1. `tenant_provider_credentials` (host-owned, single writer `agentogami/hosts/tenant_providers.py`): envelope-encrypted
   (ChaCha20-Poly1305 DEK + KEK wrap) multi-tenant Cloud BYOK provider keys, isolated completely from 04.86 end-user
   tool credentials (`cap_credentials`).
2. `workspace_model_defaults` (host-owned, single writer `agentogami/hosts/tenant_providers.py`): per-tenant workspace
   defaults (`default_brain_model`, `default_llm`, `default_embedding`, `default_reranker`), `billing_mode`
   (`managed` | `byok` | `local`), and `byok_overage_opt_in`.
3. `usage_daily_rollups` (host-owned, single writer `agentogami/hosts/usage_ledger.py`): fast `<15ms` daily token,
   cache-hit, rerank-search, credit, and catalog-estimated cost aggregates across all 4 AI subsystems (`agent_llm`,
   `brain_eval`, `embedding`, `rerank`, plus `tool`), surviving workspace `outbox_events` erasure.
"""
from alembic import op
import sqlalchemy as sa

revision = '0066'
down_revision = '0065'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'tenant_provider_credentials',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('provider_id', sa.Text(), nullable=False),
        sa.Column('wire', sa.Text(), nullable=False),
        sa.Column('base_url', sa.Text(), nullable=True),
        sa.Column('key_version', sa.SmallInteger(), nullable=False, server_default=sa.text('1')),
        sa.Column('dek_wrapped', sa.LargeBinary(), nullable=False),
        sa.Column('ciphertext', sa.LargeBinary(), nullable=False),
        sa.Column('nonce', sa.LargeBinary(), nullable=False),
        sa.Column('key_suffix', sa.Text(), nullable=False),
        sa.Column('last_probe_status', sa.Text(), nullable=True),
        sa.Column('last_probe_ms', sa.Integer(), nullable=True),
        sa.Column('last_probed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_by', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'provider_id', name='pk_tenant_provider_credentials'),
        sa.CheckConstraint("tenant_id <> '' AND tenant_id <> '*'", name='ck_tenant_provider_credentials_tenant'),
        sa.CheckConstraint("wire IN ('anthropic', 'openai', 'gemini', 'rerank')", name='ck_tenant_provider_credentials_wire'),
        sa.CheckConstraint('key_version >= 1', name='ck_tenant_provider_credentials_key_version'),
    )

    op.create_table(
        'workspace_model_defaults',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('billing_mode', sa.Text(), nullable=False, server_default=sa.text("'managed'")),
        sa.Column('default_brain_model', sa.Text(), nullable=False),
        sa.Column('default_llm', sa.Text(), nullable=False),
        sa.Column('default_embedding', sa.Text(), nullable=False),
        sa.Column('default_reranker', sa.Text(), nullable=True),
        sa.Column('byok_overage_opt_in', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('updated_by', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', name='pk_workspace_model_defaults'),
        sa.CheckConstraint("tenant_id <> '' AND tenant_id <> '*'", name='ck_workspace_model_defaults_tenant'),
        sa.CheckConstraint("billing_mode IN ('managed', 'byok', 'local')", name='ck_workspace_model_defaults_billing_mode'),
    )

    op.create_table(
        'usage_daily_rollups',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('workspace_id', sa.Text(), nullable=False),
        sa.Column('day_utc', sa.Date(), nullable=False),
        sa.Column('category', sa.Text(), nullable=False),
        sa.Column('provider_id', sa.Text(), nullable=False),
        sa.Column('model_id', sa.Text(), nullable=False),
        sa.Column('billing_mode', sa.Text(), nullable=False),
        sa.Column('run_count', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('attempt_count', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('input_tokens', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('output_tokens', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('cache_read_tokens', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('cache_write_tokens', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('unit_count', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('credits_billed', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('est_provider_cost_micros', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint(
            'client_id', 'tenant_id', 'workspace_id', 'day_utc', 'category', 'provider_id', 'model_id', 'billing_mode',
            name='pk_usage_daily_rollups',
        ),
        sa.CheckConstraint(
            "category IN ('agent_llm', 'brain_eval', 'embedding', 'rerank', 'tool')",
            name='ck_usage_daily_rollups_category',
        ),
        sa.CheckConstraint(
            "billing_mode IN ('managed', 'byok', 'local')",
            name='ck_usage_daily_rollups_billing_mode',
        ),
        sa.CheckConstraint(
            'run_count >= 0 AND attempt_count >= 0 AND input_tokens >= 0 AND output_tokens >= 0 '
            'AND cache_read_tokens >= 0 AND cache_write_tokens >= 0 AND unit_count >= 0 AND credits_billed >= 0',
            name='ck_usage_daily_rollups_nonneg',
        ),
    )
    op.create_index(
        'ix_usage_daily_rollups_tenant_day',
        'usage_daily_rollups',
        ['client_id', 'tenant_id', 'day_utc'],
    )

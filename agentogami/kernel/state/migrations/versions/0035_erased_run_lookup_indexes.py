"""item 10 S9: lookup indexes on `erased_runs` (S7 review F2).

Every workspace custodian finds a workspace's runs after the runtime purge through `erased_runs.workspace_id`
(`kernel/policy/erasure.py:workspace_runs`, the events, budget and context helpers), and `check_conversation_owner`
asks whether a conversation was erased by `erased_runs.session_digest` on EVERY upload and start. The primary key
is (client_id, tenant_id, run_id), so both lookups scanned the tenant's receipts and the scan grows with every
erasure.

Two indexes on the empty-or-small receipt table, nothing read, moved or rewritten, no column touched: an expand
step that an older binary never notices (it never reads these indexes either) and `agentogami migrate` applies after
0034. Plain CREATE INDEX: the table is receipts only and is written only by the irreversible retirement
transaction, so the brief lock is not on a hot path.
"""
from alembic import op

revision = '0035'
down_revision = '0034'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_index('ix_erased_runs_session', 'erased_runs', ['client_id', 'tenant_id', 'session_digest'])
    op.create_index('ix_erased_runs_workspace', 'erased_runs', ['client_id', 'tenant_id', 'workspace_id'])

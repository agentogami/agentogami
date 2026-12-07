"""Per-person memory for built agents, in the agent's own Postgres (`cap_memory`).

Three new tables in a new capability schema, nothing older reads them, so an older binary is unaffected (expand):
`files` (the current revision of each memory file, per client, tenant, agent, folder and owner), `receipts` (the
idempotency record of each publication) and `session_indexes` (the frozen snapshot a conversation started with). Their
one writer is `agentogami/capabilities/memory/pg_store.py`. Forward-only, no downgrade.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0045'
down_revision = '0044'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def _root():
    return [sa.Column('client_id', sa.Text(), nullable=False), sa.Column('tenant_id', sa.Text(), nullable=False),
            sa.Column('agent', sa.Text(), nullable=False, server_default=''), sa.Column('folder', sa.Text(), nullable=False),
            sa.Column('owner', sa.Text(), nullable=False)]


def upgrade():
    # As in 0024: `create_table` follows the schema map; the test-only statement listener translates the CREATE SCHEMA.
    schema = 'cap_memory'
    op.execute('CREATE SCHEMA IF NOT EXISTS cap_memory')
    root = ('client_id', 'tenant_id', 'agent', 'folder', 'owner')
    op.create_table(
        'files', *_root(),
        sa.Column('path_key', sa.Text(), nullable=False), sa.Column('path', sa.Text(), nullable=False),
        sa.Column('version', sa.Text(), nullable=False), sa.Column('sha256', sa.Text(), nullable=False),
        sa.Column('size', sa.BigInteger(), nullable=False), sa.Column('content', sa.Text(), nullable=False),
        sa.Column('run_id', sa.Text(), nullable=False), sa.Column('person', sa.Text(), nullable=False),
        sa.Column('previous', sa.Text()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint(*root, 'path_key', name='pk_memory_files'),
        sa.CheckConstraint("folder IN ('user', 'tenant')", name='ck_memory_files_folder'),
        sa.CheckConstraint("(folder = 'user' AND owner <> '') OR (folder = 'tenant' AND owner = '')",
                           name='ck_memory_files_owner'),
        sa.CheckConstraint('size >= 0', name='ck_memory_files_size'), schema=schema)
    op.create_table(
        'receipts', *_root(),
        sa.Column('key', sa.Text(), nullable=False), sa.Column('fingerprint', sa.Text(), nullable=False),
        sa.Column('result', JSONB(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint(*root, 'key', name='pk_memory_receipts'),
        sa.CheckConstraint("folder IN ('user', 'tenant')", name='ck_memory_receipts_folder'), schema=schema)
    op.create_table(
        'session_indexes',
        sa.Column('client_id', sa.Text(), nullable=False), sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('agent', sa.Text(), nullable=False, server_default=''), sa.Column('owner', sa.Text(), nullable=False),
        sa.Column('session_id', sa.Text(), nullable=False), sa.Column('snapshot', JSONB(), nullable=False),
        sa.Column('snapshot_sha256', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'agent', 'owner', 'session_id', name='pk_memory_session_indexes'),
        schema=schema)

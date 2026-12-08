"""The OCR job of a knowledge source.

Additive and forward-only, like 0050 and 0051. One new table, `cap_knowledge.ocr_jobs`: at most one row per document source
(the source's own primary key), written by the knowledge store only (`KnowledgeStore.set_ocr_job` in the ingest's transaction, then
`claim_ocr_job` / `finish_ocr_job` / `replace_after_ocr` by the host's OCR worker). It names the source's content hash, the original
file's blob, and the pages the gate chose; the worker skips a job whose source has another hash by then. The foreign key to `sources`
is ON DELETE CASCADE, so a removed or erased source takes its job with it (P70 removal, the workspace erasure); a replaced source keeps
its row, which the next ingest of it rewrites or deletes.

Locking: CREATE TABLE and its index lock nothing that exists; the foreign key takes a SHARE ROW EXCLUSIVE lock on `sources` for the
length of this migration's transaction (writers wait, readers do not). No row is read or rewritten.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0052'
down_revision = '0051'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # As in 0037, 0050 and 0051: Alembic DDL does not apply SQLAlchemy's schema map, so use the same logical->physical lookup.
    bind = op.get_bind()
    schema = bind.get_execution_options().get('schema_translate_map', {}).get('cap_knowledge', 'cap_knowledge')
    op.create_table(
        'ocr_jobs',
        sa.Column('client_id', sa.Text, primary_key=True), sa.Column('tenant_id', sa.Text, primary_key=True),
        sa.Column('index_name', sa.Text, primary_key=True), sa.Column('source_id', sa.Text, primary_key=True),
        sa.Column('workspace_id', sa.Text),
        sa.Column('content_sha256', sa.Text, nullable=False),
        sa.Column('document', JSONB, nullable=False),
        sa.Column('pages', JSONB, nullable=False),
        sa.Column('state', sa.Text, nullable=False, server_default='pending'),
        sa.Column('reason', sa.Text),
        sa.Column('attempts', sa.Integer, nullable=False, server_default='0'),
        sa.Column('not_before', sa.DateTime(timezone=True)),
        sa.Column('lease_until', sa.DateTime(timezone=True)),
        sa.Column('result', JSONB),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name', 'source_id'],
                                [f'{schema}.sources.client_id', f'{schema}.sources.tenant_id',
                                 f'{schema}.sources.index_name', f'{schema}.sources.source_id'],
                                name='fk_knowledge_ocr_jobs_source', ondelete='CASCADE'),
        sa.CheckConstraint("state IN ('pending', 'running', 'done', 'failed', 'skipped')", name='ck_knowledge_ocr_state'),
        sa.CheckConstraint('attempts >= 0', name='ck_knowledge_ocr_attempts'),
        sa.CheckConstraint("jsonb_typeof(pages) = 'array' AND jsonb_typeof(document) = 'object'", name='ck_knowledge_ocr_json'),
        schema=schema)
    op.create_index('ix_knowledge_ocr_jobs_state', 'ocr_jobs', ['client_id', 'state', 'created_at'], schema=schema)

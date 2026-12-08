"""04.85 / D147; design8.1: explicit authenticated knowledge job authority.

Legacy result rows retain their accounting and gain no invented selection.
They cannot be claimed. A running job left after interruption is unresolved;
its exact persisted attempt IDs support inspection, never automatic resend.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0023'
down_revision = '0022'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # Alembic ALTER COLUMN DDL does not apply SQLAlchemy's schema map. Retain
    # the same fixed logical→physical lookup as0018's namespace-owned trigger.
    schema = op.get_bind().get_execution_options().get('schema_translate_map', {}).get('cap_knowledge', 'cap_knowledge')
    op.add_column('ingest_results', sa.Column('state', sa.Text, nullable=False, server_default='legacy'), schema=schema)
    op.add_column('ingest_results', sa.Column('owner_subject_id', sa.Text), schema=schema)
    op.add_column('ingest_results', sa.Column('run_id', sa.Text), schema=schema)
    op.add_column('ingest_results', sa.Column('selection', JSONB), schema=schema)
    op.add_column('ingest_results', sa.Column('attempt_ids', JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")), schema=schema)
    op.create_check_constraint('ck_knowledge_job_state', 'ingest_results',
        "state IN ('legacy', 'selected', 'running', 'complete', 'partial', 'failed', 'unresolved')", schema=schema)
    op.create_check_constraint('ck_knowledge_job_authority', 'ingest_results',
        "state = 'legacy' OR (owner_subject_id IS NOT NULL AND run_id IS NOT NULL AND selection IS NOT NULL)", schema=schema)

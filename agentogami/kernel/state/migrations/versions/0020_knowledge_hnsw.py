"""04.84 / connections-knowledge 4-6; migration-owned cosine indexes.

Owner-approved sizes are 768, 1024 and 1536. New sizes require a new migration;
knowledge provisioning never creates DDL. Existing model identities stay frozen.
"""
from alembic import op
import sqlalchemy as sa

revision = '0020'
down_revision = '0019'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_check_constraint('ck_knowledge_supported_dimensions', 'indexes',
        'dimensions IN (768, 1024, 1536)', schema='cap_knowledge')
    # Ported from langgraph@49cce0c libs/checkpoint-postgres/langgraph/store/postgres/base.py:VECTOR_MIGRATIONS
    # with changes: fixed partial expression indexes in the single transactional
    # Alembic history, with explicitly qualified extension type and operator class.
    for dimensions in (768, 1024, 1536):
        op.create_index(f'ix_knowledge_cosine_{dimensions}', 'chunks',
            [sa.text(f'(embedding::public.vector({dimensions})) public.vector_cosine_ops')],
            schema='cap_knowledge', postgresql_using='hnsw',
            postgresql_where=sa.text(f'dimensions = {dimensions}'))

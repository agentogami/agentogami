"""R1 (docs/refactor/rag/STUDY-2026-11.md sections 6.3, 9, 11; agentic-rag spec 4.1; design 8.1, 10.2): the keyword column.

Additive and forward-only, like 0037: `cap_knowledge.chunks` gains a nullable `lexical` tsvector, built by the application from
the analyzer's own terms (`capabilities/knowledge/lexical.py`) and never by Postgres's parser, and a PARTIAL GIN index on the
rows that hold one. Adding a nullable column without a default is a catalog change: no row is rewritten, no chunk is touched,
and there is no backfill. A chunk written before this keeps `lexical` NULL and is found by the dense channel only; it gets a
value the next time its source is written. `text_vector` and its index are untouched, so a live agent's search (which reads
`text_vector`) does not change on deploy.

Locking: as in 0037 the column is added in the same transaction as a plain (not CONCURRENT) CREATE INDEX. ADD COLUMN takes an
ACCESS EXCLUSIVE lock on the chunks table, and the migration runs one transaction per migration, so that lock is held until the
commit: through the CREATE INDEX too. Readers and writers of the chunks table both wait for the whole migration, and the index
build's heap scan runs under that lock. Nothing is rewritten and the index holds no entry yet (every `lexical` is NULL, the
partial predicate), so the heap scan is one pass over the table and short at this scale; it is not free on a very large table.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import TSVECTOR

revision = '0050'
down_revision = '0049'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # As in 0037: Alembic DDL does not apply SQLAlchemy's schema map, so use the same logical->physical lookup.
    bind = op.get_bind()
    schema = bind.get_execution_options().get('schema_translate_map', {}).get('cap_knowledge', 'cap_knowledge')
    op.add_column('chunks', sa.Column('lexical', TSVECTOR, nullable=True), schema=schema)
    op.create_index('ix_knowledge_chunks_lexical', 'chunks', ['lexical'], schema=schema, postgresql_using='gin',
                    postgresql_where=sa.text('lexical IS NOT NULL'))

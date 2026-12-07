"""R4 (docs/refactor/rag/STUDY-2026-11.md sections 4.4, 4.5, 9, 11; agentic-rag spec 3.3; design 8.1): where a chunk sits in its document.

Additive and forward-only, like 0037 and 0050. `cap_knowledge.chunks` gains five nullable columns: `section_id` (text), and
`start_char`, `end_char`, `page_from`, `page_to` (integers). The body of a structured chunk is the cleaned text of its source at the
half-open span [start_char, end_char); the pages are 1-based. `cap_knowledge.sources` gains a nullable `anatomy` (jsonb): the document's
anatomy (R3: sections, tables, figures, contents pages, removed running lines, terms), JSON of at most 256 KiB. All of them stay NULL
until a source is written again by the new chunker, and a source ingested earlier keeps NULL for good: there is NO backfill and NO
rewrite, so a live agent's search, its citations and its test-world pins do not change on deploy (STUDY section 11). Nothing reads
the columns yet (R5 and R6 do).

Three CHECK constraints guard what the application writes: the span is both NULL or `0 <= start_char < end_char`, the pages both NULL or
`1 <= page_from <= page_to`, and an anatomy is a JSON object. They are added NOT VALID: every existing row holds NULL in the new
columns and so satisfies them, which makes the full-table validation scan pointless; Postgres enforces them for every row written or
changed from now on.

Locking: ADD COLUMN and ADD CONSTRAINT each take an ACCESS EXCLUSIVE lock on their table, and the migration runs as one transaction, so
the lock on `chunks` and on `sources` is held until the commit: readers and writers of both tables wait for the whole migration. No row
is rewritten (a nullable column without a default is a catalog change) and nothing is scanned (NOT VALID), so the wait is short even
on a large table.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0051'
down_revision = '0050'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # As in 0037 and 0050: Alembic DDL does not apply SQLAlchemy's schema map, so use the same logical->physical lookup.
    bind = op.get_bind()
    schema = bind.get_execution_options().get('schema_translate_map', {}).get('cap_knowledge', 'cap_knowledge')
    op.add_column('chunks', sa.Column('section_id', sa.Text, nullable=True), schema=schema)
    for name in ('start_char', 'end_char', 'page_from', 'page_to'):
        op.add_column('chunks', sa.Column(name, sa.Integer, nullable=True), schema=schema)
    op.add_column('sources', sa.Column('anatomy', JSONB, nullable=True), schema=schema)
    knowledge = bind.dialect.identifier_preparer.quote(schema)
    for table, name, condition in (
        ('chunks', 'ck_knowledge_chunk_span',
         '(start_char IS NULL AND end_char IS NULL) OR (start_char IS NOT NULL AND end_char IS NOT NULL AND start_char >= 0 AND start_char < end_char)'),
        ('chunks', 'ck_knowledge_chunk_pages',
         '(page_from IS NULL AND page_to IS NULL) OR (page_from IS NOT NULL AND page_to IS NOT NULL AND page_from >= 1 AND page_from <= page_to)'),
        ('sources', 'ck_knowledge_source_anatomy', "anatomy IS NULL OR jsonb_typeof(anatomy) = 'object'"),
    ):
        bind.execute(sa.text(f'ALTER TABLE {knowledge}.{table} ADD CONSTRAINT {name} CHECK ({condition}) NOT VALID'))

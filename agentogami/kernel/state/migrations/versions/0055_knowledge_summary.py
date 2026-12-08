"""Issue #80, agentic-rag spec AR.7 (docs/refactor/specs/agentic-rag.md section 6; design 8.1): the document's AI-written summary.

Additive and forward-only, like 0051. `cap_knowledge.sources` gains a nullable `summary` (jsonb): `{"state": attempted | done |
failed, "sha": the content hash the call was made for, "tries", "model", "at"}` and the model's `text` (done) or a fixed `reason` (failed).
It is MODEL-WRITTEN AND UNTRUSTED text: a card shows it as data and says so. It stays NULL until a document is uploaded after this
release, and every source ingested earlier keeps NULL for good: there is NO backfill, so no live agent's answer or card changes on deploy.

One CHECK constraint guards what the application writes (a summary is a JSON object); it is added NOT VALID because every existing row
holds NULL, which satisfies it, so the full-table validation scan is pointless; Postgres enforces it for every row written or changed from now on.

Locking: ADD COLUMN and ADD CONSTRAINT take an ACCESS EXCLUSIVE lock on `sources` until the migration's one transaction commits; no row is
rewritten (a nullable column without a default is a catalog change) and nothing is scanned (NOT VALID), so the wait is short.

Revision id: 0055 on 0054 (the copy-agent branch's 0053 and 0054 came first, and renumbered from 0053 before
this reached dev, so no database ever ran it as 0053; the ids are contiguous: tests/kernel/state/test_state_schema.py).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0055'
down_revision = '0054'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # As in 0037, 0050 and 0051: Alembic DDL does not apply SQLAlchemy's schema map, so use the same logical->physical lookup.
    bind = op.get_bind()
    schema = bind.get_execution_options().get('schema_translate_map', {}).get('cap_knowledge', 'cap_knowledge')
    op.add_column('sources', sa.Column('summary', JSONB, nullable=True), schema=schema)
    knowledge = bind.dialect.identifier_preparer.quote(schema)
    bind.execute(sa.text(f"ALTER TABLE {knowledge}.sources ADD CONSTRAINT ck_knowledge_source_summary "
                         "CHECK (summary IS NULL OR jsonb_typeof(summary) = 'object') NOT VALID"))

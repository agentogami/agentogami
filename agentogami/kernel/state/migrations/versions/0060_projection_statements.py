"""(review 1, finding 2), migration 0060: what a history projection states again, kept with it.

A compacted request sends a summary in place of the conversation's earlier messages; what that part of the conversation had
stated (the request tail's layer-7 sections and layer-8 lines) is stated again on that request, after the summary. Kept
with the projection (`history_projections.stated`, a JSON object, written once with the row by its one writer,
`kernel/context/projections.py`; the record of what it stated, as a request keeps it, `events/stated.py`), so every later request that reuses the summary sends the same bytes; without it the texts
moved forward one request on every step, and the previous step's thinking was left out on every step.

Nullable, no default: an older row states nothing again, as before. Forward-only and an expand step: a new column
nothing older reads.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0060'
down_revision = '0059'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.add_column('history_projections', sa.Column('stated', JSONB(), nullable=True))
    op.create_check_constraint('ck_history_projections_stated', 'history_projections',
                               "stated IS NULL OR jsonb_typeof(stated) = 'object'")

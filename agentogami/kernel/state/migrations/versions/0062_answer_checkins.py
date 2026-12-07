"""migration 0062: `answer_checkins`, the visitor's own answer to "Did you get your answer?".

One row per answered root run of a public chat page or widget conversation whose visitor pressed Yes or No on the one line the
door shows under the newest answer. The model never writes it: the one writer is `hosts/checkins.py` (`PRIVATE_TABLE_WRITERS`),
called only by the visitor's own request (`POST /widget/v1/runs/{run_id}/checkin`). It holds no text and no identity (the
route proved the run is the visitor's own before it wrote), so an end user's erasure has nothing of theirs to remove here and
the counts stay; a served agent's rows go with its database (the workspace retirement's `golive`).

A host table in the run's tenant, no foreign keys (0056's rule). Forward-only and an expand step: a new table nothing
older reads, so an older binary runs on this schema unchanged.
"""
from alembic import op
import sqlalchemy as sa

revision = '0062'
down_revision = '0061'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'answer_checkins',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('run_id', sa.Text(), nullable=False),
        sa.Column('answer', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'run_id', name='pk_answer_checkins'),
        sa.CheckConstraint("answer IN ('yes', 'no')", name='ck_answer_checkins_answer'),
    )

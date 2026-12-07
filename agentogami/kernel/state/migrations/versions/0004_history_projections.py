"""0004: context-owned history projections (04.70; brain-growth 4.5; design 8.1, 10.1).

Additive and forward-only in the single history. Originals remain in messages.
Ranges use half-open original message indices, grouped by original run.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "history_projections",
        sa.Column("client_id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("subject_id", sa.Text(), nullable=False),
        sa.Column("projection_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("segment_id", sa.Text(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("source_ranges", JSONB(), nullable=False),
        sa.Column("source_hash", sa.Text(), nullable=False),
        sa.Column("summarizer_attempt_id", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("projection_id", name="pk_history_projections"),
        sa.UniqueConstraint("summarizer_attempt_id", name="uq_history_projection_attempt"),
        sa.CheckConstraint("generation >= 1", name="ck_history_projection_generation"),
        sa.CheckConstraint("length(source_hash) = 64", name="ck_history_projection_hash"),
        sa.CheckConstraint("jsonb_typeof(source_ranges) = 'array' AND jsonb_array_length(source_ranges) > 0",
                           name="ck_history_projection_ranges"),
        # Existing legacy summarizer input cap (config.SUMMARIZER_INPUT_MAX_CHARS);
        # summary tokens are separately capped in the owned processor.
        sa.CheckConstraint("length(summary) BETWEEN 1 AND 200000", name="ck_history_projection_summary"),
    )
    op.create_index("ix_history_projections_session", "history_projections",
                    ["client_id", "tenant_id", "subject_id", "session_id"])

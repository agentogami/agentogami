"""04.51 / brain-growth4.2, D074: durable pre-launch intent, forward only."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None
migration_kind = "expand"


def upgrade():
    op.create_table("journal",
        *(sa.Column(key, sa.Text, nullable=False) for key in (
            "client_id", "tenant_id", "op_id", "run_id", "container_name", "network_mode",
            "fingerprint", "journal_ref", "state", "image_digest", "argv_hash")),
        sa.Column("egress_used", sa.Boolean, nullable=False),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request", JSONB, nullable=False), sa.Column("limits", JSONB, nullable=False),
        sa.Column("result", JSONB), sa.Column("result_hash", sa.Text),
        sa.PrimaryKeyConstraint("client_id", "tenant_id", "op_id", name="pk_exec_journal"),
        sa.UniqueConstraint("container_name", name="uq_exec_container"),
        sa.CheckConstraint("state IN ('begun', 'finished', 'reaped')", name="ck_exec_state"),
        sa.CheckConstraint("network_mode = 'none'", name="ck_exec_network"),
        sa.CheckConstraint("NOT egress_used", name="ck_exec_no_egress"),
        sa.CheckConstraint("(state = 'begun' AND result IS NULL AND result_hash IS NULL) OR "
            "(state IN ('finished', 'reaped') AND result IS NOT NULL AND result_hash IS NOT NULL)",
            name="ck_exec_result"), schema="cap_exec")

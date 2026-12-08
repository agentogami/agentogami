"""04.43 / brain-growth4.1: immutable task mutation outcomes survive later edits."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None
migration_kind = "expand"


def upgrade():
    op.create_table("mutation_receipts",
        sa.Column("client_id", sa.Text, nullable=False), sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False), sa.Column("receipt_id", sa.Text, nullable=False),
        sa.Column("task_id", sa.Text, nullable=False), sa.Column("tool", sa.Text, nullable=False),
        sa.Column("mutation_key", sa.Text, nullable=False), sa.Column("fingerprint", sa.Text, nullable=False),
        sa.Column("base_revision", sa.Integer, nullable=False), sa.Column("result", JSONB, nullable=False),
        sa.PrimaryKeyConstraint("client_id", "tenant_id", "receipt_id", name="pk_task_mutation_receipts"),
        sa.UniqueConstraint("client_id", "tenant_id", "task_id", "tool", "mutation_key", name="uq_task_mutation_key"),
        sa.ForeignKeyConstraint(["client_id", "tenant_id", "task_id"],
            ["cap_tasks.tasks.client_id", "cap_tasks.tasks.tenant_id", "cap_tasks.tasks.task_id"], name="fk_mutation_receipts_task"),
        sa.CheckConstraint("revision >= 0 AND base_revision >= 0", name="ck_mutation_receipts_revision"), schema="cap_tasks")

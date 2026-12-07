"""04.42 review: audited retirement of stale, never-admitted task claims."""
from alembic import op
import sqlalchemy as sa

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None
migration_kind = "expand"


def upgrade():
    physical = op.get_bind().get_execution_options().get("schema_translate_map", {}).get("cap_tasks", "cap_tasks")
    op.add_column("starts", sa.Column("retired_by", sa.Text), schema=physical)
    op.add_column("starts", sa.Column("retired_at", sa.DateTime(timezone=True)), schema=physical)
    op.add_column("starts", sa.Column("retirement_reason", sa.Text), schema=physical)
    op.drop_constraint("ck_task_start_binding", "starts", schema=physical, type_="check")
    op.create_check_constraint("ck_task_start_binding", "starts",
        "(status IN ('pending', 'retired') AND run_id IS NULL) OR (status = 'admitted' AND run_id IS NOT NULL)", schema=physical)
    op.create_check_constraint("ck_task_start_retirement", "starts",
        "(status = 'retired' AND retired_by IS NOT NULL AND retired_at IS NOT NULL AND retirement_reason IS NOT NULL AND retirement_reason = 'stale_task_revision') OR (status != 'retired' AND retired_by IS NULL AND retired_at IS NULL AND retirement_reason IS NULL)", schema=physical)

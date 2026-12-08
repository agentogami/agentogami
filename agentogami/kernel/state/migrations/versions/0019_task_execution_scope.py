"""04.59: task-owned reference to its exact approved immutable operation.

Nullable expansion leaves legacy tasks without task execution authority.
The host checks tenancy/task/receipt on every use; the FK prevents a dangling
reference. This nullable expansion follows reviewed credentials and knowledge.
"""
from alembic import op
import sqlalchemy as sa

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None
migration_kind = "expand"


def upgrade():
    physical = op.get_bind().get_execution_options().get("schema_translate_map", {}).get("cap_tasks", "cap_tasks")
    op.add_column("tasks", sa.Column("execution_scope_operation", sa.Text, nullable=True), schema=physical)
    op.create_foreign_key("fk_task_execution_operation", "tasks", "operations",
                         ["execution_scope_operation"], ["op_id"], source_schema=physical)

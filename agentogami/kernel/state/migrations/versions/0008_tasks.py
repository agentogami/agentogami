"""04.41 / brain-growth4.1: scoped tasks, todo list and conversation links.

Forward-only expansion; all three tables commit with the migration.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None
migration_kind = "expand"


def common():
    return [sa.Column("client_id", sa.Text, nullable=False), sa.Column("tenant_id", sa.Text, nullable=False),
            sa.Column("revision", sa.Integer, nullable=False)]


def upgrade():
    op.create_table("tasks", *common(),
        sa.Column("task_id", sa.Text, nullable=False), sa.Column("owner_subject_id", sa.Text, nullable=False),
        sa.Column("principal", JSONB, nullable=False), sa.Column("members", JSONB, nullable=False),
        sa.Column("repository", sa.Text), sa.Column("base_revision", sa.Text),
        sa.Column("objective", sa.Text, nullable=False), sa.Column("source_message", JSONB, nullable=False),
        sa.Column("constraints", JSONB, nullable=False), sa.Column("done_criteria", JSONB, nullable=False),
        sa.Column("state", sa.Text, nullable=False), sa.Column("waiting_reason", sa.Text),
        sa.Column("scope_snapshot", JSONB, nullable=False), sa.Column("spend_limit", sa.BigInteger, nullable=False),
        sa.Column("max_runs", sa.Integer, nullable=False), sa.Column("auto_resume", sa.Boolean, nullable=False),
        sa.Column("resume_cap", sa.Integer, nullable=False), sa.Column("task_session_id", sa.Text, nullable=False),
        sa.Column("creation_key", sa.Text, nullable=False), sa.Column("fingerprint", sa.Text, nullable=False),
        sa.PrimaryKeyConstraint("client_id", "tenant_id", "task_id", name="pk_tasks"),
        sa.UniqueConstraint("client_id", "tenant_id", "creation_key", name="uq_tasks_creation_key"),
        sa.UniqueConstraint("client_id", "tenant_id", "task_session_id", name="uq_tasks_session"),
        sa.CheckConstraint("spend_limit >= 0 AND max_runs >= 1 AND resume_cap >= 0 AND revision >= 0", name="ck_tasks_limits"),
        schema="cap_tasks")
    op.create_table("todos", *common(), sa.Column("task_id", sa.Text, nullable=False),
        sa.Column("items", JSONB, nullable=False),
        sa.PrimaryKeyConstraint("client_id", "tenant_id", "task_id", name="pk_task_todos"),
        sa.ForeignKeyConstraint(["client_id", "tenant_id", "task_id"],
            ["cap_tasks.tasks.client_id", "cap_tasks.tasks.tenant_id", "cap_tasks.tasks.task_id"], name="fk_todos_task"),
        schema="cap_tasks")
    op.create_table("links", *common(), sa.Column("link_id", sa.Text, nullable=False),
        sa.Column("task_id", sa.Text, nullable=False), sa.Column("kind", sa.Text, nullable=False), sa.Column("target", sa.Text, nullable=False),
        sa.PrimaryKeyConstraint("client_id", "tenant_id", "link_id", name="pk_task_links"),
        sa.UniqueConstraint("client_id", "tenant_id", "task_id", "kind", "target", name="uq_task_link_target"),
        sa.ForeignKeyConstraint(["client_id", "tenant_id", "task_id"],
            ["cap_tasks.tasks.client_id", "cap_tasks.tasks.tenant_id", "cap_tasks.tasks.task_id"], name="fk_links_task"),
        schema="cap_tasks")

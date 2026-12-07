"""04.42 / brain-growth4.1: durable private task claims and automatic wakes."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None
migration_kind = "expand"


def _common():
    return [sa.Column("client_id", sa.Text, nullable=False), sa.Column("tenant_id", sa.Text, nullable=False),
            sa.Column("task_id", sa.Text, nullable=False)]


def _root(name):
    return sa.ForeignKeyConstraint(["client_id", "tenant_id", "task_id"],
        ["cap_tasks.tasks.client_id", "cap_tasks.tasks.tenant_id", "cap_tasks.tasks.task_id"], name=name)


def upgrade():
    # Alembic ADD COLUMN does not use SQLAlchemy's schema translation, unlike
    # CreateTable. Honor the connection's existing isolated namespace mapping.
    physical = op.get_bind().get_execution_options().get("schema_translate_map", {}).get("cap_tasks", "cap_tasks")
    op.add_column("tasks", sa.Column("auto_resume_operation", sa.Text), schema=physical)
    op.create_table("starts", *_common(),
        sa.Column("seq", sa.Integer, nullable=False), sa.Column("wake_key", sa.Text, nullable=False),
        sa.Column("request_key", sa.Text, nullable=False), sa.Column("session_id", sa.Text, nullable=False),
        sa.Column("input", sa.Text, nullable=False), sa.Column("principal", JSONB, nullable=False),
        sa.Column("request_input", sa.Text),
        sa.Column("fingerprint", sa.Text, nullable=False), sa.Column("task_revision", sa.Integer, nullable=False),
        sa.Column("reason", sa.Text, nullable=False), sa.Column("predecessor_run_id", sa.Text),
        sa.Column("predecessor_session_id", sa.Text), sa.Column("authorization_op_id", sa.Text),
        sa.Column("status", sa.Text, nullable=False), sa.Column("run_id", sa.Text),
        sa.Column("context_exhausted_generation", sa.Integer),
        sa.PrimaryKeyConstraint("client_id", "tenant_id", "task_id", "seq", name="pk_task_starts"),
        sa.UniqueConstraint("client_id", "tenant_id", "task_id", "wake_key", name="uq_task_start_wake"),
        sa.UniqueConstraint("client_id", "tenant_id", "request_key", name="uq_task_start_request"),
        sa.UniqueConstraint("client_id", "tenant_id", "run_id", name="uq_task_start_run"),
        sa.CheckConstraint("seq >= 1 AND task_revision >= 0", name="ck_task_start_sequence"),
        sa.CheckConstraint("(status = 'pending' AND run_id IS NULL) OR (status = 'admitted' AND run_id IS NOT NULL)", name="ck_task_start_binding"),
        _root("fk_task_start_task"), schema="cap_tasks")
    op.create_index("uq_task_start_pending", "starts", ["client_id", "tenant_id", "task_id"],
        unique=True, schema="cap_tasks", postgresql_where=sa.text("status = 'pending'"))
    op.create_table("automatic_resumes", *_common(),
        sa.Column("run_id", sa.Text, nullable=False), sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("authorization_op_id", sa.Text, nullable=False),
        sa.Column("explicit_subject_id", sa.Text),
        sa.PrimaryKeyConstraint("client_id", "tenant_id", "task_id", "run_id", "generation", name="pk_task_automatic_resumes"),
        sa.CheckConstraint("generation >= 1", name="ck_task_resume_generation"),
        _root("fk_task_resume_task"), schema="cap_tasks")

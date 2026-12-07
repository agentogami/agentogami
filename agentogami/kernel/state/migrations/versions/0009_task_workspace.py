"""04.45 / brain-growth4.1 / lazy current manifest and file history."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None
migration_kind = "expand"


def _common():
    return [sa.Column("client_id",sa.Text,nullable=False),sa.Column("tenant_id",sa.Text,nullable=False),
            sa.Column("revision",sa.Integer,nullable=False),sa.Column("task_id",sa.Text,nullable=False)]


def _root(name):
    return sa.ForeignKeyConstraint(["client_id","tenant_id","task_id"],
        ["cap_tasks.tasks.client_id","cap_tasks.tasks.tenant_id","cap_tasks.tasks.task_id"],name=name)


def upgrade():
    op.create_table("workspaces",*_common(),sa.Column("files_revision",sa.Integer,nullable=False),
        sa.Column("manifest",JSONB,nullable=False),
        sa.PrimaryKeyConstraint("client_id","tenant_id","task_id",name="pk_task_workspaces"),
        _root("fk_workspaces_task"),
        sa.CheckConstraint("revision >= 0 AND files_revision >= 1",name="ck_workspaces_revision"),schema="cap_tasks")
    op.create_table("files",*_common(),sa.Column("file_id",sa.Text,nullable=False),
        sa.Column("path",sa.Text,nullable=False),sa.Column("blob_name",sa.Text,nullable=False),
        sa.Column("sha256",sa.Text,nullable=False),sa.Column("size",sa.BigInteger,nullable=False),
        sa.Column("files_revision",sa.Integer,nullable=False),sa.Column("deleted",sa.Boolean,nullable=False),
        sa.Column("write_key",sa.Text,nullable=False),sa.Column("write_fingerprint",sa.Text,nullable=False),
        sa.Column("receipt",JSONB,nullable=False),
        sa.PrimaryKeyConstraint("client_id","tenant_id","file_id",name="pk_task_files"),
        sa.UniqueConstraint("client_id","tenant_id","task_id","write_key","path",name="uq_task_file_write"),
        _root("fk_files_task"),
        sa.CheckConstraint("revision >= 0 AND files_revision >= 1 AND size >= 0",name="ck_files_revision_size"),
        schema="cap_tasks")

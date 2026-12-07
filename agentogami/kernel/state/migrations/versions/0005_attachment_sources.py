"""0005: dispatch attachment associations (04.39, design 8.1).

Original bytes, converted text and index blobs precede these rows. Forward only.
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "attachment_sources",
        *(sa.Column(name, sa.Text(), nullable=False) for name in (
            "client_id", "tenant_id", "session_id", "owner", "artifact_id", "text_artifact_id",
            "index_artifact_id", "display_name", "source_key", "converter_version")),
        sa.Column("tokens", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("artifact_id", name="pk_attachment_sources"),
        sa.UniqueConstraint("client_id", "tenant_id", "session_id", "owner", "source_key",
                            name="uq_attachment_source"),
        sa.CheckConstraint("tokens >= 0", name="ck_attachment_tokens"),
        sa.CheckConstraint("length(display_name) BETWEEN 1 AND 120", name="ck_attachment_name"),
        sa.CheckConstraint("length(source_key) = 64", name="ck_attachment_source_key"),
    )

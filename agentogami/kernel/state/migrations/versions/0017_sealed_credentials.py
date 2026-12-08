"""04.86: private scoped sealed credential custody, forward-only after 0016."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None
migration_kind = "expand"


def upgrade():
    op.execute("CREATE SCHEMA IF NOT EXISTS cap_credentials")
    op.create_table("sealed",
        sa.Column("client_id", sa.Text, nullable=False), sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("ref", sa.Text, nullable=False), sa.Column("owner_subject_id", sa.Text, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False), sa.Column("kind", sa.Text, nullable=False),
        sa.Column("key_id", sa.Text, nullable=False), sa.Column("nonce", sa.LargeBinary, nullable=False),
        sa.Column("ciphertext", sa.LargeBinary, nullable=False), sa.Column("destination", JSONB),
        sa.Column("created_by", sa.Text, nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_read_only_at", sa.DateTime(timezone=True)), sa.Column("last_test", sa.Text),
        sa.Column("probe_generation", sa.Integer, nullable=False, server_default="0"),
        sa.Column("last_tested_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("client_id", "tenant_id", "ref", name="pk_credentials_sealed"),
        sa.CheckConstraint("revision >= 0 AND probe_generation >= 0 AND octet_length(nonce) = 12", name="ck_credentials_sealed"),
        schema="cap_credentials")

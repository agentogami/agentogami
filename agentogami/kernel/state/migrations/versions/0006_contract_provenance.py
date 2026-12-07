"""0006: originating Run contract provenance (03.27; design 12.6).

Additive, nullable and without a default or backfill: historical package/SDK
labels cannot attest the contract under which an existing run was admitted.
Like core_release and run identity, only runtime admission writes this field;
normal runtime updates name their mutable columns explicitly.
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("contracts_version", sa.Text(), nullable=True))

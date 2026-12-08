"""04.52 / brain-growth 4.2: immutable broker scope, conservative effects."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None
migration_kind = "expand"


def upgrade():
    physical = op.get_bind().get_execution_options().get("schema_translate_map", {}).get("cap_exec", "cap_exec")
    op.add_column("journal", sa.Column("egress_policy", JSONB), schema=physical)
    op.add_column("journal", sa.Column("egress_policy_hash", sa.Text), schema=physical)
    op.drop_constraint("ck_exec_network", "journal", schema=physical)
    op.drop_constraint("ck_exec_no_egress", "journal", schema=physical)
    op.create_check_constraint("ck_exec_network", "journal", "network_mode IN ('none', 'broker')", schema=physical)
    op.create_check_constraint("ck_exec_egress_policy", "journal",
        "(network_mode = 'none' AND NOT egress_used AND egress_policy IS NULL AND egress_policy_hash IS NULL) OR "
        "(network_mode = 'broker' AND egress_used AND egress_policy IS NOT NULL AND egress_policy_hash IS NOT NULL)",
        schema=physical)

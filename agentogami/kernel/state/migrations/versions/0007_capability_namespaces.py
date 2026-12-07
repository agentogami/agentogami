"""04.40 / brain-growth4 namespace rule, design4.4 and8.1.

Reserve shipped capability namespaces, no domain tables yet. Forward-only in
the core history, atomic under env.py's transaction_per_migration (reference env.py:
do_run_migrations35-45, bc909070). Testing's scoped URL translates this DDL.
"""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None
migration_kind = "expand"


def upgrade():
    op.execute("CREATE SCHEMA IF NOT EXISTS cap_tasks")
    op.execute("CREATE SCHEMA IF NOT EXISTS cap_exec")
    op.execute("CREATE SCHEMA IF NOT EXISTS cap_trg")
    op.execute("CREATE SCHEMA IF NOT EXISTS cap_ver")

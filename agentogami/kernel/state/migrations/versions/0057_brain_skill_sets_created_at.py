"""SK-A2 follow-up, migration 0057: `brain_skill_sets` gains the `created_at` that every table carries.

0056 created `brain_skill_sets` with `updated_at` but without `created_at`, which the table invariant (design 8.1;
`tests/kernel/state/test_state_schema_snapshot.py`: `client_id`, `tenant_id` and `created_at` on every table of the schema) asks for.
A database that has already run 0056 never reruns it, so 0056 stays as it was and this revision adds the column.

An expand step on 0056 (forward-only): `ADD COLUMN created_at timestamptz NOT NULL DEFAULT now()`, the shape of
`brain_skill_revisions.created_at` and `budget_caps.created_at`. A set row 0056 already wrote gets the time this migration ran (its
true creation time was never recorded; `updated_at` is the nearest record and is left as it is). An older binary that inserts a set
row without naming the column still works (the default). The new binary reads the column (`brain_skill_store.read_set` selects the
whole row), so 0057 runs before the new binary, as every expand does; the brain host on a database still at 0056 refuses to start
(`DatabaseNotMigrated`).

Locking: ADD COLUMN takes an ACCESS EXCLUSIVE lock on `brain_skill_sets` until the migration's one transaction commits. The table
holds at most one row per client, and a constant-time catalog change (a stable default is not a rewrite) leaves the wait short.
The writer is unchanged: `hosts/brain_skill_store.py` is the one writer of the table (`PRIVATE_TABLE_WRITERS`).
"""
from alembic import op
import sqlalchemy as sa

revision = '0057'
down_revision = '0056'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.add_column('brain_skill_sets', sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                                                server_default=sa.text('now()')))

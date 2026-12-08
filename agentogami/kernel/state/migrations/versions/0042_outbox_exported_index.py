"""Docker feature step 5 (the step's review, finding 1): an index for reading the exported outbox in its order.

The appliance console's live stream and its newest events (`hosts/console.py`) read a client's exported events after a
cursor, `(exported_at, run_id, seq) > :cursor ORDER BY exported_at, run_id, seq LIMIT :page`, once a second for each
open console. The outbox had only its primary key and `ix_outbox_events_unexported` (the rows not yet exported), so each
read scanned every exported row of the table, which nothing but an erasure purge ever shrinks.

One partial index on the exported rows, in the cursor's order after the scope's client and tenant; nothing read, moved
or rewritten, no column touched: an expand step an older binary never notices. Plain CREATE INDEX, in the revision's
transaction: it holds writes to the outbox while it builds, which on a large outbox is a pause of the event writes
during `agentogami migrate` (the appliance migrates before the agent starts).
"""
from alembic import op
import sqlalchemy as sa

revision = '0042'
down_revision = '0041'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_index('ix_outbox_events_exported', 'outbox_events',
                    ['client_id', 'tenant_id', 'exported_at', 'run_id', 'seq'],
                    postgresql_where=sa.text('exported_at IS NOT NULL'))

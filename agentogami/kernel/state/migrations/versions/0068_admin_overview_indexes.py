"""migration 0068: indexes for the operator's Overview page (`hosts/admin_overview.py`).

The page reads the whole client's runs, model calls, settlements, rollups and day budgets for the last 7 or 30 days. Those tables had
indexes by tenant or by key, none by time, so a read for the whole client scanned every row ever written. One index each, leading with
the client and the time column the page's window filters on, so the read follows the window and not the age of the deployment:

- `ix_runs_client_created` and `ix_reservations_client_created`: `(client_id, created_at)`.
- `ix_outbox_events_settled_created`: `(client_id, created_at)` on the settlement events only (a partial index: the outbox's other
  event types are most of its rows and the page never reads them).
- `ix_usage_daily_rollups_client_day`: `(client_id, day_utc)`.
- `ix_budget_scopes_kind_period`: `(client_id, kind, period)`, for today's day rows of the people (one row per run is also kept in that table).

Forward-only and an expand step: no column, no row is touched, and an older binary never notices an index. Plain CREATE INDEX in the
revision's transaction: each holds writes to its table while it builds, a pause of seconds on the tables of a deployment this size.
On a very large table build the index with `CREATE INDEX CONCURRENTLY` outside a transaction first; `IF NOT EXISTS` then makes this a no-op.
"""
from alembic import op

revision = '0068'
down_revision = '0067'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.execute('CREATE INDEX IF NOT EXISTS ix_runs_client_created ON runs (client_id, created_at)')
    op.execute('CREATE INDEX IF NOT EXISTS ix_reservations_client_created ON reservations (client_id, created_at)')
    op.execute("CREATE INDEX IF NOT EXISTS ix_outbox_events_settled_created ON outbox_events (client_id, created_at) "
               "WHERE type = 'attempt.settled'")
    op.execute('CREATE INDEX IF NOT EXISTS ix_usage_daily_rollups_client_day ON usage_daily_rollups (client_id, day_utc)')
    op.execute('CREATE INDEX IF NOT EXISTS ix_budget_scopes_kind_period ON budget_scopes (client_id, kind, period)')

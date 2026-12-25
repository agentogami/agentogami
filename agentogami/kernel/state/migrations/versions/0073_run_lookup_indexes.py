"""migration 0073: indexes for the lookups of runs that the agent's page, the start and the end of every run make.

`runs` had an index by id and one by the client and time, so these reads went through every run ever made, and beside a self-test
the status line of an agent took seconds:

- `ix_runs_session`: `(client_id, tenant_id, session_id)`, the runs of a conversation (each status read, each message).
- `ix_runs_child_root` and `ix_runs_child_parent`: the children of a tree and of a run (each run's end, each stop, the scanner). Partial, on
  the runs that have a parent: most deployments have few, so they are almost empty and the write of a root run does not touch them.
- `ix_outbox_events_admitted_workspace`: the admissions that name a workspace, by it. Partial, so no other event is in it. The
  expression is the one `tables.admitted_workspace_id` writes into its statements; another spelling of it would not use the index.

Forward-only and an expand step: no column, no row is touched, and an older binary never notices an index. Plain CREATE INDEX in the
revision's transaction, as in 0068: each holds writes to its table while it builds, well under a second for tens of thousands of runs.
On a very large table build the index with `CREATE INDEX CONCURRENTLY` outside a transaction first; `IF NOT EXISTS` then makes this a no-op.
"""
from alembic import op

revision = '0073'
down_revision = '0072'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.execute('CREATE INDEX IF NOT EXISTS ix_runs_session ON runs (client_id, tenant_id, session_id)')
    op.execute('CREATE INDEX IF NOT EXISTS ix_runs_child_root ON runs (client_id, tenant_id, root_run_id) WHERE parent_run_id IS NOT NULL')
    op.execute('CREATE INDEX IF NOT EXISTS ix_runs_child_parent ON runs (client_id, tenant_id, parent_run_id) WHERE parent_run_id IS NOT NULL')
    op.execute("CREATE INDEX IF NOT EXISTS ix_outbox_events_admitted_workspace ON outbox_events "
               "(client_id, tenant_id, ((payload -> 'workspace') ->> 'workspace_id')) "
               "WHERE type = 'run.admitted' AND ((payload -> 'workspace') ->> 'workspace_id') IS NOT NULL")

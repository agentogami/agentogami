"""The brain's per-run spend limit and the background-task limit join the operator's caps (`budget_caps`; design sections
8.1, 9.1, 9.2).

Two nullable columns on the client's one `budget_caps` row (migration 0043):

- `per_run` (BIGINT): the brain's own per-run spend limit, in integer micro-units of the row's `currency`. NULL means "the file's
  value" (the spec's `budget.per_run`), not a scope that is off. A saved value must be above zero when set;
- `task_runs_max` (INTEGER): the most background-task runs the deployment holds at once. NULL means "the file's value"
  (`capabilities.tasks.max_task_runs_per_deployment`). A saved value must be at least 1 when set.

The bounds that depend on the running host (at most the platform's day cap for `per_run`; below the worker's `claim_limit` for
`task_runs_max`) are checked on save (`kernel/budget/caps.py`), not here: they are not facts of the table.

Their only writer stays budget (`state/writers.py`; `save_caps` writes them with the day caps in one unit and one revision;
`set_subscribed` leaves them as they are). Forward-only and an expand step: nullable columns nothing older reads, so an older
binary keeps the file values.
"""
from alembic import op
import sqlalchemy as sa

revision = '0048'
down_revision = '0047'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.add_column('budget_caps', sa.Column('per_run', sa.BigInteger(), nullable=True))
    op.add_column('budget_caps', sa.Column('task_runs_max', sa.Integer(), nullable=True))
    op.create_check_constraint('ck_budget_caps_per_run', 'budget_caps', 'per_run IS NULL OR per_run > 0')
    op.create_check_constraint('ck_budget_caps_task_runs_max', 'budget_caps', 'task_runs_max IS NULL OR task_runs_max >= 1')

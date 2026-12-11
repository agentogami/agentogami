"""migration 0070: `operator_model_routes`, the Operator area's model route: the models the deployment's operator chose for the
brain's roles (the brain, built agents, summaries), each with up to two ordered fallbacks.

One host table, client-wide (`tenant_id = '*'`, as `brain_skill_sets`), written only by `hosts/operator_routes.py`
(`PRIVATE_TABLE_WRITERS`); like `operator_audit` it is not in the kernel's metadata or `WRITERS`.

- One row per client: `roles` (`{role: {"model": "provider:model", "fallback": [...]}}`; an empty object is the server file's
  models again), the operator's `note`, a `revision` a save names (a stale one is refused), who saved it, and `history`: at most
  20 earlier versions (`{revision, roles, note, updated_by, updated_at}`, newest first), so an earlier one can be used again.
- No row: the server file's models (`deploy/<env>.models.yaml`, else `agent.yaml`), revision 0.

No foreign keys. Forward-only and an expand step: a new table nothing older reads.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0070'
down_revision = '0069'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'operator_model_routes',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('roles', JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('history', JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('updated_by', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', name='pk_operator_model_routes'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_operator_model_routes_client_wide'),
        sa.CheckConstraint("jsonb_typeof(roles) = 'object'", name='ck_operator_model_routes_roles'),
        sa.CheckConstraint("jsonb_typeof(history) = 'array' AND jsonb_array_length(history) <= 20",
                           name='ck_operator_model_routes_history'),
        sa.CheckConstraint('revision > 0', name='ck_operator_model_routes_revision'),
        sa.CheckConstraint("updated_by <> ''", name='ck_operator_model_routes_updated_by'),
    )

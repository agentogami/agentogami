"""04.56 / durable parent/child RPC binding, forward expansion only."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0022'
down_revision = '0021'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # Adapt the reviewed execution journal's scoped identity and outcome checks.
    op.create_table('rpc',
        *(sa.Column(name, sa.Text, nullable=False) for name in (
            'client_id', 'tenant_id', 'run_id', 'parent_op_id', 'tool_call_id', 'tool', 'request_hash', 'state')),
        sa.Column('sequence', sa.Integer, nullable=False), sa.Column('generation', sa.Integer, nullable=False),
        sa.Column('args', JSONB, nullable=False), sa.Column('result', JSONB), sa.Column('result_hash', sa.Text),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'parent_op_id', 'sequence', name='pk_exec_rpc'),
        sa.UniqueConstraint('run_id', 'tool_call_id', name='uq_exec_rpc_call'),
        sa.CheckConstraint('sequence BETWEEN 1 AND 50', name='ck_exec_rpc_sequence'),
        sa.CheckConstraint('generation >= 1', name='ck_exec_rpc_generation'),
        sa.CheckConstraint("length(tool) BETWEEN 1 AND 256 AND jsonb_typeof(args) = 'object'", name='ck_exec_rpc_request'),
        sa.CheckConstraint("request_hash ~ '^[0-9a-f]{64}$' AND tool_call_id ~ '^rpc-[0-9a-f]{64}$'", name='ck_exec_rpc_identity'),
        sa.CheckConstraint("state IN ('started', 'completed')", name='ck_exec_rpc_state'),
        sa.CheckConstraint("(state = 'started' AND result IS NULL AND result_hash IS NULL) OR "
            "(state = 'completed' AND result_hash ~ '^[0-9a-f]{64}$' AND result_hash IS NOT NULL)",
            name='ck_exec_rpc_result'), schema='cap_exec')

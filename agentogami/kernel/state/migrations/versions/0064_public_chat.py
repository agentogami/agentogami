"""migration 0064: a customer agent's public chat page and widget are off until the client turns them on.

`agent_addresses.public_chat`: whether the platform's public door (`hosts/agent_gateway.py`) serves the agent's chat page and widget.
An address made before this revision belonged to an agent whose public link was already in use (published it as soon as the
agent went live), so it is kept on: the column arrives with `true` for the rows there are, then new rows default to `false`.
`public_chat_by` and `public_chat_at` are the person and the time of the click that last set it (both or neither). The one writer is
policy (`kernel/policy/developer_keys.py:set_public_chat`), called only by the host route that handles the person's own click.

Forward-only and an expand step: new columns with defaults, so an older binary writes and reads the table unchanged (it
ignores the flag, and serves the public page as it always did).
"""
from alembic import op
import sqlalchemy as sa

revision = '0064'
down_revision = '0063'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.add_column('agent_addresses', sa.Column('public_chat', sa.Boolean(), nullable=False, server_default=sa.true()))
    op.alter_column('agent_addresses', 'public_chat', server_default=sa.false())
    op.add_column('agent_addresses', sa.Column('public_chat_by', sa.Text(), nullable=True))
    op.add_column('agent_addresses', sa.Column('public_chat_at', sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint('ck_agent_addresses_public_chat_click', 'agent_addresses',
                               '(public_chat_by IS NULL) = (public_chat_at IS NULL)')

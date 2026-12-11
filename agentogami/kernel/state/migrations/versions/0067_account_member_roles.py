"""migration 0067: `account_members.role`, the role an invitation gives: `member` (talks to the account's live team agents) or
`builder` (builds with the owner and acts as the account).

Forward-only and an expand step: one column with a default and a CHECK, no backfill and no index. Every row from before is a
`member`, which is what it meant then. An older binary never names the column: its inserts get `member`, and it reads every
accepted row as a member, so a builder row on old code has fewer rights, never more. Its one writer stays policy
(`kernel/policy/account_members.py`).
"""
from alembic import op
import sqlalchemy as sa

revision = '0067'
down_revision = '0066'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.add_column('account_members', sa.Column('role', sa.Text(), nullable=False, server_default=sa.text("'member'")))
    op.create_check_constraint('ck_account_members_role', 'account_members', "role IN ('member', 'builder')")

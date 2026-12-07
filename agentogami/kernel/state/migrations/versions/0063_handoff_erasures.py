"""migration 0063: `handoff_erasures`, the hand-off cards whose visitor an end user's erasure removed.

One row per hand-off card (`approvals.approval_id` of a `hand_off_to_person` call) whose visitor was erased by `agentogami memory
forget SUBJECT`: by their subject (a signed visitor's run principal, who has no contact row) or by the address or number they left.
The staff desk reads it and lists such a card with nothing of the visitor: no signed id, contact, question, summary or
conversation, only its reason ((4) extended to every erased card, waiting or missed). The visitor's text itself stays in the
run's own rows, which the erasure does not reach; this row keeps the desk from showing it. It holds no text and no identity
(a card id only). The one writer is `hosts/handoff_contacts.py` (`PRIVATE_TABLE_WRITERS`), called only by the erasure; a served
agent's rows go with its database (the workspace retirement's `golive`).

A host table in the run's tenant, no foreign keys (0056's rule). Forward-only and an expand step: a new table nothing
older reads, so an older binary runs on this schema unchanged.
"""
from alembic import op
import sqlalchemy as sa

revision = '0063'
down_revision = '0062'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'handoff_erasures',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('approval_id', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'approval_id', name='pk_handoff_erasures'),
    )

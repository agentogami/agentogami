"""migration 0061: `handoff_contacts`, how a visitor handed to a person can be reached (the small form).

One row per hand-off card (`approvals.approval_id` of a `hand_off_to_person` call) whose visitor typed an email address or a
phone number into the form the public chat page and the widget show while the hand-off waits or after nobody took it. A
visitor known by the client's signed identity is never asked and has no row (the desk names their signed id). The model never
writes it: the one writer is `hosts/handoff_contacts.py` (`PRIVATE_TABLE_WRITERS`), called only by the visitor's own request
(`POST /widget/v1/runs/{run_id}/contact`). The contact is personal data: an end user's erasure (`agentogami memory forget
SUBJECT`) deletes the subject's rows, and a served agent's rows go with its database (the workspace retirement's `golive`).

A host table in the run's tenant, no foreign keys (0056's rule). Forward-only and an expand step: a new table nothing
older reads, so an older binary runs on this schema unchanged.
"""
from alembic import op
import sqlalchemy as sa

revision = '0061'
down_revision = '0060'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'handoff_contacts',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('approval_id', sa.Text(), nullable=False),
        sa.Column('run_id', sa.Text(), nullable=False),
        sa.Column('subject_id', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('contact', sa.Text(), nullable=False),
        sa.Column('name', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'approval_id', name='pk_handoff_contacts'),
        sa.CheckConstraint("kind IN ('email', 'phone')", name='ck_handoff_contacts_kind'),
        sa.CheckConstraint("contact <> '' AND subject_id <> '' AND char_length(contact) <= 254 "
                           "AND (name IS NULL OR char_length(name) <= 80)", name='ck_handoff_contacts_text'),
    )
    op.create_index('ix_handoff_contacts_subject', 'handoff_contacts', ['client_id', 'tenant_id', 'subject_id'])

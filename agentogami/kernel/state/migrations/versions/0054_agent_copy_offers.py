"""Issue #111 / phase 2: `agent_copy_offers` (spec copy-agent section 2, "Phase 2 adds `email`", section 5 and section 10) and the erase columns of `agent_copies` (section 4).

An offer is the sender's consented intent to give a copy of an agent to whoever signs in with one email: nothing is copied until that
person accepts. One host table, client-wide (`tenant_id = '*'`, as 0044, 0046 and 0053), written only by `hosts/agent_copy.py`; readers
use `hosts/agent_copy_origins.py`. No email is stored: the recipient is the sha256 of the address, kept only while the offer is open, and a masked hint for the sender's own list. The
agent's name and the document names travel on the row only while the offer is open, because they are what the two consent screens show;
a terminal offer clears them and the hash. What stays is ids and hashes, the masked hint and the dates, so a sender can tell closed offers apart; no name, no address. No foreign keys, for the reason 0053 gives.
Forward-only and an expand step: one new table and three new nullable columns nothing older reads.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0054'
down_revision = '0053'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'agent_copy_offers',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('offer_id', sa.Text(), nullable=False),
        sa.Column('state', sa.Text(), nullable=False),
        sa.Column('request_key_sha256', sa.Text(), nullable=False),
        sa.Column('source_tenant_id', sa.Text(), nullable=False),
        sa.Column('source_subject_id', sa.Text(), nullable=False),
        sa.Column('source_workspace_id', sa.Text(), nullable=False),
        sa.Column('source_spec_hash', sa.Text(), nullable=False),
        sa.Column('source_sources_digest', sa.Text(), nullable=False),
        sa.Column('travel_digest', sa.Text(), nullable=False),
        sa.Column('with_results', sa.Boolean(), nullable=False),
        sa.Column('recipient_email_sha256', sa.Text(), nullable=True),
        sa.Column('recipient_hint', sa.Text(), nullable=True),
        sa.Column('agent_name', sa.Text(), nullable=True),
        sa.Column('document_names', JSONB(), nullable=True),
        sa.Column('language', sa.Text(), nullable=False),
        sa.Column('sender_consent_version', sa.Text(), nullable=False),
        sa.Column('sender_consent_sha256', sa.Text(), nullable=False),
        sa.Column('sender_consented_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('recipient_tenant_id', sa.Text(), nullable=True),
        sa.Column('recipient_subject_id', sa.Text(), nullable=True),
        sa.Column('recipient_consent_version', sa.Text(), nullable=True),
        sa.Column('recipient_consent_sha256', sa.Text(), nullable=True),
        sa.Column('recipient_consented_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('copy_id', sa.Text(), nullable=True),
        sa.Column('refusal_code', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'offer_id', name='pk_agent_copy_offers'),
        sa.UniqueConstraint('client_id', 'source_tenant_id', 'source_subject_id', 'request_key_sha256', name='uq_agent_copy_offers_request'),
        sa.CheckConstraint("tenant_id = '*'", name='ck_agent_copy_offers_client_wide'),
        sa.CheckConstraint("state IN ('pending', 'accepting', 'accepted', 'declined', 'revoked', 'expired', 'failed')", name='ck_agent_copy_offers_state'),
    )
    op.create_index('ix_agent_copy_offers_recipient', 'agent_copy_offers', ['client_id', 'recipient_email_sha256', 'state'])
    op.create_index('ix_agent_copy_offers_sender', 'agent_copy_offers', ['client_id', 'source_tenant_id', 'source_subject_id', sa.text('created_at DESC')])
    op.add_column('agent_copies', sa.Column('erase_reason', sa.Text(), nullable=True))
    op.add_column('agent_copies', sa.Column('erased_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('agent_copies', sa.Column('erased_by_subject_id', sa.Text(), nullable=True))

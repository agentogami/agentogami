"""05.56 / "send to my developer" links for the write-only credential card, and who entered each credential.

Additive and forward-only, like 0017, 0028 and 0034; `agentogami migrate` applies it after 0035. No existing row is read,
moved or rewritten, and an older binary never touches the new table or the two new columns.

`sealed.entered_by` / `sealed.entered_at`: who put the current value there and when ("recorded as the client's,
together with who entered it and when"). The credential stays the client's (`owner_subject_id` is unchanged); a person
writes under their own subject, a helper who used a link writes as `helper:<invite id>`. Both are NULL for a credential
written before this migration; no backfill, because the earlier writers did not record it.

`invites`: one link for one credential ref. It holds no secret and no token: the token is an HMAC-signed claim (`cit1.`,
05.53's rules) that names the invite id, and this row is the state the claim is checked against.

- Scope and identity: `(client_id, tenant_id, invite_id)`. `ref` and `owner_subject_id` name the credential the link may
  write. There is no foreign key to `sealed`: the credential usually does not exist yet when the link is made.
- `kind` and `need` are the fixed, non-secret description of the card (service name, scope text, the typed database
  destination), copied from the client's request. The helper can only fill the value into this destination; the link
  cannot point the credential anywhere else.
- `key_id` is the sealing key the token was signed under, so rotating the key keeps older links checkable.
- State is three timestamps: `expires_at` (24 hours after `created_at`), `used_at` (set in the same transaction that
  writes the credential, so a link is used if and only if its value was saved) and `revoked_at` (the client withdrew it).
  A link is live while `used_at` and `revoked_at` are NULL and `expires_at` has not passed.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0036'
down_revision = '0035'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # As in 0028: Alembic ALTER COLUMN DDL bypasses SQLAlchemy's schema map.
    schema = op.get_bind().get_execution_options().get('schema_translate_map', {}).get('cap_credentials', 'cap_credentials')
    op.add_column('sealed', sa.Column('entered_by', sa.Text(), nullable=True), schema=schema)
    op.add_column('sealed', sa.Column('entered_at', sa.DateTime(timezone=True), nullable=True), schema=schema)
    op.create_table('invites',
        sa.Column('client_id', sa.Text, nullable=False), sa.Column('tenant_id', sa.Text, nullable=False),
        sa.Column('invite_id', sa.Text, nullable=False),
        sa.Column('ref', sa.Text, nullable=False), sa.Column('owner_subject_id', sa.Text, nullable=False),
        sa.Column('kind', sa.Text, nullable=False), sa.Column('need', JSONB, nullable=False),
        sa.Column('label', sa.Text), sa.Column('language', sa.Text, nullable=False, server_default='en'),
        sa.Column('key_id', sa.Text, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True)), sa.Column('revoked_at', sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'invite_id', name='pk_credentials_invites'),
        sa.CheckConstraint("invite_id ~ '^[0-9a-f]{32}$'", name='ck_credentials_invites_id'),
        sa.CheckConstraint("kind IN ('postgresql', 'mysql', 'http', 'ssh')", name='ck_credentials_invites_kind'),
        sa.CheckConstraint("language IN ('en', 'fa')", name='ck_credentials_invites_language'),
        sa.CheckConstraint('label IS NULL OR char_length(label) <= 80', name='ck_credentials_invites_label'),
        sa.CheckConstraint('expires_at > created_at', name='ck_credentials_invites_expiry'),
        sa.CheckConstraint('used_at IS NULL OR revoked_at IS NULL', name='ck_credentials_invites_one_end'),
        schema='cap_credentials')
    op.create_index('ix_credentials_invites_ref', 'invites', ['client_id', 'tenant_id', 'owner_subject_id', 'ref'],
                    schema='cap_credentials')

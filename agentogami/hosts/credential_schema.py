"""04.86 / design 8.1: private credential custody table declarations."""
from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, Index, Integer, LargeBinary, MetaData, PrimaryKeyConstraint, Table, Text, false
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()
sealed = Table("sealed", metadata,
    Column("client_id", Text, nullable=False), Column("tenant_id", Text, nullable=False),
    Column("ref", Text, nullable=False), Column("owner_subject_id", Text, nullable=False),
    Column("revision", Integer, nullable=False), Column("kind", Text, nullable=False),
    Column("key_id", Text, nullable=False), Column("nonce", LargeBinary, nullable=False),
    Column("ciphertext", LargeBinary, nullable=False), Column("destination", JSONB),
    Column("created_by", Text, nullable=False), Column("created_at", DateTime(timezone=True), nullable=False),
    Column("verified_read_only_at", DateTime(timezone=True)), Column("last_test", Text),
    Column("probe_generation", Integer, nullable=False, server_default="0"),
    Column("last_tested_at", DateTime(timezone=True)),
    Column("success_proof", Text),
    Column("entered_by", Text), Column("entered_at", DateTime(timezone=True)),
    # / migration 0040: the owner's word, set on the credential card, that this database belongs only to this client.
    Column("dedicated", Boolean, nullable=False, server_default=false()),
    Column("dedicated_mark", Integer, nullable=False, server_default="0"),   # counts marks, unmarks and re-stores: a stale request changes nothing
    PrimaryKeyConstraint("client_id", "tenant_id", "ref", name="pk_credentials_sealed"),
    CheckConstraint("revision >= 0 AND probe_generation >= 0 AND octet_length(nonce) = 12", name="ck_credentials_sealed"),
    schema="cap_credentials")

# 05.56 / migration 0036: one "send to my developer" link per row. No secret and no token is stored: the token is an HMAC
# claim (hosts/credential_invites.py) and this row is the state it is checked against.
invites = Table("invites", metadata,
    Column("client_id", Text, nullable=False), Column("tenant_id", Text, nullable=False),
    Column("invite_id", Text, nullable=False),
    Column("ref", Text, nullable=False), Column("owner_subject_id", Text, nullable=False),
    Column("kind", Text, nullable=False), Column("need", JSONB, nullable=False),
    Column("label", Text), Column("language", Text, nullable=False, server_default="en"),
    Column("key_id", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("used_at", DateTime(timezone=True)), Column("revoked_at", DateTime(timezone=True)),
    PrimaryKeyConstraint("client_id", "tenant_id", "invite_id", name="pk_credentials_invites"),
    CheckConstraint("invite_id ~ '^[0-9a-f]{32}$'", name="ck_credentials_invites_id"),
    CheckConstraint("kind IN ('postgresql', 'mysql', 'http', 'ssh')", name="ck_credentials_invites_kind"),
    CheckConstraint("language IN ('en', 'fa')", name="ck_credentials_invites_language"),
    CheckConstraint("label IS NULL OR char_length(label) <= 80", name="ck_credentials_invites_label"),
    CheckConstraint("expires_at > created_at", name="ck_credentials_invites_expiry"),
    CheckConstraint("used_at IS NULL OR revoked_at IS NULL", name="ck_credentials_invites_one_end"),
    schema="cap_credentials")
Index("ix_credentials_invites_ref", invites.c.client_id, invites.c.tenant_id, invites.c.owner_subject_id, invites.c.ref)

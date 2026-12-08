"""The owner can mark a database credential "this database belongs only to this client".

Additive and forward-only, like 0036 and 0039: `cap_credentials.sealed` gains two NOT NULL columns, the boolean `dedicated` (false)
and the integer `dedicated_mark` (0). No row is read, moved or rewritten (PostgreSQL adds a constant default without touching the
rows), nothing is backfilled, and an older binary ignores the columns and inserts rows that take the defaults, so this is an
expand step the routine `agentogami migrate` path reaches.

Why columns and not a field of `destination`: the destination is part of the data the credential's ciphertext is sealed
against (`adapters/secrets/sealed_pg.py`) and is compared whole by the probe, the kept-query pin and the go-live seal, so a
flag kept there could not change without re-entering the secret and would make every one of those comparisons disagree. The
flag is a statement about who owns the database, not about where it is, so it lives beside `entered_by`, is changed by the
authenticated owner alone (`CredentialService.set_dedicated`) and does not change the revision (a pinned kept query keeps its
revision). Every row that exists today is not dedicated, so no stored query changes meaning.

`dedicated_mark` counts the owner's marks and unmarks (and a re-stored value). A mark request names the count the owner saw,
and the update applies only at that count, so a stale request, replayed after a later mark or unmark, changes nothing.

Run every instance on a build that knows 0040 before anyone uses the box: an older binary neither clears the mark when it
stores a new value nor counts it, so a mixed-version fleet across 0040 can leave a re-stored credential marked.
"""
from alembic import op
import sqlalchemy as sa

revision = '0040'
down_revision = '0039'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # As in 0036: Alembic ALTER TABLE DDL does not apply SQLAlchemy's schema map, so use the same logical->physical lookup.
    schema = op.get_bind().get_execution_options().get('schema_translate_map', {}).get('cap_credentials', 'cap_credentials')
    op.add_column('sealed', sa.Column('dedicated', sa.Boolean(), nullable=False, server_default=sa.false()), schema=schema)
    op.add_column('sealed', sa.Column('dedicated_mark', sa.Integer(), nullable=False, server_default='0'), schema=schema)

"""05.26: durable current credential-test identity, forward-only after0027."""
from alembic import op
import sqlalchemy as sa

revision = '0028'
down_revision = '0027'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # No backfill: cached legacy success cannot prove which contract was tested.
    # As in0023: Alembic ALTER COLUMN DDL bypasses SQLAlchemy's schema map.
    schema = op.get_bind().get_execution_options().get('schema_translate_map', {}).get('cap_credentials', 'cap_credentials')
    op.add_column('sealed', sa.Column('success_proof', sa.Text(), nullable=True), schema=schema)

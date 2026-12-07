"""A person's Home conversation generation (brain-first-studio §3.1 amended; design section 8.1).

One host table, `home_generations`: one row per person (`client_id`, `tenant_id`, `subject_id`) holding the number of the person's
CURRENT Home conversation. No row means generation 0, whose session id is today's `home:<h>` unchanged; generation n >= 1 is
`home:<h>:<n>`. "New conversation" moves the number up by one with a compare-and-set on the generation the person is leaving, so a
double click or a second tab makes one bump. The old generations' runs stay in `runs` and are not listed.

The table is the host's, like `billing_agent_cursors` (0047): not in the kernel's metadata or writer map, and `hosts/home_conversation.py`
is its one writer (design section 8.1). Forward-only and an expand step: a new table nothing older reads, and an older
binary keeps one Home conversation per person.
"""
from alembic import op
import sqlalchemy as sa

revision = '0049'
down_revision = '0048'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table(
        'home_generations',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('subject_id', sa.Text(), nullable=False),
        sa.Column('generation', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'subject_id', name='pk_home_generations'),
        sa.CheckConstraint('generation >= 0', name='ck_home_generations_generation'),
        sa.CheckConstraint("client_id <> '' AND tenant_id <> '' AND subject_id <> ''", name='ck_home_generations_owner'),
    )

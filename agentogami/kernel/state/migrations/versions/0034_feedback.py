"""05.55 / delivered-chat feedback and the review set's settings, under the quality namespace.

Additive and forward-only, like 0026, 0029, 0031 and 0033. Two new, empty tables in `cap_quality`; no existing row is
read, moved or rewritten, and an older binary never touches them, so this is an expand step that `agentogami migrate`
applies after 0033. Same `create_table` shape as 0029 and 0033 (SQLAlchemy applies the test schema map to
`create_table`). Neither table is registered in the public NamespaceStore: a host row module writes them (as it does
`build_tasks`), and no tool, draft or tested agent reads them.

`feedback`: one rating of one answer, by one giver.

- Scope and identity: `(client_id, tenant_id, feedback_id)`. `run_id` is the run whose answer was rated (the "message id" of
  `POST /v1/feedback` is the run's id); `spec_hash` the agent version that run was admitted under; `subject_id` the giver
  (a signed end user `widget-user:<id>`, an anonymous visitor, or a staff subject), `giver_kind` which of them.
  One giver has one rating per run (`uq_feedback_run_giver`): a changed mind is an update, not a second row.
- `rating`: `up`, `down`, or `flag` (the client's Flag button in Try & runs). `comment` is untrusted text, at most 2000
  characters, redacted before it is stored, quoted and never obeyed.
- The review set is the rows with `rating` `down` or `flag` whose `state` is `new` or `drafted`. `state` runs `new` ->
  `drafted` (the brain grouped it into a draft case, `draft_id`) -> `promoted` (the client confirmed it and the case joined a
  new set version; `case_ref` names it, the `source_ref` of the case) or `dropped`. A group is the rows that share a
  `draft_id`; there is no groups table.
- Custody for erasure: `workspace_id` and `workspace_owner_subject_id` are the run's 0027 origin pair, copied
  when the row is written; both are NULL for a customer chat of a delivered agent (its runs have no workspace). The
  composite foreign key to `cap_quality.workspaces` is enforced only when `workspace_id` is set (MATCH SIMPLE), and a row
  with an origin must carry both halves (`ck_feedback_origin_pair`).
- There is no foreign key to `runs`: the runtime purge deletes a run's row while its erasure receipt stays, and the feedback
  custodian (`hosts/feedback_custody.py`, S6 census, manifest, purge) deletes these rows by their own identity first.

`feedback_settings`: the per-agent switch. No row means feedback is ON (on by default). `scope_key` is
`deployment` or `workspace:<id>`; the client switches it off from the product, the host writes one row per switch.

"""
from alembic import op
import sqlalchemy as sa

revision = '0034'
down_revision = '0033'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.create_table('feedback',
        sa.Column('client_id', sa.Text, primary_key=True),
        sa.Column('tenant_id', sa.Text, primary_key=True),
        sa.Column('feedback_id', sa.Text, primary_key=True),
        sa.Column('run_id', sa.Text, nullable=False),
        sa.Column('spec_hash', sa.Text, nullable=False),
        sa.Column('subject_id', sa.Text, nullable=False),
        sa.Column('giver_kind', sa.Text, nullable=False),
        sa.Column('rating', sa.Text, nullable=False),
        sa.Column('comment', sa.Text),
        sa.Column('state', sa.Text, nullable=False, server_default='new'),
        sa.Column('draft_id', sa.Text),
        sa.Column('case_ref', sa.Text),
        sa.Column('workspace_id', sa.Text),
        sa.Column('workspace_owner_subject_id', sa.Text),
        sa.Column('revision', sa.Integer, nullable=False, server_default='0'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'workspace_id'],
            ['cap_quality.workspaces.client_id', 'cap_quality.workspaces.tenant_id',
             'cap_quality.workspaces.workspace_id'], name='fk_feedback_workspace'),
        sa.CheckConstraint("rating IN ('up', 'down', 'flag')", name='ck_feedback_rating'),
        sa.CheckConstraint("giver_kind IN ('end_user', 'staff')", name='ck_feedback_giver'),
        sa.CheckConstraint("state IN ('new', 'drafted', 'promoted', 'dropped')", name='ck_feedback_state'),
        sa.CheckConstraint('comment IS NULL OR char_length(comment) <= 2000', name='ck_feedback_comment'),
        sa.CheckConstraint('revision >= 0', name='ck_feedback_revision'),
        sa.CheckConstraint('(workspace_id IS NULL) = (workspace_owner_subject_id IS NULL)', name='ck_feedback_origin_pair'),
        sa.CheckConstraint("(state IN ('drafted', 'promoted')) = (draft_id IS NOT NULL)", name='ck_feedback_draft'),
        sa.CheckConstraint("(state = 'promoted') = (case_ref IS NOT NULL)", name='ck_feedback_case'),
        sa.UniqueConstraint('client_id', 'tenant_id', 'run_id', 'subject_id', name='uq_feedback_run_giver'),
        schema='cap_quality')
    op.create_index('ix_feedback_review', 'feedback', ['client_id', 'tenant_id', 'state', 'created_at'],
                    schema='cap_quality', postgresql_where=sa.text("rating IN ('down', 'flag')"))
    op.create_index('ix_feedback_workspace', 'feedback', ['client_id', 'tenant_id', 'workspace_id'],
                    schema='cap_quality', postgresql_where=sa.text('workspace_id IS NOT NULL'))
    op.create_table('feedback_settings',
        sa.Column('client_id', sa.Text, primary_key=True),
        sa.Column('tenant_id', sa.Text, primary_key=True),
        sa.Column('scope_key', sa.Text, primary_key=True),
        sa.Column('enabled', sa.Boolean, nullable=False),
        sa.Column('updated_by', sa.Text, nullable=False),
        sa.Column('revision', sa.Integer, nullable=False, server_default='0'),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("scope_key = 'deployment' OR scope_key ~ '^workspace:ws_[0-9a-f]{12}$'", name='ck_feedback_settings_scope'),
        sa.CheckConstraint('revision >= 0', name='ck_feedback_settings_revision'),
        schema='cap_quality')

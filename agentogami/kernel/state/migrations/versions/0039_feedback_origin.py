"""05.58 / a feedback item can come from a live agent's conversation, and says which.

Additive and forward-only, like 0027 and 0037: `cap_quality.feedback` gains one nullable `origin` JSON object and a check that
it is an object. No row is read, moved or rewritten, nothing is backfilled, and an older binary ignores the column, so this is an
expand step that `agentogami migrate` applies after 0038's contract (the routine path reaches it).

`origin` is NULL for every item that exists today: a rating of a run the Studio itself holds (the customer chats of a delivered
agent, and the client's own flags of Try & runs), whose question and answer are read from `runs` by `run_id`. For an item the
client imported from a LIVE conversation ("Make this a test case", `hosts/studio_conversations.py`) there is no run in the Studio
to read, so `origin` is the item's own provenance and the one exchange that was chosen:
`{"source": "live", "session": "<served session id>", "run": "<served run id>", "question": "...", "answer": "..."}`, the question
and the answer redacted and cut to 600 characters. That is all of the conversation the Studio keeps; the rest stays in the served
deployment, which retains and erases it. The item's `run_id` is `live:<served run id>`, so the unique key refuses a second import
of the same answer and no Studio run can share its name. Custody is unchanged: the row's `workspace_id` and owner pair are the
workspace's, so the feedback custodian erases it with the agent.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0039'
down_revision = '0038'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # As in 0023 and 0037: Alembic DDL does not apply SQLAlchemy's schema map, so use the same logical->physical lookup.
    bind = op.get_bind()
    schema = bind.get_execution_options().get('schema_translate_map', {}).get('cap_quality', 'cap_quality')
    op.add_column('feedback', sa.Column('origin', JSONB, nullable=True), schema=schema)
    # NOT VALID, then VALIDATE: adding the check takes only a brief lock, and the scan of the table runs under the weaker one
    # that lets reads and writes go on (a new column is NULL in every row, so the scan finds nothing, but the habit is the rule).
    table = f'{bind.dialect.identifier_preparer.quote(schema)}.feedback'
    bind.execute(sa.text(f"ALTER TABLE {table} ADD CONSTRAINT ck_feedback_origin "
                         "CHECK (origin IS NULL OR jsonb_typeof(origin) = 'object') NOT VALID"))
    bind.execute(sa.text(f'ALTER TABLE {table} VALIDATE CONSTRAINT ck_feedback_origin'))

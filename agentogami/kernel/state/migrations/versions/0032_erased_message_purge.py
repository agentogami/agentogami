"""item 10 S6.1: `messages` stay insert-only, except the erasure purge of a receipted run.

0001's `trg_messages_insert_only` refuses every UPDATE and DELETE of `messages` (originals never change).
requires real payload deletion when a workspace is erased, so this revision replaces only the trigger
FUNCTION (the trigger itself is unchanged): UPDATE stays refused, and DELETE is allowed only for a row whose
run has an `erased_runs` receipt in the same client and tenant, for a workspace whose lifecycle row (same
owner) is `retiring` or `erased`, and whose `runs` row, while it still exists (the purge deletes messages
first), carries that same scope and workspace origin. The database therefore refuses a message purge before
its receipt and the retirement are visible to the deleting transaction (runtime's purge also refuses inside
the retirement transaction itself; `kernel/runtime/run_erasure.py`). Older binaries never delete a message, so this is an
expand step: routine `agentogami migrate` applies it after 0031.

Pattern from 0001_initial.py (the same plpgsql trigger function, CREATE OR REPLACE keeps its trigger) (L530-558: one owner-and-scope
existence check decides before the row is touched).
"""
from alembic import op

revision = '0032'
down_revision = '0031'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.execute(
        "CREATE OR REPLACE FUNCTION messages_insert_only() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN "
        "IF TG_OP = 'DELETE' AND EXISTS (SELECT 1 FROM erased_runs e JOIN workspace_lifecycle w "
        "ON w.client_id = e.client_id AND w.tenant_id = e.tenant_id AND w.workspace_id = e.workspace_id "
        "AND w.owner_subject_id = e.workspace_owner_subject_id "
        "WHERE e.client_id = OLD.client_id AND e.tenant_id = OLD.tenant_id AND e.run_id = OLD.run_id "
        "AND w.state IN ('retiring', 'erased') "
        "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.run_id = OLD.run_id AND (r.client_id <> e.client_id "
        "OR r.tenant_id <> e.tenant_id OR r.workspace_id IS DISTINCT FROM e.workspace_id "
        "OR r.workspace_owner_subject_id IS DISTINCT FROM e.workspace_owner_subject_id))) THEN RETURN OLD; END IF; "
        "RAISE EXCEPTION USING MESSAGE = 'messages are insert-only: ' || TG_OP || ' refused'; "
        "END $$"
    )

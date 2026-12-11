"""migration 0071: the Operator area's list of changes also records what did not change: a key change the provider refused (or
whose check was unclear, so nothing was saved), a check of the key in use, and "Back to the server file" under its own name.

- `ck_operator_audit_action` takes three more actions: `route_file` (every role uses the server file's models again, as a new
  revision), `key_refused` (a new key was not saved) and `key_tested` (the key in use was checked).
- `ck_operator_audit_detail` takes one more key, `outcome`: the check's fixed outcome code (`accepted`, `answered`, or the probe's
  failure code such as `key_refused`). Like `hint`, `revision` and `note` it is not a value: a key still has no column or key to
  land in, and `hosts/operator_audit.py` accepts only codes from its closed list.

Forward-only and an expand step: each check is replaced under the same name by one that accepts every row the old one did, in this
revision's one transaction, so no stored row is read, moved or rewritten, and an older binary writes only actions and keys that stay
valid. Each is added NOT VALID and then validated, as 0041 does.
"""
from alembic import op

revision = '0071'
down_revision = '0070'
branch_labels = None
depends_on = None
migration_kind = 'expand'

ACTIONS = ('key_set', 'key_restored', 'key_removed', 'route_saved', 'route_restored', 'route_file', 'key_refused', 'key_tested')


def upgrade():
    listed = ", ".join(f"'{action}'" for action in ACTIONS)
    op.execute("ALTER TABLE operator_audit DROP CONSTRAINT ck_operator_audit_action")
    op.execute(f"ALTER TABLE operator_audit ADD CONSTRAINT ck_operator_audit_action CHECK (action IN ({listed})) NOT VALID")
    op.execute("ALTER TABLE operator_audit VALIDATE CONSTRAINT ck_operator_audit_action")
    op.execute("ALTER TABLE operator_audit DROP CONSTRAINT ck_operator_audit_detail")
    op.execute("ALTER TABLE operator_audit ADD CONSTRAINT ck_operator_audit_detail CHECK (jsonb_typeof(detail) = 'object' AND "
               "detail - 'hint' - 'revision' - 'note' - 'outcome' = '{}'::jsonb) NOT VALID")
    op.execute("ALTER TABLE operator_audit VALIDATE CONSTRAINT ck_operator_audit_detail")

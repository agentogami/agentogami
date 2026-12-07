"""W2: the evaluation journal holds confirmation trials: `evaluation_attempt_states.retry` accepts 0 to 5, not only 0 and 1.

A case whose decided verdict is a failure decided by the judge runs again, up to three trials in all, decided 2 of 3
(capabilities/quality/trials.py). Each trial keeps the one rerun after `invalid`, so a slot's `retry` is 2 x trial + rerun
(capabilities/quality/evaluation.py `slot_retry`). The unique key (client, tenant, op, case_index, role, retry) of 0031 is unchanged
and now holds each trial's attempt and its rerun once, so a confirmation trial can never be journaled twice.

Forward-only and an expand step, like 0039: the check `retry IN (0,1)` of 0031 (`evaluation_attempt_states_retry_check`) is
replaced by `retry >= 0 AND retry <= 5` under the same name, in this revision's one transaction (a failure leaves the old check
and the 0040 stamp). The new check accepts every value the old one did, so no stored row is read, moved or rewritten, and an older
binary writes only 0 and 1, which stay valid. It is added NOT VALID and then validated, as 0039 does. Run every instance on a build
that knows 0041 before a self-test runs a confirmation trial: an older binary refuses to read a reservation with retry 2 or more
(its AttemptClaim allows 0 and 1), and so does not settle that evaluation.
"""
from alembic import op
import sqlalchemy as sa

revision = '0041'
down_revision = '0040'
branch_labels = None
depends_on = None
migration_kind = 'expand'

CHECK = 'evaluation_attempt_states_retry_check'


def upgrade():
    # As in 0023, 0037 and 0039: Alembic DDL does not apply SQLAlchemy's schema map, so use the same logical->physical lookup.
    bind = op.get_bind()
    schema = bind.get_execution_options().get('schema_translate_map', {}).get('cap_quality', 'cap_quality')
    table = f'{bind.dialect.identifier_preparer.quote(schema)}.evaluation_attempt_states'
    bind.execute(sa.text(f'ALTER TABLE {table} DROP CONSTRAINT {CHECK}'))
    bind.execute(sa.text(f'ALTER TABLE {table} ADD CONSTRAINT {CHECK} CHECK (retry >= 0 AND retry <= 5) NOT VALID'))
    bind.execute(sa.text(f'ALTER TABLE {table} VALIDATE CONSTRAINT {CHECK}'))

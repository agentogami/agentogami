"""D272 0030: digest-only run request keys; empty erased-run receipts and artifact write intents.

Definition b272-0030 (sealed R2/D263/D272), as written:

1. `run_requests.request_key` becomes `request_keys.request_key_digest` of the exact stored key: the same
   column name, text type, `pk_run_requests` column tuple and name, and every fingerprint, run pointer
   and time preserved. A temporary digest column is filled in bounded keyset batches, then checked:
   a malformed key, an unencodable key or two rows of one scope with one digest refuse the revision.
   Only then, in the same transaction, the PK is dropped, the key column takes the digests in one
   statement, the temporary column goes and the same PK returns. The old PK is never updated in place
   row by row: a stored raw key may equal another row's digest. Nothing infers that a 64-hex key is
   already hashed.
2. `erased_runs` (runtime) and `artifact_write_intents` (dispatch) are created empty. No code writes
   them yet; no foreign key requires a payload row that deletion removes.

A CONTRACT step and a maintenance step: no rollback below 0030. Release N inserts and compares raw keys,
so it can neither run beside nor after this conversion. The routine `agentogami migrate` stops at 0029;
0030 runs only under `agentogami migrate --contract` (05.46), inside its one outer transaction, after
`migrate._lock_work` (NOWAIT) and `_check_work` refuse while an older release has nonterminal runs,
live leases or pending approvals: stop older deployments and prevent restart/traffic first. Its own
first statement takes `run_requests` ACCESS EXCLUSIVE NOWAIT, so nothing admits a request during the
conversion and an in-flight start refuses the migration cleanly instead of queueing behind it. This
release refuses to open its kernel until 0030 has committed (`hosts.wiring._require_digest_request_keys`
probes `erased_runs`, created in this same transaction). Re-running upgrade is Alembic's no-op, not a
second conversion.
"""
import re

from alembic import op
import sqlalchemy as sa

from agentogami.kernel.state import request_keys
from agentogami.kernel.state.migrate import MigrationRefused

revision = '0030'
down_revision = '0029'
branch_labels = None
depends_on = None
migration_kind = 'contract'

BATCH = 500
# Frozen like 0001/0002's lists: `RunStatus` terminal values, `Mode`, `PrincipalKind` as of 0030.
TERMINAL_RUN_STATUSES = ('completed', 'failed', 'cancelled', 'limit_reached')
MODES = ('chat', 'work')
PRINCIPAL_KINDS = ('user', 'service', 'trigger')
INTENT_STATES = ('pending', 'published')
# `contracts._Name` (the RunRequest key): at least one non-whitespace character.
_NONBLANK = re.compile(r'\S')


class _Refused(MigrationRefused):
    """Safe operator diagnostics (the CLI prints them as a refusal): never a stored key, scope or run id."""


def _sql_list(values):
    assert all(value.replace('_', '').isalpha() and value.islower() for value in values), values
    return ', '.join(f"'{value}'" for value in values)


def _digest(raw):
    if not isinstance(raw, str) or _NONBLANK.search(raw) is None:
        raise _Refused('0030 refused: a stored request key is malformed; nothing was converted')
    try:
        # Looked up on the module, so the one helper is the one encoding.
        return request_keys.request_key_digest(raw)
    except (TypeError, UnicodeEncodeError):
        raise _Refused('0030 refused: a stored request key cannot be encoded; nothing was converted') from None



# (L46-87: a Python data backfill through op.get_bind() inside the revision's own transaction), with
# changes: bounded keyset batches over the primary key into a temporary column, and refusal, not skip.
def _backfill(bind):
    key = ('client_id', 'tenant_id', 'subject_id', 'request_key')
    select = ('SELECT client_id, tenant_id, subject_id, request_key FROM run_requests {where} '
              'ORDER BY client_id, tenant_id, subject_id, request_key LIMIT :limit')
    after = None
    while True:
        where = '' if after is None else 'WHERE (client_id, tenant_id, subject_id, request_key) > (:c, :t, :s, :k)'
        params = {'limit': BATCH} if after is None else {'limit': BATCH, **dict(zip('ctsk', after))}
        rows = bind.execute(sa.text(select.format(where=where)), params).all()
        if not rows:
            return
        bind.execute(sa.text(
            'UPDATE run_requests SET request_key_digest = :digest WHERE client_id = :client_id '
            'AND tenant_id = :tenant_id AND subject_id = :subject_id AND request_key = :request_key'),
            [{**dict(zip(key, row)), 'digest': _digest(row.request_key)} for row in rows])
        after = tuple(rows[-1])


def _check(bind):
    missing = bind.execute(sa.text('SELECT count(*) FROM run_requests WHERE request_key_digest IS NULL')).scalar_one()
    if missing:
        raise _Refused('0030 refused: a stored request key was not converted; nothing was converted')
    collision = bind.execute(sa.text(
        'SELECT 1 FROM run_requests GROUP BY client_id, tenant_id, subject_id, request_key_digest '
        'HAVING count(*) > 1 LIMIT 1')).first()
    if collision is not None:
        raise _Refused('0030 refused: two stored request keys of one scope share a digest; nothing was converted')


def upgrade():
    bind = op.get_bind()
    bind.execute(sa.text('LOCK TABLE run_requests IN ACCESS EXCLUSIVE MODE NOWAIT'))
    op.add_column('run_requests', sa.Column('request_key_digest', sa.Text(), nullable=True))
    _backfill(bind)
    _check(bind)
    op.drop_constraint('pk_run_requests', 'run_requests', type_='primary')
    bind.execute(sa.text('UPDATE run_requests SET request_key = request_key_digest'))
    op.drop_column('run_requests', 'request_key_digest')
    op.create_primary_key('pk_run_requests', 'run_requests', ['client_id', 'tenant_id', 'subject_id', 'request_key'])

    # runtime writes it, later, only from a verified frozen closure in the irreversible retirement
    # transaction. Identity and verified digests only: no input, result, principal/scope JSON, labels,
    # reasons, raw sessions, request keys, tool names or SDK history. `run_created_at` is the original
    # run's time; `created_at` is the receipt's. Settled accounting stays with its custodian.
    op.create_table('erased_runs',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('run_id', sa.Text(), nullable=False),
        sa.Column('workspace_id', sa.Text(), nullable=False),
        sa.Column('workspace_owner_subject_id', sa.Text(), nullable=False),
        sa.Column('root_run_id', sa.Text(), nullable=False),
        sa.Column('parent_run_id', sa.Text(), nullable=True),
        sa.Column('principal_kind', sa.Text(), nullable=False),
        sa.Column('principal_subject_digest', sa.Text(), nullable=False),
        sa.Column('session_digest', sa.Text(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        sa.Column('mode', sa.Text(), nullable=False),
        sa.Column('generation', sa.Integer(), nullable=False),
        sa.Column('spec_hash', sa.Text(), nullable=False),
        sa.Column('request_fingerprint', sa.Text(), nullable=False),
        sa.Column('provenance_digest', sa.Text(), nullable=False),
        sa.Column('run_created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'run_id', name='pk_erased_runs'),
        sa.CheckConstraint(f'status IN ({_sql_list(TERMINAL_RUN_STATUSES)})', name='ck_erased_runs_status'),
        sa.CheckConstraint(f'mode IN ({_sql_list(MODES)})', name='ck_erased_runs_mode'),
        sa.CheckConstraint(f'principal_kind IN ({_sql_list(PRINCIPAL_KINDS)})', name='ck_erased_runs_principal_kind'))

    # dispatch writes it, later, before the first final/temporary byte: a private pending-write record,
    # never a published Artifact. Both origin fields are NULL together only when attribution is
    # unproved, which never exempts deletion. No payload, filename, MIME text, idempotency key or JSON.
    op.create_table('artifact_write_intents',
        sa.Column('client_id', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('intent_id', sa.Text(), nullable=False),
        sa.Column('owner_subject_id', sa.Text(), nullable=False),
        sa.Column('workspace_id', sa.Text(), nullable=True),
        sa.Column('workspace_owner_subject_id', sa.Text(), nullable=True),
        sa.Column('run_id', sa.Text(), nullable=True),
        sa.Column('session_digest', sa.Text(), nullable=True),
        sa.Column('blob_name', sa.Text(), nullable=False),
        sa.Column('temporary_name', sa.Text(), nullable=False),
        sa.Column('sha256', sa.Text(), nullable=False),
        sa.Column('size', sa.BigInteger(), nullable=False),
        sa.Column('state', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'intent_id', name='pk_artifact_write_intents'),
        sa.UniqueConstraint('client_id', 'blob_name', name='uq_artifact_write_intents_blob_name'),
        sa.UniqueConstraint('client_id', 'temporary_name', name='uq_artifact_write_intents_temporary_name'),
        sa.CheckConstraint('size >= 0', name='ck_artifact_write_intents_size'),
        sa.CheckConstraint(f'state IN ({_sql_list(INTENT_STATES)})', name='ck_artifact_write_intents_state'),
        sa.CheckConstraint('(workspace_id IS NULL) = (workspace_owner_subject_id IS NULL)',
                           name='ck_artifact_write_intents_origin'))

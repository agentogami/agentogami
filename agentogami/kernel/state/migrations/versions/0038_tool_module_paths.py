"""05.49: the brain's tool modules moved out of the core package, so stored specs follow.

A spec snapshot names its tool modules by import path (`tools.modules`), and a run that resumes loads them by that name. The
product's move renamed the brain's: `agentogami.ext.brain.<m>` became `brain.<m>` and `agentogami.ext.<m>` became
`brain.ext.<m>`. A snapshot that still says the old path cannot be composed by this release (and the core keeps no alias that
names a client), so this revision rewrites them.

For each snapshot whose `tools.modules` (and the `module` fields of its stored report) hold an old path: the module names
are renamed, the spec's hash is recomputed (it is the sha256 of the spec's canonical JSON, `kernel/compose/load.py:spec_hash`),
the snapshot is stored under the new hash, and the copies of the hash in `runs` and `feedback` follow. The old snapshot row
goes. History stays as it was: `erased_runs` receipts and the outbox events keep the hash they were written with (they are
records of what happened, not references the runtime resolves). A snapshot whose stored hash is not the hash of its stored
spec is left alone (it could not be loaded before either).

Idempotent: a snapshot with no old path is not touched, so a second run (or a database that never held one) changes nothing.
A CONTRACT step: release N cannot compose the renamed snapshots, so it runs under `agentogami migrate --contract`, with the
older deployments stopped, like 0030. No downgrade.
"""
import hashlib
import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0038'
down_revision = '0037'
branch_labels = None
depends_on = None
migration_kind = 'contract'

# Longest first: `agentogami.ext.brain.x` -> `brain.x`, then `agentogami.ext.x` -> `brain.ext.x`.
RENAMES = (('agentogami.ext.brain', 'brain'), ('agentogami.ext', 'brain.ext'))


def rename(module):
    for old, new in RENAMES:
        if module == old or module.startswith(old + '.'):
            return new + module[len(old):]
    return module


def canonical_hash(spec):
    text = json.dumps(spec, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _rename_report(value, key=None):
    """The `module` fields (and `modules` lists) of a stored report; no other string is touched."""
    if isinstance(value, dict):
        return {k: _rename_report(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_rename_report(item, key) for item in value]
    if isinstance(value, str) and key in ('module', 'modules'):
        return rename(value)
    return value


def rewrite(connection):
    """Rename the old module paths in every stored snapshot and re-key it by its new hash. Returns the snapshots changed."""
    rows = connection.execute(sa.text(
        "SELECT client_id, tenant_id, spec_hash, spec, report FROM spec_snapshots "
        "WHERE spec::text LIKE '%agentogami.ext%' OR report::text LIKE '%agentogami.ext%'")).mappings().all()
    # As in 0023 and 0037: raw SQL does not apply SQLAlchemy's schema map, so look the quality schema up the same way.
    schema = connection.get_execution_options().get('schema_translate_map', {}).get('cap_quality', 'cap_quality')
    feedback = connection.dialect.identifier_preparer.quote(schema) + '.feedback'
    changed = 0
    for row in rows:
        spec, old_hash = row['spec'], row['spec_hash']
        modules = ((spec.get('tools') or {}).get('modules')) if isinstance(spec, dict) else None
        if not isinstance(modules, list) or canonical_hash(spec) != old_hash:
            continue
        renamed = [rename(module) if isinstance(module, str) else module for module in modules]
        if renamed == modules:
            continue
        new_spec = {**spec, 'tools': {**spec['tools'], 'modules': renamed}}
        new_hash = canonical_hash(new_spec)
        report = _rename_report(row['report'])
        key = {'client': row['client_id'], 'old': old_hash, 'new': new_hash}
        connection.execute(sa.text(
            "INSERT INTO spec_snapshots (client_id, tenant_id, spec_hash, spec, report, core_release, created_at) "
            "SELECT client_id, tenant_id, :new, :spec, :report, core_release, created_at FROM spec_snapshots "
            "WHERE client_id = :client AND spec_hash = :old ON CONFLICT DO NOTHING"
        ).bindparams(sa.bindparam('spec', type_=JSONB), sa.bindparam('report', type_=JSONB)),
            {**key, 'spec': new_spec, 'report': report})
        for table in ('runs', feedback):
            connection.execute(sa.text(f"UPDATE {table} SET spec_hash = :new WHERE client_id = :client AND spec_hash = :old"), key)
        connection.execute(sa.text("DELETE FROM spec_snapshots WHERE client_id = :client AND spec_hash = :old"), key)
        changed += 1
    return changed


def upgrade():
    rewrite(op.get_bind())

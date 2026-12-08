"""05.27: what QualityService.publish leaves behind for a set, so a test can name the workspace's CURRENT set.

Publishing stores each case as an approved version (never retiring one a newer set replaced) and the set version,
approved by an operation admitted at some time. The current set is the newest such set (`build_task.current_set_pin`).
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy.dialects.postgresql import insert

from agentogami.capabilities.quality.models import digest, make_manifest
from agentogami.capabilities.quality.service import version_key
from agentogami.capabilities.quality.tables import versions
from agentogami.kernel.state import tables
from tests.kernel.state.conftest import StateDb

T0 = datetime(2026, 10, 1, tzinfo=timezone.utc)


async def add_current_set(conn, wid, payloads, *, minutes=0, settings=None, tag='1', states=None, client='c1', tenant='t1'):
    """Insert the cases (approved unless `states` says otherwise; a version already stored is left as it is) and one
    approved set holding exactly `payloads`, approved `minutes` after T0. Returns the set's manifest."""
    manifest = make_manifest(tuple(payloads), settings=settings or {})
    op = f'op-set-{tag}-{wid}'
    db = StateDb(None)
    await conn.execute(tables.runs.insert().values(**db.run_row(client_id=client, tenant_id=tenant, run_id=f'run-{op}',
        status='completed')))
    await conn.execute(tables.operations.insert().values(**db.operation_row(client_id=client, tenant_id=tenant, op_id=op,
        run_id=f'run-{op}', created_at=T0 + timedelta(minutes=minutes))))
    rows = [('case', digest(payload), payload, (states or {}).get(digest(payload), 'approved')) for payload in payloads]
    rows.append(('set', manifest.sha256, manifest.model_dump(mode='json'), 'approved'))
    for kind, version, payload, state in rows:
        await conn.execute(insert(versions).values(client_id=client, tenant_id=tenant,
            version_key=version_key(wid, kind, version), workspace_id=wid, version_id=version, revision=0, kind=kind,
            payload=payload, sha256=digest(payload), approval_id='approval-' + tag, op_id=op, state=state
            ).on_conflict_do_nothing())
    return manifest

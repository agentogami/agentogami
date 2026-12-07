"""04.54 hard worker-loss proof; existing Hermes-derived kill harness only.

Parent creates the real approved operation. The child executes its real worker
claim and parks only after a separately observed branch receipt COMMIT. A file
journal is the offline destination, not kernel state or a replacement authority.
"""
import asyncio
import json
from pathlib import Path

from sqlalchemy import select

from agentogami.hosts.pr_phases import phases
from agentogami.kernel.state import tables
from agentogami.testing.faults.harness import kill_at_barrier, spawn_child


async def kill_branch_worker(harness, kernel, run_id, directory, schema):
    import agentogami
    from agentogami.testing.reference.harness import _store_for
    store = _store_for(schema)
    payload = {'schema': store.name, 'url': store.url.render_as_string(hide_password=False),
        'client_id': harness.client_id, 'clock': harness.clock().isoformat(),
        'harness_dir': str(harness._dir), 'scripts': harness._scripts, 'run_id': run_id,
        'directory': str(directory), 'origin': str(Path(agentogami.__file__).resolve())}
    config = directory / 'worker.json'
    config.write_text(json.dumps(payload), encoding='utf-8')
    script = """
import json
from pathlib import Path
import agentogami
import pytest
from sqlalchemy.engine import make_url
from agentogami.testing.db import PgSchema
from agentogami.testing.pr_native import native_pr_case
import agentogami.testing.reference.harness as module
payload = json.loads(Path(CONFIG).read_text(encoding='utf-8'))
assert Path(agentogami.__file__).resolve() == Path(payload['origin']), 'worker source differs'
schema = PgSchema(payload['schema'], make_url(payload['url']))
with pytest.MonkeyPatch.context() as patch:
    patch.setattr(module, '_store_for', lambda ignored: schema)
    native_pr_case(schema, Path(payload['directory']), patch, 'hard-kill-worker', restart=payload)
raise AssertionError('worker returned past its required hard-kill barrier')
""".replace('CONFIG', repr(str(config)))
    child = spawn_child(script)
    await asyncio.to_thread(kill_at_barrier, child, directory / 'branch-committed',
        what='PR worker after branch receipt COMMIT and before PR intent')
    async with kernel.host.engine.connect() as conn:
        operation = (await conn.execute(select(tables.operations).where(
            tables.operations.c.client_id == harness.client_id,
            tables.operations.c.run_id == run_id))).mappings().one()
        journal = (await conn.execute(select(phases).where(
            phases.c.client_id == harness.client_id, phases.c.tenant_id == harness.principal.tenant_id,
            phases.c.op_id == operation['op_id']))).mappings().all()
        run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
    assert run['status'] == 'running' and operation['status'] == 'admitted'
    assert len(journal) == 4 and all(row['state'] == 'finished' for row in journal)
    assert not any(row['step'] == 'pr' for row in journal)
    target = operation['preconditions']['target']
    [branch] = [row for row in journal if row['step'] == 'branch']
    assert branch['receipt'] == {'ref': 'refs/heads/' + target['branch'], 'sha': target['head']}
    effects = destination_rows(directory)
    assert len(effects) == 4 and len({row['path'] for row in effects}) == 4
    assert 'pr' not in effects[-1]['state']
    assert effects[-1]['state']['branch']['object']['sha'] == target['head']
    assert effects[-1]['state']['commit'] == {'sha': target['head'], 'tree': {'sha': target['tree']},
        'parents': [{'sha': target['base']}]}
    return dict(operation), effects[-1]['state']


def destination_rows(directory):
    return [json.loads(line) for line in (directory / 'destination.jsonl').read_text(encoding='utf-8').splitlines()]

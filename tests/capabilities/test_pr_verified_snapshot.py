"""04.54 snapshot uses native task/file/verification operations and exact receipts."""
from dataclasses import replace
import hashlib
import importlib.util
import json
from uuid import uuid4

import pytest

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec, GuardViolation, RunStatus, VerificationStatus
from agentogami.kernel.policy import scope_of
from agentogami.testing import tasks
from agentogami.testing.reference.harness import ReferenceKernel


@pytest.mark.postgres
def test_pr_snapshot_uses_actual_current_task_verification_and_files(pg_schema):
    assert importlib.util.find_spec('agentogami.hosts.pr_snapshot'), 'PR preparation needs the authoritative task verification reader'
    from agentogami.hosts.pr_snapshot import verified_snapshot
    client = tasks.fixture_client()
    spec = client.spec.model_dump(mode='json')
    spec['capabilities']['ver'] = {'idempotency_window_s': 600.0}
    harness = ReferenceKernel(pg_schema, client=replace(client, spec=AgentSpec.model_validate(spec)), catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes': frozenset({'tasks.read', 'tasks.write'})})
    async def scenario(kernel):
        session = 'pr-snapshot-' + uuid4().hex
        criterion = json.dumps({'gate': 'artifact', 'path': 'report.txt', 'sha256': hashlib.sha256(b'report\n').hexdigest()},
            sort_keys=True, separators=(',', ':'))
        created = await tasks.admit(harness, kernel, (('create_task', {**tasks.CREATE,
            'repository': 'owner/project', 'base_revision': 'a'*40, 'done_criteria': [criterion]}),),
            session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, created)
        task_id = next(row['task_id'] for row in (await tasks.rows(kernel, harness))['tasks']
            if row['source_message']['run_id'] == created)
        written = await tasks.admit(harness, kernel, (('ws_write', {
            'task': task_id, 'path': 'report.txt', 'content': 'report\n'}),), session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, written)
        async def read():
            async with kernel.host.units(scope_of(harness.principal)) as uow:
                return await verified_snapshot(kernel.composer._verification, uow, harness.principal,
                    task_id, spec_ref=kernel.spec_ref)
        with pytest.raises(GuardViolation, match='passing verification'):
            await read()
        verified = await tasks.admit(harness, kernel, (('verify_task', {'task': task_id}),),
            session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, verified)
        assert (await kernel.runtime.result(verified, harness.principal)).status is RunStatus.COMPLETED
        assert (await kernel.runtime.result(verified, harness.principal)).verification_status is VerificationStatus.PASSED
        snapshot = await read()
        assert snapshot.files == (('report.txt', b'report\n'),)
        assert snapshot.deleted == ()
        assert snapshot.proof['repository'] == 'owner/project' and snapshot.proof['base_revision'] == 'a'*40
        assert snapshot.proof['files_revision'] == 1
        changed = await tasks.admit(harness, kernel, (('ws_write', {
            'task': task_id, 'path': 'later.txt', 'content': 'new file'}),), session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, changed)
        with pytest.raises(GuardViolation, match='passing verification'):
            await read()
    harness._drive(scenario)

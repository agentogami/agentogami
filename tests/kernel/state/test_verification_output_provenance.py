"""04.90 producer prerequisite: real workspace receipts bind sandbox input.

The admitted-operation fixture supplies authority, not successful sandbox
evidence. This file tests only the production output publication boundary.
"""
from datetime import timedelta

import pytest
from sqlalchemy import select

from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
from agentogami.capabilities.tasks.workspace import Workspace
from agentogami.contracts import GuardViolation
from agentogami.hosts.sandbox_outputs import SandboxOutputs
from agentogami.hosts.task_artifacts import task_artifact_names
from agentogami.hosts.task_schema import files
from agentogami.kernel.state import SqlUnitOfWorkFactory, namespaces as ns
from test_capability_namespaces import call, deps_for, runtime
from test_sandbox_outputs import DIGEST, admitted_output, execution_call
from test_task_schema import running, store_for, task_values


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['empty', 'empty-history', 'empty-history-changed', 'unchanged', 'same-bytes-new-revision'])
def test_verification_output_receipt_binds_exact_input_revision(state_db, tmp_path, change):
    owner = running(state_db)
    action, request, outputs = admitted_output(state_db, owner)
    task = action.prepared.args['task']
    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        fence = runtime(units, owner['deadline']-timedelta(days=1)).fence
        raw = FilesystemArtifactStore(tmp_path/'blobs', client_id='c1', referenced=task_artifact_names(units, 'c1'))
        store = store_for(engine, owner)
        workspace = Workspace(store, artifacts=raw)
        with call(ns, deps_for(owner)):
            async with store.transaction() as tx:
                await tx.insert('tasks', task_values(task, creation=task))
            if change.startswith('empty-history'):
                # An authoritative empty manifest can retain a higher revision
                # after deletion/history. No successful execution is seeded.
                async with store.transaction() as tx:
                    await tx.insert('workspaces', {'task_id':task,'manifest':{},'files_revision':7})
            elif change != 'empty':
                first = await workspace.write(task, 'input.txt', 'original bytes', write_key='input')
        promoter = SandboxOutputs(units=units, fence=fence, artifacts=raw, task=task, image_digest=DIGEST)
        principal = deps_for(owner).identity.principal
        with execution_call(deps_for(owner), action):
            manifest = await promoter.manifest(principal, request)
        bound = request.model_copy(update={'files': manifest})
        if change in {'same-bytes-new-revision','empty-history-changed'}:
            with call(ns, deps_for(owner)):
                if change == 'empty-history-changed':
                    async with store.transaction() as tx:
                        state = await tx.get('workspaces',task)
                        await tx.compare_and_set('workspaces',task,expected_revision=state['revision'],
                            values={'manifest':{},'files_revision':8})
                else:
                    await workspace.write(task, 'input.txt', 'original bytes', base_hash=first['sha256'], write_key='rewrite')
            with execution_call(deps_for(owner), action):
                with pytest.raises(GuardViolation, match='input manifest'):
                    await promoter.promote(principal, bound, outputs, {})
            async with engine.connect() as conn:
                assert not (await conn.execute(select(files).where(files.c.write_key == 'execution-output:'+bound.op_id))).all()
            return
        with execution_call(deps_for(owner), action):
            await promoter.promote(principal, bound, outputs, {})
        async with engine.connect() as conn:
            rows = (await conn.execute(select(files).where(files.c.task_id == task,
                files.c.write_key == 'execution-output:'+bound.op_id))).mappings().all()
        assert len(rows) == 2 and rows[0]['receipt'] == rows[1]['receipt']
        receipt = rows[0]['receipt']
        assert 'execution' in receipt, 'output publication must retain authoritative input revision provenance'
        proof = receipt['execution']
        assert proof['op_id'] == bound.op_id
        assert proof['input_files_revision'] == (7 if change == 'empty-history' else 0 if change == 'empty' else 1)
        assert proof['input_files'] == [f.model_dump(mode='json') for f in manifest]
        assert receipt['files_revision'] == proof['input_files_revision']+1
        assert set(proof['input_manifest']) == (set() if change.startswith('empty') else {'input.txt'})
    state_db.run(scenario)

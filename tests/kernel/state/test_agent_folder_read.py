"""`load_agent` reads the agent folder from the person's own workbench, only the files the folder format names, read only."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
from agentogami.capabilities.tasks.workbench import workbench_task_id
from agentogami.contracts import Principal
from agentogami.kernel.state import SqlUnitOfWorkFactory, namespaces as ns
from test_capability_namespaces import call, deps_for, runtime
from test_task_schema import running, store_for, task_values

pytestmark = pytest.mark.postgres


def test_the_folder_is_read_from_the_persons_own_workbench_and_only_its_named_files(state_db, tmp_path):
    from agentogami.capabilities.tasks.workspace import Workspace
    from agentogami.hosts.agent_folder_read import work_folder
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, task_artifact_names
    from brain.agent_folder import is_folder_file
    owner = running(state_db)
    task = workbench_task_id('c1', 't1', 'u1', 'ws_1')

    async def go(engine):
        store = store_for(engine, owner)
        units = SqlUnitOfWorkFactory(engine)
        fence = runtime(units, owner['deadline'] - timedelta(days=1)).fence
        raw = FilesystemArtifactStore(tmp_path / 'blobs', client_id='c1', referenced=task_artifact_names(units, 'c1'))
        workspace = Workspace(store, artifacts=GuardedTaskArtifacts(raw, units=units, fence=fence))
        with call(ns, deps_for(owner)):
            async with store.transaction() as tx:
                await tx.insert('tasks', task_values(task))
            await workspace.write_many(task, {path: {'content': text} for path, text in {
                'work/agent/agent.yaml': 'name: A\n', 'work/agent/instructions.md': 'Answer.\n',
                'work/agent/tools/total.py': 'def total(x: int) -> int:\n    """Add."""\n    return x\n',
                'work/agent/tests/t1.md': 'hello\n=====\nmore\n', 'work/agent/exam.yaml': 'cases: []\n',
                'work/notes/plan.md': 'not the agent\n'}.items()}, write_key='w1')
        kernel = SimpleNamespace(host=SimpleNamespace(artifacts=raw))
        mine = SimpleNamespace(principal=Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind='user', scopes=frozenset()))
        read = await work_folder(units, lambda: kernel, mine, 'ws_1', wanted=is_folder_file)('work/agent')
        assert read['task'] == task and read['skipped'] == []
        assert read['files'] == {'agent.yaml': 'name: A\n', 'instructions.md': 'Answer.\n',
                                 'tools/total.py': 'def total(x: int) -> int:\n    """Add."""\n    return x\n'}
        other = SimpleNamespace(principal=Principal(client_id='c1', tenant_id='t1', subject_id='u2', kind='user', scopes=frozenset()))
        assert (await work_folder(units, lambda: kernel, other, 'ws_1', wanted=is_folder_file)('work/agent'))['files'] is None, \
            'another person reads nothing of this workbench'
    state_db.run(go)


def test_the_workbench_digest_moves_with_an_edit_and_not_with_the_same_bytes_again(state_db, tmp_path):
    """What the brain guard keys a workbench-reading tool's exact call on."""
    from agentogami.capabilities.tasks.workspace import Workspace
    from agentogami.hosts.agent_folder_read import workbench_digest
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, task_artifact_names
    owner = running(state_db)
    task = workbench_task_id('c1', 't1', 'u1', 'ws_digest')
    mine = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind='user', scopes=frozenset())

    async def go(engine):
        store = store_for(engine, owner)
        units = SqlUnitOfWorkFactory(engine)
        fence = runtime(units, owner['deadline'] - timedelta(days=1)).fence
        raw = FilesystemArtifactStore(tmp_path / 'blobs', client_id='c1', referenced=task_artifact_names(units, 'c1'))
        workspace = Workspace(store, artifacts=GuardedTaskArtifacts(raw, units=units, fence=fence))
        assert await workbench_digest(units, mine, 'ws_digest') == '', 'no workbench yet'
        with call(ns, deps_for(owner)):
            async with store.transaction() as tx:
                await tx.insert('tasks', task_values(task, creation='request-digest'))
            first = await workspace.write(task, 'work/agent/access.yaml', 'queries: []\n',
                                          write_key='w1')
            before = await workbench_digest(units, mine, 'ws_digest')
            assert len(before) == 16
            again = await workspace.write(task, 'work/agent/access.yaml', 'queries: []\n', base_hash=first['sha256'],
                                          write_key='w2')
            assert await workbench_digest(units, mine, 'ws_digest') == before, 'the same bytes written again change nothing'
            await workspace.write(task, 'work/agent/access.yaml', '', base_hash=again['sha256'], write_key='w3')
            assert await workbench_digest(units, mine, 'ws_digest') not in (before, '')
        other = Principal(client_id='c1', tenant_id='t1', subject_id='u2', kind='user', scopes=frozenset())
        assert await workbench_digest(units, other, 'ws_digest') == '', 'another person reads nothing of this workbench'
    state_db.run(go)


def test_a_read_of_a_workbench_not_opened_yet_says_so_and_names_no_tool_the_designer_lacks(state_db, tmp_path):
    """Ws_list and ws_glob on the workbench id of the status line, before its
    first write, answered "There is no task with that id. Use the task id create_task returned (list_tasks shows yours)": the id
    was right, and p14 offers neither tool."""
    from agentogami.capabilities.tasks.workspace import Workspace, WorkspaceRefused
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, task_artifact_names
    owner = running(state_db)
    task = workbench_task_id('c1', 't1', 'u1', 'ws_not_opened')

    async def go(engine):
        store = store_for(engine, owner)
        units = SqlUnitOfWorkFactory(engine)
        fence = runtime(units, owner['deadline'] - timedelta(days=1)).fence
        raw = FilesystemArtifactStore(tmp_path / 'blobs', client_id='c1', referenced=task_artifact_names(units, 'c1'))
        workspace = Workspace(store, artifacts=GuardedTaskArtifacts(raw, units=units, fence=fence))
        with call(ns, deps_for(owner)):
            with pytest.raises(WorkspaceRefused) as refused:
                await workspace.list(task)
        reason = refused.value.model_reason
        assert 'first ws_write or run_code' in reason and 'create_task' not in reason and 'list_tasks' not in reason, reason
    state_db.run(go)

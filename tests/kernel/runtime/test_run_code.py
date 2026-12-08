"""04.56 / governed children use actual dispatch and the owned sandbox."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentogami.capabilities.exec.descriptor import descriptor
from agentogami.contracts import AgentSpec, ExecLimits, PolicyApprovalSpec
from agentogami.kernel.compose import Composer
from test_task_execution_scope import scoped_task_rig, IMAGE
from test_tasks import task_start, task_decide, task_rows
from test_dispatch_admission import resume
from test_task_mutations import mutate


def code_rig(db, monkeypatch, tmp_path, *, wall_time=30.0, configure=None, start=True, priced_writes=False):
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    from agentogami.hosts.task_artifacts import task_artifact_names
    rig, authority = scoped_task_rig(db, monkeypatch)
    if priced_writes:
        # Retain the production callback and its real transport fixture; only
        # price it, as test_dispatch_admission.write_rig does, to prove holds.
        from dataclasses import replace
        from agentogami.capabilities.tasks import coding_files
        from agentogami.contracts import ToolCost
        original_tools = coding_files.make_tools
        def priced(*args, **kwargs):
            result = []
            for binding in original_tools(*args, **kwargs):
                if binding.spec.name == 'ws_write':
                    declaration = binding.spec.model_copy(update={'cost': ToolCost(per_call=19)})
                    binding = binding.model_copy(update={'spec': declaration, 'fixtures': tuple(
                        replace(fixture, spec=declaration) for fixture in binding.fixtures)})
                result.append(binding)
            return tuple(result)
        monkeypatch.setattr(coding_files, 'make_tools', priced)
    from agentogami.hosts.task_sandbox import _TaskSandboxRoute
    invoke = _TaskSandboxRoute.run
    rig.code_errors = []
    async def observed_run(self, *args):
        try:
            return await invoke(self, *args)
        except BaseException as error:
            import traceback
            rig.code_errors.append(''.join(traceback.format_exception(type(error), error, error.__traceback__)))
            raise
    monkeypatch.setattr(_TaskSandboxRoute, 'run', observed_run)
    from agentogami.hosts.run_code import CodeSession
    request = CodeSession.request
    async def observed_request(self, raw):
        try:
            return await request(self, raw)
        except BaseException as error:
            import traceback
            rig.code_errors.append(''.join(traceback.format_exception(type(error), error, error.__traceback__)))
            raise
    monkeypatch.setattr(CodeSession, 'request', observed_request)
    from agentogami.adapters import code_rpc
    transfer = code_rpc._transfer
    def observed_transfer(*args, **kwargs):
        try:
            return transfer(*args, **kwargs)
        except code_rpc._PollReaped:
            raise
        except BaseException as error:
            import traceback
            rig.code_errors.append(''.join(traceback.format_exception(type(error), error, error.__traceback__)))
            raise
    monkeypatch.setattr(code_rpc, '_transfer', observed_transfer)
    authority.staff = True
    rig.clock.now = datetime.now(timezone.utc)
    rig.deadline = rig.clock() + timedelta(hours=1)
    rig.scopes |= {'tools.execute', 'tasks.read', 'tasks.write'}
    rig.allowed_tools |= {'run_code', 'run_in_sandbox', 'ws_read', 'ws_write'}
    raw = rig.agent.model_dump(mode='json')
    raw.update(audience='internal')
    raw['capabilities']['exec'] = {'timeout_s': wall_time}
    rig.agent = AgentSpec.model_validate(raw)
    rig.census._turns[0].calls[0].args['execution_scope'].update(
        egress_hosts=[], expires_at=rig.deadline.isoformat())
    original = Composer.__init__
    def wired(self, **kwargs):
        kwargs['artifacts'] = FilesystemArtifactStore(tmp_path/'blobs', client_id=rig.client_id,
            referenced=task_artifact_names(kwargs['units'], rig.client_id))
        host = TaskSandboxHost(image_digest=IMAGE, image='python@'+IMAGE, staging_root=tmp_path,
            limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
                wall_time_s=wall_time, output_bytes=60000), scratch_quota_bytes=6*1024*1024,
            manifest_limit_bytes=65536, sandbox_python='python')
        def binding(service):
            return host.bind(units=kwargs['units'], fence=kwargs['fence'], artifacts=kwargs['artifacts'],
                clock=kwargs['clock'], execution_scope=service, environment=kwargs['deploy'].environment)
        kwargs['execution'], kwargs['_task_execution_binding'] = binding(None), binding
        original(self, **kwargs)
        from agentogami.hosts.task_files import TaskFilePreflight
        self._tasks.file_preflight = TaskFilePreflight(kwargs['artifacts'], authority=self._tasks.authority)
        self._conditional_approval_defaults = {**self._conditional_approval_defaults,
            'run_code': PolicyApprovalSpec(reviewers={'role': 'supervisor'}),
            'run_in_sandbox': PolicyApprovalSpec(reviewers={'role': 'supervisor'})}
    monkeypatch.setattr(Composer, '__init__', wired)
    if configure is not None:
        configure(rig)
    if not start:
        return rig, authority, None
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    return rig, authority, task


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_nested_call_goes_through_dispatch(runtime_db, monkeypatch, tmp_path):
    parts = descriptor.build(SimpleNamespace(config=SimpleNamespace(timeout_s=30.0), _pr=None))
    assert 'run_code' in {binding.spec.name for binding in parts.tools}, '04.56 needs the governed run_code declaration'
    combined = descriptor.build(SimpleNamespace(config=SimpleNamespace(timeout_s=30.0), _pr=object()))
    assert {binding.spec.name for binding in combined.tools} == {'run_in_sandbox', 'run_code', 'open_pr'}
    rig, authority, task = code_rig(runtime_db, monkeypatch, tmp_path)
    code = "from agentogami_tools import call\nprint(call('read_task', task=" + repr(task['task_id']) + ")['objective'])"
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert operation['status'] == 'succeeded', rig.code_errors
    assert 'Implement the requested report.' in operation['receipt']['destination']['stdout_excerpt']


def test_run_code_private_rpc_table_cannot_be_registered_as_capability_state():
    from sqlalchemy import Column, Integer, MetaData, Table, Text
    from agentogami.kernel.state.namespaces import NamespaceStore, StoreTable
    forged = Table('rpc', MetaData(), *(Column(name, Text) for name in
        ('client_id', 'tenant_id', 'subject_id', 'id')), Column('revision', Integer), schema='cap_exec')
    with pytest.raises(ValueError, match='private.*RPC'):
        NamespaceStore('exec', {'rpc': StoreTable(forged, 'id')}, units=object(),
            fence=object(), authority=object())


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_workspace_child_write_preserves_launch_manifest(runtime_db, monkeypatch, tmp_path):
    from test_task_mutations import capability_rows
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    code = ("from agentogami_tools import call\nprint(call('ws_write', task=" + repr(task['task_id'])
        + ",path='report.txt',content='first',base_hash=None))")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    operations = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert {row['tool']: row['status'] for row in operations} == {
        'run_code': 'succeeded', 'ws_write': 'succeeded'}, rig.code_errors
    rows = capability_rows(rig, 'files')
    assert any(row['path'] == 'report.txt' and row['files_revision'] == 1 for row in rows)
    outputs = [row for row in rows if row['path'].startswith('.execution/')]
    assert len(outputs) == 2
    assert all(row['receipt']['execution']['input_files_revision'] == 0 for row in outputs)
    assert all(row['receipt']['execution']['input_files'] == [] for row in outputs)
    assert runtime_db.rows('approvals', 'run_id=:r', {'r': run}) == []
    assert rig.result(run).status.value == 'completed'


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_full_workspace_read_receipt_authorizes_only_current_overwrite(runtime_db, monkeypatch, tmp_path):
    from test_task_mutations import capability_rows
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    code = ("from agentogami_tools import call\ntask=" + repr(task['task_id'])
        + "\ncall('ws_write',task=task,path='report.txt',content='first',base_hash=None)"
        + "\nread=call('ws_read',task=task,path='report.txt')"
        + "\nprint(call('ws_write',task=task,path='report.txt',content='second',base_hash=read['sha256']))")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    operations = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert len([row for row in operations if row['tool'] == 'ws_write' and row['status'] == 'succeeded']) == 2, rig.code_errors
    rows = [row for row in capability_rows(rig, 'files') if row['path'] == 'report.txt']
    assert sorted(row['files_revision'] for row in rows) == [1, 2]
    assert [row['tool_name'] for row in runtime_db.rows('message_tool_calls', 'run_id=:r', {'r': run})] == ['run_code']


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_nested_approval_is_returned_without_creating_approval_or_effect(runtime_db, monkeypatch, tmp_path):
    from test_task_mutations import capability_rows
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    raw = rig.agent.model_dump(mode='json')
    raw['policy']['approvals']['ws_write'] = {'reviewers': {'role': 'supervisor'}}
    rig.agent = AgentSpec.model_validate(raw)
    code = ("from agentogami_tools import call\nprint(call('ws_write',task=" + repr(task['task_id'])
        + ",path='report.txt',content='first',base_hash=None))")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert operation['status'] == 'succeeded', rig.code_errors
    assert 'approval_required' in operation['receipt']['destination']['stdout_excerpt']
    assert runtime_db.rows('approvals', 'run_id=:r', {'r': run}) == []
    assert not any(row['path'] == 'report.txt' for row in capability_rows(rig, 'files'))


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_durable_replay_checks_current_policy_before_result_disclosure(runtime_db, monkeypatch, tmp_path):
    from agentogami.hosts.run_code import CodeSession
    from agentogami.contracts import PolicySpec
    from agentogami.kernel.policy.revisions import record_revision
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    invoke = CodeSession.request
    calls = []
    async def publish_between(self, raw):
        result = await invoke(self, raw)
        calls.append(True)
        if len(calls) == 1:
            policy = rig.agent.policy.model_dump(mode='json')
            policy['approvals']['read_task'] = {'reviewers': {'role': 'supervisor'}}
            async with self.outputs.units(self.records.scope) as uow:
                await record_revision(uow, rig.client_id, PolicySpec.model_validate(policy),
                    author='test-operator', effective_at=rig.clock())
        return result
    monkeypatch.setattr(CodeSession, 'request', publish_between)
    code = ("import agentogami_tools as tools\nargs={'task':" + repr(task['task_id']) + "}"
        + "\ntools.call('read_task',**args)\ntools._seq=0\nresult=tools.call('read_task',**args)"
        + "\nprint(result.get('error','LEAK'))")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert operation['status'] == 'succeeded', rig.code_errors
    assert 'LEAK' not in operation['receipt']['destination']['stdout_excerpt']
    assert 'approval_required' in operation['receipt']['destination']['stdout_excerpt']
    assert runtime_db.rows('budget_scopes', 'key=:r', {'r': run})[0]['tool_calls'] == 2


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_inherited_context_cannot_impersonate_owned_rpc_poll(runtime_db, monkeypatch, tmp_path):
    import asyncio
    from agentogami.hosts.run_code import CodeSession
    from agentogami.contracts import GuardViolation
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    invoke = CodeSession.request
    attacks = []
    async def attack(self, raw):
        async def inherited():
            try:
                await invoke(self, raw)
            except GuardViolation:
                attacks.append('refused')
            else:
                attacks.append('accepted')
        await asyncio.create_task(inherited())
        return await invoke(self, raw)
    monkeypatch.setattr(CodeSession, 'request', attack)
    code = "from agentogami_tools import call\nprint(call('read_task',task=" + repr(task['task_id']) + ").get('objective','missing'))"
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    assert attacks == ['refused']
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert operation['status'] == 'succeeded', rig.code_errors
    assert 'Implement the requested report.' in operation['receipt']['destination']['stdout_excerpt']


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_rpc_count_locks_budget_before_owned_task(runtime_db, monkeypatch, tmp_path):
    from contextvars import ContextVar
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from agentogami.capabilities.exec.rpc import CodeRequests
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    active = ContextVar('rpc-count-test', default=False)
    statements = []
    begin = CodeRequests.begin
    async def observed(self, *args):
        reset = active.set(True)
        try:
            return await begin(self, *args)
        finally:
            active.reset(reset)
    def query(connection, cursor, statement, parameters, context, many):
        if active.get():
            statements.append(statement)
    monkeypatch.setattr(CodeRequests, 'begin', observed)
    event.listen(Engine, 'before_cursor_execute', query)
    try:
        run = mutate(rig, 'run_code', {'task': task['task_id'], 'code':
            "from agentogami_tools import call\ncall('read_task',task=" + repr(task['task_id']) + ")"})
    finally:
        event.remove(Engine, 'before_cursor_execute', query)
    budget = next(i for i, sql in enumerate(statements) if 'UPDATE ' in sql and 'budget_scopes ' in sql)
    owned = next(i for i, sql in enumerate(statements) if '.tasks ' in sql and 'FOR UPDATE' in sql)
    assert budget < owned, 'RPC count reverses shared budget before task lock order'
    assert runtime_db.rows('operations', 'run_id=:r', {'r': run})[0]['status'] == 'succeeded', rig.code_errors


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_admission_policy_race_cannot_consult_or_consume_session_grant(runtime_db, monkeypatch, tmp_path):
    import agentogami.kernel.dispatch.admission as module
    from agentogami.contracts import PolicySpec
    from agentogami.kernel.policy.revisions import record_revision
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    admit, usable = module.Admission.admit, module.usable
    grants = []
    async def race(self, deps, prepared, tool, check_live):
        if tool.name == 'ws_write':
            policy = rig.agent.policy.model_dump(mode='json')
            policy['approvals']['ws_write'] = {'reviewers': {'role': 'supervisor'}}
            from agentogami.kernel.policy import scope_of
            async with self.units(scope_of(deps.identity.principal)) as uow:
                await record_revision(uow, rig.client_id, PolicySpec.model_validate(policy),
                    author='test-operator', effective_at=rig.clock())
        return await admit(self, deps, prepared, tool, check_live)
    async def observed(uow, run, tool, *args, **kwargs):
        if tool.name == 'ws_write':
            grants.append(tool.name)
        return await usable(uow, run, tool, *args, **kwargs)
    monkeypatch.setattr(module.Admission, 'admit', race)
    monkeypatch.setattr(module, 'usable', observed)
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code':
        "from agentogami_tools import call\nprint(call('ws_write',task=" + repr(task['task_id'])
        + ",path='report.txt',content='first',base_hash=None))"})
    assert grants == [], 'nested approval race must return Ask before looking for a grant'
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert operation['status'] == 'succeeded', rig.code_errors
    assert 'approval_required' in operation['receipt']['destination']['stdout_excerpt']
    assert runtime_db.rows('approvals', 'run_id=:r', {'r': run}) == []


def _bridge_sources(runtime_db, run):
    """The sequences of the bridge receipts each ws_write child of `run` named as what the script saw of its file (in order)."""
    writes = sorted((row for row in runtime_db.rows('operations', 'run_id=:r', {'r': run}) if row['tool'] == 'ws_write'),
                    key=lambda row: row['created_at'])
    return [[source['sequence'] for source in row['preconditions'].get('rpc_read_sources', [])] for row in writes]


@pytest.mark.postgres
@pytest.mark.docker
def test_d758_a_script_overwrites_its_own_file_without_reading_it_and_a_file_changed_since_it_saw_it_is_refused(
        runtime_db, monkeypatch, tmp_path):
    """Run_code's bridge asked the script to read a file whole before writing it. Now it refuses only a
    file that changed since the script last read or wrote it, as the model's own calls are refused."""
    from agentogami.capabilities.exec.rpc import CodeRequests
    from test_task_mutations import capability_rows
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    code = ("from agentogami_tools import call\ntask=" + repr(task['task_id'])
        + "\ncall('ws_write',task=task,path='report.txt',content='first')"
        + "\nprint(call('ws_write',path='report.txt',content='second'))")      # no read, no base_hash, no task
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    assert sorted(row['files_revision'] for row in capability_rows(rig, 'files') if row['path'] == 'report.txt') == [1, 2], \
        rig.code_errors
    assert _bridge_sources(runtime_db, run) == [[], [1]]
    # the attack: the file changes after the script saw it (another writer), so its next write is refused and nothing is written
    finish = CodeRequests.finish
    async def other_writer(self, row, result):
        await finish(self, row, result)
        if row['tool'] == 'ws_write' and row['sequence'] == 1:
            from sqlalchemy import update
            from agentogami.hosts.task_schema import files
            async with self.units(self.scope) as uow:
                await uow.session.execute(update(files).where(files.c.task_id == task['task_id'], files.c.path == 'stale.txt')
                                          .values(files_revision=files.c.files_revision + 7))
    monkeypatch.setattr(CodeRequests, 'finish', other_writer)
    code = ("from agentogami_tools import call\ntask=" + repr(task['task_id'])
        + "\ncall('ws_write',task=task,path='stale.txt',content='mine')"
        + "\nprint(call('ws_write',task=task,path='stale.txt',content='over theirs'))")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    assert [row['status'] for row in runtime_db.rows('operations', 'run_id=:r', {'r': run}) if row['tool'] == 'ws_write'] \
        == ['succeeded'], 'the second write was refused before any operation'
    assert [row for row in capability_rows(rig, 'files') if row['path'] == 'stale.txt' and row['size'] == len('over theirs')] == []


@pytest.mark.postgres
@pytest.mark.docker
def test_d761_a_scripts_ws_write_keeps_one_file_per_call(runtime_db, monkeypatch, tmp_path):
    """The model's ws_write takes several files (`files`); run_code's bridge keeps the single form (its evidence of what a
    script saw is per file), so a script's call with files is refused with the cause and writes nothing; the single form works."""
    from test_task_mutations import capability_rows
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    code = ("from agentogami_tools import call\ntask=" + repr(task['task_id'])
        + "\nprint(call('ws_write',task=task,files=[{'path':'a.txt','content':'a'},{'path':'b.txt','content':'b'}]))"
        + "\nprint(call('ws_write',task=task,path='c.txt',content='c')['path'])")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    assert [row['status'] for row in runtime_db.rows('operations', 'run_id=:r', {'r': run}) if row['tool'] == 'ws_write'] \
        == ['succeeded'], rig.code_errors
    assert sorted(row['path'] for row in capability_rows(rig, 'files') if not row['path'].startswith('.execution/')) == ['c.txt']


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_arbitrary_stored_read_result_is_not_a_dispatch_receipt(runtime_db, monkeypatch, tmp_path):
    import hashlib
    import json
    from agentogami.hosts.run_code import CodeSession
    from agentogami.hosts.task_files import TaskFilePreflight
    from agentogami.capabilities.tasks.coding_files import text_result
    from test_task_mutations import capability_rows
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    invoke = CodeSession.request
    async def forge(self, raw):
        if json.loads(raw)['seq'] == 3:
            args = {'task': task['task_id'], 'path': 'report.txt'}
            async with self.outputs.units(self.records.scope) as uow:
                run = await uow.runs.get(self.ctx.deps.identity.run_id)
                file = await TaskFilePreflight(self.outputs.artifacts).current(uow, run, args['task'], args['path'])
                result = text_result(args['task'], args['path'], file, 'first')
            # Deliberately fabricate a perfectly current durable request/result
            # pair WITHOUT any child dispatch, modeling a borrowed host writer.
            row, fresh = await self.records.begin(2, 'ws_read', args)
            assert fresh
            await self.records.finish(row, result)
        return await invoke(self, raw)
    monkeypatch.setattr(CodeSession, 'request', forge)
    code = ("import agentogami_tools as tools\ntask=" + repr(task['task_id'])
        + "\ntools.call('ws_write',task=task,path='report.txt',content='first',base_hash=None)"
        + "\ntools._seq=2\nprint(tools.call('ws_write',task=task,path='report.txt',content='forged',base_hash="
        + repr(hashlib.sha256(b'first').hexdigest()) + "))")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    # The script's own write (sequence 1) is its sighting of the file, so the overwrite needs no read; a stored result alone
    # (the fabricated sequence 2) is never counted as evidence of what the script saw
    assert len([row for row in capability_rows(rig, 'files') if row['path'] == 'report.txt']) == 2, rig.code_errors
    assert _bridge_sources(runtime_db, run) == [[], [1]], 'a stored result alone cannot fabricate an actual read'
    assert [row['tool_name'] for row in runtime_db.rows('message_tool_calls', 'run_id=:r', {'r': run})] == ['run_code']


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_output_stream_caps_retain_tail_and_full_durable_spill(runtime_db, monkeypatch, tmp_path):
    from test_task_mutations import capability_rows
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    code = "import sys\nsys.stdout.write('A'*55000+'STDOUT_END')\nsys.stderr.write('B'*15000+'STDERR_END')"
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert operation['status'] == 'succeeded', rig.code_errors
    result = operation['receipt']['destination']
    assert len(result['stdout_excerpt'].encode()) <= 50000
    assert len(result['stderr_excerpt'].encode()) <= 10000
    assert result['stdout_excerpt'].endswith('STDOUT_END') and result['stderr_excerpt'].endswith('STDERR_END')
    assert result['truncated'] is True
    outputs = {row['path'].rsplit('/', 1)[-1]: row for row in capability_rows(rig, 'files')}
    assert outputs['stdout.txt']['size'] == 55010 and outputs['stderr.txt']['size'] == 15010


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('conflict', [False, True], ids=['same-request', 'changed-request'])
def test_run_code_duplicate_workspace_sequence_has_one_effect_and_one_charge(runtime_db, monkeypatch, tmp_path, conflict):
    from test_task_mutations import capability_rows
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.run_code import CodeSession
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    runs = []
    invoke = CodeSession.request
    async def observe(self, raw):
        runs.append(self.ctx.deps.identity.run_id)
        return await invoke(self, raw)
    monkeypatch.setattr(CodeSession, 'request', observe)
    code = ("import agentogami_tools as tools\nargs={'task':" + repr(task['task_id'])
        + ",'path':'report.txt','content':'first','base_hash':None}"
        + "\nfirst=tools.call('ws_write',**args)\ntools._seq=0\n"
        + ("args['content']='changed'\n" if conflict else '')
        + "second=tools.call('ws_write',**args)\nprint(first==second)")
    try:
        run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    except GuardViolation:
        assert conflict
        run = runs[0]
    assert len(runs) == 2
    assert len([row for row in capability_rows(rig, 'files') if row['path'] == 'report.txt']) == 1
    assert runtime_db.rows('budget_scopes', 'key=:r', {'r': run})[0]['tool_calls'] == 2
    operations = {row['tool']: row for row in runtime_db.rows('operations', 'run_id=:r', {'r': run})}
    assert operations['ws_write']['status'] == 'succeeded'
    assert operations['run_code']['status'] == ('unknown' if conflict else 'succeeded'), rig.code_errors
    if not conflict:
        assert 'True' in operations['run_code']['receipt']['destination']['stdout_excerpt']


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_fifty_real_child_calls_exhaust_bridge_ceiling(runtime_db, monkeypatch, tmp_path):
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path, wall_time=120.0)
    code = ("from agentogami_tools import call\nfor i in range(50):\n result=call('read_task',task="
        + repr(task['task_id']) + ")\n assert result['objective']\n"
        + "print(call('read_task',task=" + repr(task['task_id']) + ")['error'])")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert operation['status'] == 'succeeded', rig.code_errors
    assert 'Tool call limit reached (50)' in operation['receipt']['destination']['stdout_excerpt']
    assert runtime_db.rows('budget_scopes', 'key=:r', {'r': run})[0]['tool_calls'] == 51
    from sqlalchemy import select
    from agentogami.capabilities.exec.rpc import rpc
    async def requests(engine):
        async with engine.connect() as conn:
            return list((await conn.execute(select(rpc).where(rpc.c.run_id == run))).mappings())
    rows = runtime_db.run(requests)
    assert sorted(row['sequence'] for row in rows) == list(range(1, 51))
    assert {row['state'] for row in rows} == {'completed'}


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('change', ['staff', 'scope', 'cancel', 'generation', 'task-done', 'unrelated-unknown', 'expiry'])
def test_run_code_child_effect_rechecks_current_authority_and_unresolved_writes(runtime_db, monkeypatch, tmp_path, change):
    from sqlalchemy import insert, select, update
    from uuid import uuid4
    from agentogami.capabilities.tasks.workspace import Workspace
    from agentogami.hosts.task_schema import tasks
    from agentogami.kernel.state import tables
    from agentogami.contracts import Cancelled, GuardViolation, LimitReached, StaleGeneration
    from agentogami.kernel.policy import scope_of
    from test_task_mutations import capability_rows
    rig, authority, task = code_rig(runtime_db, monkeypatch, tmp_path)
    write = Workspace.write
    touched = []
    async def invalidate(self, *args, **kwargs):
        identity = self._store._authority().deps.identity
        touched.append(identity.run_id)
        if change == 'staff':
            authority.staff = False
        elif change == 'scope':
            authority.scopes = identity.principal.scopes - {'tasks.write'}
        elif change == 'expiry':
            rig.clock.now += timedelta(hours=2)
        else:
            async with self._store._units(scope_of(identity.principal)) as uow:
                if change == 'cancel':
                    await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == identity.run_id)
                        .values(cancel_requested=True))
                elif change == 'generation':
                    await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == identity.run_id)
                        .values(generation=identity.generation+1))
                elif change == 'task-done':
                    await uow.session.execute(update(tasks).where(tasks.c.task_id == task['task_id']).values(state='done'))
                else:
                    row = dict((await uow.session.execute(select(tables.operations).where(
                        tables.operations.c.run_id == identity.run_id, tables.operations.c.tool == 'run_code'))).mappings().one())
                    row.update(op_id=str(uuid4()), tool_call_id='unrelated', resource_key='exec:unrelated', status='unknown')
                    await uow.session.execute(insert(tables.operations).values(**row))
        return await write(self, *args, **kwargs)
    monkeypatch.setattr(Workspace, 'write', invalidate)
    try:
        run = mutate(rig, 'run_code', {'task': task['task_id'], 'code':
            "from agentogami_tools import call\nprint(call('ws_write',task=" + repr(task['task_id'])
            + ",path='report.txt',content='must not commit',base_hash=None))"})
    except (Cancelled, GuardViolation, LimitReached, StaleGeneration):
        run = touched[0]
    assert touched == [run]
    assert not any(row['path'] == 'report.txt' for row in capability_rows(rig, 'files'))
    children = [row for row in runtime_db.rows('operations', 'run_id=:r', {'r': run}) if row['tool'] == 'ws_write']
    assert len(children) == 1 and children[0]['status'] != 'succeeded'
    if change == 'unrelated-unknown':
        assert runtime_db.rows('operations', 'run_id=:r AND tool_call_id=:c', {'r': run, 'c': 'unrelated'})[0]['status'] == 'unknown'


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_hidden_read_denial_is_budgeted_and_recorded(runtime_db, monkeypatch, tmp_path):
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    rig.allowed_tools -= {'list_tasks'}
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code':
        "from agentogami_tools import call\nprint(call('list_tasks')['error'])"})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert operation['status'] == 'succeeded', rig.code_errors
    denied = [row for row in runtime_db.rows('outbox_events', 'run_id=:r', {'r': run})
        if row['type'] == 'tool.denied']
    assert len(denied) == 1 and denied[0]['payload']['tool'] == 'list_tasks', (
        'hidden RPC calls must reach the ordinary dispatch denial writer')
    assert runtime_db.rows('budget_scopes', 'key=:r', {'r': run})[0]['tool_calls'] == 2
    calls = runtime_db.rows('message_tool_calls', 'run_id=:r', {'r': run})
    assert [row['tool_name'] for row in calls] == ['run_code'], 'RPC must never fabricate model calls'


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_supervisor_quiesces_overlapping_poll_without_losing_result(runtime_db, monkeypatch, tmp_path):
    import subprocess
    from agentogami.adapters.code_rpc import TRANSFER
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    original = subprocess.run
    delivered, killed = [], []
    def overlap(argv, *args, **kwargs):
        if isinstance(argv, list) and TRANSFER in argv:
            index = argv.index(TRANSFER)
            if delivered and index == len(argv)-1:
                argv = list(argv)
                argv[index] = "import pathlib,time;pathlib.Path('/scratch/rpc/race').touch();time.sleep(5)\n" + TRANSFER
                result = original(argv, *args, **kwargs)
                killed.append(result.returncode)
                return result
            if index == len(argv)-2:
                result = original(argv, *args, **kwargs)
                delivered.append(True)
                return result
        return original(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'run', overlap)
    code = ("from agentogami_tools import call\nfrom pathlib import Path\nimport time\n"
        "result=call('read_task',task=" + repr(task['task_id']) + ")\n"
        "while not Path('/scratch/rpc/race').exists():time.sleep(0.01)\nprint(result['objective'])")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert killed == [137], killed
    assert operation['status'] == 'succeeded', rig.code_errors
    assert 'Implement the requested report.' in operation['receipt']['destination']['stdout_excerpt']


@pytest.mark.postgres
@pytest.mark.docker
def test_run_code_poll_waits_for_owned_container_to_start(runtime_db, monkeypatch, tmp_path):
    import subprocess
    import time
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    original = subprocess.Popen
    created = []
    def delayed_start(argv, *args, **kwargs):
        if isinstance(argv, list) and len(argv) > 2 and argv[1] == 'run':
            name = argv[argv.index('--name')+1]
            answer = subprocess.run([argv[0], 'create', *argv[2:]], capture_output=True, timeout=10)
            assert answer.returncode == 0, 'owned offline container must be created'
            created.append(name)
            time.sleep(2)  # expose the real created state to the actual RPC poll
            argv = [argv[0], 'start', '--attach', name]
        return original(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', delayed_start)
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code':
        "from agentogami_tools import call\nprint(call('read_task',task=" + repr(task['task_id']) + ")['objective'])"})
    assert len(created) == 1
    assert runtime_db.rows('operations', 'run_id=:r', {'r': run})[0]['status'] == 'succeeded', rig.code_errors


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('field', ['run_id', 'tool_call_id', 'tool', 'args'])
def test_run_code_child_dispatch_rejects_changed_durable_request_fields(runtime_db, monkeypatch, tmp_path, field):
    from sqlalchemy import update
    from agentogami.contracts import GuardViolation
    from agentogami.capabilities.exec.rpc import CodeRequests, rpc
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    begin = CodeRequests.begin
    touched = []
    async def corrupt(self, *args):
        row, fresh = await begin(self, *args)
        if fresh:
            touched.append(row['run_id'])
            value = {'task': 'different'} if field == 'args' else 'different'
            if field == 'tool_call_id':
                value = 'rpc-'+'0'*64
            async with self.units(self.scope) as uow:
                await uow.session.execute(update(rpc).where(rpc.c.parent_op_id == self.parent,
                    rpc.c.sequence == row['sequence']).values(**{field: value}))
        return row, fresh
    monkeypatch.setattr(CodeRequests, 'begin', corrupt)
    with pytest.raises(GuardViolation, match='child differs from its durable request'):
        mutate(rig, 'run_code', {'task': task['task_id'], 'code':
            "from agentogami_tools import call\nprint(call('read_task',task=" + repr(task['task_id']) + ")['objective'])"})
    assert len(touched) == 1
    [run] = touched
    assert runtime_db.rows('operations', 'run_id=:r', {'r': run})[0]['status'] == 'unknown', rig.code_errors
    assert any('child differs from its durable request' in error for error in rig.code_errors)


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('change', ['parent', 'path', 'revision'])
def test_run_code_workspace_read_receipt_cannot_cross_parent_path_or_revision(runtime_db, monkeypatch, tmp_path, change):
    import hashlib
    from sqlalchemy import update
    from agentogami.capabilities.exec.rpc import CodeRequests, rpc, request_hash
    from agentogami.kernel.dispatch.prepare import canonical_json
    from test_task_mutations import capability_rows
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    finish = CodeRequests.finish
    changed = []
    async def tamper(self, row, result):
        await finish(self, row, result)
        if row['tool'] != 'ws_read':
            return
        if change == 'parent':
            values = {'parent_op_id': 'different-parent'}
        elif change == 'path':
            args = {**row['args'], 'path': 'different.txt'}
            values = {'args': args, 'request_hash': request_hash('ws_read', args)}
        else:
            altered = {**result, 'files_revision': result['files_revision']+1}
            values = {'result': altered, 'result_hash': hashlib.sha256(canonical_json(altered).encode()).hexdigest()}
        async with self.units(self.scope) as uow:
            await uow.session.execute(update(rpc).where(rpc.c.parent_op_id == self.parent,
                rpc.c.sequence == row['sequence']).values(**values))
        changed.append(row['tool_call_id'])
    monkeypatch.setattr(CodeRequests, 'finish', tamper)
    code = ("from agentogami_tools import call\ntask=" + repr(task['task_id'])
        + "\ncall('ws_write',task=task,path='report.txt',content='first',base_hash=None)"
        + "\nread=call('ws_read',task=task,path='report.txt')"
        + "\nprint(call('ws_write',task=task,path='report.txt',content='forged',base_hash="
        + repr(hashlib.sha256(b'first').hexdigest()) + "))")
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    assert len(changed) == 1
    # The overwrite stands on the script's own write (sequence 1); the altered read receipt (sequence 2) is never evidence
    assert len([row for row in capability_rows(rig, 'files') if row['path'] == 'report.txt']) == 2, rig.code_errors
    assert _bridge_sources(runtime_db, run) == [[], [1]]


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('packet', ['authority', 'utf8', 'oversize', 'symlink'])
def test_run_code_native_rpc_rejects_untrusted_framing_before_dispatch(runtime_db, monkeypatch, tmp_path, packet):
    import json
    from agentogami.contracts import GuardViolation
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    request = {'seq': 1, 'tool': 'read_task', 'args': {'task': task['task_id']}}
    if packet == 'authority':
        request['principal'] = 'fabricated'
        payload = repr(json.dumps(request).encode())
    elif packet == 'utf8':
        payload = "b'\\xff'"
    else:
        payload = "b'x'*65537"
    code = "from pathlib import Path\nimport time\np=Path('/scratch/rpc/req_000001')\n"
    code += ("p.symlink_to('/etc/hostname')" if packet == 'symlink' else 'p.write_bytes('+payload+')')
    code += '\ntime.sleep(10)'
    if packet == 'authority':
        with pytest.raises(GuardViolation, match='request framing refused'):
            mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
        [operation] = runtime_db.rows('operations', "client_id=:c AND tool='run_code'", {'c': rig.client_id})
        run = operation['run_id']
    else:
        run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    assert runtime_db.rows('operations', 'run_id=:r', {'r': run})[0]['status'] == 'unknown'
    assert runtime_db.rows('budget_scopes', 'key=:r', {'r': run})[0]['tool_calls'] == 1
    assert not runtime_db.rows('outbox_events', "run_id=:r AND type='tool.completed'", {'r': run})


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('boundary', ['spill', 'timeout'])
def test_run_code_native_supervisor_enforces_spill_and_wall_time(runtime_db, monkeypatch, tmp_path, boundary):
    import time
    from test_task_mutations import capability_rows
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path, wall_time=2.0 if boundary == 'timeout' else 30.0)
    code = ('import time\nprint("started",flush=True)\ntime.sleep(20)' if boundary == 'timeout' else
        "import os\nfor i in range(5100):os.write(1,b'x'*1000)")
    started = time.monotonic()
    run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    if boundary == 'timeout':
        from sqlalchemy import select
        from agentogami.capabilities.exec.journal import journal, _observation
        from agentogami.adapters.execution import _inspect_execution, _remove_container
        assert time.monotonic()-started < 15, '20s script must not outlive its 2s execution bound and teardown'
        assert operation['status'] == 'unknown' and operation['receipt']['destination'] is None
        assert operation['receipt']['model_result'] == 'Tool outcome unavailable'
        async def observation(engine):
            async with engine.connect() as conn:
                return (await conn.execute(select(journal).where(journal.c.op_id == operation['op_id']))).mappings().one()
        row = runtime_db.run(observation)
        owned = _inspect_execution('docker', row['container_name'], _observation(row), 'python@'+IMAGE)
        try:
            assert owned is None or not owned['running'], 'timeout must stop the actual owned container'
        finally:
            if owned is not None:
                _remove_container('docker', owned['id'])
    else:
        assert operation['status'] == 'succeeded', rig.code_errors
        result = operation['receipt']['destination']
        assert result['truncated'] is True
        assert len(result['stdout_excerpt'].encode()) <= 50000
        stdout = next(row for row in capability_rows(rig, 'files') if row['path'].endswith('/stdout.txt'))
        assert stdout['size'] == 5_000_000


@pytest.mark.parametrize('data', [b'\xff'*60000, ('🙂'*20000).encode(), b'a\x00'*60000],
    ids=['invalid-utf8', 'multibyte-utf8', 'nul-removal'])
def test_run_code_stream_excerpt_bounds_invalid_and_multibyte_utf8(data):
    from agentogami.adapters.code_rpc import stream_excerpt
    result = stream_excerpt(data, 50000)
    assert len(result.encode('utf-8')) <= 50000
    assert '\x00' not in result and 'TRUNCATED' in result


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('kind', ['workspace', 'mcp'])
def test_run_code_native_followup_checks_control_barrier_before_parent_task_lock(runtime_db, monkeypatch, tmp_path, kind):
    from contextvars import ContextVar
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from agentogami.kernel.budget import Budget
    from agentogami.kernel.dispatch.admission import Admission
    from agentogami.capabilities.tasks.workspace import Workspace
    from test_task_mutations import capability_rows
    active = ContextVar('bridge-followup-order', default=False)
    statements, calls = [], []
    method = 'followup' if kind == 'workspace' else 'read_resend'
    followup, barrier = getattr(Admission, method), Budget._check_admission
    async def observe(self, *args, **kwargs):   # `failure=` since the hang fix (followup / resolve_uncertain)
        reset = active.set(True)
        try:
            return await followup(self, *args, **kwargs)
        finally:
            active.reset(reset)
    async def check(self, *args):
        if active.get():
            statements.append('ADMISSION_BARRIER')
        return await barrier(self, *args)
    def query(connection, cursor, statement, parameters, context, many):
        if active.get():
            statements.append(statement)
    monkeypatch.setattr(Admission, method, observe)
    monkeypatch.setattr(Budget, '_check_admission', check)
    configure = None
    if kind == 'workspace':
        write = Workspace.write
        async def lose(self, *args, **kwargs):
            result = await write(self, *args, **kwargs)
            calls.append(True)
            if len(calls) == 1:
                raise OSError('test: first committed workspace reply lost')
            return result
        monkeypatch.setattr(Workspace, 'write', lose)
    else:
        import httpx
        from pydantic_ai.tools import ToolDefinition
        from agentogami.adapters import mcp as adapter
        from agentogami.kernel.compose import DeploySpec
        from test_mcp_execution import NAME, SCHEMA, Server
        server = Server(drop=1)
        def configure(rig):
            raw = rig.agent.model_dump(mode='json')
            raw['mcp'] = {'fixture': {'allow': {'echo': {'effect': 'read', 'scopes': ['tools.read'],
                'schema': adapter.tool_definition_pin(ToolDefinition(name=NAME, description='echo', parameters_json_schema=SCHEMA)),
                'timeout_s': 5.0}}}}
            from execute_harness import deploy_file
            deploy = (rig.deploy or deploy_file()).model_dump(mode='json')
            deploy['mcp'] = {'fixture': {'url': 'http://fixture.invalid/mcp', 'auth': deploy['providers']['anthropic']['api_key']}}
            rig.agent, rig.deploy = AgentSpec.model_validate(raw), DeploySpec.model_validate(deploy)
            rig.allowed_tools |= {NAME}
            rig.scopes |= {'tools.read'}
        def http_factory(**kwargs):
            kwargs['follow_redirects'] = False
            return httpx.AsyncClient(transport=server, **kwargs)
        monkeypatch.setattr(adapter, '_http_client_factory', http_factory)
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path, configure=configure)
    code = ("from agentogami_tools import call\nprint(call('ws_write',task=" + repr(task['task_id'])
        + ",path='report.txt',content='one effect',base_hash=None))" if kind == 'workspace' else
        "from agentogami_tools import call\nprint(call(" + repr(NAME) + ",key='one'))")
    event.listen(Engine, 'before_cursor_execute', query)
    try:
        run = mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})
    finally:
        event.remove(Engine, 'before_cursor_execute', query)
    first_barrier = statements.index('ADMISSION_BARRIER')
    task_lock = next(i for i, sql in enumerate(statements) if '.tasks ' in sql and 'FOR UPDATE' in sql)
    assert first_barrier < task_lock, 'nested resend reverses task-control barrier before owned task lock'
    if kind == 'workspace':
        assert len(calls) == 2 and len([r for r in capability_rows(rig, 'files') if r['path'] == 'report.txt']) == 1
    else:
        assert len(server.calls) == 2
    assert next(r for r in runtime_db.rows('operations', 'run_id=:r', {'r': run}) if r['tool'] == 'run_code')['status'] == 'succeeded', rig.code_errors

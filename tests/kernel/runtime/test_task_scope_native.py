"""04.59: real task approval -> dispatch -> host -> journal -> isolated broker."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

import pytest
from agentogami.contracts import AgentSpec, ExecLimits, PolicyApprovalSpec
from agentogami.kernel.compose import Composer
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from test_task_execution_scope import scoped_task_rig, IMAGE
from test_tasks import task_start, task_decide, task_rows
from test_dispatch_admission import resume
from test_task_mutations import mutate

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'adapters'))
from test_egress_docker import egress_network, launcher

pytestmark = [pytest.mark.postgres, pytest.mark.docker]


def native_scope_rig(db, monkeypatch, tmp_path, broker):
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    rig, authority = scoped_task_rig(db, monkeypatch)
    authority.staff = True
    rig.clock.now = datetime.now(timezone.utc)
    rig.deadline = rig.clock() + timedelta(hours=1)
    rig.scopes |= {'tools.execute'}
    rig.allowed_tools |= {'run_in_sandbox'}
    raw = rig.agent.model_dump(mode='json')
    raw.update(audience='internal')
    raw['capabilities']['exec'] = {'timeout_s': 20.0}
    rig.agent = AgentSpec.model_validate(raw)
    proposal = rig.census._turns[0].calls[0].args
    proposal['execution_scope'].update(egress_hosts=['11.45.52.3:8080'], expires_at=rig.deadline.isoformat())
    previous = Composer.__init__
    routes = []
    def wired(self, **kwargs):
        from agentogami.hosts.task_artifacts import task_artifact_names
        kwargs['artifacts'] = FilesystemArtifactStore(tmp_path/'blobs', client_id=rig.client_id,
            referenced=task_artifact_names(kwargs['units'], rig.client_id))
        host = TaskSandboxHost(image_digest=IMAGE, image='python@'+IMAGE, staging_root=tmp_path,
            limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
                wall_time_s=20.0, output_bytes=4096), scratch_quota_bytes=5*1024*1024,
            manifest_limit_bytes=65536, sandbox_python='python', egress=broker)
        def binding(service):
            made = host.bind(units=kwargs['units'], fence=kwargs['fence'], artifacts=kwargs['artifacts'],
                clock=kwargs['clock'], execution_scope=service, environment=kwargs['deploy'].environment)
            made.backend.requests = []
            original = made.requests['run_in_sandbox']
            def observed(action):
                request = original(action)
                made.backend.requests.append(request)
                return request
            made = _ExecutionBinding(made.backend, made.mode, made.limits,
                {**made.requests, 'run_in_sandbox': observed}, made.environment)
            routes.append(made.backend)
            return made
        kwargs['execution'] = binding(None)
        kwargs['_task_execution_binding'] = binding
        previous(self, **kwargs)
        self._conditional_approval_defaults = {**self._conditional_approval_defaults,
            'run_in_sandbox': PolicyApprovalSpec(reviewers={'role': 'supervisor'}),
            'revise_task': PolicyApprovalSpec(reviewers={'role': 'supervisor'})}
    monkeypatch.setattr(Composer, '__init__', wired)
    return rig, authority, routes


def test_native_scope_cannot_widen_task_tool_ceiling(runtime_db, monkeypatch, tmp_path):
    rig, authority, routes = native_scope_rig(runtime_db, monkeypatch, tmp_path, None)
    rig.census._turns[0].calls[0].args['scope'] = sorted(rig.allowed_tools - {'run_in_sandbox'})
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    run = mutate(rig, 'run_in_sandbox', {'task': task['task_id'],
        'argv': ['python', '-c', 'print(1)'], 'egress_hosts': []})
    assert runtime_db.rows('operations', 'run_id=:r', {'r': run}) == []
    assert sum(len(route.requests) for route in routes) == 0
    source = rig.db.rows('operations', 'op_id=:o', {'o': task['execution_scope_operation']})[0]
    revised = mutate(rig, 'revise_task', lambda run: {'task': task['task_id'],
        'expected_revision': task['revision'], 'execution_scope': source['args']['execution_scope'],
        'reason': 'Approve scope revision', 'source_message': {'run_id': run, 'idx': 0, 'part': 0}})
    task_decide(rig, authority, revised)
    resume(rig, revised)
    assert 'run_in_sandbox' not in task_rows(rig)[0]['scope_snapshot']['allowed_tools']
    again = mutate(rig, 'run_in_sandbox', {'task': task['task_id'],
        'argv': ['python', '-c', 'print(1)'], 'egress_hosts': []})
    assert runtime_db.rows('operations', 'run_id=:r', {'r': again}) == []
    assert sum(len(route.requests) for route in routes) == 0


@pytest.mark.parametrize('explicit', [False, True])
def test_native_task_without_execution_scope_preserves_default_narrowing(runtime_db, monkeypatch, tmp_path, explicit):
    rig, _, routes = native_scope_rig(runtime_db, monkeypatch, tmp_path, None)
    proposal = rig.census._turns[0].calls[0].args
    proposal.pop('execution_scope')
    if explicit:
        proposal['scope'] = sorted(rig.allowed_tools)
    created = task_start(rig)
    rows = task_rows(rig)
    if explicit:
        assert rows == []
    else:
        assert len(rows) == 1
        assert rows[0]['execution_scope_operation'] is None
        assert 'run_in_sandbox' not in rows[0]['scope_snapshot']['allowed_tools']
    assert runtime_db.rows('approvals', 'run_id=:r', {'r': created}) == []
    assert sum(len(route.requests) for route in routes) == 0


def test_execute_inside_task_scope_not_asked_again(runtime_db, monkeypatch, tmp_path, egress_network):
    rig, authority, routes = native_scope_rig(runtime_db, monkeypatch, tmp_path, launcher(egress_network))
    created = task_start(rig)
    assert rig.result(created).status.value == 'waiting_approval'
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    code = "import socket;s=socket.socket(socket.AF_UNIX);s.connect('/egress/proxy.sock');s.sendall(b'CONNECT 11.45.52.3:8080 HTTP/1.1\\r\\nHost: 11.45.52.3:8080\\r\\n\\r\\n');d=b''\nwhile b'local-proof' not in d:d+=s.recv(4096)\nprint(d.decode());s.close()"
    run = mutate(rig, 'run_in_sandbox', {'task': task['task_id'], 'argv': ['python', '-c', code]})
    assert runtime_db.rows('approvals', 'run_id=:r', {'r': run}) == []
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert operation['status'] == 'succeeded', operation
    assert 'local-proof' in operation['receipt']['destination']['stdout_excerpt']
    assert operation['approval_id'] is None and operation['grant_id'] is None
    assert sum(len(route.requests) for route in routes) == 1


@pytest.mark.parametrize('proposed', [
    {'argv': ['python', '-c', "print('DROP TABLE records')"], 'egress_hosts': []},
    {'argv': ['python', '-c', 'print(1)'], 'egress_hosts': ['other.test:443']},
    {'argv': ['python', '-c', 'print(1)'], 'egress_hosts': [], 'credential_refs': ['unverified-writable-ref']},
])
def test_danger_pattern_new_host_and_writable_credential_asked(runtime_db, monkeypatch, tmp_path, proposed):
    rig, authority, routes = native_scope_rig(runtime_db, monkeypatch, tmp_path, None)
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    run = mutate(rig, 'run_in_sandbox', {'task': task['task_id'], **proposed})
    assert rig.result(run).status.value == 'waiting_approval'
    [approval] = runtime_db.rows('approvals', 'run_id=:r', {'r': run})
    assert approval['status'] == 'pending'
    assert sum(len(route.requests) for route in routes) == 0


def test_task_start_retains_only_current_approved_execution(runtime_db, monkeypatch, tmp_path):
    import httpx
    from test_task_starter import starter_for
    from agentogami.kernel.policy import scope_of
    rig, authority, _ = native_scope_rig(runtime_db, monkeypatch, tmp_path, None)
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task['task_id'])
            run_id = await runtime._start_task(claim)
            async with runtime._units(scope_of(rig.principal())) as uow:
                run = await uow.runs.get(run_id)
                assert 'run_in_sandbox' in run.scope.allowed_tools
    runtime_db.run(go)


@pytest.mark.parametrize('change', ['staff', 'expiry', 'task_revision'])
def test_native_scope_rechecked_after_broker_readiness(runtime_db, monkeypatch, tmp_path, egress_network, change):
    import subprocess
    import httpx
    from sqlalchemy import select
    from agentogami.capabilities.exec.journal import journal
    from test_task_starter import starter_for
    from test_egress_docker import docker
    rig, authority, routes = native_scope_rig(runtime_db, monkeypatch, tmp_path, launcher(egress_network))
    expiry = rig.clock() + timedelta(seconds=60)
    if change == 'expiry':
        from agentogami.kernel.runtime import Runtime
        runtime_init = Runtime.__init__
        def longer_lease(self, *args, **kwargs):
            runtime_init(self, *args, **{**kwargs, 'lease_s': 120.0})
        monkeypatch.setattr(Runtime, '__init__', longer_lease)
        rig.census._turns[0].calls[0].args['execution_scope']['expires_at'] = expiry.isoformat()
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    original = subprocess.Popen
    launches, reached = [], []

    async def pause(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            _, starter = await starter_for(rig, authority, engine, client)
            await starter.control(rig.principal(), task['task_id'], task['revision'], 'paused', 'human pause')

    class Readiness:
        def __init__(self, stream):
            self.stream = stream
        def readline(self, size):
            line = self.stream.readline(size)
            assert line == b'ready\n'
            # This is the real Docker readiness byte, after real journal COMMIT.
            # Change actual host identity/clock/task state, not backend approval.
            if change == 'staff': authority.staff = False
            elif change == 'expiry': rig.clock.now = expiry
            else: runtime_db.run(pause)
            reached.append(change)
            return line
        def close(self):
            self.stream.close()

    def transport(argv, *args, **kwargs):
        process = original(argv, *args, **kwargs)
        if '/app/broker.py' in argv:
            process.stdout = Readiness(process.stdout)
        elif argv[1:2] == ['run'] and 'python@'+IMAGE in argv:
            launches.append(argv)
        return process
    monkeypatch.setattr(subprocess, 'Popen', transport)
    from agentogami.contracts import GuardViolation
    with pytest.raises(GuardViolation):
        mutate(rig, 'run_in_sandbox', {'task': task['task_id'], 'argv': ['python', '-c', "print('effect')"]})
    assert reached == [change]
    assert launches == [], 'revoked task scope reached an execution worker'
    assert 'accepted' not in docker('logs', egress_network+'-server')
    [operation] = runtime_db.rows('operations', "client_id=:c AND tool='run_in_sandbox'", {'c': rig.client_id})
    assert operation['status'] == 'unknown' and operation['resolution'] is None
    async def evidence(engine):
        async with engine.connect() as conn:
            row = (await conn.execute(select(journal).where(journal.c.op_id == operation['op_id']))).mappings().one()
            assert row['state'] == 'begun' and row['result'] is None and row['network_mode'] == 'broker'
    runtime_db.run(evidence)
    assert sum(len(route.requests) for route in routes) == 1


def test_native_scope_changed_host_image_requires_new_approval(runtime_db, monkeypatch, tmp_path):
    rig, authority, routes = native_scope_rig(runtime_db, monkeypatch, tmp_path, None)
    rig.census._turns[0].calls[0].args['execution_scope']['image_digest'] = 'sha256:' + '0'*64
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    run = mutate(rig, 'run_in_sandbox', {'task': task['task_id'],
        'argv': ['python', '-c', 'print(1)'], 'egress_hosts': []})
    assert rig.result(run).status.value == 'waiting_approval'
    assert sum(len(route.requests) for route in routes) == 0


def test_native_network_effect_before_lost_journal_finish_stays_unknown(runtime_db, monkeypatch, tmp_path, egress_network):
    from sqlalchemy import select
    from agentogami.capabilities.exec.journal import ExecutionJournal, journal
    from test_egress_docker import docker
    rig, authority, routes = native_scope_rig(runtime_db, monkeypatch, tmp_path, launcher(egress_network))
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    reached = []
    async def lost_finish(self, principal, result):
        assert 'local-proof' in result.stdout_excerpt
        reached.append(result.op_id)
        raise RuntimeError('test: lost worker before journal finish COMMIT')
    monkeypatch.setattr(ExecutionJournal, 'finish', lost_finish)
    code = "import socket;s=socket.socket(socket.AF_UNIX);s.connect('/egress/proxy.sock');s.sendall(b'CONNECT 11.45.52.3:8080 HTTP/1.1\\r\\nHost: 11.45.52.3:8080\\r\\n\\r\\n');d=b''\nwhile b'local-proof' not in d:d+=s.recv(4096)\nprint(d.decode());s.close()"
    run = mutate(rig, 'run_in_sandbox', {'task': task['task_id'], 'argv': ['python', '-c', code]})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    async def evidence(engine):
        async with engine.connect() as conn:
            return dict((await conn.execute(select(journal).where(journal.c.op_id == operation['op_id']))).mappings().one())
    row = runtime_db.run(evidence)
    try:
        assert reached == [operation['op_id']]
        assert 'accepted' in docker('logs', egress_network+'-server')
        assert operation['status'] == 'unknown' and operation['resolution'] is None
        assert row['state'] == 'begun' and row['result'] is None and row['network_mode'] == 'broker'
        assert sum(len(route.requests) for route in routes) == 1
        assert runtime_db.rows('approvals', 'run_id=:r', {'r': run}) == []
    finally:
        # Only the exact fixture-owned stopped worker; no shared container.
        assert row['container_name'].startswith('agentogami-exec-')
        docker('rm', '-f', row['container_name'], check=False)
        docker('volume', 'rm', row['container_name']+'-egress', check=False)


@pytest.mark.parametrize('change', ['expiry', 'staff'])
def test_native_offline_scope_revocation_during_authority_read_cannot_launch(runtime_db, monkeypatch, tmp_path, change):
    import subprocess
    from sqlalchemy import select
    from agentogami.capabilities.exec.journal import journal
    from agentogami.contracts import GuardViolation
    from agentogami.hosts import task_execution
    from agentogami.kernel.runtime import Runtime
    from test_egress_docker import docker
    rig, authority, _ = native_scope_rig(runtime_db, monkeypatch, tmp_path, None)
    expiry = rig.clock() + timedelta(seconds=60)
    rig.census._turns[0].calls[0].args['execution_scope']['expires_at'] = expiry.isoformat()
    runtime_init = Runtime.__init__
    def longer_lease(self, *args, **kwargs):
        runtime_init(self, *args, **{**kwargs, 'lease_s': 120.0})
    monkeypatch.setattr(Runtime, '__init__', longer_lease)
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    current, popen = task_execution.current_requester, subprocess.Popen
    reached, launches = [], []
    async def authority_read(*args):
        found = await current(*args)
        async with rig.probe.engine.connect() as conn:
            begun = (await conn.execute(select(journal.c.op_id).where(
                journal.c.client_id == rig.client_id, journal.c.state == 'begun'))).first()
        if begun and not reached:
            if change == 'expiry':
                rig.clock.now = expiry
            else:
                authority.staff = False
            reached.append(begun[0])
        return found
    def transport(argv, *args, **kwargs):
        if argv[1:2] == ['run'] and 'python@'+IMAGE in argv:
            launches.append(argv)
        return popen(argv, *args, **kwargs)
    monkeypatch.setattr(task_execution, 'current_requester', authority_read)
    monkeypatch.setattr(subprocess, 'Popen', transport)
    with pytest.raises(GuardViolation):
        mutate(rig, 'run_in_sandbox', {'task': task['task_id'],
            'argv': ['python', '-c', "print('effect')"], 'egress_hosts': []})
    async def evidence(engine):
        async with engine.connect() as conn:
            return dict((await conn.execute(select(journal).where(journal.c.client_id == rig.client_id))).mappings().one())
    row = runtime_db.run(evidence)
    try:
        assert reached == [row['op_id']]
        assert launches == [], 'revocation during awaited identity read reached a worker'
        assert row['state'] == 'begun' and row['result'] is None
    finally:
        assert row['container_name'].startswith('agentogami-exec-')
        docker('rm', '-f', row['container_name'], check=False)

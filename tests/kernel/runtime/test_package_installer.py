"""04.57/D182: real task/approval/dispatch/journal and isolated imports."""
import httpx
import pytest
import hashlib
import json
import os
import sys
from pathlib import Path

# test_web_fetch lives in the adapters tests, a sibling folder that is on sys.path only while pytest collects it.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'adapters'))

from agentogami.contracts import GuardViolation
from agentogami.hosts.task_execution import TaskExecutionAuthority
from agentogami.kernel.policy import scope_of
from test_run_code import code_rig
from test_tasks import task_start, task_decide, task_rows
from test_dispatch_admission import resume
from test_task_mutations import mutate

pytestmark = pytest.mark.postgres


def test_installer_preparation_refuses_unapproved_lock_without_call_approval(runtime_db, monkeypatch, tmp_path):
    rig, authority, task = code_rig(runtime_db, monkeypatch, tmp_path)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            service = TaskExecutionAuthority(units=runtime._units, authority=authority, clock=rig.clock)
            async with runtime._units(scope_of(rig.principal())) as uow:
                run = await uow.runs.get(task['source_message']['run_id'])
                with pytest.raises(GuardViolation, match='package'):
                    await service.facts(uow, run, {'task': task['task_id'], 'index': 'https://evil.test/',
                        'packages': [{'name': 'six', 'version': '1.17.0', 'sha256': 'a'*64}]})
    runtime_db.run(go)


# The reviewed immutable image. A Linux rebuild of the locked inventory has its own manifest
# (scripts/native_release_checks.py records it); AGENTOGAMI_0457_IMAGE=<repo>@sha256:<that> selects it.
IMAGE = ('sha256:' + os.environ['AGENTOGAMI_0457_IMAGE'].rsplit('@sha256:', 1)[1] if '@sha256:' in os.environ.get('AGENTOGAMI_0457_IMAGE', '')
    else 'sha256:1b4914b9d8adba9b30ef009d76bd5f807e6ec85d151270635d986c66cc34c062')
INDEX = 'https://packages.example.test/reviewed/'
SIX_SHA = '4721f391ed90541fddacab5acf947aa0d3dc7d27b2e1e8eda2be8970586c3274'


def installer_rig(db, monkeypatch, tmp_path, *, start=True):
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from test_web_fetch import Network, response
    import test_run_code
    wheel_path = Path(os.environ['AGENTOGAMI_0457_SIX_WHEEL'])
    data = wheel_path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == SIX_SHA, 'native acceptance needs the reviewed exact six wheel'
    class ObservedNetwork(Network):
        after_download = None
        async def connect_tcp(self, *args, **kwargs):
            stream = await super().connect_tcp(*args, **kwargs)
            read = stream.read
            async def observed_read(*args, **kwargs):
                raw = await read(*args, **kwargs)
                if raw and self.after_download is not None:
                    callback, self.after_download = self.after_download, None
                    await callback()
                return raw
            stream.read = observed_read
            return stream
    network = ObservedNetwork(response(data))
    import subprocess
    popen = subprocess.Popen
    network.launches = []
    def observed_popen(argv, *args, **kwargs):
        if argv[1:2] == ['run'] and '--entrypoint' in argv:
            network.launches.append(list(argv))
        return popen(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', observed_popen)
    # The leaf network is scripted; kernel, approval, transport, installer,
    # journal, artifact store, runner and interpreter are original services.
    monkeypatch.setattr(test_run_code, 'IMAGE', IMAGE)
    original = TaskSandboxHost.__init__
    def configured(self, **kwargs):
        kwargs['limits'] = kwargs['limits'].model_copy(update={'memory_bytes': 256*1024*1024})
        kwargs.update(image=os.environ['AGENTOGAMI_0457_IMAGE'],
            installer={'wheels': [{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA,
                'index': INDEX, 'url': INDEX+wheel_path.name, 'filename': wheel_path.name,
                'licence': 'MIT', 'dependencies': [], 'requires_python': '>=2.7, !=3.0.*, !=3.1.*, !=3.2.*',
                'imports': ['six']}],
                'python_version': [3, 11], 'max_wheel_bytes': 65536,
                'max_unpacked_bytes': 1048576, 'max_files': 128, '_network_backend': network})
        original(self, **kwargs)
    monkeypatch.setattr(TaskSandboxHost, '__init__', configured)
    original_bind = TaskSandboxHost.bind
    def observed_bind(self, **kwargs):
        network.units, network.fence, network.host = kwargs['units'], kwargs['fence'], self
        return original_bind(self, **kwargs)
    monkeypatch.setattr(TaskSandboxHost, 'bind', observed_bind)
    def configure(rig):
        rig.allowed_tools |= {'install_packages'}
        rig.census._turns[0].calls[0].args['execution_scope'].update(image_digest=IMAGE,
            egress_hosts=['packages.example.test:443'], package_index=INDEX,
            packages=[{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA}])
    rig, authority, task = code_rig(db, monkeypatch, tmp_path, wall_time=90.0, configure=configure, start=start)
    original_facts = TaskExecutionAuthority.facts
    async def observed_facts(self, *args, **kwargs):
        try:
            return await original_facts(self, *args, **kwargs)
        except BaseException:
            import traceback
            rig.code_errors.append(traceback.format_exc())
            raise
    monkeypatch.setattr(TaskExecutionAuthority, 'facts', observed_facts)
    return rig, authority, task, network


@pytest.mark.docker
def test_governed_installer_persists_import_for_later_run_code(runtime_db, monkeypatch, tmp_path):
    from test_web_fetch import resolver
    rig, authority, task, network = installer_rig(runtime_db, monkeypatch, tmp_path)
    # Patch DNS only after Postgres setup; the HTTP transport still validates
    # every answer and dials only the public numeric address.
    resolver(monkeypatch, [['93.184.216.34']])
    host_six = sys.modules.get('six')
    installed = mutate(rig, 'install_packages', {'task': task['task_id'], 'index': INDEX,
        'packages': [{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA}]})
    rows = runtime_db.rows('operations', 'run_id=:r', {'r': installed})
    assert len(rows) == 1, rig.code_errors
    [operation] = rows
    assert operation['status'] == 'succeeded', rig.code_errors
    code = """import six, socket
from pathlib import Path
assert six.__version__=='1.17.0'
assert six.__file__.startswith('/scratch/work/.installed/')
try:
    Path('/workspace/.installed/six.py').write_text('must remain readonly')
except OSError:
    pass
else:
    raise AssertionError('readonly manifest became writable')
s=socket.socket(); s.settimeout(0.2)
try:
    s.connect(('93.184.216.34',443))
except OSError:
    pass
else:
    raise AssertionError('offline sandbox gained egress')
finally:
    s.close()
from agentogami_tools import call
denied=call('install_packages',task=TASK,index=INDEX,packages=PINS)
assert 'not available' in str(denied).lower()
print('persisted-six')
""".replace('TASK', repr(task['task_id'])).replace('INDEX', repr(INDEX)).replace('PINS',
        repr([{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA}]))
    used = mutate(rig, 'run_code', {'task': task['task_id'], 'installation': operation['op_id'], 'code': code})
    [execution] = runtime_db.rows('operations', 'run_id=:r', {'r': used})
    assert execution['status'] == 'succeeded', rig.code_errors
    from agentogami.kernel.dispatch.receipt import receipt_parts
    receipt = receipt_parts(execution['receipt'])[0]
    assert receipt['exit_code'] == 0 and receipt['stdout_excerpt'] == 'persisted-six\n'
    assert network.connected == [('93.184.216.34', 443)]
    assert sys.modules.get('six') is host_six, 'wheel code must never import on the host'
    assert len(network.launches) == 2
    for launch in network.launches:
        assert launch[launch.index('--network')+1] == 'none' and '--read-only' in launch
        assert launch[launch.index('--mount')+1].endswith('dst=/workspace,readonly')
        assert not {'--env', '-e', '--privileged', '--cap-add'} & set(launch)


@pytest.mark.docker
def test_installer_revoked_after_journal_finish_cannot_admit_success(runtime_db, monkeypatch, tmp_path):
    from test_web_fetch import resolver
    from agentogami.capabilities.exec.journal import ExecutionJournal
    rig, authority, task, network = installer_rig(runtime_db, monkeypatch, tmp_path)
    resolver(monkeypatch, [['93.184.216.34']])
    original = ExecutionJournal.finish
    async def revoke(self, principal, result):
        await original(self, principal, result)
        authority.staff = False
    monkeypatch.setattr(ExecutionJournal, 'finish', revoke)
    with pytest.raises(GuardViolation):
        mutate(rig, 'install_packages', {'task': task['task_id'], 'index': INDEX,
            'packages': [{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA}]})
    [operation] = runtime_db.rows('operations', "client_id=:c AND tool='install_packages'", {'c': rig.client_id})
    assert operation['status'] != 'succeeded'
    assert network.connected == [('93.184.216.34', 443)]


@pytest.mark.parametrize('change', ['name', 'version', 'hash', 'index', 'image', 'staff', 'expiry'])
def test_installer_outside_exact_current_authority_never_sends(runtime_db, monkeypatch, tmp_path, change):
    from datetime import timedelta
    rig, authority, _, network = installer_rig(runtime_db, monkeypatch, tmp_path, start=False)
    proposal = rig.census._turns[0].calls[0].args['execution_scope']
    if change == 'image': proposal['image_digest'] = 'sha256:'+'0'*64
    if change == 'expiry': proposal['expires_at'] = (rig.clock()+timedelta(seconds=30)).isoformat()
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    if change == 'staff': authority.staff = False
    if change == 'expiry': rig.clock.now += timedelta(seconds=30)
    args = {'task': task['task_id'], 'index': INDEX,
        'packages': [{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA}]}
    if change == 'name': args['packages'][0]['name'] = 'unreviewed'
    if change == 'version': args['packages'][0]['version'] = '1.16.0'
    if change == 'hash': args['packages'][0]['sha256'] = 'a'*64
    if change == 'index': args['index'] = 'https://evil.test/'
    run = mutate(rig, 'install_packages', args)
    assert runtime_db.rows('operations', 'run_id=:r', {'r': run}) == []
    assert network.connected == []
    assert 'This call could not be authorized.' in json.dumps([row['payload'] for row in rig.messages(run)])


def test_installer_revoked_during_download_preserves_unknown_without_launch(runtime_db, monkeypatch, tmp_path):
    from test_web_fetch import resolver
    rig, authority, task, network = installer_rig(runtime_db, monkeypatch, tmp_path)
    resolver(monkeypatch, [['93.184.216.34']])
    async def revoke():
        authority.staff = False
    network.after_download = revoke
    with pytest.raises(GuardViolation):
        mutate(rig, 'install_packages', {'task': task['task_id'], 'index': INDEX,
            'packages': [{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA}]})
    [operation] = runtime_db.rows('operations', "client_id=:c AND tool='install_packages'", {'c': rig.client_id})
    assert operation['status'] == 'unknown'
    async def evidence(engine):
        from sqlalchemy import select
        from agentogami.capabilities.exec.journal import journal
        async with engine.connect() as conn:
            assert not (await conn.execute(select(journal).where(journal.c.op_id == operation['op_id']))).first()
    runtime_db.run(evidence)
    assert network.connected == [('93.184.216.34', 443)]
    async def recover(engine):
        from sqlalchemy import update
        from agentogami.contracts import OutcomeKind
        from agentogami.hosts.execution import ExecutionRecovery
        from agentogami.kernel.state import tables
        from agentogami.kernel.state.repositories import OperationRepository
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            async with runtime._units(scope_of(rig.principal())) as uow:
                await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == operation['run_id']).values(
                    status='needs_reconciliation', generation=operation['generation']+1,
                    lease_owner=None, lease_expires_at=None))
            async with runtime._units(scope_of(rig.principal())) as uow:
                run = await uow.runs.get(operation['run_id'])
                admitted = await OperationRepository(uow.session, uow.scope).get(operation['op_id'])
            recovery = ExecutionRecovery(runtime._units, fence=runtime._fence_recovered,
                clock=rig.clock, backend=network.host.backend)
            assert (await recovery(run, admitted)).kind is OutcomeKind.UNCERTAIN
            assert (await recovery(run, admitted)).kind is OutcomeKind.UNCERTAIN
    runtime_db.run(recover)
    assert network.launches == [] and network.connected == [('93.184.216.34', 443)]


@pytest.mark.parametrize('change', ['cancel', 'generation', 'caller'])
def test_installer_download_cannot_outlive_current_run_authority(runtime_db, monkeypatch, tmp_path, change):
    from sqlalchemy import select, update
    from agentogami.contracts import Cancelled, StaleGeneration
    from agentogami.capabilities.exec.journal import journal
    from agentogami.kernel.dispatch.namespaces import namespace_context
    from agentogami.kernel.state import tables
    from test_web_fetch import resolver
    rig, authority, task, network = installer_rig(runtime_db, monkeypatch, tmp_path)
    resolver(monkeypatch, [['93.184.216.34']])
    reached = []
    async def invalidate():
        identity = namespace_context()[0].deps.identity
        reached.append(identity.run_id)
        if change == 'caller':
            authority.scopes = identity.principal.scopes - {'tools.execute'}
        else:
            async with network.units(scope_of(identity.principal)) as uow:
                await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == identity.run_id).values(
                    **({'cancel_requested': True} if change == 'cancel' else {'generation': identity.generation+1})))
    network.after_download = invalidate
    try:
        mutate(rig, 'install_packages', {'task': task['task_id'], 'index': INDEX,
            'packages': [{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA}]})
    except (GuardViolation, Cancelled, StaleGeneration):
        pass
    assert len(reached) == 1
    [operation] = runtime_db.rows('operations', "client_id=:c AND tool='install_packages'", {'c': rig.client_id})
    assert operation['status'] in {'unknown', 'admitted'}
    async def evidence(engine):
        async with engine.connect() as conn:
            assert not (await conn.execute(select(journal).where(journal.c.op_id == operation['op_id']))).first()
    runtime_db.run(evidence)
    assert network.launches == [] and network.connected == [('93.184.216.34', 443)]


def test_installer_staff_proof_is_current_after_task_lock_wait(runtime_db, monkeypatch, tmp_path):
    rig, authority, task, network = installer_rig(runtime_db, monkeypatch, tmp_path)
    original = TaskExecutionAuthority.task
    reached = []
    async def after_lock(self, *args, **kwargs):
        row = await original(self, *args, **kwargs)
        if kwargs.get('lock') and kwargs.get('tool') == 'install_packages':
            reached.append('lock acquired')
            authority.staff = False
        return row
    monkeypatch.setattr(TaskExecutionAuthority, 'task', after_lock)
    with pytest.raises(GuardViolation):
        mutate(rig, 'install_packages', {'task': task['task_id'], 'index': INDEX,
            'packages': [{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA}]})
    assert reached and network.connected == [] and network.launches == []

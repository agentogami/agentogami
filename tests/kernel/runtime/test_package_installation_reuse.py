"""04.57/D182: installation receipts never become transferable environments."""
import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'adapters'))  # test_web_fetch, as test_package_installer

from agentogami.kernel.policy import scope_of
from test_package_installer import installer_rig, INDEX, SIX_SHA
from test_task_mutations import mutate
from test_web_fetch import resolver

pytestmark = [pytest.mark.postgres, pytest.mark.docker]


def test_installed_run_code_retains_exact_pinned_skill_snapshot(runtime_db, monkeypatch, tmp_path):
    import hashlib
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.kernel.compose import Composer
    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    from test_tasks import task_start, task_decide, task_rows
    from test_dispatch_admission import resume
    source = tmp_path/'skills'/'report'
    (source/'scripts').mkdir(parents=True)
    (source/'SKILL.md').write_bytes(b'---\nname: report\ndescription: A report\n---\nUse the pinned script.\n')
    original_script = b'import six\nprint("PINNED_SKILL_"+six.__version__)\n'
    (source/'scripts'/'report.py').write_bytes(original_script)
    pin = skill_tree_pin(source)
    rig, authority, _, network = installer_rig(runtime_db, monkeypatch, tmp_path, start=False)
    raw = rig.agent.model_dump(mode='json')
    raw['skills'] = [{'path':'skills/report','hash':pin,'listed':True}]
    rig.agent = AgentSpec.model_validate(raw)
    initialize = Composer.__init__
    def pinned_root(self, **kwargs):
        initialize(self, **kwargs)
        # This existing rig supplies its fixed reference root internally. Bind
        # the test's trusted package root before any real pin read/assembly.
        self._client_root = tmp_path
    monkeypatch.setattr(Composer,'__init__',pinned_root)
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    resolver(monkeypatch, [['93.184.216.34']])
    installed = mutate(rig,'install_packages',{'task':task['task_id'],'index':INDEX,
        'packages':[{'name':'six','version':'1.17.0','sha256':SIX_SHA}]})
    [operation] = runtime_db.rows('operations','run_id=:r',{'r':installed})
    assert operation['status'] == 'succeeded', rig.code_errors
    backend = TaskSandboxHost.backend
    altered = []
    def after_pin(self, journal, *, outputs=None, rpc=None):
        if outputs is not None and not altered:
            (source/'scripts'/'report.py').write_bytes(b'print("UNAPPROVED_REPLACEMENT")\n')
            altered.append(True)
        return backend(self,journal,outputs=outputs,rpc=rpc)
    monkeypatch.setattr(TaskSandboxHost,'backend',after_pin)
    virtual = 'skills/'+pin[7:]+'/scripts/report.py'
    used = mutate(rig,'run_code',{'task':task['task_id'],'installation':operation['op_id'],
        'code':"import runpy\nrunpy.run_path('/workspace/"+virtual+"')"})
    [execution] = runtime_db.rows('operations','run_id=:r',{'r':used})
    assert execution['status'] == 'succeeded', rig.code_errors
    receipt = execution['receipt']['destination']
    assert receipt['exit_code'] == 0 and receipt['stdout_excerpt'] == 'PINNED_SKILL_1.17.0\n', (
        'installed consumer lost the pinned script: '+receipt['stderr_excerpt'])
    assert altered == [True] and b'UNAPPROVED_REPLACEMENT' in (source/'scripts'/'report.py').read_bytes()
    from test_task_mutations import capability_rows
    outputs = [row for row in capability_rows(rig,'files') if row['write_key']=='execution-output:'+execution['op_id']]
    assert outputs
    for row in outputs:
        [script] = row['receipt']['execution']['skill_inputs']
        assert script['path'] == virtual and script['ref']['sha256'] == hashlib.sha256(original_script).hexdigest()
    assert network.connected == [('93.184.216.34',443)], 'restored installation must never reacquire packages'


def test_installer_artifact_reuse_requires_original_known_task_scope_and_manifest(runtime_db, monkeypatch, tmp_path):
    from sqlalchemy import select, update
    from agentogami.capabilities.exec.journal import journal
    from agentogami.hosts.task_schema import tasks
    from agentogami.kernel.state import tables
    rig, authority, task, network = installer_rig(runtime_db, monkeypatch, tmp_path)
    resolver(monkeypatch, [['93.184.216.34']])
    installed = mutate(rig, 'install_packages', {'task': task['task_id'], 'index': INDEX,
        'packages': [{'name': 'six', 'version': '1.17.0', 'sha256': SIX_SHA}]})
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': installed})
    assert operation['status'] == 'succeeded', rig.code_errors
    from execute_harness import Call, StreamCensus, Turn
    from test_tasks import task_start, task_decide, task_rows
    from test_dispatch_admission import resume
    [creation] = runtime_db.rows('operations', 'op_id=:o', {'o': task['execution_scope_operation']})
    rig.turns[:] = [Turn(calls=(Call('create_task', copy.deepcopy(creation['args'])),)), Turn(text='done')]
    rig.census = StreamCensus(rig.turns)
    second = task_start(rig)
    task_decide(rig, authority, second)
    resume(rig, second)
    [other] = [row for row in task_rows(rig) if row['task_id'] != task['task_id']]
    refused = mutate(rig, 'run_code', {'task': other['task_id'], 'installation': operation['op_id'],
        'code': "raise AssertionError('foreign task must not adopt installation')"})
    assert runtime_db.rows('operations', 'run_id=:r', {'r': refused}) == []
    assert 'This call could not be authorized.' in json.dumps([row['payload'] for row in rig.messages(refused)])
    async def snapshot(engine):
        async with engine.connect() as conn:
            return dict((await conn.execute(select(journal).where(journal.c.op_id == operation['op_id']))).mappings().one())
    original = runtime_db.run(snapshot)

    async def alter(engine, attack, *, restore=False):
        async with engine.begin() as conn:
            if attack == 'scope':
                await conn.execute(update(tasks).where(tasks.c.task_id == task['task_id']).values(
                    execution_scope_operation=task['execution_scope_operation'] if restore else None))
            elif attack == 'unknown':
                await conn.execute(update(tables.operations).where(tables.operations.c.op_id == operation['op_id'])
                    .values(status='succeeded' if restore else 'unknown'))
            elif attack == 'foreign':
                # An otherwise identical sibling task cannot adopt this install.
                # Its real ACL/session/scope fields stay intact; only the source
                # install's admitted task binding is made foreign.
                args = dict(operation['args'])
                if not restore: args['task'] = 'a-different-task'
                await conn.execute(update(tables.operations).where(tables.operations.c.op_id == operation['op_id']).values(args=args))
            else:
                result = copy.deepcopy(original['result'])
                if not restore:
                    file = next(f for f in result['scratch_files'] if f['path'].startswith('.installed/'))
                    file['ref']['sha256'] = '0'*64
                await conn.execute(update(journal).where(journal.c.op_id == operation['op_id']).values(result=result))
    reached = []
    for attack in ('ref', 'unknown', 'foreign', 'scope'):
        runtime_db.run(lambda engine: alter(engine, attack))
        refused = mutate(rig, 'run_code', {'task': task['task_id'], 'installation': operation['op_id'],
            'code': "raise AssertionError('unusable installation must never reach interpreter')"})
        assert runtime_db.rows('operations', 'run_id=:r', {'r': refused}) == [], attack
        assert 'This call could not be authorized.' in json.dumps([row['payload'] for row in rig.messages(refused)]), attack
        reached.append(attack)
        runtime_db.run(lambda engine: alter(engine, attack, restore=True))
    assert network.connected == [('93.184.216.34', 443)], 'artifact refusals must never reacquire/install'
    assert reached == ['ref', 'unknown', 'foreign', 'scope']

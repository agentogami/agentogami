"""T04.94 through the explicit trusted native host composition (not 05.20).

Reuse pr_native's offline GitHub/secret boundary, ReferenceKernel's model
transport, and the Hermes-derived crash harness. All task, execution, approval,
checkpoint, recovery, and completion writes belong to the production services.
"""
import asyncio
import hashlib
import json
import os
from datetime import timedelta
from pathlib import Path
import time

from sqlalchemy import select

from agentogami.contracts import ExecLimits, RunStatus
from agentogami.hosts.scanner import Scanner
from agentogami.hosts.task_start_schema import automatic_resumes, starts
from agentogami.hosts.worker import Worker
from agentogami.kernel.state import tables
from agentogami.testing import tasks
from agentogami.testing.faults.harness import kill_at_barrier, spawn_child

# Existing 04.56/04.59 approved cached Python image, not a mutable image tag.
IMAGE = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
OBJECTIVE = 'Implement the requested report.'


def sandbox(directory):
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    return TaskSandboxHost(image_digest=IMAGE, image='python@' + IMAGE,
        staging_root=directory, limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024,
            max_processes=24, wall_time_s=60.0, output_bytes=60000),
        scratch_quota_bytes=6*1024*1024, manifest_limit_bytes=65536, sandbox_python='python')


def tree_sha(entries):
    """Offline destination computes Git's tree wire format independently."""
    root = {}
    for entry in entries:
        assert entry['mode'] == '100644' and entry['type'] == 'blob'
        node = root
        *parents, name = entry['path'].split('/')
        for parent in parents:
            node = node.setdefault(parent, {})
        node[name] = entry['sha']
    def digest(node):
        raw = b''
        for name, value in sorted(node.items(), key=lambda pair: pair[0] + ('/' if isinstance(pair[1], dict) else '')):
            mode, sha = ('40000', digest(value)) if isinstance(value, dict) else ('100644', value)
            raw += (mode + ' ' + name).encode() + b'\0' + bytes.fromhex(sha)
        return hashlib.sha1(b'tree ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
    return digest(root)


async def run_row(kernel, run_id):
    async with kernel.host.engine.connect() as conn:
        return dict((await conn.execute(select(tables.runs).where(
            tables.runs.c.run_id == run_id))).mappings().one())


async def work_until(kernel, run_id, status):
    """Same real Worker as serve; poll durable status, never guess a sleep."""
    worker = Worker(kernel.runtime, worker_id='first-work:' + str(os.getpid()),
        claim_limit=1, claim_every_s=0.02, drain_s=0)
    worker.start()
    try:
        end = time.monotonic() + 90
        while time.monotonic() < end:
            row = await run_row(kernel, run_id)
            if row['status'] == status:
                return row
            assert row['status'] not in {'failed', 'denied', 'limit_reached', 'cancelled'}, row
            await asyncio.sleep(0.02)
        raise AssertionError(f'worker never reached {status}: {row}')
    finally:
        await worker.stop()


async def approve_owner(harness, kernel, run_id):
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    async with kernel.host.engine.connect() as conn:
        approvals = (await conn.execute(select(tables.approvals).where(
            tables.approvals.c.run_id == run_id, tables.approvals.c.status == 'pending'))).mappings().all()
    assert len(approvals) == 1
    approval = approvals[0]
    owner = await kernel.composer._authority.current(harness.client_id, 't1', 'u1')
    assert owner.client_staff and owner.principal == harness.principal
    declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
    decisions = ApprovalDecisions(kernel.host.units, kernel.composer._authority,
        tools=declarations, clock=harness.clock, approvals_decided=kernel.runtime.approvals_decided)
    await decisions.decide(approval['approval_id'], owner.principal, 'approve', approval['revision'])
    return approval


async def kill_checkpoint_worker(harness, kernel, run_id, directory, schema):
    """Adapt pr_restart.kill_branch_worker, preserving origin and exact schema."""
    import agentogami
    from agentogami.testing.reference.harness import _store_for
    store = _store_for(schema)
    payload = {'schema': store.name, 'url': store.url.render_as_string(hide_password=False),
        'client_id': harness.client_id, 'clock': harness.clock().isoformat(),
        'harness_dir': str(harness._dir), 'scripts': harness._scripts, 'run_id': run_id,
        'directory': str(directory), 'origin': str(Path(agentogami.__file__).resolve())}
    config = directory / 'first-work-worker.json'
    config.write_text(json.dumps(payload), encoding='utf-8')
    script = """
import json
from pathlib import Path
import agentogami
import pytest
from sqlalchemy.engine import make_url
from agentogami.testing.db import PgSchema
from agentogami.testing.pr_native import native_pr_case
from agentogami.testing.reference.harness import observe_read
import agentogami.testing.reference.harness as module
payload = json.loads(Path(CONFIG).read_text(encoding='utf-8'))
assert Path(agentogami.__file__).resolve() == Path(payload['origin'])
schema = PgSchema(payload['schema'], make_url(payload['url']))
directory = Path(payload['directory'])
with pytest.MonkeyPatch.context() as patch, observe_read('read_task', directory/'read.jsonl', barrier=directory/'checkpoint'):
    patch.setattr(module, '_store_for', lambda ignored: schema)
    native_pr_case(schema, directory, patch, 'first-work-worker', restart=payload)
raise AssertionError('worker escaped checkpoint barrier')
""".replace('CONFIG', repr(str(config)))
    child = spawn_child(script)
    await asyncio.to_thread(kill_at_barrier, child, directory / 'checkpoint',
        what='First Work worker after execution checkpoint and before next read', deadline=90)
    row = await run_row(kernel, run_id)
    assert row['status'] == 'running' and row['lease_owner'].startswith('first-work:')
    async with kernel.host.engine.connect() as conn:
        operations = (await conn.execute(select(tables.operations).where(
            tables.operations.c.run_id == run_id))).mappings().all()
        messages = (await conn.execute(select(tables.messages).where(
            tables.messages.c.run_id == run_id).order_by(tables.messages.c.idx))).mappings().all()
    assert any(op['tool'] == 'run_code' and op['status'] == 'succeeded' for op in operations)
    assert any(op['tool'] == 'ws_write' and op['status'] == 'succeeded' for op in operations)
    assert any('tool-return' in json.dumps(message['payload']) for message in messages), 'durable checkpoint absent'
    assert not (directory / 'read.jsonl').exists(), 'next tool body must not run before the kill'
    return row, child.pid, child.returncode


async def journey(harness, kernel, directory, schema, *, restart, requests, remote, witnesses, actions, lookup_calls):
    if restart is not None:
        await work_until(kernel, restart['run_id'], 'waiting_approval')
        raise AssertionError('child escaped its checkpoint kill')
    criterion = json.dumps({'gate': 'artifact', 'path': 'report.txt',
        'sha256': hashlib.sha256(b'report\n').hexdigest()}, sort_keys=True, separators=(',', ':'))
    create = {**tasks.CREATE, 'objective': OBJECTIVE, 'repository': 'owner/project',
        'base_revision': 'a'*40, 'done_criteria': [criterion],
        'limits': {'spend': 500000, 'max_runs': 2}, 'auto_resume': True, 'resume_cap': 1,
        'scope': ['read_task', 'attach_task', 'ws_read', 'ws_write', 'run_code', 'verify_task', 'open_pr'],
        'execution_scope': {'goal': OBJECTIVE, 'image_digest': IMAGE, 'egress_hosts': [],
            'credential_refs': [], 'package_index': None,
            'expires_at': (harness.clock() + timedelta(hours=1)).isoformat()}}
    created = await kernel.runtime._start_authenticated(harness.principal, 'conversation-A', OBJECTIVE, 'create')
    harness._scripts[created] = (('create_task', create),)
    await work_until(kernel, created, 'waiting_approval')
    assert (await tasks.rows(kernel, harness))['tasks'] == []
    creation_approval = await approve_owner(harness, kernel, created)
    await work_until(kernel, created, 'completed')
    [original] = (await tasks.rows(kernel, harness))['tasks']
    task_id = original['task_id']
    scanner = Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted)
    await scanner.scan_once()
    async with kernel.host.engine.connect() as conn:
        [start] = (await conn.execute(select(starts).where(starts.c.client_id == harness.client_id))).mappings().all()
    run_id = start['run_id']
    assert start['session_id'] == original['task_session_id'] != 'conversation-A'
    assert start['input'].startswith(OBJECTIVE + '\n')
    code = "from agentogami_tools import call\nprint(call('ws_write',task=" + repr(task_id) + ",path='report.txt',content='report\\n',base_hash=None))"
    harness._scripts[run_id] = (('run_code', {'task': task_id, 'code': code}),
        ('read_task', {'task': task_id}), ('verify_task', {'task': task_id}),
        ('open_pr', {'task': task_id, 'title': 'Verified report', 'body': 'Exact verified files.'}))
    before, pid, exit_code = await kill_checkpoint_worker(harness, kernel, run_id, directory, schema)
    harness.clock.advance(kernel.host.settings.lease_s + 1)
    recovered = await scanner.scan_once()
    assert (run_id, RunStatus.INTERRUPTED) in recovered.recovered
    await scanner.scan_once()
    await work_until(kernel, run_id, 'waiting_approval')
    assert not any(request.method == 'POST' for request in requests), 'PR needs its separate human decision'

    # Exactly one configured task slot is occupied, including approval wait.
    from agentogami.hosts.task_controls import TaskControls
    async with kernel.host.engine.connect() as conn:
        occupied = (await conn.execute(select(starts).where(starts.c.client_id == harness.client_id,
            TaskControls._occupied()))).mappings().all()
    assert len(occupied) == kernel.spec.capabilities['tasks']['max_task_runs_per_deployment'] == 1
    before_chat = await tasks.rows(kernel, harness)
    chat = await kernel.runtime._start_authenticated(harness.principal, 'conversation-A',
        'What is two plus two?', 'quick-question', mode='chat', _selected_mode=True)
    harness._scripts[chat] = ()
    from agentogami.testing.census import CensusTransport, Text
    harness._transports[chat] = CensusTransport('anthropic', [Text('Four.')])
    chat_row = await work_until(kernel, chat, 'completed')
    assert (await kernel.runtime.result(chat, harness.principal)).output == 'Four.'
    assert chat_row['mode'] == 'chat'
    assert not {'run_code', 'run_in_sandbox', 'create_task'} & set(chat_row['scope']['allowed_tools'])
    assert await tasks.rows(kernel, harness) == before_chat, 'chat allocated task/workspace state'
    async with kernel.host.engine.connect() as conn:
        assert not (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == chat))).all()
    followup = await tasks.admit(harness, kernel, (
        ('attach_task', {'task': task_id, 'session': 'conversation-B'}),
        ('read_task', {'task': task_id})), session='conversation-B', key='followup')
    await work_until(kernel, followup, 'completed')
    async with kernel.host.engine.connect() as conn:
        history = (await conn.execute(select(tables.messages.c.payload).where(
            tables.messages.c.run_id == followup))).scalars().all()
    [read] = [part['content'] for message in history for part in message.get('parts', [])
        if part.get('part_kind') == 'tool-return' and part.get('tool_name') == 'read_task']
    assert read['task_id'] == task_id and read['objective'] == OBJECTIVE
    assert read['owner_subject_id'] == 'u1'
    assert (await run_row(kernel, followup))['principal'] == (await run_row(kernel, created))['principal']
    linked = await tasks.rows(kernel, harness)
    assert {'conversation-A', 'conversation-B'} <= {row['target'] for row in linked['links']}
    [current] = linked['tasks']
    for field in ('objective', 'spend_limit', 'max_runs', 'owner_subject_id', 'principal',
                  'task_session_id', 'scope_snapshot', 'execution_scope_operation', 'auto_resume', 'resume_cap'):
        assert current[field] == original[field], field
    pr_approval = await approve_owner(harness, kernel, run_id)
    await work_until(kernel, run_id, 'completed')
    assert len(witnesses) == len(actions) == len(lookup_calls) == 1
    async with kernel.host.engine.connect() as conn:
        operations = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().all()
        [publication] = [op for op in operations if op['tool'] == 'open_pr']
        resumes = (await conn.execute(select(automatic_resumes).where(
            automatic_resumes.c.task_id == task_id))).mappings().all()
        task_starts = (await conn.execute(select(starts).where(starts.c.task_id == task_id))).mappings().all()
        attempts = (await conn.execute(select(tables.outbox_events).where(
            tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == 'operation.attempt',
            tables.outbox_events.c.op_id == publication['op_id']).order_by(tables.outbox_events.c.seq))).mappings().all()
        approvals = (await conn.execute(select(tables.approvals).where(
            tables.approvals.c.approval_id.in_([creation_approval['approval_id'], pr_approval['approval_id']])))).mappings().all()
        [budget] = (await conn.execute(select(tables.budget_scopes).where(
            tables.budget_scopes.c.client_id == harness.client_id,
            tables.budget_scopes.c.kind == 'root_run', tables.budget_scopes.c.key == run_id))).mappings().all()
    assert len(resumes) == len(task_starts) == 1
    assert resumes[0]['authorization_op_id'] == original['creation_key'] == creation_approval['op_id']
    assert resumes[0]['explicit_subject_id'] is None
    assert task_starts[0] == start
    after = await run_row(kernel, run_id)
    for field in ('session_id', 'input', 'scope', 'deadline', 'principal'):
        assert before[field] == after[field], field
    assert after['generation'] > before['generation']
    assert len(approvals) == 2 and all(row['status'] == 'consumed' and row['decided_by'] == 'u1' for row in approvals)
    assert budget['held'] == 0 and 0 < budget['settled'] <= original['spend_limit']
    assert publication['status'] == 'succeeded' and publication['approval_id'] == pr_approval['approval_id']
    assert publication['op_id'] == witnesses[0]['op_id'] == actions[0].prepared.op_id
    assert publication['digest'] == witnesses[0]['digest'] == pr_approval['digest']
    assert publication['idempotency_key'] == actions[0].idempotency_key == lookup_calls[0]
    assert tuple(row['payload'].get('purpose', 'tool') for row in attempts) == ('tool', 'lookup')
    target = publication['preconditions']['target']
    snapshot = publication['preconditions']['snapshot']
    state = await tasks.rows(kernel, harness)
    [workspace] = state['workspaces']
    [verification] = [op for op in operations if op['tool'] == 'verify_task']
    [execution] = [op for op in operations if op['tool'] == 'run_code']
    assert verification['status'] == execution['status'] == 'succeeded'
    assert execution['preconditions']['scope_operation'] == original['execution_scope_operation']
    assert snapshot['task_id'] == task_id and snapshot['owner_subject_id'] == 'u1'
    assert snapshot['files_revision'] == workspace['files_revision'] == verification['preconditions']['files_revision']
    assert snapshot['result'] == 'passed'
    assert {item['path']: item['file_id'] for item in snapshot['files']} == workspace['manifest']
    provision = kernel.composer._pr.source.read()
    assert publication['preconditions']['provision'] == provision.binding
    assert provision.actor_id == 42 and provision.repository_id == 17
    assert target['repository'] == 'owner/project' and target['head'] == remote['pr']['head']['sha']
    assert len([request for request in requests if request.method == 'POST' and request.url.path.endswith('/pulls')]) == 1
    assert len([op for op in operations if op['tool'] == 'ws_write']) == 1
    [current] = (await tasks.rows(kernel, harness))['tasks']
    await kernel.runtime._task_starts.control(harness.principal, task_id, current['revision'], 'verifying', 'review')
    [current] = (await tasks.rows(kernel, harness))['tasks']
    completed = await kernel.runtime._task_starts.complete(harness.principal, task_id, current['revision'])
    assert completed['passed'] == completed['total'] == 1
    await scanner.scan_once()
    assert await kernel.runtime.claim('no-repeat', 1) == []
    proof = {'automatic_resumes': len(resumes), 'pr_effects': 1, 'worker_killed': True,
        'worker_launcher_pid': pid, 'worker_identity': before['lease_owner'], 'worker_exit': exit_code,
        'task_state': completed['state'], 'task_id': task_id, 'run_id': run_id,
        'pr_operation': publication['op_id'], 'head': target['head'], 'source': str(Path(__file__).resolve())}
    (directory / 'first-work-proof.json').write_text(json.dumps(proof, indent=2), encoding='utf-8')
    print(json.dumps(proof, sort_keys=True))
    return proof

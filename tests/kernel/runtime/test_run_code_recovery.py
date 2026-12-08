"""04.56 native process death and scanner readback; no bridge replay permission."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest
import httpx
from sqlalchemy import select, update

from agentogami.capabilities.exec.journal import journal, _observation
from agentogami.capabilities.exec.rpc import rpc
from agentogami.hosts.task_schema import files
from agentogami.contracts import Conflict, ConflictKind, GuardViolation, RunFence
from agentogami.kernel.state import tables
from test_task_execution_scope import IMAGE


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('checkpoint,order', [('request', None),
    ('child-effect', 'child-first'), ('child-effect', 'parent-first'),
    ('result', None), ('outer-finish', None)])
def test_run_code_native_crash_preserves_acknowledged_effects_and_never_replays(runtime_db, monkeypatch, tmp_path, checkpoint, order):
    worker = Path(__file__).with_name('run_code_worker.py')
    payload = {'schema': runtime_db.schema.name, 'url': runtime_db.schema.url.render_as_string(hide_password=False),
        'staging': str(tmp_path), 'checkpoint': checkpoint, 'order': order}
    crashed = subprocess.run([sys.executable, '-B', str(worker)], input=json.dumps(payload),
        text=True, capture_output=True, timeout=90,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert crashed.returncode == 86, crashed.stderr[-4000:]
    evidence = json.loads(crashed.stdout)
    assert Path(evidence['origin']).resolve().is_relative_to(worker.parents[3]/'agentogami')
    client, run_id, parent = evidence['client_id'], evidence['run_id'], evidence['parent_op_id']
    async def rows(engine):
        async with engine.connect() as conn:
            async def scoped(table):
                return list((await conn.execute(select(table).where(table.c.client_id == client))).mappings())
            return await scoped(journal), await scoped(rpc), await scoped(files)
    owned, requests, before = runtime_db.run(rows)
    [intent] = owned
    try:
        [request] = requests
        assert request['state'] == ('started' if checkpoint in {'request', 'child-effect'} else 'completed')
        report = [row for row in before if row['path'] == 'report.txt']
        assert len(report) == (0 if checkpoint == 'request' else 1)
        operations = runtime_db.rows('operations', 'run_id=:r', {'r': run_id})
        child = [row for row in operations if row['tool'] == 'ws_write']
        assert [row['status'] for row in child] == ([] if checkpoint == 'request' else
            ['admitted' if checkpoint == 'child-effect' else 'succeeded'])
        assert next(row for row in operations if row['op_id'] == parent)['status'] == 'admitted'
        assert intent['state'] == ('finished' if checkpoint == 'outer-finish' else 'begun')
        if order:
            assert (child[0]['op_id'] < parent) == (order == 'child-first')
        reservations = runtime_db.rows('reservations', 'run_id=:r', {'r': run_id})
        attempts = [event for event in runtime_db.events(run_id) if event['type'] == 'operation.attempt']
        messages = runtime_db.rows('messages', 'run_id=:r ORDER BY idx', {'r': run_id})
        from test_run_code import code_rig
        rig, authority, _ = code_rig(runtime_db, monkeypatch, tmp_path, start=False, priced_writes=True)
        rig.client_id = client
        rig.scopes |= {'operator'}
        rig.clock.now = datetime.now(timezone.utc)+timedelta(minutes=2)

        async def recover(engine):
            from agentogami.hosts.scanner import Scanner
            from agentogami.hosts.wiring import _task_execution_recovery
            from agentogami.hosts.task_sandbox import TaskSandboxHost
            from agentogami.contracts import ExecLimits
            from agentogami.kernel.dispatch.reconciliation import OperationRecovery
            from agentogami.kernel.policy import scope_of
            from agentogami.kernel.state.repositories import OperationRepository
            host = TaskSandboxHost(image_digest=IMAGE, image='python@'+IMAGE, staging_root=tmp_path,
                limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
                    wall_time_s=30.0, output_bytes=60000), scratch_quota_bytes=6*1024*1024,
                manifest_limit_bytes=65536, sandbox_python='python')
            async with httpx.AsyncClient(transport=rig.census) as client_http:
                runtime = await rig.wired(engine, client_http)
                await runtime.recover(run_id)
                service = OperationRecovery(runtime._units, client, authority=authority,
                    bind=runtime._assembler.recovery_binding, fence=runtime._fence_recovered,
                    deps=runtime._recovery_deps, budget=runtime._budget, spec_ref=runtime._spec_ref,
                    clock=rig.clock, _execution_recovery=_task_execution_recovery(
                        runtime._units, runtime._fence_recovered, rig.clock, host))
                expected = tuple(sorted([parent] + ([child[0]['op_id']] if checkpoint == 'child-effect' else [])))
                if checkpoint == 'outer-finish':
                    expected = ()
                if order == 'child-first':
                    # Tampering is confined to rolled-back savepoints. None of
                    # these rows may authenticate a child, even with a correct
                    # tool name or a self-consistent replacement request hash.
                    child_id = child[0]['op_id']
                    changed_args = {**request['args'], 'content': 'substituted'}
                    from agentogami.capabilities.exec.rpc import request_hash
                    attacks = [
                        (rpc, {'parent_op_id': child_id}), (rpc, {'generation': request['generation']+1}),
                        (rpc, {'run_id': 'other-run'}), (rpc, {'tool_call_id': 'rpc-'+'0'*64}),
                        (rpc, {'tool': 'ws_edit'}), (rpc, {'request_hash': '0'*64}),
                        (rpc, {'args': changed_args, 'request_hash': request_hash('ws_write', changed_args)}),
                        (tables.operations, {'digest': '0'*64}),
                        (tables.operations, {'tool_version': 'other'}),
                    ]
                    for table, values in attacks:
                        async with runtime._units(scope_of(rig.principal())) as uow:
                            run = await uow.runs.get(run_id)
                            await runtime._fence_recovered(uow, RunFence(run_id=run_id, generation=run.generation))
                            nested = await uow.session.begin_nested()
                            selector = (table.c.tool_call_id == request['tool_call_id'] if table is rpc
                                else table.c.op_id == child_id)
                            await uow.session.execute(update(table).where(table.c.run_id == run_id, selector).values(**values))
                            current = await OperationRepository(uow.session, uow.scope).get(child_id)
                            try:
                                authenticated = await service._execution_recovery.interrupted_child(uow, run, current)
                            except GuardViolation:
                                authenticated = False
                            assert authenticated is False, values
                            await nested.rollback()
                assert await service.reconcile_admitted(run_id) == expected
                assert await service.reconcile_admitted(run_id) == expected
                scanner = Scanner(runtime, reconcile=service.reconcile_admitted)
                await scanner.scan_once()
                await scanner.scan_once()
                inspected = await runtime.inspect(run_id, rig.principal())
                assert all(op.status.value != 'admitted' for op in inspected.operations)
                assert (await runtime.result(run_id, rig.principal())).unresolved_operations == expected
                if checkpoint == 'child-effect':
                    unknown = await service.list_unknown(rig.principal())
                    assert child[0]['op_id'] in {op.op_id for op in unknown}
                    assert next(op for op in inspected.operations if op.op_id == child[0]['op_id']).status.value == 'unknown'
                    assert next(op for op in inspected.operations if op.op_id == child[0]['op_id']).resource_key == child[0]['resource_key']
                    assert inspected.usage.held.amount >= 19
                    with pytest.raises(Conflict) as blocked:
                        await runtime.resume(run_id, rig.principal())
                    assert blocked.value.kind is ConflictKind.RESOLVE_FIRST
            assert rig.census.requests == []
        runtime_db.run(recover)
        after = runtime_db.run(rows)
        assert after == (owned, requests, before)
        parent_after = runtime_db.rows('operations', 'op_id=:p', {'p': parent})[0]
        assert parent_after['status'] == ('succeeded' if checkpoint == 'outer-finish' else 'unknown')
        assert len(runtime_db.rows('operations', 'run_id=:r', {'r': run_id})) == len(operations)
        assert runtime_db.rows('reservations', 'run_id=:r', {'r': run_id}) == reservations
        assert [event for event in runtime_db.events(run_id) if event['type'] == 'operation.attempt'] == attempts
        assert runtime_db.rows('messages', 'run_id=:r ORDER BY idx', {'r': run_id}) == messages
    finally:
        # Only this worker's attested sandbox is removed; no shared lifecycle.
        from agentogami.adapters.execution import _inspect_execution, _remove_container
        observed = _observation(intent)
        found = _inspect_execution('docker', intent['container_name'], observed, 'python@'+IMAGE)
        if found is not None:
            _remove_container('docker', found['id'])

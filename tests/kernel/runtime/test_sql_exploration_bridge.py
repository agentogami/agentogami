"""04.88 task-only model SQL through real CodeSession and native databases."""
import inspect
import json

import pytest

import test_sql_tool_bridge as bridge
from test_sql_tool_bridge import sql_database as _shared_sql_database, stdout, rpc_rows
from agentogami.hosts.sql_tools import SqlTools
from agentogami.testing.db import isolated_schema

_bridge_rig, _sql_run = bridge.bridge_rig, bridge.sql_run

pytestmark = [pytest.mark.postgres, pytest.mark.docker]


@pytest.fixture
def sql_database(pg_schema):
    
    # Grant only this business schema's tables; finish role teardown first.
    with isolated_schema(pg_schema.url) as schema:
        yield from _shared_sql_database.__wrapped__(schema)


def exploration_rig(db, monkeypatch, tmp_path, case, **kwargs):
    assert 'exploration' in inspect.signature(SqlTools).parameters, 'host has no opt-in task SQL exploration'
    original = bridge.code_rig
    def configured(*args, **options):
        rig, authority, task = original(*args, **options)
        rig.allowed_tools |= {'sql_explore'}
        return rig, authority, task
    monkeypatch.setattr(bridge, 'code_rig', configured)
    def factory(**options):
        options['declarations'] = ()
        return SqlTools(**options, exploration=True)
    monkeypatch.setattr(bridge, 'SqlTools', factory)
    return _bridge_rig(db, monkeypatch, tmp_path, case, **kwargs)


def explore_run(rig, task, sql, parameters=None, *, ref='database', suffix=''):
    code = 'from agentogami_tools import call\nprint(call("sql_explore",ref=' + repr(ref)
    code += ',sql=' + repr(sql) + ',parameters=' + repr(parameters or {}) + '))\n' + suffix
    return _sql_run(rig, task, code)


def test_task_sql_exploration_native_without_named_registry(runtime_db, sql_database, monkeypatch, tmp_path):
    rig, _, task, _ = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    schema = sql_database.binding.destination.schema
    run = explore_run(rig, task, f'SELECT total FROM {schema}.orders WHERE total > %(floor)s ORDER BY total', {'floor': 0})
    output = stdout(runtime_db, run, rig.code_errors)
    assert "'total': 10" in output and "'total': 900" in output, output
    assert "'untrusted': True" in output
    assert len(rig.sql_reads) == 1
    [request] = rpc_rows(runtime_db, run)
    assert request['tool'] == 'sql_explore' and request['state'] == 'completed'
    assert set(request['args']) == {'ref', 'sql', 'parameters'}
    evidence = json.dumps([rig.census.bodies(), rig.messages(run), runtime_db.events(run), request], default=str)
    for value in json.loads(sql_database.credential.reveal()).values():
        assert value not in evidence


@pytest.mark.parametrize('change', ['none', 'revision', 'missing_evidence', 'result'])
def test_task_sql_exploration_replay_requires_original_binding_and_result(runtime_db, sql_database, monkeypatch, tmp_path, change):
    from dataclasses import asdict
    from types import SimpleNamespace
    from agentogami.hosts.run_code import CodeSession
    rig, _, task, services = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    original, seen = CodeSession.request, []
    async def replay(self, raw):
        result = await original(self, raw)
        seen.append(result)
        if len(seen) == 1:
            assert result['ok'], result
            if change == 'revision':
                await services[-1].put(rig.principal(), 'database', SimpleNamespace(
                    value=sql_database.credential.reveal(), kind='postgresql',
                    destination=asdict(sql_database.binding.destination), expected_revision=0))
            elif change == 'missing_evidence':
                getattr(self.kernel._sql_tools, '_exploration_calls', {}).clear()
            elif change == 'result':
                import hashlib
                from sqlalchemy import update
                from agentogami.capabilities.exec.rpc import rpc
                from agentogami.kernel.dispatch.prepare import canonical_json
                forged = {**result, 'rows': [{'value': 666}]}
                async with self.outputs.units(self.records.scope) as uow:
                    await uow.session.execute(update(rpc).where(rpc.c.parent_op_id == self.records.parent).values(
                        result=forged, result_hash=hashlib.sha256(canonical_json(forged).encode()).hexdigest()))
        return result
    monkeypatch.setattr(CodeSession, 'request', replay)
    run = explore_run(rig, task, 'SELECT 7 AS value', suffix=
        'import agentogami_tools as t\nt._seq=0\nprint(t.call("sql_explore",ref="database",sql="SELECT 7 AS value",parameters={}))')
    assert len(rig.sql_reads) == 1 and len(seen) == 2, (seen, rig.code_errors)
    assert list(seen[0]['rows']) == [{'value': 7}]
    if change == 'none':
        assert json.loads(json.dumps(seen[1])) == json.loads(json.dumps(seen[0]))
    else:
        assert seen[1] == {'error': 'rows_not_approved'}, 'fresh metadata must not sanction cached rows'
    assert stdout(runtime_db, run, rig.code_errors)


def test_task_sql_exploration_rechecks_authority_before_delivering_rows(runtime_db, sql_database, monkeypatch, tmp_path):
    from agentogami.adapters.sql import PostgresDriver
    authority_holder = []
    class RevokeAfterNativeRead:
        async def read(self, *args, **kwargs):
            result = await PostgresDriver(dev=True).read(*args, **kwargs)
            authority_holder[0].scopes = authority_holder[1] - {'tools.read'}
            return result
    rig, authority, task, _ = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database,
        driver=RevokeAfterNativeRead())
    authority_holder[:] = [authority, rig.scopes]
    run = explore_run(rig, task, 'SELECT 7 AS value')
    output = stdout(runtime_db, run, rig.code_errors)
    assert len(rig.sql_reads) == 1
    assert "'value': 7" not in output, 'revocation during native I/O must prevent row delivery'


def test_task_sql_exploration_changed_destination_never_becomes_sandbox_egress(runtime_db, sql_database, monkeypatch, tmp_path):
    from dataclasses import asdict, replace
    from types import SimpleNamespace
    from agentogami.hosts.task_sandbox import _TaskSandboxRoute
    rig, _, task, services = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    async def change(engine):
        destination = replace(sql_database.binding.destination, port=54321)
        await services[-1].put(rig.principal(), 'database', SimpleNamespace(value=sql_database.credential.reveal(),
            kind='postgresql', destination=asdict(destination), expected_revision=0))
    # Rebuild the service on this loop; fixture services from save are disposed.
    async def change_on_host(engine):
        import httpx
        async with httpx.AsyncClient(transport=rig.census) as client:
            await rig.wired(engine, client)
            await change(engine)
    runtime_db.run(change_on_host)
    launched, original = [], _TaskSandboxRoute.run
    async def observe(self, *args):
        launched.append(True)
        return await original(self, *args)
    monkeypatch.setattr(_TaskSandboxRoute, 'run', observe)
    run = explore_run(rig, task, 'SELECT 7 AS value')
    assert not launched, 'changed SQL metadata cannot expose the old database endpoint to sandbox egress'
    assert runtime_db.events(run)
    assert rig.sql_reads == []


@pytest.mark.parametrize('attack', ['missing_ref', 'missing_destination', 'foreign_owner', 'foreign_tenant',
    'foreign_client', 'cleared', 'expired', 'staff', 'credential_authority', 'task_tool', 'ref_swap'])
def test_rows_need_approved_task_scope(runtime_db, sql_database, monkeypatch, tmp_path, attack):
    from datetime import datetime, timedelta
    from sqlalchemy import update
    from agentogami.hosts.credential_schema import sealed
    from agentogami.hosts.task_schema import tasks
    from test_task_mutations import mutate
    def proposal(scope):
        if attack == 'missing_ref':
            scope['credential_refs'] = []
        elif attack == 'missing_destination':
            scope['egress_hosts'] = []
        elif attack == 'expired':
            scope['expires_at'] = (datetime.fromisoformat(scope['expires_at']) - timedelta(minutes=59)).isoformat()
    rig, authority, task, services = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database, proposal=proposal)
    if attack.startswith('foreign_') or attack == 'task_tool':
        # Use the same scoped UOW as the production credential host.
        async def alter(engine):
            import httpx
            from agentogami.kernel.policy import scope_of
            async with httpx.AsyncClient(transport=rig.census) as client:
                await rig.wired(engine, client)
                async with services[-1]._kernel.host.units(scope_of(rig.principal())) as uow:
                    if attack == 'task_tool':
                        scope = {**task['scope_snapshot'], 'allowed_tools': [
                            name for name in task['scope_snapshot']['allowed_tools'] if name != 'sql_explore']}
                        await uow.session.execute(update(tasks).where(tasks.c.task_id == task['task_id']).values(scope_snapshot=scope))
                    else:
                        field = {'foreign_owner': 'owner_subject_id', 'foreign_tenant': 'tenant_id', 'foreign_client': 'client_id'}[attack]
                        await uow.session.execute(update(sealed).where(sealed.c.ref == 'database',
                            sealed.c.client_id == rig.client_id).values(**{field: 'foreign'}))
        runtime_db.run(alter)
    elif attack == 'cleared':
        mutate(rig, 'revise_task', lambda run: {'task': task['task_id'], 'expected_revision': task['revision'],
            'clear_execution_scope': True, 'reason': 'Scope ended',
            'source_message': {'run_id': run, 'idx': 0, 'part': 0}})
    elif attack == 'expired':
        rig.clock.now += timedelta(minutes=2)
    elif attack == 'staff':
        authority.staff = False
    elif attack == 'credential_authority':
        authority.scopes = rig.scopes - {'credentials.write'}
    run = explore_run(rig, task, 'SELECT 7 AS value', ref='swapped' if attack == 'ref_swap' else 'database')
    if rig.result(run).status.value == 'waiting_approval':
        bridge.task_decide(rig, authority, run)
        bridge.resume(rig, run)
    assert rig.sql_reads == [], 'unapproved or foreign task/ref reached SQL'
    assert runtime_db.events(run)
    evidence = json.dumps([rig.messages(run), runtime_db.events(run), rpc_rows(runtime_db, run)], default=str)
    assert '"value": 7' not in evidence


def test_task_sql_exploration_copied_context_cannot_read(runtime_db, sql_database, monkeypatch, tmp_path):
    import asyncio
    from agentogami.hosts.sql_tools import _BoundSqlTools
    rig, _, task, _ = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    original, scope, attacks = _BoundSqlTools.explore, _BoundSqlTools._scope, []
    async def copied(self, action, declaration):
        attacks.append((await asyncio.create_task(original(self, action, declaration))).ok)
        return await original(self, action, declaration)
    async def copied_io(self, uow, *args, **kwargs):
        if kwargs.get('_owned_task') is asyncio.current_task():
            from agentogami.contracts import GuardViolation
            with pytest.raises(GuardViolation):
                await asyncio.create_task(scope(self, uow, *args, **kwargs))
            attacks.append(False)
        return await scope(self, uow, *args, **kwargs)
    monkeypatch.setattr(_BoundSqlTools, 'explore', copied)
    monkeypatch.setattr(_BoundSqlTools, '_scope', copied_io)
    run = explore_run(rig, task, 'SELECT 7 AS value')
    assert len(attacks) >= 4 and not any(attacks)
    assert len(rig.sql_reads) == 1 and "'value': 7" in stdout(runtime_db, run, rig.code_errors)


@pytest.mark.parametrize('change', ['revision', 'destination'])
def test_task_sql_exploration_wait_rotation_refuses_old_binding(runtime_db, sql_database, monkeypatch, tmp_path, change):
    from dataclasses import asdict, replace
    from types import SimpleNamespace
    from agentogami.hosts.run_code import CodeSession
    rig, _, task, services = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    original, rotated = CodeSession.request, []
    async def on_request(self, raw):
        async def rotate():
            rig.key_hook = None
            destination = sql_database.binding.destination
            if change == 'destination':
                destination = replace(destination, schema='changed')
            await services[-1].put(rig.principal(), 'database', SimpleNamespace(value=sql_database.credential.reveal(),
                kind='postgresql', destination=asdict(destination), expected_revision=0))
            rotated.append(True)
        rig.key_hook = rotate
        return await original(self, raw)
    monkeypatch.setattr(CodeSession, 'request', on_request)
    run = explore_run(rig, task, 'SELECT 7 AS value')
    assert rotated == [True] and rig.sql_reads == []
    assert "'value': 7" not in stdout(runtime_db, run, rig.code_errors)


def test_task_sql_exploration_deadline_drains_owned_key_wait(runtime_db, sql_database, monkeypatch, tmp_path):
    import asyncio
    from agentogami.adapters.sql import SqlHelper
    from agentogami.hosts.run_code import CodeSession
    rig, _, task, _ = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    deadline, request, state = SqlHelper._deadline, CodeSession.request, []
    async def short(self, operation, timeout_ms):
        assert timeout_ms == 30_000
        return await deadline(self, operation, 1000)
    async def on_request(self, raw):
        async def key_wait():
            state.append('waiting')
            try:
                await asyncio.Event().wait()
            finally:
                state.append('drained')
        rig.key_hook = key_wait
        result = await request(self, raw)
        assert state == ['waiting', 'drained'], 'deadline returned before its owned key task ended'
        return result
    monkeypatch.setattr(SqlHelper, '_deadline', short)
    monkeypatch.setattr(CodeSession, 'request', on_request)
    run = explore_run(rig, task, 'SELECT 7 AS value')
    assert 'query_cancelled' in stdout(runtime_db, run, rig.code_errors) and not rig.sql_reads


def test_task_sql_exploration_credential_lock_wait_rechecks_staff(runtime_db, sql_database, monkeypatch, tmp_path):
    # Reuse the existing actual pg_locks barrier and its zero-native-I/O attack.
    monkeypatch.setattr(bridge, 'bridge_rig', exploration_rig)
    monkeypatch.setattr(bridge, 'sql_run', lambda rig, task: explore_run(rig, task, 'SELECT 7 AS value'))
    bridge.test_sql_bridge_rechecks_staff_after_credential_wait_before_any_send(
        runtime_db, sql_database, monkeypatch, tmp_path, 'credential_row_lock')


@pytest.mark.parametrize('host,alias,other', [('db.test', 'DB.TEST.:5432', 'db.test.:443'),
    ('2001:db8::1', '[2001:0db8:0:0:0:0:0:1]:5432', '[2001:db8::1]:443')])
def test_task_sql_exploration_classifies_owned_endpoints(runtime_db, sql_database, monkeypatch, tmp_path, host, alias, other):
    import base64
    from dataclasses import asdict
    from types import SimpleNamespace
    from agentogami.adapters.sql import SqlDestination, SqlSshRoute
    from agentogami.contracts import GuardViolation, SecretRef
    from agentogami.kernel.policy import scope_of
    rig, _, _, services = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    key = 'ssh-ed25519 ' + base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + b'x' * 32).decode()
    route = SqlSshRoute(SecretRef(secret='bastion'), '0', 'bastion.test', 22, key, '10.1.2.3')
    hosts = [alias, 'BASTION.TEST.:22', other, 'bastion.test:443', 'other.test:443']
    async def scenario(engine):
        import httpx
        async with httpx.AsyncClient(transport=rig.census) as client:
            await rig.wired(engine, client)
            service = services[-1]
            await service.put(rig.principal(), 'bastion', SimpleNamespace(value='synthetic-key', kind='ssh', destination=None, expected_revision=None))
            metadata = {**asdict(SqlDestination(host, 5432, 'db', 'data')),
                'ssh': {**asdict(route), 'credential': 'bastion'}}
            await service.put(rig.principal(), 'database', SimpleNamespace(value=sql_database.credential.reveal(),
                kind='postgresql', destination=metadata, expected_revision=0))
            bound = SqlTools(credentials=service, exploration=True).bind(object(), fence=None)
            scope = SimpleNamespace(credential_refs=['database', 'bastion'], egress_hosts=hosts)
            run = SimpleNamespace(principal=rig.principal())
            async with service._kernel.host.units(scope_of(rig.principal())) as uow:
                assert await bound.sandbox_hosts(uow, run, scope, hosts) == [other, 'bastion.test:443', 'other.test:443']
                for refs in (['bastion'], ['unknown']):
                    with pytest.raises(GuardViolation):
                        await bound.sandbox_hosts(uow, run, SimpleNamespace(credential_refs=refs, egress_hosts=hosts), hosts)
            await service.put(rig.principal(), 'bastion', SimpleNamespace(value='rotated-key', kind='ssh', destination=None, expected_revision=0))
            async with service._kernel.host.units(scope_of(rig.principal())) as uow:
                with pytest.raises(GuardViolation):
                    await bound.sandbox_hosts(uow, run, scope, hosts)
    runtime_db.run(scenario)


def test_task_sql_exploration_crash_after_nested_write_never_resends(runtime_db, sql_database, monkeypatch, tmp_path):
    from agentogami.capabilities.exec.rpc import CodeRequests
    from test_task_mutations import capability_rows
    rig, authority, task, _ = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    finish, results = CodeRequests.finish, []
    async def lose(self, row, result):
        if row['tool'] == 'sql_explore':
            results.append(result)
            raise RuntimeError('simulated worker loss before SQL RPC completion')
        return await finish(self, row, result)
    monkeypatch.setattr(CodeRequests, 'finish', lose)
    code = "from agentogami_tools import call\ncall('ws_write',task=" + repr(task['task_id'])
    code += ",path='kept.txt',content='completed workspace effect',base_hash=None)\n"
    code += "call('sql_explore',ref='database',sql='SELECT 7 AS value',parameters={})"
    run = _sql_run(rig, task, code)
    assert len(results) == 1 and results[0]['ok'] and len(rig.sql_reads) == 1
    operations = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert {row['tool']: row['status'] for row in operations} == {'run_code': 'unknown', 'ws_write': 'succeeded'}
    requests = rpc_rows(runtime_db, run)
    assert {row['tool']: row['state'] for row in requests} == {'ws_write': 'completed', 'sql_explore': 'started'}
    assert any(row['path'] == 'kept.txt' for row in capability_rows(rig, 'files'))
    [parent] = [row for row in operations if row['tool'] == 'run_code']
    before = (operations, requests, len(rig.census.requests))
    async def reconcile(engine):
        import httpx
        from agentogami.kernel.dispatch.reconciliation import OperationRecovery
        from agentogami.hosts.wiring import _task_execution_recovery
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            host = runtime._assembler._execution.backend.host
            recovery = OperationRecovery(runtime._units, rig.client_id, authority=authority,
                bind=runtime._assembler.recovery_binding, fence=runtime._fence_recovered,
                deps=runtime._recovery_deps, budget=runtime._budget, spec_ref=runtime._spec_ref, clock=rig.clock,
                _execution_recovery=_task_execution_recovery(runtime._units, runtime._fence_recovered, rig.clock, host))
            assert await recovery.reconcile_admitted(run) == (parent['op_id'],)
    runtime_db.run(reconcile)
    assert (runtime_db.rows('operations', 'run_id=:r', {'r': run}), rpc_rows(runtime_db, run), len(rig.census.requests)) == before
    assert len(rig.sql_reads) == 1


@pytest.mark.parametrize('change', ['expiry', 'tools_read'])
def test_task_sql_exploration_replay_final_receipt_wait_rechecks_authority(runtime_db, sql_database, monkeypatch, tmp_path, change):
    from datetime import timedelta
    from sqlalchemy.ext.asyncio import AsyncSession
    from agentogami.capabilities.exec.rpc import rpc
    from agentogami.hosts.run_code import CodeSession
    from agentogami.hosts.sql_tools import _BoundSqlTools
    rig, authority, task, _ = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    replay, execute, request = _BoundSqlTools.replay, AsyncSession.execute, CodeSession.request
    inside, changed, seen = [None], [], []
    async def in_replay(self, *args):
        inside[0] = self
        try:
            return await replay(self, *args)
        finally:
            inside[0] = None
    async def after_receipt(self, statement, *args, **kwargs):
        result = await execute(self, statement, *args, **kwargs)
        if inside[0] and not changed and hasattr(statement, 'get_final_froms') and rpc in statement.get_final_froms():
            if change == 'expiry':
                # Advance the injected task-authority clock only: keep the
                # unrelated worker lease and real sandbox deadline valid.
                inside[0].execution.clock = lambda: rig.deadline + timedelta(seconds=1)
            else:
                authority.scopes = rig.scopes - {'tools.read'}
            changed.append(True)
        return result
    async def observe(self, raw):
        result = await request(self, raw)
        seen.append(result)
        return result
    monkeypatch.setattr(_BoundSqlTools, 'replay', in_replay)
    monkeypatch.setattr(AsyncSession, 'execute', after_receipt)
    monkeypatch.setattr(CodeSession, 'request', observe)
    from agentogami.contracts import GuardViolation
    try:
        explore_run(rig, task, 'SELECT 7 AS value', suffix=
            'import agentogami_tools as t\nt._seq=0\nprint(t.call("sql_explore",ref="database",sql="SELECT 7 AS value",parameters={}))')
    except GuardViolation:
        # Expiry may also prevent the parent output commit; the observed RPC
        # response itself must already refuse the cached database rows.
        assert change == 'expiry'
    assert changed == [True] and len(seen) == 2 and len(rig.sql_reads) == 1
    assert seen[0]['ok'] and seen[1] == {'error': 'rows_not_approved'}, 'receipt lookup reused authority from before its await'


@pytest.mark.parametrize('change', ['policy_revocation', 'authority_expiry'])
def test_task_sql_exploration_replay_final_policy_await_uses_current_requester(runtime_db, sql_database, monkeypatch, tmp_path, change):
    from datetime import timedelta
    from sqlalchemy.ext.asyncio import AsyncSession
    from agentogami.capabilities.exec.rpc import rpc
    from agentogami.hosts.run_code import CodeSession
    import agentogami.hosts.sql_tools as sql
    rig, authority, task, _ = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    replay, execute, request = sql._BoundSqlTools.replay, AsyncSession.execute, CodeSession.request
    revision, requester = sql.current_revision, sql.current_requester
    inside, tail, changed, seen = [None], [], [], []
    # After the receipt lookup: _scope's policy read, the shared task/source entry's (04.96), then the final one.
    final_policy_tail = ['receipt', 'policy', 'policy', 'policy']

    async def in_replay(self, *args):
        inside[0] = self
        try:
            return await replay(self, *args)
        finally:
            inside[0] = None

    async def after_receipt(self, statement, *args, **kwargs):
        result = await execute(self, statement, *args, **kwargs)
        if inside[0] and hasattr(statement, 'get_final_froms') and rpc in statement.get_final_froms():
            tail.append('receipt')
        return result

    async def after_policy(uow):
        result = await revision(uow)
        if tail:
            tail.append('policy')
            if tail == final_policy_tail and change == 'policy_revocation':
                # A dynamic CurrentAuthority is independent of the locked DB
                # rows. Revoke at the final policy await, after the old lookup.
                authority.scopes = rig.scopes - {'tools.read'}
                changed.append(True)
        return result

    async def after_authority(*args):
        result = await requester(*args)
        if tail == final_policy_tail and change == 'authority_expiry':
            # The final authority lookup can itself suspend past task expiry.
            inside[0].execution.clock = lambda: rig.deadline + timedelta(seconds=1)
            changed.append(True)
        return result

    async def observe(self, raw):
        result = await request(self, raw)
        seen.append(result)
        return result

    monkeypatch.setattr(sql._BoundSqlTools, 'replay', in_replay)
    monkeypatch.setattr(AsyncSession, 'execute', after_receipt)
    monkeypatch.setattr(sql, 'current_revision', after_policy)
    monkeypatch.setattr(sql, 'current_requester', after_authority)
    monkeypatch.setattr(CodeSession, 'request', observe)
    from agentogami.contracts import GuardViolation
    try:
        explore_run(rig, task, 'SELECT 7 AS value', suffix=
            'import agentogami_tools as t\nt._seq=0\nprint(t.call("sql_explore",ref="database",sql="SELECT 7 AS value",parameters={}))')
    except GuardViolation:
        assert change == 'authority_expiry'
    assert changed == [True] and len(seen) == 2 and len(rig.sql_reads) == 1, (tail, changed, seen)
    assert seen[0]['ok'] and seen[1] == {'error': 'rows_not_approved'}, 'final policy await reused a stale requester'


def test_sql_named_replay_expiry_during_final_requester_lookup_withholds_rows(runtime_db, sql_database, monkeypatch, tmp_path):
    from datetime import timedelta
    from agentogami.hosts.run_code import CodeSession
    import agentogami.hosts.sql_tools as sql
    rig, _, task, _ = _bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    scope, requester, request = sql._BoundSqlTools._scope, sql.current_requester, CodeSession.request
    replay_checks, changed, seen = [], [], []

    async def in_scope(self, *args, **kwargs):
        if kwargs.get('replay'):
            replay_checks.append(self)
        return await scope(self, *args, **kwargs)

    async def after_authority(*args):
        result = await requester(*args)
        if len(replay_checks) == 2 and not changed:
            replay_checks[-1].execution.clock = lambda: rig.deadline + timedelta(seconds=1)
            changed.append(True)
        return result

    async def observe(self, raw):
        result = await request(self, raw)
        seen.append(result)
        return result

    monkeypatch.setattr(sql._BoundSqlTools, '_scope', in_scope)
    monkeypatch.setattr(sql, 'current_requester', after_authority)
    monkeypatch.setattr(CodeSession, 'request', observe)
    from agentogami.contracts import GuardViolation
    try:
        _sql_run(rig, task, 'from agentogami_tools import call\nprint(call("sql_orders",label=""))\n'
            'import agentogami_tools as t\nt._seq=0\nprint(t.call("sql_orders",label=""))')
    except GuardViolation:
        pass  # Expiry may also prevent committing the parent output.
    assert changed == [True] and len(seen) == 2 and len(rig.sql_reads) == 1
    assert seen[0]['ok'] and seen[1] == {'error': 'rows_not_approved'}, 'named replay released rows after task expiry'


def test_task_sql_exploration_top_level_read_cannot_borrow_task_authority(runtime_db, sql_database, monkeypatch, tmp_path):
    rig, _, _, _ = exploration_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    run = bridge.mutate(rig, 'sql_explore', {'ref': 'database', 'sql': 'SELECT 7 AS value', 'parameters': {}})
    assert not rig.sql_reads and not rpc_rows(runtime_db, run)
    assert 'rows_not_approved' in json.dumps(rig.messages(run), default=str)

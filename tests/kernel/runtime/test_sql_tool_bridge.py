"""Declared SQL READ through the actual sandbox and CodeSession dispatch."""
from dataclasses import asdict
import json
from types import SimpleNamespace
import sys
from pathlib import Path

import pytest
from psycopg import sql as pgsql

from agentogami.adapters.sql import NamedQuery
from agentogami.contracts import Secret, SecretRef
from agentogami.kernel.compose import Composer
from agentogami.kernel.compose.deploy import CredentialKeysSpec
from agentogami.hosts.sql_tools import SqlTools
from test_run_code import code_rig
from test_tasks import task_start, task_decide, task_rows
from test_dispatch_admission import resume
from test_task_mutations import mutate

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'adapters'))
from test_sql_connector import sql_database

pytestmark = [pytest.mark.postgres, pytest.mark.docker]
KEY_REF = SecretRef(secret='sql-bridge/sealing')
KEY = 'synthetic-sql-bridge-key'


def bridge_rig(db, monkeypatch, tmp_path, case, *, proposal=None, declarations=None, driver=None, ssh=None):
    from agentogami.hosts.credentials import CredentialService
    from agentogami.adapters.sql import PostgresDriver, SqlBinding
    rig, authority, _ = code_rig(db, monkeypatch, tmp_path, start=False)
    rig.scopes |= {'credentials.write', 'tools.read'}
    rig.allowed_tools |= {'sql_orders'}
    scope = rig.census._turns[0].calls[0].args['execution_scope']
    destination = case.binding.destination if hasattr(case, 'binding') else case.destination
    scope.update(credential_refs=['database'], egress_hosts=[f'{destination.host}:{destination.port}'])
    if ssh is not None:
        route, _ = ssh
        scope['credential_refs'].append(route.credential.secret)
        scope['egress_hosts'].append(f'{route.bastion_host}:{route.bastion_port}')
    if proposal is not None:
        proposal(scope)
    if destination.driver == 'postgresql':
        case.admin.execute(pgsql.SQL("UPDATE {}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'").format(
            pgsql.Identifier(destination.schema)))
    else:
        case.admin(f"UPDATE {destination.schema}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'")
    declaration = NamedQuery('sql_orders', f'SELECT tenant_id,total,label FROM {destination.schema}.orders '
        "WHERE (%(label)s = '' OR label = %(label)s) ORDER BY total", {'label': str}, True, 'tenant_id', 2, 2000)
    previous = Composer.__init__
    services = []
    rig.sql_reads = []
    rig.key_hook = None

    native = PostgresDriver(dev=True) if driver is None else driver
    class ObservedDriver:
        async def read(self, *args, **kwargs):
            rig.sql_reads.append(True)
            return await native.read(*args, **kwargs)

    def wired(self, **kwargs):
        previous(self, **kwargs)
        original = kwargs['secrets']
        class Keys:
            async def resolve(self, ref):
                value = Secret(KEY) if ref == KEY_REF else await original.resolve(ref)
                if ref == KEY_REF and rig.key_hook is not None:
                    await rig.key_hook()
                return value
        config = CredentialKeysSpec(active_key_id='v1', keys={'v1': KEY_REF})
        kernel = SimpleNamespace(host=SimpleNamespace(units=kwargs['units'], secrets=Keys(),
            settings=SimpleNamespace(client_id=rig.client_id)), client=SimpleNamespace(
            deploy=SimpleNamespace(credentials=config)), clock=rig.clock)
        service = CredentialService(kernel, authority)
        services.append(service)
        binding = SqlBinding(rig.client_id, 't1', 'u1', SecretRef(secret='database'), '0', destination,
            None if ssh is None else ssh[0])
        self._sql_tools = SqlTools(credentials=service,
            declarations=((binding, declaration),) if declarations is None else declarations(binding, declaration),
            _drivers={destination.driver: ObservedDriver()})

    monkeypatch.setattr(Composer, '__init__', wired)
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)

    async def save(engine):
        import httpx
        async with httpx.AsyncClient(transport=rig.census) as client:
            await rig.wired(engine, client)
            metadata = asdict(destination)
            if ssh is not None:
                route, value = ssh
                await services[-1].put(rig.principal(), route.credential.secret, SimpleNamespace(
                    value=value.reveal(), kind='ssh', destination=None, expected_revision=None))
                metadata['ssh'] = {**asdict(route), 'credential': route.credential.secret}
            await services[-1].put(rig.principal(), 'database', SimpleNamespace(value=case.credential.reveal(),
                kind=destination.driver, destination=metadata, expected_revision=None))
    db.run(save)
    return rig, authority, task, services


def sql_run(rig, task, code=None):
    code = code or "from agentogami_tools import call\nprint(call('sql_orders',label=''))"
    return mutate(rig, 'run_code', {'task': task['task_id'], 'code': code})


def stdout(db, run, errors=()):
    operations = db.rows('operations', 'run_id=:r AND tool=\'run_code\'', {'r': run})
    assert operations, json.dumps([r['payload'] for r in db.rows('messages', 'run_id=:r', {'r': run})])
    [operation] = operations
    assert operation['status'] == 'succeeded', errors
    return operation['receipt']['destination']['stdout_excerpt']


def rpc_rows(db, run):
    from agentogami.capabilities.exec.rpc import rpc
    from sqlalchemy import select
    async def records(engine):
        async with engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(select(rpc).where(rpc.c.run_id == run))).mappings()]
    return db.run(records)


def test_db_credential_remains_in_trusted_sql_helper(runtime_db, sql_database, monkeypatch, tmp_path):
    rig, _, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    run = sql_run(rig, task)
    output = stdout(runtime_db, run)
    assert "'total': 10" in output and "'total': 20" in output, (output, rig.code_errors)
    assert '900' not in output and "'total': 30" not in output
    assert "'untrusted': True" in output and "'capped': True" in output
    [request] = rpc_rows(runtime_db, run)
    assert request['tool'] == 'sql_orders' and request['state'] == 'completed'
    assert request['args'] == {'label': ''}
    leaked = json.dumps([rig.census.bodies(), rig.messages(run), runtime_db.events(run), request], default=str)
    assert sql_database.credential.reveal() not in leaked and KEY not in leaked
    for value in json.loads(sql_database.credential.reveal()).values():
        assert value not in leaked


@pytest.mark.parametrize('revoke', ['none', 'task_tool', 'credential_scope'])
def test_sql_bridge_replay_rechecks_current_task_tool_ceiling(runtime_db, sql_database, monkeypatch, tmp_path, revoke):
    from agentogami.hosts.run_code import CodeSession
    from agentogami.hosts.task_schema import tasks
    from sqlalchemy import update
    rig, authority, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    invoke, seen = CodeSession.request, []
    async def change(self, raw):
        result = await invoke(self, raw)
        seen.append(result)
        if len(seen) == 1:
            assert '10' in json.dumps(result)
            if revoke == 'task_tool':
                async with self.outputs.units(self.records.scope) as uow:
                    scope = {**task['scope_snapshot'], 'allowed_tools': [
                        tool for tool in task['scope_snapshot']['allowed_tools'] if tool != 'sql_orders']}
                    await uow.session.execute(update(tasks).where(tasks.c.client_id == rig.client_id,
                        tasks.c.task_id == task['task_id']).values(scope_snapshot=scope))
            elif revoke == 'credential_scope':
                authority.scopes = rig.scopes - {'credentials.write'}
        return result
    monkeypatch.setattr(CodeSession, 'request', change)
    run = sql_run(rig, task, "import agentogami_tools as t\nt.call('sql_orders',label='')\n"
        "t._seq=0\nprint(t.call('sql_orders',label=''))")
    output = stdout(runtime_db, run)
    assert len(rig.sql_reads) == 1, 'valid replay must reuse its result without another database read'
    if revoke == 'none':
        assert "'total': 10" in output and len(seen) == 2
    else:
        assert "'total': 10" not in output and 'rows_not_approved' in output, output


@pytest.mark.parametrize('attack', ['missing_ref', 'missing_destination', 'client', 'tenant', 'owner',
    'ref', 'version', 'destination'])
def test_sql_bridge_scope_egress_and_secret_isolation(runtime_db, sql_database, monkeypatch, tmp_path, attack):
    from dataclasses import replace
    def proposal(scope):
        if attack == 'missing_ref':
            scope['credential_refs'] = []
        elif attack == 'missing_destination':
            scope['egress_hosts'] = []
    def declarations(binding, query):
        changes = {'client': {'client_id': 'other'}, 'tenant': {'tenant_id': 'other'},
            'owner': {'subject_id': 'other'}, 'ref': {'credential': SecretRef(secret='other')},
            'version': {'credential_version': '1'},
            'destination': {'destination': replace(binding.destination, port=binding.destination.port + 1)}}
        return ((replace(binding, **changes.get(attack, {})), query),)
    rig, _, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database,
        proposal=proposal, declarations=declarations)
    run = sql_run(rig, task)
    assert rig.sql_reads == [], 'substituted or unapproved binding reached a native database driver'
    evidence = json.dumps([rig.messages(run), runtime_db.events(run)], default=str)
    assert sql_database.credential.reveal() not in evidence and KEY not in evidence
    assert "'total': 10" not in evidence
    assert runtime_db.events(run), 'the refused attempt must retain its ordinary dispatch audit'


@pytest.mark.parametrize('arguments', ["label=1", "label='',__tenant_id='tenant-b'", "sql='SELECT 1'",
    "label='',credential='other'", "label='',destination='evil.test:5432'", "label=\"x' OR true; DROP TABLE orders; --\""])
def test_sql_bridge_accepts_only_typed_bound_query_parameters(runtime_db, sql_database, monkeypatch, tmp_path, arguments):
    rig, authority, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    run = sql_run(rig, task, "from agentogami_tools import call\nprint(call('sql_orders'," + arguments + '))')
    if arguments.startswith('label="x'):
        assert rig.result(run).status.value == 'waiting_approval'
        task_decide(rig, authority, run)
        resume(rig, run)
    output = stdout(runtime_db, run, rig.code_errors)
    if arguments.startswith('label="x'):
        assert len(rig.sql_reads) == 1 and "'rows': []" in output
    else:
        assert rig.sql_reads == [] and 'Invalid tool arguments' in output
    assert sql_database.admin.execute(pgsql.SQL('SELECT count(*) FROM {}.orders').format(
        pgsql.Identifier(sql_database.binding.destination.schema))).fetchone() == (4,)


@pytest.mark.parametrize('encoding', ['plaintext', 'url', 'base64', 'numeric'])
def test_sql_bridge_sanitizes_native_credential_rows_before_rpc(runtime_db, sql_database, monkeypatch, tmp_path, encoding):
    import base64
    from urllib.parse import quote
    case = sql_database
    schema = case.binding.destination.schema
    if encoding == 'numeric':
        password = '731923471'
        case.admin.execute(pgsql.SQL('ALTER ROLE {} PASSWORD {}').format(pgsql.Identifier(case.role), pgsql.Literal(password)))
        case.credential = Secret(json.dumps({'user': case.role, 'password': password}))
        case.admin.execute(pgsql.SQL('UPDATE {}.orders SET total=%s WHERE total=10').format(pgsql.Identifier(schema)),
            (int(password),))
    else:
        if encoding == 'base64':
            # Below the generic long-blob sanitizer threshold: only the exact
            # resolved-credential fingerprint can stop this disclosure.
            short = 'short-db8'
            case.admin.execute(pgsql.SQL('ALTER ROLE {} PASSWORD {}').format(pgsql.Identifier(case.role), pgsql.Literal(short)))
            case.credential = Secret(json.dumps({'user':case.role,'password':short}))
        password = json.loads(case.credential.reveal())['password']
        value = password if encoding == 'plaintext' else quote(quote(password, safe=''), safe='') if encoding == 'url' else base64.b64encode(password.encode()).decode()
        case.admin.execute(pgsql.SQL('UPDATE {}.orders SET label=%s WHERE total=10').format(pgsql.Identifier(schema)), (value,))
    rig, _, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, case)
    # Numeric secret must fall within the returned page, independently of order.
    if encoding == 'numeric':
        case.admin.execute(pgsql.SQL('UPDATE {}.orders SET total=999999999 WHERE total IN (20,30)').format(pgsql.Identifier(schema)))
    # Hash enumerated bytes: the existing workspace guard correctly refuses
    # raw publication of the sandbox's own RPC token, independently of DB custody.
    code = "import os,pathlib,hashlib\nfrom agentogami_tools import call\n"
    code += "print([hashlib.sha256(v.encode()).hexdigest() for v in os.environ.values()])\n"
    code += "print([hashlib.sha256(p.read_bytes()).hexdigest() for p in pathlib.Path('/workspace').rglob('*') if p.is_file()])\n"
    code += "print(call('sql_orders',label=''))"
    run = sql_run(rig, task, code)
    output = stdout(runtime_db, run, rig.code_errors)
    assert 'result_credential_refused' in output and password not in output
    import hashlib
    for value in (password, case.credential.reveal(), KEY):
        assert hashlib.sha256(value.encode()).hexdigest() not in output
    evidence = json.dumps([rig.census.bodies(),rig.messages(run),runtime_db.events(run),rpc_rows(runtime_db,run)],default=str)
    assert password not in evidence and KEY not in evidence
    assert base64.b64encode(password.encode()).decode() not in evidence
    assert base64.urlsafe_b64encode(password.encode()).decode().rstrip('=') not in evidence


def test_sql_bridge_revalidates_writable_role_before_native_rows(runtime_db, sql_database, monkeypatch, tmp_path):
    rig, _, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    sql_database.grant('UPDATE')
    run = sql_run(rig, task)
    output = stdout(runtime_db, run)
    assert 'credential_not_readonly' in output and "'total': 10" not in output


def test_sql_bridge_inherited_context_cannot_duplicate_native_read(runtime_db, sql_database, monkeypatch, tmp_path):
    import asyncio
    from agentogami.hosts.sql_tools import _BoundSqlTools
    rig, _, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    read, attacks = _BoundSqlTools.read, []
    async def copied_context(self, action, declaration):
        stolen = await asyncio.create_task(read(self, action, declaration))
        attacks.append(stolen.ok)
        return await read(self, action, declaration)
    monkeypatch.setattr(_BoundSqlTools, 'read', copied_context)
    run = sql_run(rig, task)
    assert attacks == [False], 'inherited action/context must not duplicate its original native receiver'
    assert len(rig.sql_reads) == 1
    assert "'total': 10" in stdout(runtime_db, run, rig.code_errors)


def test_sql_bridge_queued_policy_publisher_cannot_cycle_credential_custody(runtime_db, sql_database, monkeypatch, tmp_path):
    import asyncio
    from sqlalchemy import text
    from agentogami.hosts.sql_tools import _BoundSqlTools
    from agentogami.kernel.policy.revisions import lock_exclusive
    rig, _, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    original, publishers, publication, observed_queue = _BoundSqlTools._scope, [], [], []

    async def gated(self, uow, *args, **kwargs):
        result = await original(self, uow, *args, **kwargs)
        if publishers:
            assert not publishers[0].done(), 'policy custody ended before native I/O'
            return result
        started = asyncio.Event()
        publisher_pid = []
        async def publish():
            try:
                async with self.execution.units(uow.scope) as writer:
                    await writer.session.execute(text("SET LOCAL lock_timeout='3000ms'"))
                    publisher_pid.append((await writer.session.execute(text('SELECT pg_backend_pid()'))).scalar_one())
                    started.set()
                    await lock_exclusive(writer)
                    publication.append('committed')
            except Exception:
                publication.append('lock_timeout')
        publishers.append(asyncio.create_task(publish()))
        await asyncio.wait_for(started.wait(), 5)
        deadline = asyncio.get_running_loop().time() + 5
        while True:
            blocked = (await uow.session.execute(text('SELECT cardinality(pg_blocking_pids(:pid))>0'),
                {'pid': publisher_pid[0]})).scalar_one()
            if blocked:
                observed_queue.append(True)
                break
            assert asyncio.get_running_loop().time() < deadline, 'publisher did not queue behind custody'
            await asyncio.sleep(.01)
        return result

    monkeypatch.setattr(_BoundSqlTools, '_scope', gated)
    from agentogami.hosts.run_code import CodeSession
    invoke = CodeSession.request
    async def joined(self, raw):
        try:
            return await invoke(self, raw)
        finally:
            if publishers:
                await asyncio.gather(*publishers)
    monkeypatch.setattr(CodeSession, 'request', joined)
    run = sql_run(rig, task)
    assert observed_queue == [True]
    assert publication == ['committed'], 'queued publisher timed out behind nested policy custody'
    assert len(rig.sql_reads) == 1 and "'total': 10" in stdout(runtime_db, run, rig.code_errors)


@pytest.mark.parametrize('checkpoint', ['external_key', 'credential_row_lock'])
def test_sql_bridge_rechecks_staff_after_credential_wait_before_any_send(runtime_db, sql_database, monkeypatch, tmp_path, checkpoint):
    import asyncio
    from agentogami.hosts.run_code import CodeSession
    from agentogami.hosts import credential_rows
    from sqlalchemy import text
    rig, authority, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database)
    invoke, checkpoints, runs = CodeSession.request, [], []
    async def gated(self, raw):
        runs.append(self.ctx.deps.identity.run_id)
        entered, release = asyncio.Event(), asyncio.Event()
        async def key_wait():
            entered.set()
            await release.wait()
        async def lock_credential():
            async with self.outputs.units(self.records.scope) as uow:
                await credential_rows.owned(uow, 'database', rig.principal(), lock=True)
                entered.set()
                await release.wait()
        blocker = None
        if checkpoint == 'external_key':
            rig.key_hook = key_wait
        else:
            blocker = asyncio.create_task(lock_credential())
            await asyncio.wait_for(entered.wait(), 3)
        async def revoke_after_wait():
            if checkpoint == 'external_key':
                await asyncio.wait_for(entered.wait(), 10)
            else:
                async with self.outputs.units(self.records.scope) as uow:
                    schema = uow.session.bind.get_execution_options()['schema_translate_map']['cap_credentials']
                    deadline = asyncio.get_running_loop().time() + 10
                    while True:
                        blocked = (await uow.session.execute(text('SELECT EXISTS(SELECT 1 FROM pg_locks '
                            'WHERE relation=to_regclass(:table) AND cardinality(pg_blocking_pids(pid))>0)'),
                            {'table': schema + '.sealed'})).scalar_one()
                        if blocked:
                            break
                        assert asyncio.get_running_loop().time() < deadline, 'real credential row wait was not reached'
                        await asyncio.sleep(.01)
            checkpoints.append(checkpoint)
            authority.staff = False
            release.set()
        revoker = asyncio.create_task(revoke_after_wait())
        try:
            return await invoke(self, raw)
        finally:
            release.set()
            await revoker
            if blocker is not None:
                await blocker
    monkeypatch.setattr(CodeSession, 'request', gated)
    from agentogami.contracts import GuardViolation
    with pytest.raises(GuardViolation, match='execution approval is no longer current'):
        sql_run(rig, task)
    [run] = runs
    assert checkpoints == [checkpoint]
    assert rig.sql_reads == [], 'revoked staff scope crossed a credential wait and sent to SQL'
    assert '"total": 10' not in json.dumps(rig.messages(run), default=str)


def test_sql_bridge_native_deadline_returns_only_sanitized_failure(runtime_db, sql_database, monkeypatch, tmp_path):
    from dataclasses import replace
    def queries(binding, query):
        return ((binding, replace(query, sql="SELECT 't1' AS tenant_id, pg_catalog.pg_sleep(2) AS value",
            parameters={}, row_cap=1, timeout_ms=100)),)
    rig, _, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, sql_database, declarations=queries)
    run = sql_run(rig, task, "from agentogami_tools import call\nprint(call('sql_orders'))")
    assert 'query_cancelled' in stdout(runtime_db, run, rig.code_errors)
    assert len(rig.sql_reads) == 1


@pytest.mark.parametrize('change',['cleared','expired'])
def test_sql_bridge_exact_execute_approval_cannot_replace_current_row_scope(runtime_db, sql_database, monkeypatch, tmp_path, change):
    from datetime import datetime, timedelta
    def proposal(scope):
        if change == 'expired':
            expiry = datetime.fromisoformat(scope['expires_at']) - timedelta(minutes=59)
            scope['expires_at'] = expiry.isoformat()
    rig, authority, task, _ = bridge_rig(runtime_db,monkeypatch,tmp_path,sql_database,proposal=proposal)
    if change == 'cleared':
        mutate(rig,'revise_task',lambda run:{'task':task['task_id'],'expected_revision':task['revision'],
            'clear_execution_scope':True,'reason':'Scope ended','source_message':{'run_id':run,'idx':0,'part':0}})
    else:
        rig.clock.now += timedelta(minutes=2)
    run = sql_run(rig,task)
    assert rig.result(run).status.value == 'waiting_approval'
    task_decide(rig,authority,run)
    resume(rig,run)
    assert rig.sql_reads == [], 'an exact EXECUTE approval cannot grant SQL row scope'
    assert "'total': 10" not in stdout(runtime_db,run,rig.code_errors)


def test_sql_bridge_crash_reconciles_nested_effects(runtime_db, sql_database, monkeypatch, tmp_path):
    from agentogami.capabilities.exec.rpc import CodeRequests
    from test_task_mutations import capability_rows
    rig, authority, task, _ = bridge_rig(runtime_db,monkeypatch,tmp_path,sql_database)
    original, read = CodeRequests.finish, []
    async def crash_before_rpc_complete(self,row,result):
        if row['tool'] == 'sql_orders':
            read.append(result)
            raise RuntimeError('simulated loss before SQL RPC completion')
        return await original(self,row,result)
    monkeypatch.setattr(CodeRequests,'finish',crash_before_rpc_complete)
    code = "from agentogami_tools import call\ncall('ws_write',task=" + repr(task['task_id'])
    code += ",path='kept.txt',content='completed workspace effect',base_hash=None)\ncall('sql_orders',label='')"
    run = sql_run(rig,task,code)
    assert len(read) == 1 and len(rig.sql_reads) == 1
    operations = runtime_db.rows('operations','run_id=:r',{'r':run})
    assert {row['tool']:row['status'] for row in operations} == {'run_code':'unknown','ws_write':'succeeded'}
    requests = rpc_rows(runtime_db,run)
    assert {row['tool']:row['state'] for row in requests} == {'ws_write':'completed','sql_orders':'started'}
    assert any(row['path']=='kept.txt' for row in capability_rows(rig,'files'))
    [parent] = [row for row in operations if row['tool']=='run_code']
    assert parent['effect'] == 'execute'
    assert rig.result(run).unresolved_operations == (parent['op_id'],)
    before = (operations,requests,len(rig.census.requests))
    async def reconcile(engine):
        import httpx
        from agentogami.kernel.dispatch.reconciliation import OperationRecovery
        from agentogami.hosts.wiring import _task_execution_recovery
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine,client)
            host = runtime._assembler._execution.backend.host
            recovery = OperationRecovery(runtime._units,rig.client_id,authority=authority,
                bind=runtime._assembler.recovery_binding,fence=runtime._fence_recovered,
                deps=runtime._recovery_deps,budget=runtime._budget,spec_ref=runtime._spec_ref,clock=rig.clock,
                _execution_recovery=_task_execution_recovery(runtime._units,runtime._fence_recovered,rig.clock,host))
            assert await recovery.reconcile_admitted(run) == (parent['op_id'],)
    runtime_db.run(reconcile)
    assert (runtime_db.rows('operations','run_id=:r',{'r':run}),rpc_rows(runtime_db,run),len(rig.census.requests)) == before
    assert len(rig.sql_reads) == 1

"""Explicit D190 real-MySQL SQL bridge slice; own schema/user, stable TLS relay.

Selected by this exact path; requires the approved AGENTOGAMI_MYSQL_TEST_RESOURCE.
"""
import json
import sys
from pathlib import Path
import pytest

from agentogami.adapters.sql import MySQLDriver
from test_sql_tool_bridge import bridge_rig, sql_run, stdout
from mysql_server_acceptance import mysql_server
from test_sql_tool_bridge import sql_database
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'hosts'))
from ssh_server_acceptance import ssh_server


@pytest.mark.parametrize('backend', ['sql_database', 'mysql_server'])
def test_sql_bridge_paired_ssh_uses_only_owned_io_task_and_rechecks_replay(runtime_db, request, ssh_server, monkeypatch, tmp_path, backend):
    import asyncio
    from agentogami.adapters.sql import PostgresDriver
    from agentogami.hosts.sql_tools import _BoundSqlTools
    from agentogami.hosts.run_code import CodeSession
    case = request.getfixturevalue(backend)
    from dataclasses import replace
    destination = case.binding.destination if backend == 'sql_database' else replace(case.destination, port=case.resource['port'])
    tunnel, route, secret, destination = ssh_server.connection(destination)
    if backend == 'mysql_server':
        from types import SimpleNamespace
        # Reuse ssh_server_acceptance's real relay target. The direct fixture's
        # in-process socket redirect for port3306 cannot redirect OpenSSH.
        case = SimpleNamespace(destination=destination,
            credential=case.credential, admin=case.admin, resource=case.resource)
    else:
        case = replace(case, binding=replace(case.binding, destination=destination))
    driver = (PostgresDriver(dev=True, ssh_tunnel=tunnel) if backend == 'sql_database'
        else MySQLDriver(ca_file=case.resource['ca_file'], ssh_tunnel=tunnel))
    failures = []
    class Native:
        async def read(self, *args, **kwargs):
            try:
                return await driver.read(*args, **kwargs)
            except Exception as error:
                import traceback
                while error is not None:
                    failures.append((type(error).__name__, [(frame.name, frame.lineno)
                        for frame in traceback.extract_tb(error.__traceback__)]))
                    error = error.__context__
                raise
    rig, _, task, services = bridge_rig(runtime_db, monkeypatch, tmp_path, case,
        driver=Native(), ssh=(route, secret),
        declarations=lambda binding, query: ((binding, replace(query, timeout_ms=5000)),))
    read, scope, attacks = _BoundSqlTools.read, _BoundSqlTools._scope, []
    async def copied(self, action, declaration):
        attacks.append((await asyncio.create_task(read(self, action, declaration))).ok)
        return await read(self, action, declaration)
    async def copied_io(self, uow, *args, **kwargs):
        # The helper's legitimate child cannot lend its grant to another task.
        if kwargs.get('_owned_task') is asyncio.current_task():
            try:
                await asyncio.create_task(scope(self, uow, *args, **kwargs))
            except Exception:
                attacks.append(False)
            else:
                attacks.append(True)
        return await scope(self, uow, *args, **kwargs)
    monkeypatch.setattr(_BoundSqlTools, 'read', copied)
    monkeypatch.setattr(_BoundSqlTools, '_scope', copied_io)
    invoke, seen, runs = CodeSession.request, [], []
    async def rotate(self, raw):
        result = await invoke(self, raw)
        seen.append(result)
        if len(seen) == 1:
            runs.append(self.ctx.deps.identity.run_id)
            assert '10' in json.dumps(result), (result, rig.sql_reads, attacks)
            from types import SimpleNamespace
            await services[-1].put(rig.principal(), route.credential.secret, SimpleNamespace(
                value=secret.reveal(), kind='ssh', destination=None, expected_revision=0))
            # Same persisted request key: CodeSession's parent proof refuses
            # the changed companion before any cached SQL result can escape.
            from agentogami.contracts import GuardViolation
            with pytest.raises(GuardViolation, match='trusted SQL destination classification is unavailable'):
                await invoke(self, raw)
            seen.append({'refused_before_cached_result': True})
        return result
    monkeypatch.setattr(CodeSession, 'request', rotate)
    from agentogami.contracts import GuardViolation
    try:
        run = sql_run(rig, task)
    except GuardViolation as error:
        assert str(error) == 'trusted SQL destination classification is unavailable'
        [run] = runs
    if not seen or not seen[0].get('ok'):
        print('NATIVE_FAILURE_FRAMES', json.dumps(failures), flush=True)
    assert seen and seen[0].get('ok'), (seen, failures, attacks)
    assert len(rig.sql_reads) == 1 and len(seen) == 2, (seen, failures, attacks, rig.code_errors)
    assert [row['total'] for row in seen[0]['rows']] == [10, 20]
    assert seen[1] == {'refused_before_cached_result': True}
    assert len(attacks) >= 3 and not any(attacks), 'copied task duplicated the owned SQL execution'
    evidence = json.dumps([rig.messages(run), runtime_db.events(run), seen], default=str)
    for credential in (case.credential, secret):
        parts = json.loads(credential.reveal())
        # SSH's public login is root: metadata legitimately has root_run_id.
        # Match a serialized value, and keep raw/encoded secret-byte checks.
        assert json.dumps(parts['user']) not in evidence
        for name, value in parts.items():
            if name != 'user':
                assert value not in evidence and json.dumps(value) not in evidence


def test_sql_bridge_mysql_real_server_runs_only_declared_bound_capped_reads(runtime_db, mysql_server, monkeypatch, tmp_path):
    case = mysql_server
    rig, _, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, case,
        driver=MySQLDriver(ca_file=case.resource['ca_file']))
    code = "from agentogami_tools import call\nprint(call('sql_orders',label=''))\n"
    code += "print(call('sql_orders',label=\"x' OR TRUE --\"))\nprint(call('sql_orders',label=1))"
    run = sql_run(rig, task, code)
    output = stdout(runtime_db, run, rig.code_errors)
    assert "'total': 10" in output and "'total': 20" in output
    assert "'total': 30" not in output and '900' not in output
    assert "'untrusted': True" in output and "'capped': True" in output
    assert "'rows': []" in output and 'Invalid tool arguments' in output
    assert len(rig.sql_reads) == 2
    assert case.admin(f'SELECT COUNT(*) FROM {case.database}.orders') == '4'
    evidence = json.dumps([rig.census.bodies(),rig.messages(run),runtime_db.events(run)], default=str)
    for value in json.loads(case.credential.reveal()).values():
        assert value not in evidence


def test_sql_bridge_mysql_real_server_rechecks_changed_writable_role(runtime_db, mysql_server, monkeypatch, tmp_path):
    case = mysql_server
    rig, _, task, _ = bridge_rig(runtime_db, monkeypatch, tmp_path, case,
        driver=MySQLDriver(ca_file=case.resource['ca_file']))
    case.admin(f"GRANT INSERT ON {case.database}.* TO '{case.user}'@'%'")
    run = sql_run(rig, task)
    output = stdout(runtime_db, run, rig.code_errors)
    assert 'credential_not_readonly' in output and "'total': 10" not in output

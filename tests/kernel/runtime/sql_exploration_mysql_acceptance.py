"""Explicit 04.88 real MySQL/OpenSSH acceptance; stable owned resources only."""
from dataclasses import asdict, replace
import json
from types import SimpleNamespace

import pytest

from agentogami.adapters.sql import MySQLDriver, PostgresDriver
from agentogami.testing.db import run_async
from test_sql_connector import principal
from test_sql_exploration_bridge import exploration_rig, explore_run, _sql_run
from test_sql_tool_bridge import sql_database, stdout, rpc_rows
from mysql_server_acceptance import mysql_server
from ssh_server_acceptance import ssh_server

pytestmark = [pytest.mark.postgres, pytest.mark.docker]


def test_task_sql_exploration_mysql_native_no_named_registry(runtime_db, mysql_server, monkeypatch, tmp_path):
    case = mysql_server
    rig, _, task, _ = exploration_rig(runtime_db, monkeypatch, tmp_path, case,
        driver=MySQLDriver(ca_file=case.resource['ca_file']))
    run = explore_run(rig, task, f'SELECT total FROM {case.database}.orders WHERE total > %(minimum)s ORDER BY total', {'minimum': 0})
    output = stdout(runtime_db, run, rig.code_errors)
    assert "'total': 10" in output and "'total': 900" in output and "'untrusted': True" in output
    assert len(rig.sql_reads) == 1
    evidence = json.dumps([rig.census.bodies(), rig.messages(run), runtime_db.events(run), rpc_rows(runtime_db, run)], default=str)
    for value in json.loads(case.credential.reveal()).values():
        assert value not in evidence


def test_task_sql_exploration_mysql_caps_mutations_and_routines(mysql_server):
    case = mysql_server
    helper = case.helper()
    query = 'WITH RECURSIVE seq AS (SELECT 1 AS n UNION ALL SELECT n+1 FROM seq WHERE n<101) SELECT n FROM seq'
    result = run_async(helper.explore(principal(), query, {}))
    assert result.ok and result.capped and len(result.rows) == 100
    assert result.rows[0] == {'n': 1} and result.rows[-1] == {'n': 100}
    for query in (f'WITH changed AS (DELETE FROM {case.database}.orders RETURNING total) SELECT * FROM changed',
                  f'SELECT 1; DELETE FROM {case.database}.orders'):
        refused = run_async(helper.explore(principal(), query, {}))
        assert not refused.ok and not refused.rows
    # The existing MySQL verifier refuses EXECUTE grants, even if the routine
    # uses SECURITY DEFINER. Do not infer arbitrary routine semantics from SQL.
    case.admin(f'DELIMITER $$\nCREATE FUNCTION {case.database}.explore_write() RETURNS INTEGER DETERMINISTIC MODIFIES SQL DATA '
        f'SQL SECURITY DEFINER BEGIN DELETE FROM {case.database}.orders; RETURN 1; END$$\nDELIMITER ;\n'
        f"GRANT EXECUTE ON FUNCTION {case.database}.explore_write TO '{case.user}'@'%';")
    refused = run_async(helper.explore(principal(), f'SELECT {case.database}.explore_write() AS value', {}))
    assert refused.error == 'credential_not_readonly'
    assert case.admin(f'SELECT COUNT(*) FROM {case.database}.orders') == '4'


@pytest.mark.parametrize('backend', ['sql_database', 'mysql_server'])
@pytest.mark.parametrize('checkpoint', ['key_wait', 'replay'])
def test_task_sql_exploration_paired_companion_rotation_cannot_rebind_original_call(runtime_db, request, ssh_server,
        monkeypatch, tmp_path, backend, checkpoint):
    from agentogami.hosts.run_code import CodeSession
    case = request.getfixturevalue(backend)
    tunnel, route, secret = ssh_server
    if backend == 'mysql_server':
        case = SimpleNamespace(destination=replace(case.destination, port=case.resource['port']),
            credential=case.credential, admin=case.admin, resource=case.resource)
    destination = case.binding.destination if hasattr(case, 'binding') else case.destination
    driver = (PostgresDriver(dev=True, ssh_tunnel=tunnel) if backend == 'sql_database'
        else MySQLDriver(ca_file=case.resource['ca_file'], ssh_tunnel=tunnel))
    rig, _, task, services = exploration_rig(runtime_db, monkeypatch, tmp_path, case, driver=driver, ssh=(route, secret))
    original, seen, rotated = CodeSession.request, [], []
    async def rotate():
        rig.key_hook = None
        await services[-1].put(rig.principal(), route.credential.secret, SimpleNamespace(value=secret.reveal(),
            kind='ssh', destination=None, expected_revision=0))
        metadata = {**asdict(destination), 'ssh': {**asdict(replace(route, credential_version='1')),
            'credential': route.credential.secret}}
        # Both current rows are now mutually valid. A fresh derivation would
        # wrongly authorize the original call; captured versions must refuse.
        await services[-1].put(rig.principal(), 'database', SimpleNamespace(value=case.credential.reveal(),
            kind=destination.driver, destination=metadata, expected_revision=0))
        rotated.append(True)
    async def change(self, raw):
        if checkpoint == 'key_wait':
            rig.key_hook = rotate
        result = await original(self, raw)
        seen.append(result)
        if checkpoint == 'replay' and len(seen) == 1:
            assert result['ok'], result
            await rotate()
        return result
    monkeypatch.setattr(CodeSession, 'request', change)
    sql = f'SELECT total FROM {destination.schema}.orders ORDER BY total'
    call = 't.call("sql_explore",ref="database",sql=' + repr(sql) + ',parameters={})'
    code = 'import agentogami_tools as t\nprint(' + call + ')'
    if checkpoint == 'replay':
        code += '\nt._seq=0\nprint(' + call + ')'
    run = _sql_run(rig, task, code)
    assert rotated == [True]
    if checkpoint == 'key_wait':
        assert not rig.sql_reads and len(seen) == 1 and not seen[0]['ok']
    else:
        assert len(rig.sql_reads) == 1 and len(seen) == 2
        assert [row['total'] for row in seen[0]['rows']] == [10, 20, 30, 900]
        assert seen[1] == {'error': 'rows_not_approved'}
    assert stdout(runtime_db, run, rig.code_errors)
    evidence = json.dumps([rig.messages(run), runtime_db.events(run), seen], default=str)
    assert case.credential.reveal() not in evidence and secret.reveal() not in evidence
    for credential in (case.credential, secret):
        for name, value in json.loads(credential.reveal()).items():
            if name != 'user':
                assert value not in evidence and json.dumps(value) not in evidence

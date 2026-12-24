"""04.88a explicit owned MySQL8.4.11 metadata acceptance, no lifecycle changes."""
import json

import pymysql
import pytest

from agentogami.adapters.sql import introspection
from agentogami.adapters.sql.introspection import SqlIntrospector
from agentogami.testing.db import run_async
from mysql_server_acceptance import mysql_server
from test_sql_connector import FixedSecrets, allowed, principal


def service(case):
    helper = case.helper()
    return SqlIntrospector(binding=helper.binding, secrets=FixedSecrets(case.credential),
        driver=helper.driver, authorize_metadata=allowed)


def test_real_mysql_fixed_introspection_keys_exact_counts_and_hostile_names(mysql_server):
    case = mysql_server
    table = '`child";--`'
    case.admin(f'CREATE TABLE {case.database}.parent (z int, a int, PRIMARY KEY(z,a));'
        f'CREATE TABLE {case.database}.{table} (x int, y int, marker text, '
        f'FOREIGN KEY (x,y) REFERENCES {case.database}.parent(z,a));'
        f'INSERT INTO {case.database}.parent VALUES (7,9);'
        f"INSERT INTO {case.database}.{table} VALUES (7,9,'MYSQL_ROW_MUST_NEVER_LEAVE');")
    result = run_async(service(case).introspect(principal()))
    assert result.ok, result.error
    assert result.untrusted and result.metadata['engine'] == 'mysql'
    assert [s['name'] for s in result.metadata['schemas']] == [case.database]
    tables = {t['name']: t for t in result.metadata['schemas'][0]['tables']}
    assert set(tables) == {'orders', 'parent', 'child";--'}
    assert tables['orders']['row_count'] == 4
    assert tables['parent']['primary_keys'] == ['z', 'a']
    assert tables['child";--']['foreign_keys'] == [
        {'column': 'x', 'ref_schema': case.database, 'ref_table': 'parent', 'ref_column': 'z'},
        {'column': 'y', 'ref_schema': case.database, 'ref_table': 'parent', 'ref_column': 'a'}]
    assert tables['child";--']['columns'] == [
        {'name': 'x', 'type': 'int', 'nullable': True},
        {'name': 'y', 'type': 'int', 'nullable': True},
        {'name': 'marker', 'type': 'text', 'nullable': True}]
    assert tables['child";--']['row_count'] == 1
    assert 'MYSQL_ROW_MUST_NEVER_LEAVE' not in json.dumps(result.metadata)
    # A previous successful metadata call is never a cached readonly credential.
    case.admin(f"GRANT UPDATE ON {case.database}.* TO '{case.user}'@'%'")
    result = run_async(service(case).introspect(principal()))
    assert result.error == 'credential_not_readonly' and result.metadata is None


def test_real_mysql_fixed_introspection_refuses_credential_in_catalog(mysql_server):
    case = mysql_server
    name = json.loads(case.credential.reveal())['password']
    case.admin(f'CREATE TABLE {case.database}.`{name}` (id int)')
    result = run_async(service(case).introspect(principal()))
    assert result.error == 'result_credential_refused' and result.metadata is None


def test_real_mysql_fixed_introspection_percent_identifier_counts_are_parameterless(mysql_server):
    case = mysql_server
    name = 'percent%table";--'
    case.admin(f'CREATE TABLE {case.database}.`{name}` (id int); '
        f'INSERT INTO {case.database}.`{name}` VALUES (1),(2);')
    result = run_async(service(case).introspect(principal()))
    assert result.ok, result.error
    tables = {t['name']: t for t in result.metadata['schemas'][0]['tables']}
    assert tables[name]['row_count'] == 2
    assert tables['orders']['row_count'] == 4


@pytest.mark.parametrize('target_grant', ['table', 'database'])
def test_real_mysql_fixed_introspection_cross_database_keys_require_complete_target_visibility(mysql_server, target_grant):
    case = mysql_server
    target = case.database + '_private'
    user = f"'{case.user}'@'%'"
    case.admin(f'CREATE DATABASE {target};')
    try:
        case.admin(f'CREATE TABLE {target}.private_parent (private_id int, second_id int, PRIMARY KEY(private_id,second_id)); '
            f'CREATE TABLE {case.database}.child (x int, y int, FOREIGN KEY(x,y) REFERENCES {target}.private_parent(private_id,second_id)); '
            f'INSERT INTO {target}.private_parent VALUES (7,9); INSERT INTO {case.database}.child VALUES (7,9);')
        result = run_async(service(case).introspect(principal()))
        assert result.ok, result.error
        tables = {t['name']: t for t in result.metadata['schemas'][0]['tables']}
        assert tables['child']['row_count'] == 1 and tables['orders']['row_count'] == 4
        assert tables['child']['foreign_keys'] == [], 'inaccessible MySQL target key metadata escaped role visibility'
        assert target not in json.dumps(result.metadata)
        granted_object = 'private_parent' if target_grant == 'table' else '*'
        case.admin(f'GRANT SELECT ON {target}.{granted_object} TO {user};')
        result = run_async(service(case).introspect(principal()))
        assert result.ok, result.error
        tables = {t['name']: t for t in result.metadata['schemas'][0]['tables']}
        assert tables['child']['foreign_keys'] == [
            {'column': 'x', 'ref_schema': target, 'ref_table': 'private_parent', 'ref_column': 'private_id'},
            {'column': 'y', 'ref_schema': target, 'ref_table': 'private_parent', 'ref_column': 'second_id'}]
    finally:
        case.admin(f'DROP TABLE IF EXISTS {case.database}.child; DROP DATABASE {target};')


@pytest.mark.parametrize('visible_columns', ['visible', 'visible,hidden_pk'])
def test_real_mysql_fixed_introspection_partial_source_grants_remain_inconclusive(mysql_server, visible_columns):
    case = mysql_server
    user = f"'{case.user}'@'%'"
    case.admin(f'CREATE TABLE {case.database}.parent (a int, b int, PRIMARY KEY(a,b)); '
        f'CREATE TABLE {case.database}.child (visible int, hidden_pk int, hidden_fk int, PRIMARY KEY(visible,hidden_pk), '
        f'FOREIGN KEY(visible,hidden_fk) REFERENCES {case.database}.parent(a,b)); '
        f'REVOKE SELECT ON {case.database}.* FROM {user}; GRANT SELECT ON {case.database}.orders TO {user}; '
        f'GRANT SELECT ON {case.database}.parent TO {user}; '
        f'GRANT SELECT({visible_columns}) ON {case.database}.child TO {user};')
    result = run_async(service(case).introspect(principal()))
    assert result.error == 'credential_not_readonly' and result.metadata is None


def test_real_mysql_fixed_introspection_partial_composite_target_grant_remains_inconclusive(mysql_server):
    case = mysql_server
    target = case.database + '_private'
    user = f"'{case.user}'@'%'"
    case.admin(f'CREATE DATABASE {target};')
    try:
        case.admin(f'CREATE TABLE {target}.private_parent (private_id int, second_id int, PRIMARY KEY(private_id,second_id)); '
            f'CREATE TABLE {case.database}.child (x int, y int, FOREIGN KEY(x,y) REFERENCES {target}.private_parent(private_id,second_id)); '
            f'GRANT SELECT(private_id) ON {target}.private_parent TO {user};')
        result = run_async(service(case).introspect(principal()))
        assert result.error == 'credential_not_readonly' and result.metadata is None
    finally:
        case.admin(f'DROP TABLE IF EXISTS {case.database}.child; DROP DATABASE {target};')


def test_real_mysql_layout_of_sixty_tables_is_one_connection_with_the_same_reads(mysql_server, monkeypatch):
    case = mysql_server
    connections, statements = [], []
    connect, execute = pymysql.connections.Connection.connect, pymysql.cursors.SSCursor.execute

    def connected(conn, *args, **kwargs):
        connections.append(conn)
        return connect(conn, *args, **kwargs)

    def executed(cursor, statement, args=None):
        statements.append(statement)
        return execute(cursor, statement, args)
    monkeypatch.setattr(pymysql.connections.Connection, 'connect', connected)
    monkeypatch.setattr(pymysql.cursors.SSCursor, 'execute', executed)
    seen, made = [], 0
    for count in (3, 60):
        case.admin(''.join(f'CREATE TABLE {case.database}.t{i:04d} (id int PRIMARY KEY, note text); '
                           f"INSERT INTO {case.database}.t{i:04d} VALUES (1,'a'),(2,'b');" for i in range(made, count)))
        made = count
        connections.clear(), statements.clear()
        result = run_async(service(case).introspect(principal()))
        assert result.ok, result.error
        tables = {t['name']: t for t in result.metadata['schemas'][0]['tables']}
        assert len(tables) == count + 1 and len(connections) == 1
        seen.append(len(statements))
    assert seen[0] == seen[1]
    assert tables['t0059']['row_count'] == 2 and tables['t0059']['primary_keys'] == ['id']


def test_real_mysql_large_tables_are_estimated_and_a_slow_count_never_fails_the_read(mysql_server, monkeypatch):
    case = mysql_server
    monkeypatch.setattr(introspection, 'EXACT_COUNT_ROWS', 50)
    case.admin(f'CREATE TABLE {case.database}.large (id int PRIMARY KEY); '
        f'INSERT INTO {case.database}.large WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<400) '
        f'SELECT i FROM n; ANALYZE TABLE {case.database}.large;')
    result = run_async(service(case).introspect(principal()))
    assert result.ok, result.error
    tables = {t['name']: t for t in result.metadata['schemas'][0]['tables']}
    assert tables['large']['row_count_estimated'] is True and 300 < tables['large']['row_count'] < 500
    assert tables['orders']['row_count'] == 4 and 'row_count_estimated' not in tables['orders']
    monkeypatch.setattr(introspection, 'COUNT_MS', 200)
    monkeypatch.setattr(introspection, '_count_statement', lambda schema, names: 'SELECT 0 AS i, COUNT(*) AS n FROM '
        'information_schema.columns a, information_schema.columns b, information_schema.columns c')
    result = run_async(service(case).introspect(principal()))
    assert result.ok, result.error
    tables = {t['name']: t for t in result.metadata['schemas'][0]['tables']}
    # cut by its own time: the statistics' estimate stands, marked (a finished count of that size would have said unknown)
    assert tables['orders']['row_count_estimated'] is True and tables['orders']['columns']
    assert tables['large']['row_count_estimated'] is True

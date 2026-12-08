"""04.88a explicit owned MySQL8.4.11 metadata acceptance, no lifecycle changes."""
import json

import pytest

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

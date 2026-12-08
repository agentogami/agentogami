"""Shared builders for the 04.97 scratch-world tests (tests/adapters and tests/hosts).

They live here, not in a test module, so a test of one directory never imports a test module of another: that import only
worked when the other directory had been collected in the same pytest session (a sharded run failed with
ModuleNotFoundError). tests/ is on sys.path through tests/conftest.py.
"""
from importlib import import_module, util


def world_sql():
    assert util.find_spec('agentogami.adapters.test_world') is not None, '04.97 scratch Postgres adapter is missing'
    return import_module('agentogami.adapters.test_world.postgres')


def database(rows=1):
    return {'schema': {'engine': 'postgresql', 'schemas': [{'name': 'client_data', 'tables': [{
        'name': 'orders', 'columns': [{'name': 'tenant_id', 'type': 'text', 'nullable': False},
            {'name': 'total', 'type': 'integer', 'nullable': False}],
        'primary_keys': [], 'foreign_keys': [], 'row_count': rows}]}]},
        'sample_rows': {'orders': [{'tenant_id': 't1', 'total': n} for n in range(rows)]},
        'synthetic_rows': {}, 'row_cap': 200}

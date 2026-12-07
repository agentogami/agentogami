"""04.97 bounded PG scratch data and exact fixed-query AST adaptation."""
import pytest
from world_support import database, world_sql


def test_sample_cap_enforced():
    adapter = world_sql()
    assert len(adapter.validate_database(database(200)).rows['orders']) == 200
    for fixture in (database(201), {**database(2), 'row_cap': 1},
            {**database(200), 'synthetic_rows': {'orders': [{'tenant_id': 't1', 'total': 201}]}}):
        with pytest.raises(ValueError, match='sample_cap_exceeded'):
            adapter.validate_database(fixture)
    fixture = database()
    fixture['schema']['schemas'][0]['tables'][0]['columns'][1]['type'] = 'integer); DROP SCHEMA public CASCADE --'
    with pytest.raises(ValueError, match='unsupported_schema'):
        adapter.validate_database(fixture)


@pytest.mark.parametrize('sql,expected', [
    ('SELECT tenant_id,total FROM client_data.orders WHERE total=%(amount)s', '"quality_0123456789abcdef0123456789abcdef".orders'),
    ('WITH chosen AS (SELECT * FROM "client_data"."orders") SELECT * FROM chosen', '"quality_0123456789abcdef0123456789abcdef"."orders"'),
    ('SELECT "o".tenant_id, "o".total FROM "client_data"."orders" AS "o"', 'AS "o"'),
    ("SELECT tenant_id, total, 'client_data.orders' AS note FROM client_data.orders", "'client_data.orders'"),
])
def test_world_query_maps_only_approved_relations_and_keeps_parameters(sql, expected):
    adapter = world_sql()
    result = adapter.world_query(sql, source_schema='client_data', tables={'orders'},
        world_schema='quality_0123456789abcdef0123456789abcdef')
    assert expected in result
    if '%(amount)s' in sql:
        assert '%(amount)s' in result
    assert 'FROM client_data.orders' not in result


@pytest.mark.parametrize('sql', [
    'SELECT * FROM foreign_data.orders', 'SELECT * FROM cap_quality.cases',
    'WITH x AS (DELETE FROM client_data.orders RETURNING *) SELECT * FROM x',
    'SELECT * INTO stolen FROM client_data.orders', 'SELECT * FROM client_data.orders FOR UPDATE',
    "SELECT pg_read_file('/sensitive')", 'SELECT pg_catalog.pg_sleep(999)',
    'SELECT * FROM missing', 'SELECT * FROM other_database.client_data.orders',
])
def test_world_query_refuses_unsupported_or_foreign_sql(sql):
    with pytest.raises(ValueError, match='unsupported_world_query'):
        world_sql().world_query(sql, source_schema='client_data', tables={'orders'},
            world_schema='quality_0123456789abcdef0123456789abcdef')


def test_mysql_fixture_is_refused_before_any_world_exists():
    """quality.md 04.97 / section 10: a MySQL client stops and asks; only a PostgreSQL schema is a world."""
    fixture = database()
    fixture['schema']['engine'] = 'mysql'
    with pytest.raises(ValueError, match='unsupported_schema'):
        world_sql().validate_database(fixture)


def test_the_publication_gate_refuses_mysql_and_an_over_cap_sample():
    """The same two rules at normalize_fixture, the one gate every stored fixture passes (T04.97b)."""
    from agentogami.capabilities.quality.models import normalize_fixture
    def payload(rows=1, **changes):
        fixture = database(rows)
        return {'schema': fixture['schema'], 'sample_rows': fixture['sample_rows'], 'synthetic_rows': {},
            'recorded_responses': [], 'knowledge_refs': [], 'provenance': 'uploaded:test', 'privacy': 'normal',
            'allowed_judge_providers': [], 'row_cap': 200, **changes}
    assert normalize_fixture(payload(200)).row_cap == 200
    for refused in (payload(201), payload(2, row_cap=1), payload(1, row_cap=201),
            payload(1, synthetic_rows={'orders': [{'tenant_id': 't1', 'total': n} for n in range(200)]})):
        with pytest.raises(ValueError, match='invalid quality fixture'):
            normalize_fixture(refused)
    mysql = payload()
    mysql['schema']['engine'] = 'mysql'
    with pytest.raises(ValueError, match='invalid quality fixture'):
        normalize_fixture(mysql)

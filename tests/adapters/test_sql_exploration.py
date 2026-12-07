"""04.88 model SQL is separate from reviewed declarations."""
import pytest
from agentogami.testing.db import run_async
from test_sql_connector import sql_database, helper_for, principal


def test_exploration_query_bounds_and_framing():
    import agentogami.adapters.sql as sql
    assert callable(getattr(sql.SqlHelper, 'explore', None)), 'task SQL exploration is not implemented'
    from agentogami.adapters.sql.exploration import ExplorationQuery
    query = ExplorationQuery('SELECT %(value)s AS value', {'value': 7})
    assert not isinstance(query, sql.NamedQuery)
    statement, bound = query.bind()
    assert statement == 'SELECT * FROM (SELECT %(value)s AS value) AS __agentogami_rows LIMIT %(__row_cap)s'
    assert bound == {'value': 7, '__row_cap': 101}
    assert query.row_cap == 100 and query.timeout_ms == 30000
    for statement, arguments in [
        ('DELETE FROM orders', {}), ('SELECT 1; SELECT 2', {}),
        ('SELECT %(__tenant_id)s', {'__tenant_id': 'foreign'}),
        ('SELECT %(value)s', {}), ('SELECT 1', {'extra': 1}),
        ('SELECT %s', {}), ('SELECT %(v)s', {'v': float('inf')}),
        ('SELECT %(v)s', {'v': None}), ('SELECT %(v)s', {'v': []}),
    ]:
        with pytest.raises(ValueError):
            ExplorationQuery(statement, arguments)


@pytest.mark.postgres
def test_exploration_native_cap_transaction_and_role(sql_database):
    helper = helper_for(sql_database)
    result = run_async(helper.explore(principal(),
        "SELECT n, current_setting('transaction_read_only') AS readonly FROM generate_series(1,101) AS n ORDER BY n", {}))
    assert result.ok and result.capped and len(result.rows) == 100
    assert result.rows[0] == {'n': 1, 'readonly': 'on'} and result.rows[-1]['n'] == 100
    exact = run_async(helper.explore(principal(), 'SELECT n FROM generate_series(1,100) AS n', {}))
    assert exact.ok and not exact.capped and len(exact.rows) == 100
    sql_database.grant('INSERT')
    assert run_async(helper.explore(principal(), 'SELECT 1 AS n', {})).error == 'credential_not_readonly'


@pytest.mark.postgres
def test_exploration_native_mutating_cte_and_definer_cannot_write(sql_database):
    from psycopg import sql
    schema = sql_database.binding.destination.schema
    # One implicit transaction: the definer function is executable by the fixture's login only, never PUBLIC. A PUBLIC-executable
    # SECURITY DEFINER routine anywhere in the shared test database makes every concurrent test world refuse itself
    # (world_privileges_widened: its check is database-wide on purpose).
    sql_database.admin.execute(sql.SQL('CREATE FUNCTION {s}.explore_write() RETURNS integer LANGUAGE plpgsql '
        'SECURITY DEFINER AS $$ BEGIN INSERT INTO {s}._agentogami_write_probe_ VALUES (1); RETURN 1; END $$; '
        'REVOKE EXECUTE ON FUNCTION {s}.explore_write() FROM PUBLIC; '
        'GRANT EXECUTE ON FUNCTION {s}.explore_write() TO {r}').format(
            s=sql.Identifier(schema), r=sql.Identifier(sql_database.role)))
    try:
        helper = helper_for(sql_database)
        for statement in (f'WITH changed AS (INSERT INTO {schema}._agentogami_write_probe_ VALUES (1) RETURNING x) SELECT * FROM changed',
                          f'SELECT {schema}.explore_write() AS value', 'SELECT 1; SELECT 2'):
            result = run_async(helper.explore(principal(), statement, {}))
            assert not result.ok and not result.rows
        assert sql_database.admin.execute(sql.SQL('SELECT count(*) FROM {}._agentogami_write_probe_').format(
            sql.Identifier(schema))).fetchone() == (0,)
    finally:
        sql_database.admin.execute(sql.SQL('DROP FUNCTION {}.explore_write()').format(sql.Identifier(schema)))


def test_exploration_tool_optin_and_model_authority_fields():
    from agentogami.adapters.sql.tools import task_exploration
    from agentogami.hosts.sql_tools import SqlTools
    from agentogami.contracts import EffectClass
    from pydantic import ValidationError
    source = SqlTools(credentials=object())
    assert source.bind(object(), fence=None).bindings == ()
    declared = task_exploration(None).spec
    assert declared.effect is EffectClass.READ and declared.scopes == {'tools.read'} and declared.untrusted
    for name in ('actor', 'task', 'destination', 'revision', 'ssh', 'row_cap', 'timeout_ms'):
        with pytest.raises(ValidationError):
            declared.input_model.model_validate({'ref': 'db', 'sql': 'SELECT 1', 'parameters': {}, name: 'forged'})

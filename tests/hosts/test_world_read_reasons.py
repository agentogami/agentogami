"""A lookup that fails in a self-test says why. Every unexpected error of such a read was one code, `rows_not_approved`, so neither the
checker, the owner nor the Brain could tell a table the test data lacks from a time given without its date."""
import pytest

from test_api import api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from tests.hosts.test_quality_test_world import owned_world_resources  # noqa: F401  (fixture)
from tests.hosts.test_world_visitor import _read_in_the_world

from agentogami.adapters.sql import NamedQuery, SqlRefused
from agentogami.adapters.test_world.postgres import ScratchPostgres
from agentogami.contracts import GuardViolation
from agentogami.testing.db import run_async


def asked(sql, **parameters):
    return NamedQuery('order_lookup', sql, parameters or {'status': str}, False, None, 5, 5000, public=True)


BY_STATUS = asked('SELECT o.id, o.status FROM shop.orders o WHERE o.status = %(status)s')
SINCE = asked("SELECT o.id FROM shop.orders o WHERE CAST(%(start)s AS TIMESTAMP) > CAST('2020-01-01' AS TIMESTAMP)", start=str)


@pytest.mark.postgres
@pytest.mark.parametrize('query,arguments,error,state', [
    (BY_STATUS, {'status': 'returned'}, None, None),   # a value the test data has no row for is an answer, not a failure
    (asked('SELECT h.opens FROM shop.hours h WHERE h.store = %(store)s', store=str), {'store': 'North'}, 'data_not_held', None),
    (asked('SELECT o.discount FROM shop.orders o WHERE o.status = %(status)s'), {'status': 'pending'}, 'data_not_held', None),
    (asked("SELECT o.id FROM shop.orders o WHERE o.status = %(status)s AND o.status > now()"), {'status': 'pending'}, 'data_not_held', None),
    (asked("SELECT repeat(o.status, 2) AS total FROM shop.orders o WHERE o.status = %(status)s"), {'status': 'pending'}, 'read_not_supported', None),
    (SINCE, {'start': '12:00'}, 'sql_statement_failed', '22007'),   # a time without its date, by the database's own code, as on the real one
], ids=['no-row-of-that-value', 'no-such-table', 'no-such-column', 'held-as-another-type', 'sql-the-test-cannot-run', 'time-without-a-date'])
def test_a_lookup_that_fails_in_the_test_says_why(api_db, tmp_path, monkeypatch, owned_world_resources, query, arguments, error, state):
    read = _read_in_the_world(api_db, tmp_path, monkeypatch, query, arguments=arguments)
    assert (read['ok'], read['error'], read.get('sqlstate'), read['rows']) == (error is None, error, state, [])


@pytest.mark.postgres
@pytest.mark.parametrize('raised,error', [(GuardViolation('the run is over'), 'rows_not_approved'), (RuntimeError('host=10.0.0.9'), 'read_failed')])
def test_a_read_nobody_approved_and_a_fault_of_the_test_itself_are_told_apart(api_db, tmp_path, monkeypatch, owned_world_resources, raised, error):
    async def fails(self, *args, **more):
        raise raised
    monkeypatch.setattr(ScratchPostgres, 'read', fails)
    read = _read_in_the_world(api_db, tmp_path, monkeypatch, BY_STATUS, arguments={'status': 'pending'})
    assert read['error'] == error and '10.0.0.9' not in str(read)


@pytest.mark.parametrize('arguments,code', [({}, 'parameters_refused'), ({'status': 7}, 'parameters_refused'), ({'status': 'pending'}, 'read_failed')])
def test_a_missing_or_wrong_argument_and_a_test_database_that_is_gone_have_their_own_codes(arguments, code):
    """The world's login is not there: the read never reaches a database, and that is not the arguments' fault."""
    with pytest.raises(SqlRefused) as refused:
        run_async(ScratchPostgres(None).read('quality_' + '0' * 32, BY_STATUS, arguments, 't1', source_schema='shop', tables={'orders'}))
    assert refused.value.code == code


def test_a_lookup_the_test_could_not_answer_is_no_failed_tool_for_the_brain_to_repair():
    from agentogami.hosts.quality_evidence import TOOL_FAILURE_HEAD as HEAD, tool_failure_counts
    rows = [{'result': 'passed', 'evidence': [HEAD + f'store_hours failed with {code}' for code in ('data_not_held', 'read_not_supported', 'read_failed')]
             + [HEAD + 'free_tables failed with sql_statement_failed (SQLSTATE 22007)', HEAD + 'stock failed with rows_not_approved']}]
    assert tool_failure_counts(rows) == {'free_tables': 1, 'stock': 1}


def test_the_checker_and_the_report_line_carry_the_same_reason():
    import json
    from agentogami.hosts.quality_evidence import _sql_error
    for code in ('data_not_held', 'read_not_supported', 'read_failed'):
        assert _sql_error(json.dumps({'ok': False, 'error': code, 'rows': [], 'columns': []})) == code

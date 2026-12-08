"""04.96a / reuse the actual trusted SQL kit and local PG."""
import pytest

from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination, SqlHelper
from agentogami.capabilities.quality.generation import Computation, RecordQuestion
from agentogami.capabilities.quality.generation_sources import sample_sql_cases
from agentogami.contracts import SecretRef
from agentogami.testing.db import run_async
from tests.adapters.test_sql_connector import (
    NeverConnect, NeverResolve, helper_for, principal, sql_database,
)


QUESTION = (RecordQuestion(input='What is the total of the approved sample?',
                           computation=Computation(operation='sum', field='total')),)


@pytest.mark.postgres
def test_quality_generation_computes_actual_tenant_sql_records(sql_database):
    schema = sql_database.binding.destination.schema
    query = NamedQuery(name='orders', sql=f'SELECT tenant_id, total FROM {schema}.orders ORDER BY total',
        parameters={}, tenant_scoped=True, tenant_column='tenant_id', row_cap=3, timeout_ms=1000)
    helper = helper_for(sql_database, queries=(query,))
    cases = run_async(sample_sql_cases(helper, principal(), query_name='orders', parameters={},
        source_id='persisted-read-operation', tile='orders', questions=QUESTION, row_cap=3))
    # Tenant-a has 10+20+30. Tenant-b's 900 must not participate.
    assert cases[0].expected.answer == '60'
    assert cases[0].lifecycle == 'draft'
    assert '900' not in cases[0].provenance


def test_quality_generation_requires_scope_before_sql_credentials():
    query = NamedQuery(name='orders', sql='SELECT tenant_id, total FROM orders', parameters={},
        tenant_scoped=True, tenant_column='tenant_id', row_cap=3, timeout_ms=1000)
    binding = SqlBinding('client-a', 'tenant-a', 'staff-a', SecretRef(secret='database-ref'), '1',
                         SqlDestination('db.example.test', 5432, 'customer', 'public'))
    calls = []
    async def refused(*args):
        calls.append(args)
        return False
    helper = SqlHelper(binding=binding, secrets=NeverResolve(), driver=NeverConnect(),
        authorize_metadata=refused, authorize_rows=refused, queries=(query,))
    with pytest.raises(ValueError, match='quality'):
        run_async(sample_sql_cases(helper, principal(), query_name='orders', parameters={},
            source_id='unapproved-read', tile='orders', questions=QUESTION, row_cap=3))
    assert calls == [(principal(), binding, 'orders')]


@pytest.mark.postgres
def test_quality_generation_computes_bounded_sample_when_source_has_more_rows(sql_database):
    query = NamedQuery(name='sample', sql=f'SELECT tenant_id, total FROM {sql_database.binding.destination.schema}.orders ORDER BY total',
        parameters={}, tenant_scoped=True, tenant_column='tenant_id', row_cap=2, timeout_ms=1000)
    helper = helper_for(sql_database, queries=(query,))
    cases = run_async(sample_sql_cases(helper, principal(), query_name='sample', parameters={},
        source_id='bounded-sample', tile='orders', questions=QUESTION, row_cap=2))
    assert cases[0].expected.answer == '30'


def test_quality_source_query_cap_is_checked_before_credentials_or_authorizer():
    query = NamedQuery(name='orders', sql='SELECT total FROM orders', parameters={},
        tenant_scoped=False, tenant_column=None, row_cap=201, timeout_ms=1000)
    binding = SqlBinding('client-a', 'tenant-a', 'staff-a', SecretRef(secret='database-ref'), '1',
                         SqlDestination('db.example.test', 5432, 'customer', 'public'))
    calls = []
    async def allowed(*args):
        calls.append(args)
        return True
    helper = SqlHelper(binding=binding, secrets=NeverResolve(), driver=NeverConnect(),
        authorize_metadata=allowed, authorize_rows=allowed, queries=(query,))
    with pytest.raises(ValueError, match='quality'):
        run_async(sample_sql_cases(helper, principal(), query_name='orders', parameters={},
            source_id='too-large', tile='orders', questions=QUESTION))
    assert calls == []


@pytest.mark.postgres
def test_quality_sample_rechecks_current_authority_after_source_read(sql_database):
    query = NamedQuery(name='sample', sql=f'SELECT total FROM {sql_database.binding.destination.schema}.orders LIMIT 1',
        parameters={}, tenant_scoped=False, tenant_column=None, row_cap=1, timeout_ms=1000)
    calls = []
    async def revoke_after_read(*args):
        calls.append(args)
        return len(calls) == 1
    helper = helper_for(sql_database, queries=(query,), authorize_rows=revoke_after_read)
    with pytest.raises(ValueError, match='quality source read unavailable'):
        run_async(sample_sql_cases(helper, principal(), query_name='sample', parameters={},
            source_id='revoked', tile='orders', questions=QUESTION, row_cap=1))
    assert len(calls) == 2

"""The brain declares an optional parameter with a type ending in `?` (`str?`); the host stages it as an optional
parameter of the named query, the try binds what the brain leaves out as NULL, and 's try receipt matches the build."""
import asyncio

import pytest
from pydantic import ValidationError

from agentogami.adapters.sql import SqlBinding, SqlDestination
from agentogami.adapters.sql.kept import _candidate
from agentogami.contracts import SecretRef
from agentogami.hosts import build_checks, trial_receipts
from agentogami.hosts.brain_named_queries import QueryRefused, named_query_of
from agentogami.hosts.brain_trials import example_problems
from test_brain_trials import _trials  # noqa: F401

SQL = ('SELECT id, tenant_id, total FROM orders WHERE (%(customer)s IS NULL OR customer_id = %(customer)s) '
       'AND total > %(floor)s')
ARGS = {'credential': 'shop_db', 'name': 'find_orders', 'sql': SQL, 'parameters': {'customer': 'int?', 'floor': 'int'},
        'tenant_column': 'tenant_id', 'row_cap': 20}


def test_a_type_ending_in_a_question_mark_declares_an_optional_parameter():
    query = named_query_of(ARGS)
    assert query.optional == {'customer'} and query.parameters == {'customer': int, 'floor': int}
    assert named_query_of({**ARGS, 'parameters': {'customer': 'int', 'floor': 'int'}}).optional == frozenset()
    with pytest.raises(QueryRefused, match='IS NULL OR'):
        named_query_of({**ARGS, 'sql': 'SELECT id, tenant_id, total FROM orders WHERE customer_id = %(customer)s '
                                        'AND total > %(floor)s'})
    with pytest.raises(QueryRefused, match='visitor'):
        named_query_of({**ARGS, 'tenant_column': None, 'visitor_parameter': 'customer'}, dedicated=True)
    with pytest.raises(QueryRefused, match="'int\\?\\?'|str, int, float or bool"):
        named_query_of({**ARGS, 'parameters': {'customer': 'int??', 'floor': 'int'}})


def test_the_brains_two_tools_accept_the_optional_types_and_nothing_else():
    from brain.named_query_tools import NamedQueryArgs
    from brain.trial_tools import TryQueryArgs
    for model, extra in ((NamedQueryArgs, {}), (TryQueryArgs, {'examples': {'floor': 1}})):
        model.model_validate({**ARGS, **extra})
        for kind in ('date', 'int!', '?int', 'int??'):
            with pytest.raises(ValidationError):
                model.model_validate({**ARGS, **extra, 'parameters': {'customer': kind, 'floor': 'int'}})


def test_the_try_needs_every_required_example_and_lets_an_optional_one_be_left_out():
    query = named_query_of(ARGS)
    assert example_problems(query, {'floor': 1}) == []
    assert example_problems(query, {'floor': 1, 'customer': None}) == []
    assert example_problems(query, {'floor': 1, 'customer': 7}) == []
    assert example_problems(query, {'customer': 7}) == ['give an example value for floor (int)']
    assert example_problems(query, {'floor': 1, 'customer': 'seven'}) == ['the example for customer must be a int, not str']


def test_the_try_binds_a_left_out_filter_as_null_and_reads(monkeypatch):
    trials, _ = _trials(monkeypatch)
    answer = asyncio.run(trials.named_query({**ARGS, 'examples': {'floor': 10}}))
    assert answer['ok'] is True and answer['rows_read'] is True, answer
    [(bound, query, examples)] = trials.reads
    assert query.optional == {'customer'} and examples == {'floor': 10}


def test_the_try_receipt_matches_the_staged_record_with_optional_parameters():
    binding = SqlBinding('c', 't', 's', SecretRef(secret='shop_db'), '0', SqlDestination('db.example.com', 5432, 'shop', 'shop'))
    record = _candidate(binding, named_query_of(ARGS))
    assert build_checks.query_args(record)['parameters'] == {'customer': 'int?', 'floor': 'int'}
    assert trial_receipts.named_query_hash(build_checks.query_args(record)) == trial_receipts.named_query_hash(ARGS)

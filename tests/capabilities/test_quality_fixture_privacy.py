"""04.97 privacy carry (96-W review F2): customer rows in a fixture default to sensitive for the judge policy."""
import pytest

from agentogami.capabilities.quality.models import QualityScope, normalize_fixture
from agentogami.contracts import ToolOutcome
from agentogami.hosts.quality_judge import build_judge_request
from agentogami.hosts.test_world import demo_fixture
from tests.capabilities.test_quality_grading import SCOPE
from tests.hosts.test_quality_judge import JUDGED, answer_case, observed

CUSTOMER = {'id': 5, 'first_name': 'Sara', 'last_name': 'Ahmadi', 'date_created': '2026-01-02',
            'total_spent': '120.00', 'orders_count': 3}


def with_reads(*records, **changes):
    raw = demo_fixture(QualityScope(client_id='client', tenant_id='t1', workspace_id='w', subject_id='u1')
                       ).model_dump(mode='json', by_alias=True)
    raw['recorded_responses'] = list(records)
    return normalize_fixture({**raw, **changes})


def customers(rows=(CUSTOMER,), **record):
    return {'tool': 'list_customers', 'version': '1', 'arguments': {'page': 1, 'per_page': 100},
            'customer_id': None, 'response': ToolOutcome.success(
                model_result={'customers': list(rows)}).model_dump(mode='json'), **record}


def product():
    return {'tool': 'search_products', 'version': '1', 'arguments': {'query': 'book'}, 'customer_id': None,
            'response': ToolOutcome.success(model_result={'products': []}).model_dump(mode='json')}


def test_customer_rows_from_a_list_customers_sample_default_to_sensitive():
    """An omitted or 'normal' privacy cannot hide recorded customer rows from the judge policy."""
    assert with_reads(customers()).privacy == 'sensitive'
    assert with_reads(customers(), privacy='normal').privacy == 'sensitive'
    assert with_reads(customers(), privacy='sensitive').privacy == 'sensitive'


def test_one_customers_own_record_is_a_customer_row_too():
    own = {'tool': 'get_customer', 'version': '1', 'arguments': {}, 'customer_id': 5,
           'response': ToolOutcome.success(model_result=CUSTOMER).model_dump(mode='json')}
    assert with_reads(own).privacy == 'sensitive'


def test_a_fixture_without_customer_rows_keeps_its_declared_privacy():
    assert with_reads(product()).privacy == 'normal'
    assert with_reads(customers(rows=())).privacy == 'normal'  # no customer row was recorded
    failed = customers(response=ToolOutcome.no_effect_failure(model_result={'error': 'not_found'}).model_dump(mode='json'))
    assert with_reads(failed).privacy == 'normal'
    assert with_reads(product(), privacy='sensitive').privacy == 'sensitive'  # raising it stays allowed


def test_the_default_is_stored_so_the_pinned_digest_matches_what_is_read():
    from agentogami.capabilities.quality.service import normalize_payload
    from agentogami.capabilities.quality.models import digest
    raw = demo_fixture(SCOPE).model_dump(mode='json', by_alias=True)
    raw['recorded_responses'] = [customers()]
    stored = normalize_payload('fixture', raw)
    assert stored['privacy'] == 'sensitive'
    assert digest(normalize_fixture(stored).model_dump(mode='json', by_alias=True)) == digest(stored)


def test_customer_sample_reaches_only_a_judge_provider_the_fixture_allows():
    """T04.97d with the carry: the fixture was declared 'normal' and still blocks an unlisted provider."""
    pinned = with_reads(customers(), privacy='normal')
    with pytest.raises(ValueError, match='judge_provider_not_allowed'):
        build_judge_request(answer_case(), observed(pin=pinned), settings=JUDGED, fixture=pinned)
    allowed = with_reads(customers(), allowed_judge_providers=['local'])
    assert build_judge_request(answer_case(), observed(pin=allowed), settings=JUDGED,
                               fixture=allowed).binding.provider == 'local'


def orders(customer_id=5, **record):
    return {'tool': 'my_orders', 'version': '1', 'arguments': {}, 'customer_id': customer_id,
            'response': ToolOutcome.success(model_result={'orders': [{'id': 9, 'status': 'processing'}]}).model_dump(mode='json'),
            **record}


def test_a_customers_orders_read_with_a_customer_id_is_sensitive_too():
    """04.97 F3 carry: a recorded customer read that succeeded and names a customer (`customer_id` is not null) links the
    sample to a person, whatever the read returned: it defaults to sensitive and a declared 'normal' cannot hide it."""
    assert with_reads(orders()).privacy == 'sensitive'
    assert with_reads(orders(), privacy='normal').privacy == 'sensitive'
    empty = orders(response=ToolOutcome.success(model_result={'orders': []}).model_dump(mode='json'))
    assert with_reads(empty).privacy == 'sensitive', 'the customer id alone identifies the person'
    order = {'tool': 'get_order', 'version': '1', 'arguments': {'order_id': 9}, 'customer_id': 5,
             'response': ToolOutcome.success(model_result={'id': 9, 'status': 'processing'}).model_dump(mode='json')}
    assert with_reads(order).privacy == 'sensitive'


def test_a_failed_or_anonymous_read_does_not_raise_privacy():
    failed = orders(response=ToolOutcome.no_effect_failure(model_result={'error': 'not_found'}).model_dump(mode='json'))
    assert with_reads(failed).privacy == 'normal', 'a failed read recorded no customer data'
    assert with_reads(product()).privacy == 'normal', 'no customer id: a catalogue read'

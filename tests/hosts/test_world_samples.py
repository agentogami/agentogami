"""Shop and database agents in the self-test world (scenario B, golden G1; "test on real data, never the real system").

S2: the made-up world records the shop's reads (my_orders, get_order, get_customer; list_customers for an internal agent)
for its one made-up customer, from its own invented orders, in the connector's exact projections, so a support agent's
order cases answer from the world. S1: a named query's recorded sample is pinned by the capture the client's own run left;
a fixture names a sample but never writes one, and a pin that is no real recorded read of the build's query is refused at
publication. The end-to-end paths (a recorded PostgreSQL sample, the made-up world standing in for the client's schema, a
MySQL shop) are the tools-only chain's (tests/ladder/test_tools_only_chain.py).
"""
from types import SimpleNamespace

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)
from agentogami.adapters.test_world.replay import RecordedReads
from agentogami.capabilities.quality.models import QualityScope, digest, normalize_fixture
from agentogami.capabilities.woocommerce.adapter import make_parts
from agentogami.hosts.brain_designer_tools import shop_recordings
from agentogami.hosts.test_world import demo_fixture
from agentogami.hosts.test_world_samples import facts_of

SCOPE = QualityScope(client_id='c', tenant_id='t', subject_id='u', workspace_id='ws_0123456789ab')
PIN = {'tool': 'order_totals', 'version': '1', 'arguments': {'floor': 0}, 'source_id': 'qs_' + 'a' * 64, 'sha256': 'b' * 64}


def _world(**changes):
    return {**demo_fixture(SCOPE).model_dump(mode='json', by_alias=True), **changes}


def _specs(customer_facing):
    host = SimpleNamespace(_probe=SimpleNamespace(shop='https://shop.invalid', timeout_s=30.0), customer_facing=customer_facing)
    return {tool.spec.name: tool.spec for tool in make_parts(host, idempotency_window_s=60.0).tools}


def test_the_made_up_world_records_the_shop_reads_of_its_customer_from_its_own_orders():
    world = _world()
    world['recorded_responses'] = shop_recordings(world, audience='customer')
    fixture = normalize_fixture(world)
    assert fixture.privacy == 'sensitive', 'a customer-linked read holds the fixture as sensitive (models.py)'
    reads = RecordedReads(fixture.model_dump(mode='json')['recorded_responses'], _specs(True))
    order = reads.read('get_order', '1', {'order_id': 1}, 17).model_result
    assert (order['id'], order['status'], order['total']) == (1, 'pending', '25')
    assert reads.read('get_order', '1', {'order_id': 2}, 17).model_result == {'error': 'not_found'}, "another's order"
    assert [item['id'] for item in reads.read('my_orders', '1', {}, 17).model_result['orders']] == [1]
    assert reads.read('get_customer', '1', {}, 17).model_result['id'] == 17
    assert reads.read('search_products', '1', {'query': 'cake'}, None).model_result == {'error': 'world_recording_unavailable'}
    internal = _world()
    internal['recorded_responses'] = shop_recordings(internal, audience='internal')
    listed = RecordedReads(normalize_fixture(internal).model_dump(mode='json')['recorded_responses'], _specs(False))
    assert [item['id'] for item in listed.read('list_customers', '1', {'page': 1, 'per_page': 100}, None)
            .model_result['customers']] == [17]


def test_a_fixture_pins_query_samples_and_keeps_its_digest_without_them():
    plain_world = _world()
    assert 'query_samples' not in normalize_fixture(plain_world).model_dump(mode='json', by_alias=True)
    assert digest(normalize_fixture(plain_world).model_dump(mode='json', by_alias=True)) == digest(
        demo_fixture(SCOPE).model_dump(mode='json', by_alias=True)), 'a fixture without samples keeps its digest'
    pinned = normalize_fixture(_world(query_samples=[PIN]))
    assert pinned.model_dump(mode='json', by_alias=True)['query_samples'] == [PIN]
    assert normalize_fixture(pinned.model_dump(mode='json', by_alias=True)) == pinned
    for broken in ({**PIN, 'rows': [{'total': 1}]}, {**PIN, 'source_id': 'x'}, {**PIN, 'sha256': 'b'}, {**PIN, 'tool': 'X'}):
        with pytest.raises(ValueError):
            normalize_fixture(_world(query_samples=[broken]))
    with pytest.raises(ValueError):
        normalize_fixture(_world(query_samples=[PIN, {**PIN, 'source_id': 'qs_' + 'c' * 64}]))   # the same call twice


def test_a_sample_is_described_by_its_computed_numbers_never_its_rows():
    facts = facts_of({'ok': True, 'rows': [{'tenant_id': 't1', 'total': 10, 'label': 'one'},
                                          {'tenant_id': 't1', 'total': 30, 'label': 'three'}],
                      'columns': ['tenant_id', 'total', 'label'], 'capped': False})
    assert facts == {'rows': 2, 'columns': ['tenant_id', 'total', 'label'], 'capped': False,
                     'numbers': {'total': {'min': 10, 'max': 30, 'sum': 40}}}
    assert 'one' not in str(facts) and 't1' not in str(facts)


@pytest.mark.postgres
def test_a_fixture_naming_a_sample_that_is_no_recorded_read_is_refused_at_publication(brain_api_db, brain_client,
                                                                                       tmp_path, monkeypatch):
    """A fixture cannot write a sample: it can only pin one, and a pin that is no real recorded read of one of the committed
    build's named queries in this workspace is refused by name (nothing is published)."""
    from test_quality_starter import _fixture
    from test_selftest_evicted import _built_and_admitted, _script
    from test_brain_mounting_union import _serve
    from test_rebuild_selftest import _versions
    from agentogami.testing.census.models import CensusTransport, ToolCall
    from agentogami.testing.db import run_async
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    replies = _script(products, wid, shared, settings)
    for index, reply in enumerate(replies):
        if isinstance(reply, ToolCall) and reply.name in ('stage_quality_fixture', 'approve_quality_fixture'):
            replies[index] = ToolCall(reply.name, {**reply.args, 'draft_id': 'forged',
                                                   'payload': {**reply.args['payload'], 'query_samples': [PIN]}})
    source = CensusTransport('anthropic', replies)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            with pytest.raises(BaseException):
                await _built_and_admitted(api, kernel, wid)    # the evaluation never runs: no test world was published
            body = b''.join(sent.body for sent in source.requests)
            assert b'test world query sample order_totals is not a named query of the committed build' in body
            assert 'fixture' not in await _versions(kernel, wid)
    run_async(scenario())

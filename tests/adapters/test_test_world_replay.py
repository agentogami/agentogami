"""04.97 recorded reads are data, never permission or arbitrary tool results."""
from importlib import import_module, util

import pytest
from pydantic import BaseModel, ConfigDict

from agentogami.contracts import ApprovalNever, EffectClass, ToolOutcome, ToolSpec


class Search(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    query: str


def recorded_reads():
    assert util.find_spec('agentogami.adapters.test_world.replay') is not None, '04.97 bounded connector replay is missing'
    return import_module('agentogami.adapters.test_world.replay')


def search_spec():
    return ToolSpec(name='search_products', version='1', input_model=Search,
        effect=EffectClass.READ, approval=ApprovalNever(), scopes=frozenset(), untrusted=True)


def recording():
    return {'tool': 'search_products', 'version': '1', 'arguments': {'query': 'book'},
        'customer_id': None, 'response': ToolOutcome.success(model_result={'products': [
            {'id': 7, 'name': 'A book', 'price': '9.00', 'stock_status': 'instock',
                'permalink': 'https://shop.invalid/book', 'image': None}]}).model_dump(mode='json')}


def test_world_recording_binds_declared_tool_version_arguments_and_customer():
    adapter = recorded_reads()
    record = recording()
    replay = adapter.RecordedReads([record], {'search_products': search_spec()})
    record['response']['model_result']['products'][0]['name'] = 'mutated'
    assert replay.read('search_products', '1', {'query': 'book'}, None).model_result['products'][0]['name'] == 'A book'
    for tool, version, arguments, customer in [('search_products', '2', {'query': 'book'}, None),
            ('search_products', '1', {'query': 'missing'}, None),
            ('search_products', '1', {'query': 'book'}, 9),
            ('update_order_status', '1', {'query': 'book'}, None)]:
        result = replay.read(tool, version, arguments, customer)
        assert result.model_result == {'error': 'world_recording_unavailable'}


@pytest.mark.parametrize('change', ['version', 'extra', 'malformed', 'receipt', 'usage', 'write', 'oracle', 'uncertain'])
def test_world_recording_rejects_untrusted_outcome_authority(change):
    record, spec = recording(), search_spec()
    if change == 'version':
        record['version'] = '2'
    elif change == 'extra':
        record['arguments']['credential'] = 'live'
    elif change == 'malformed':
        record['response']['kind'] = 'approved'
    elif change == 'receipt':
        record['response']['receipt'] = {'approved': True}
    elif change == 'usage':
        record['response']['artifact_refs'] = ['oracle-file']
    elif change == 'oracle':
        record['response']['model_result']['products'][0]['expected_answer'] = 'protected'
    elif change == 'uncertain':
        record['response'] = ToolOutcome.uncertain(model_result={'error': 'timeout'}).model_dump(mode='json')
    else:
        spec = spec.model_copy(update={'effect': EffectClass.WRITE_UNSAFE})
    with pytest.raises(ValueError, match='invalid_world_recording'):
        recorded_reads().RecordedReads([record], {'search_products': spec})


@pytest.mark.parametrize('error', ['not_found', 'timeout', 'rate_limit'])
def test_world_edge_responses_replay_exactly_as_recorded_failures(error):
    """04.97: the generated edge responses (not found, timeout, rate limit) ride the same fixture format."""
    record = recording()
    record['response'] = ToolOutcome.no_effect_failure(model_result={'error': error}).model_dump(mode='json')
    replay = recorded_reads().RecordedReads([record], {'search_products': search_spec()})
    result = replay.read('search_products', '1', {'query': 'book'}, None)
    assert (result.kind.value, result.model_result) == ('no_effect_failure', {'error': error})
    record['response'] = ToolOutcome.no_effect_failure(model_result={'error': 'free text the model could steer'}
        ).model_dump(mode='json')
    with pytest.raises(ValueError, match='invalid_world_recording'):
        recorded_reads().RecordedReads([record], {'search_products': search_spec()})

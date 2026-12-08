"""04.97 finite, exact approved Woo read recordings; no transport or fallback."""
import json

from agentogami.contracts import EffectClass, OutcomeKind, ToolOutcome
from agentogami.adapters.woocommerce import _order_view, _customer_view, _text


def _view(tool, row):
    """Exact delivered projection; reuse the connector's actual view functions."""
    if type(row) is not dict or type(row.get('id')) is not int or row['id'] <= 0:
        raise ValueError
    if tool in {'my_orders', 'get_order'}:
        expected = _order_view({**row, 'line_items': row.get('items')})
    elif tool in {'get_customer', 'list_customers'}:
        expected = _customer_view(row)
    elif tool == 'search_products':
        # Production search_products projects inline; there is no reusable
        # product-view helper. Validate its finite result contract, not raw
        # provider records or a second business operation implementation.
        expected = {'id': row['id'], **{key: _text(row.get(key)) for key in
            ('name', 'price', 'stock_status', 'permalink')}, 'image': _text(row.get('image')) or None}
    else:
        raise ValueError
    if row != expected:
        raise ValueError


class RecordedReads:
    def __init__(self, records, specs):
        self._records = {}
        try:
            for record in records:
                if set(record) != {'tool', 'version', 'arguments', 'response', 'customer_id'}:
                    raise ValueError
                spec = specs[record['tool']]
                if (spec.effect is not EffectClass.READ or spec.version != record['version']
                        or record['customer_id'] is not None and (
                            type(record['customer_id']) is not int or record['customer_id'] <= 0)):
                    raise ValueError
                if (spec.name in {'my_orders', 'get_order', 'get_customer'}) != (record['customer_id'] is not None):
                    raise ValueError
                arguments = spec.input_model.model_validate(record['arguments']).model_dump(mode='json')
                if arguments != record['arguments']:
                    raise ValueError
                outcome = ToolOutcome.model_validate(record['response'])
                if outcome.receipt is not None or outcome.usage is not None or outcome.artifact_refs:
                    raise ValueError
                result = outcome.model_result
                if type(result) is not dict:
                    raise ValueError
                if outcome.kind is OutcomeKind.SUCCESS:
                    key = {'search_products': 'products', 'my_orders': 'orders',
                        'list_customers': 'customers'}.get(spec.name)
                    if key is not None:
                        if (set(result) != {key} or type(result[key]) is not list
                                or len(result[key]) > (arguments['per_page'] if spec.name == 'list_customers' else 5)):
                            raise ValueError
                        for row in result[key]:
                            _view(spec.name, row)
                    elif spec.name in {'get_order', 'get_customer'}:
                        _view(spec.name, result)
                        if spec.name == 'get_order' and result['id'] != arguments['order_id']:
                            raise ValueError
                        if spec.name == 'get_customer' and result['id'] != record['customer_id']:
                            raise ValueError
                    else:
                        raise ValueError
                elif (outcome.kind is not OutcomeKind.NO_EFFECT_FAILURE or set(result) != {'error'}
                        or result['error'] not in {'not_found', 'timeout', 'rate_limit', 'woocommerce_request_failed'}):
                    raise ValueError
                key = self._key(spec.name, spec.version, arguments, record['customer_id'])
                encoded = json.dumps(outcome.model_dump(mode='json'), ensure_ascii=False, allow_nan=False)
                if len(encoded.encode()) > 65_536 or key in self._records:
                    raise ValueError
                self._records[key] = encoded
        except Exception:
            raise ValueError('invalid_world_recording') from None

    @staticmethod
    def _key(tool, version, arguments, customer):
        return json.dumps([tool, version, arguments, customer], sort_keys=True, separators=(',', ':'), allow_nan=False)

    def read(self, tool, version, arguments, customer):
        encoded = self._records.get(self._key(tool, version, arguments, customer))
        if encoded is None:
            return ToolOutcome.no_effect_failure(model_result={'error': 'world_recording_unavailable'})
        return ToolOutcome.model_validate_json(encoded)

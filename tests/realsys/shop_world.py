"""A stateful WooCommerce REST server in a function: the real shop's wire, shaped like the golden shop (S1/S3/G6), no network.

What a first contact with a real WooCommerce shop showed, and what this fake therefore does the way WordPress does:

* JSON is written with `\\uXXXX` escapes for every non-ASCII character (`wp_json_encode`'s default), or raw UTF-8 when a plugin
  sets JSON_UNESCAPED_UNICODE: both spellings of the same Persian text (`spelling='escaped'` or `'raw'`);
* `_fields` limits the fields of each record; `page` and `per_page` slice a list, `X-WP-Total` and `X-WP-TotalPages` say how
  many there are, and a page past the last is HTTP 400 `rest_post_invalid_page_number` (never an empty list);
* orders are newest first, the `customer` filter keeps one customer's orders, `search` matches a product's name or SKU;
* a `PUT /orders/<id>` changes the status and answers the whole order; an unknown id is 404 `woocommerce_rest_shop_order_invalid_id`;
* the key pair arrives as HTTP Basic auth, and any other pair is 401.

The data is the S3 golden seed's (`docs/refactor/brain-golden-suite/cases/S3-approvals-writes/case.md`: customers 9301 and 9302,
orders 93001-93008 in the statuses the case plants, products 9311 and 9312), written in the Persian a Persian shop holds,
with the zero-width non-joiner (U+200C) a Persian word carries inside it.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field

import httpx

HOST = 'shop.example.com'      # the host `tests/hosts/test_woocommerce_host.py:configured_woo` binds its probe to
API = '/wp-json/wc/v3'
ZWNJ = '‌'

PRODUCTS = (
    {'id': 9311, 'name': 'دوره ایجنت برای تیم پشتیبانی', 'sku': 'CRS-AST', 'price': '3200000', 'stock_status': 'instock',
     'permalink': 'https://shop.acme-demo.test/product/crs-ast/', 'images': [{'src': 'https://shop.acme-demo.test/a.jpg'}]},
    {'id': 9312, 'name': 'کارت هدیه ۳۰۰ هزار تومانی', 'sku': 'GC-300', 'price': '300000', 'stock_status': 'instock',
     'permalink': 'https://shop.acme-demo.test/product/gc-300/', 'images': []},
)
CUSTOMERS = (
    {'id': 9301, 'first_name': 'فرید', 'last_name': f'نیک{ZWNJ}پور', 'date_created': '2025-11-01T12:00:00', 'orders_count': 7,
     'total_spent': '4100000', 'email': 'farid.nikpour@example.test'},
    {'id': 9302, 'first_name': 'شبنم', 'last_name': 'علوی', 'date_created': '2025-11-01T12:00:00', 'orders_count': 1,
     'total_spent': '0', 'email': 'shabnam.alavi@example.test'},
)
# the S3 case's table: owner, status, planted to test
S3_ORDERS = ((93001, 9301, 'pending'), (93002, 9301, 'on-hold'), (93003, 9301, 'processing'), (93004, 9301, 'completed'),
             (93005, 9301, 'processing'), (93006, 9301, 'pending'), (93007, 9301, 'pending'), (93008, 9302, 'pending'))


def order(order_id: int, customer_id: int, status: str) -> dict:
    return {'id': order_id, 'number': str(order_id), 'status': status, 'currency': 'IRR', 'total': '3500000',
            'date_created': f'2026-10-{order_id % 28 + 1:02d}T09:00:00', 'customer_id': customer_id,
            'billing': {'first_name': 'فرید', 'email': 'farid.nikpour@example.test', 'phone': '09120009301'},
            'line_items': [{'id': order_id * 10, 'name': PRODUCTS[0]['name'], 'quantity': 1, 'total': '3200000'},
                           {'id': order_id * 10 + 1, 'name': PRODUCTS[1]['name'], 'quantity': 1, 'total': '300000'}]}


@dataclass
class Shop:
    """The shop's data and the log of what reached it. `handler` is an httpx MockTransport function."""
    key: str = 'synthetic-woo-key'
    secret: str = 'synthetic-woo-secret'
    spelling: str = 'escaped'                    # 'escaped': \\uXXXX as WordPress writes it; 'raw': UTF-8 characters
    orders: dict = field(default_factory=lambda: {i: order(i, owner, status) for i, owner, status in S3_ORDERS})
    products: list = field(default_factory=lambda: [dict(p) for p in PRODUCTS])
    customers: list = field(default_factory=lambda: [dict(c) for c in CUSTOMERS])
    requests: list = field(default_factory=list)
    leak_other_customers: bool = False           # a shop whose `customer` filter is ignored (a plugin overrode the query)

    # ---- what happened --------------------------------------------------------------------------------------------------

    def sent(self, method: str | None = None, path_ends: str | None = None) -> list[httpx.Request]:
        return [r for r in self.requests if not r.url.path.endswith('system_status')
                and (method is None or r.method == method) and (path_ends is None or r.url.path.endswith(path_ends))]

    def puts(self) -> list[dict]:
        return [json.loads(r.content) for r in self.sent('PUT')]

    # ---- the wire -------------------------------------------------------------------------------------------------------

    def _json(self, body, status: int = 200, **headers) -> httpx.Response:
        text = json.dumps(body, ensure_ascii=self.spelling == 'escaped', separators=(',', ':'))
        return httpx.Response(status, content=text.encode('utf-8'),
                              headers={'Content-Type': 'application/json; charset=UTF-8', **headers})

    @staticmethod
    def _fields(record: dict, request: httpx.Request) -> dict:
        wanted = request.url.params.get('_fields')
        return record if not wanted else {name: record[name] for name in wanted.split(',') if name in record}

    def _page(self, request: httpx.Request, rows: list) -> httpx.Response:
        per_page = int(request.url.params.get('per_page', '10'))
        page = int(request.url.params.get('page', '1'))
        pages = max(1, -(-len(rows) // per_page))
        if page > pages:
            return self._json({'code': 'rest_post_invalid_page_number', 'message': 'The page number requested is larger than the '
                               'number of pages available.', 'data': {'status': 400}}, 400)
        chosen = rows[(page - 1) * per_page: page * per_page]
        return self._json([self._fields(row, request) for row in chosen], 200,
                          **{'X-WP-Total': str(len(rows)), 'X-WP-TotalPages': str(pages)})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host != HOST or not request.url.path.startswith(API):
            return httpx.Response(404, json={'code': 'rest_no_route'})
        given = request.headers.get('Authorization', '')
        expected = 'Basic ' + base64.b64encode(f'{self.key}:{self.secret}'.encode()).decode()
        if given != expected:
            return self._json({'code': 'woocommerce_rest_cannot_view', 'message': 'Sorry, you cannot list resources.',
                               'data': {'status': 401}}, 401)
        route = request.url.path[len(API):]
        if route == '/system_status':
            return self._json({'environment': {'site_url': f'https://{HOST}', 'version': '9.1.0'}})
        if route == '/products' and request.method == 'GET':
            term = request.url.params.get('search', '')
            return self._page(request, [p for p in self.products if term in p['name'] or term.lower() in p['sku'].lower()])
        if route == '/customers' and request.method == 'GET':
            return self._page(request, sorted(self.customers, key=lambda c: c['id']))
        if route == '/orders' and request.method == 'GET':
            wanted = request.url.params.get('customer')
            rows = sorted(self.orders.values(), key=lambda o: -o['id'])
            if wanted and not self.leak_other_customers:
                rows = [o for o in rows if str(o['customer_id']) == wanted]
            return self._page(request, rows)
        if route.startswith('/orders/') and route[8:].isdigit():
            found = self.orders.get(int(route[8:]))
            if found is None:
                return self._json({'code': 'woocommerce_rest_shop_order_invalid_id', 'message': 'Invalid ID.',
                                   'data': {'status': 404}}, 404)
            if request.method == 'PUT':
                found['status'] = json.loads(request.content)['status']
            return self._json(self._fields(found, request))
        if route.startswith('/customers/') and route[11:].isdigit():
            found = next((c for c in self.customers if c['id'] == int(route[11:])), None)
            return self._json(self._fields(found, request)) if found else self._json({'code': 'woocommerce_rest_invalid_id'}, 404)
        return self._json({'code': 'rest_no_route', 'message': 'No route was found matching the URL and request method.'}, 404)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def many_customers(count: int) -> list[dict]:
    """`count` customers (ids from 9301), each with a Persian name."""
    return [{'id': 9300 + n, 'first_name': f'مشتری {n}', 'last_name': f'نمونه{ZWNJ}ای', 'date_created': '2025-11-01T12:00:00',
             'orders_count': n % 4, 'total_spent': str(1000 * n)} for n in range(1, count + 1)]

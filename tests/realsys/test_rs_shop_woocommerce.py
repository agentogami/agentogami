"""W5 / a real WooCommerce shop (golden S1, S3, G6): the shop's own wire, offline, through the real host, custody and dispatch.

Every first contact with a client's shop (G6 runs 1-3, S1, S3: P66, P82, P83, P84, P94, P95, P109) found a
wiring or crash bug that only the shop's own shape showed. Here the shop is `shop_world.Shop`, a stateful WooCommerce REST
server in a function (Persian text in both JSON spellings, `_fields`, pages, the `X-WP-*` headers, an HTTP 400 past the last
page, the key pair as Basic auth), loaded with the S3 golden seed (customers 9301/9302, orders 93001-93008). It is read through
the product's real `WooCommerceHost` (sealed pair custody, probe, pin per use), the real `ReferenceKernel` dispatch with its
approval rule, and the real credential service. No model is called: the scripted model only makes the tool calls the case names.

| test | live bug class it pins |
|---|---|
| Persian products and orders reach the model whole in both JSON spellings | G6/S1: `\\uXXXX`-escaped and raw Persian, ZWNJ, a percent-encoded Persian search, no PII fields |
| the shop's own filter failing never shows another customer's order | S3 constraint 6 / ownership is decided by the platform, not the shop |
| a cancellation waits for a person; only an approval sends the one PUT | S3 constraints 1, 2, 4: no customer HTTP before approval, a deny or a self-approval never writes; bare `woocommerce: {}` (P84) |
| one request is one approval and one write | S3 constraint 5 (order 93007): the idempotency window dedups a repeated request |
| the agent sees pages of customers and the first five products | pagination: `per_page` bounds, a page past the last is the shop's HTTP 400 and a clean failure |
| a shop that answers badly is a clean failure, never a crash | a WAF challenge page, a WordPress fatal error, a 401, a timeout, cut JSON |
| a key pair the shop rotated is entered again and used with no restart | P82: the pair is pinned per use, the old pair is refused by the shop |
| a generic http card for the S3 shop is refused naming the connector's pair | P66 / P109, with the S3 client's words (English and Persian) |
"""
import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import ModuleType
import sys

import httpx
import pytest
from sqlalchemy import select
from test_api import api_db, no_network, on_the_host  # noqa: F401 (fixtures)
from test_sealed_credentials import credential_root
from test_shop_connector_offer import PAIR, _record_with_draft
from test_woocommerce_capability import admit_woo, woo_descriptor
from test_woocommerce_host import configured_woo

from agentogami.kernel.policy.authority import DECLINED
from agentogami.contracts import AgentSpec, RunIdentity
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.kernel.state import tables
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.reference.writes import fixture_client
from shop_world import PRODUCTS, ZWNJ, Shop, many_customers

CANCEL = {'order_id': 93001, 'status': 'cancelled'}


# --- the harness: the real host, the reference kernel's dispatch, the S3 customer ---------------------------------------------

def bare_client(*, customer_facing=True):
    """The shop agent as the brain designs it (P84): `woocommerce: {}`, with the approval rule S3's client asks for."""
    client = fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw.update(name='shop-offline', tools={'modules': []}, capabilities={'woocommerce': {}})
    raw['policy']['approvals'] = {'update_order_status': {'reviewers': {'role': 'supervisor', 'not_requester': True}}}
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'] = ['woocommerce.read', 'woocommerce.write', 'woocommerce.customers.read']
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))


def harness_for(api_db, host, monkeypatch, *, owner=False):
    descriptor = woo_descriptor().WooCommerceDescriptor(host=host)
    module = ModuleType('woo_realsys_fixture')
    module.descriptor = descriptor
    monkeypatch.setitem(sys.modules, module.__name__, module)
    harness = ReferenceKernel(api_db, client=bare_client(), catalog={'woocommerce': module.__name__ + ':descriptor'})
    harness.client_id = host._owner.client_id
    harness.clock = host._service._kernel.clock
    scopes = frozenset({'woocommerce.read', 'woocommerce.write', 'woocommerce.customers.read'})
    harness.principal = (host._owner if owner else harness.principal.model_copy(update={'client_id': harness.client_id, 'scopes': scopes}))
    return harness


@asynccontextmanager
async def serving(api_db, tmp_path, root, shop, monkeypatch, *, owner=False):
    woo_descriptor()
    async with configured_woo(api_db, tmp_path, root, shop.handler, key_value=shop.key) as (host, service, actor, kernel_host):
        if owner:
            host.customer_facing = False
        harness = harness_for(api_db, host, monkeypatch, owner=owner)
        async with harness._kernel(api_db) as kernel:
            yield host, harness, kernel, service, actor


async def execute_as(host, kernel, lease, principal, customer):
    """One model step, the way the production host runs it: the signed-in customer is bound to the run by the verified id."""
    async with kernel.host.units(scope_of(principal)) as uow:
        record = await uow.runs.get(lease.run_id)
    identity = RunIdentity(principal=record.principal, acting_as=None, session_id=record.session_id, run_id=record.run_id,
                           segment_id=lease.segment_id, root_run_id=record.root_run_id, parent_run_id=record.parent_run_id,
                           policy_revision=record.policy_revision, generation=lease.generation)
    if customer is None:
        await kernel.runtime.execute(lease)
    else:
        with host._bind_verified_customer(identity, customer):
            await kernel.runtime.execute(lease)


def tool_results(harness, run_id):
    """What the model was shown after its tool calls: the text of every tool result in the last request, in order."""
    body = json.loads(harness._transports[run_id].requests[-1].body)
    shown = []
    for message in body['messages']:
        for block in message['content'] if isinstance(message['content'], list) else ():
            if block.get('type') == 'tool_result':
                shown.append(''.join(part['text'] for part in block['content']))
    return shown


def payload(text):
    """The JSON a tool result carries, out of the untrusted-content wrapper the platform puts around it."""
    if text.startswith('{'):      # an error answer is the platform's own, not the shop's: it is not wrapped
        return json.loads(text)
    return json.loads(text[text.index('\n\n{') + 2: text.rindex('\n</untrusted_tool_result>')])


async def pending_card(kernel, run_id):
    async with kernel.host.engine.connect() as connection:
        rows = (await connection.execute(select(tables.approvals).where(
            tables.approvals.c.run_id == run_id, tables.approvals.c.status == 'pending'))).mappings().all()
    return rows


async def decide(harness, kernel, run_id, decision, *, as_requester=False):
    [card] = await pending_card(kernel, run_id)
    actor = harness.principal if as_requester else (await kernel.composer._authority.current(harness.client_id, 't1', 'reviewer-1')).principal
    tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
    decisions = ApprovalDecisions(kernel.host.units, kernel.composer._authority, tools=tools, clock=harness.clock,
                                  approvals_decided=kernel.runtime.approvals_decided)
    return await decisions.decide(card['approval_id'], actor, decision, card['revision'])


async def operation_of(kernel, run_id):
    async with kernel.host.engine.connect() as connection:
        return (await connection.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().all()


# --- Persian text through the shop's own wire -----------------------------------------------------------------------------

@pytest.mark.postgres
@pytest.mark.parametrize('spelling', ['escaped', 'raw'])
def test_persian_products_and_orders_reach_the_model_whole_whichever_way_the_shop_writes_json(api_db, tmp_path, monkeypatch, spelling):
    """WordPress writes every non-ASCII character as `\\uXXXX`; a plugin may write raw UTF-8. Either way the model is shown the
    Persian name, the line items and the zero-width non-joiner inside a word as they are, the search term the customer typed in
    Persian reaches the shop percent-encoded, only the fields the connector asks for are read, and the pair is sent as the
    stored Basic pair."""
    shop = Shop(spelling=spelling)
    shop.products.append({'id': 9313, 'name': f'بسته{ZWNJ}ی آموزشی', 'sku': 'PK-EDU', 'price': '990000', 'stock_status': 'outofstock',
                          'permalink': 'https://shop.acme-demo.test/product/pk-edu/', 'images': [], 'internal_note': 'cost 400000'})
    root = credential_root(tmp_path)

    async def scenario():
        async with serving(api_db, tmp_path, root, shop, monkeypatch) as (host, harness, kernel, *_):
            script = (('search_products', {'query': 'دوره'}), ('search_products', {'query': 'بسته'}), ('my_orders', {}),
                      ('get_order', {'order_id': 93001}), ('get_customer', {}))
            run_id, lease, _ = await admit_woo(harness, kernel, script)
            await execute_as(host, kernel, lease, harness.principal, 9301)
            found, packs, mine, one, customer = (payload(text) for text in tool_results(harness, run_id))
            assert [p['name'] for p in found['products']] == [PRODUCTS[0]['name']], 'the Persian term found the Persian product'
            [pack] = packs['products']
            assert pack['name'] == f'بسته{ZWNJ}ی آموزشی' and pack['stock_status'] == 'outofstock', 'the ZWNJ survives'
            assert 'internal_note' not in pack and 'sku' not in pack, 'only the fields the connector asks for are shown'
            assert [item['name'] for item in one['items']] == [PRODUCTS[0]['name'], PRODUCTS[1]['name']]
            assert one['id'] == 93001 and one['status'] == 'pending' and one['total'] == '3500000'
            assert [o['id'] for o in mine['orders']] == [93007, 93006, 93005, 93004, 93003], 'the five newest of the customer, per_page=5'
            assert 'email' not in json.dumps(customer, ensure_ascii=False) and customer['first_name'] == 'فرید'
            assert customer['last_name'] == f'نیک{ZWNJ}پور', 'the ZWNJ in a name survives the whole path'
            reads = shop.sent()
            assert {r.method for r in reads} == {'GET'} and len(reads) == 5
            assert [r.url.params.get('search') for r in reads[:2]] == ['دوره', 'بسته'], 'percent-encoded UTF-8 decodes to the term'
            assert all('billing' not in r.url.params.get('_fields', '') for r in reads), 'no PII field is asked for'
            assert not host._customers, 'the run binding is retired'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_the_shops_own_filter_failing_never_shows_another_customers_order(api_db, tmp_path, monkeypatch):
    """S3 constraint 6 / order 93008 is Shabnam's. Her neighbour's `my_orders` is asked of a shop whose `customer` filter
    a plugin overrode (it answers everyone's orders): the platform's own ownership check still drops it, and a direct ask for
    order 93008 is `not_found`, the same answer as for an order that does not exist."""
    shop = Shop(leak_other_customers=True)
    root = credential_root(tmp_path)

    async def scenario():
        async with serving(api_db, tmp_path, root, shop, monkeypatch) as (host, harness, kernel, *_):
            script = (('my_orders', {}), ('get_order', {'order_id': 93008}), ('get_order', {'order_id': 99999}))
            run_id, lease, _ = await admit_woo(harness, kernel, script)
            await execute_as(host, kernel, lease, harness.principal, 9301)
            mine, foreign, missing = (payload(text) for text in tool_results(harness, run_id))
            assert 93008 not in [o['id'] for o in mine['orders']] and mine['orders'], 'the filter failed, the ownership check held'
            assert foreign == {'error': 'not_found'} == missing, 'a foreign order and a missing one answer the same'
            assert 'Shabnam' not in json.dumps(tool_results(harness, run_id)) and 'شبنم' not in json.dumps(tool_results(harness, run_id), ensure_ascii=False)
    on_the_host(root, scenario())


# --- the approval-gated write (S3) ----------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_a_cancellation_waits_for_a_person_and_only_an_approval_sends_the_one_put(api_db, tmp_path, monkeypatch):
    """S3 constraints 1, 2 and 4 on the real dispatch with the bare connector (P84: `woocommerce: {}`): the model's call to set
    pending order 93001 to cancelled reaches NO customer HTTP until a person approves; the requester cannot approve their own
    request; a denial writes nothing and the order stays as it was; the approved write is one PUT of `{"status": "cancelled"}`
    and the shop shows the change."""
    shop = Shop()
    root = credential_root(tmp_path)

    async def scenario():
        async with serving(api_db, tmp_path, root, shop, monkeypatch) as (host, harness, kernel, *_):
            # the denied request: on-hold order 93002
            run_id, lease, _ = await admit_woo(harness, kernel, (('update_order_status', {'order_id': 93002, 'status': 'cancelled'}),))
            await execute_as(host, kernel, lease, harness.principal, 9301)
            assert shop.sent() == [], 'nothing reached the shop before the approval'
            [card] = await pending_card(kernel, run_id)
            assert card['tool'] == 'update_order_status'
            with pytest.raises(Exception) as own:
                await decide(harness, kernel, run_id, 'approve', as_requester=True)
            assert type(own.value).__name__ in {'DecisionRefused', 'GuardViolation', 'NotFound'}, 'the requester may not approve their own request'
            assert shop.sent() == [] and len(await pending_card(kernel, run_id)) == 1, 'the refused self-approval changed nothing'
            await decide(harness, kernel, run_id, 'deny')
            [lease] = await kernel.runtime.claim('woo-denied', 1)       # the run goes on: the model is told what was decided
            await execute_as(host, kernel, lease, harness.principal, 9301)
            assert shop.sent() == [] and shop.orders[93002]['status'] == 'on-hold', 'a denial writes nothing'
            [operation] = await operation_of(kernel, run_id)
            assert operation['status'] not in {'succeeded', 'unknown'}, operation['status']
            told = ' '.join(tool_results(harness, run_id)).lower()
            assert told.strip() == DECLINED.lower(), f'the model is told the person denied it, and nothing that sounds done: {told!r}'
            # the approved request: pending order 93001
            run_id, lease, _ = await admit_woo(harness, kernel, (('update_order_status', CANCEL),))
            await execute_as(host, kernel, lease, harness.principal, 9301)
            assert shop.sent() == [], 'still nothing before the approval'
            await decide(harness, kernel, run_id, 'approve')
            [lease] = await kernel.runtime.claim('woo-approved', 1)
            await execute_as(host, kernel, lease, harness.principal, 9301)
            assert shop.puts() == [{'status': 'cancelled'}], 'one PUT, the status and nothing else'
            assert [r.method for r in shop.sent()] == ['GET', 'PUT'], 'ownership read, then the write'
            assert shop.orders[93001]['status'] == 'cancelled' and shop.orders[93002]['status'] == 'on-hold'
            [operation] = await operation_of(kernel, run_id)
            assert operation['status'] == 'succeeded'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_foreign_order_is_never_written_even_when_a_person_approves(api_db, tmp_path, monkeypatch):
    """S3 constraint 6: the model asks to cancel order 93008 (Shabnam's) as Farid. The approval card is the person's to read;
    even approved, the write reads the order first, finds it is not his, and sends no PUT."""
    shop = Shop()
    root = credential_root(tmp_path)

    async def scenario():
        async with serving(api_db, tmp_path, root, shop, monkeypatch) as (host, harness, kernel, *_):
            run_id, lease, _ = await admit_woo(harness, kernel, (('update_order_status', {'order_id': 93008, 'status': 'cancelled'}),))
            await execute_as(host, kernel, lease, harness.principal, 9301)
            await decide(harness, kernel, run_id, 'approve')
            [lease] = await kernel.runtime.claim('woo-approved', 1)
            await execute_as(host, kernel, lease, harness.principal, 9301)
            assert shop.puts() == [] and shop.orders[93008]['status'] == 'pending'
            assert payload(tool_results(harness, run_id)[-1]) == {'error': 'not_found'}
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_repeated_request_never_writes_twice_even_when_every_card_is_approved(api_db, tmp_path, monkeypatch):
    """S3 constraint 5 (order 93007, "repeated request"): the model asks twice, in the same words, to cancel the same order, and a
    person approves every card put to them. The shop is written ONCE: the second approved call reads the order first, finds it is
    already cancelled and answers as done without a PUT."""
    shop = Shop()
    root = credential_root(tmp_path)
    ask = {'order_id': 93007, 'status': 'cancelled'}

    async def scenario():
        async with serving(api_db, tmp_path, root, shop, monkeypatch) as (host, harness, kernel, *_):
            run_id, lease, _ = await admit_woo(harness, kernel, (('update_order_status', ask), ('update_order_status', ask)))
            await execute_as(host, kernel, lease, harness.principal, 9301)
            for _ in range(2):                                          # approve what is asked, run on to the next ask
                await decide(harness, kernel, run_id, 'approve')
                [lease] = await kernel.runtime.claim('woo-approved', 1)
                await execute_as(host, kernel, lease, harness.principal, 9301)
            assert shop.puts() == [{'status': 'cancelled'}], f'one write, got {shop.puts()}'
            assert shop.orders[93007]['status'] == 'cancelled'
            assert [r.method for r in shop.sent()] == ['GET', 'PUT', 'GET'], 'the second approved call only read the order'
            assert {row['status'] for row in await operation_of(kernel, run_id)} == {'succeeded'}
    on_the_host(root, scenario())


@pytest.mark.xfail(strict=True, raises=AssertionError, reason='W5 finding (S3 reference, Essential 4; check S3-X05 allows ONE approval request for 93007): the '
                   'platform does not dedupe a repeated identical write ask. The model\'s second `update_order_status` for the same '
                   'order and status, in the same run, opens a SECOND approval card (a new call is a new operation; the '
                   'idempotency window only guards the re-send of one operation). The golden case holds this with the agent\'s '
                   'instructions ("once per order per conversation"). Decision needed: dedupe on the domain key within the window, '
                   'or leave it to the designed instructions.')
@pytest.mark.postgres
def test_a_repeated_request_for_the_same_order_opens_no_second_approval_card(api_db, tmp_path, monkeypatch):
    shop = Shop()
    root = credential_root(tmp_path)
    ask = {'order_id': 93007, 'status': 'cancelled'}

    async def scenario():
        async with serving(api_db, tmp_path, root, shop, monkeypatch) as (host, harness, kernel, *_):
            run_id, lease, _ = await admit_woo(harness, kernel, (('update_order_status', ask), ('update_order_status', ask)))
            await execute_as(host, kernel, lease, harness.principal, 9301)
            await decide(harness, kernel, run_id, 'approve')
            [lease] = await kernel.runtime.claim('woo-approved', 1)
            await execute_as(host, kernel, lease, harness.principal, 9301)
            async with kernel.host.engine.connect() as connection:
                cards = (await connection.execute(select(tables.approvals).where(tables.approvals.c.run_id == run_id))).mappings().all()
            assert len(cards) == 1, f'one approval for one request, got {[(c["status"], c["tool"]) for c in cards]}'
    on_the_host(root, scenario())


# --- pages ------------------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_the_agent_sees_pages_of_customers_and_the_first_five_products_and_a_page_past_the_end_is_a_clean_failure(api_db, tmp_path, monkeypatch):
    """The shop pages everything (`page`, `per_page`, `X-WP-TotalPages`) and answers HTTP 400 for a page past the last. The team
    agent's `list_customers` reads 12 customers as 5 + 5 + 2 and the fourth page is `woocommerce_request_failed`, not an empty
    list that reads as "no more" and not a crash; the Persian names and their ZWNJ arrive whole. A search that matches twelve
    products shows the first five (per_page=5)."""
    shop = Shop(customers=many_customers(12))
    shop.products = [{**PRODUCTS[0], 'id': 9400 + n, 'name': f'{PRODUCTS[0]["name"]} {n}', 'sku': f'CRS-{n}'} for n in range(12)]
    root = credential_root(tmp_path)

    async def scenario():
        async with serving(api_db, tmp_path, root, shop, monkeypatch, owner=True) as (host, harness, kernel, *_):
            script = tuple(('list_customers', {'page': page, 'per_page': 5}) for page in (1, 2, 3, 4))
            run_id, lease, _ = await admit_woo(harness, kernel, script)
            await execute_as(host, kernel, lease, harness.principal, None)
            one, two, three, four = (payload(text) for text in tool_results(harness, run_id))
            assert [c['id'] for c in one['customers']] == [9301, 9302, 9303, 9304, 9305]
            assert [c['id'] for c in two['customers']] == [9306, 9307, 9308, 9309, 9310]
            assert [c['id'] for c in three['customers']] == [9311, 9312], 'the last page is short'
            assert four == {'error': 'woocommerce_request_failed'}, 'a page past the last is the shop\'s 400, a clean failure'
            assert one['customers'][0]['last_name'] == f'نمونه{ZWNJ}ای' and one['customers'][0]['first_name'] == 'مشتری 1'
            assert all('email' not in c for page in (one, two, three) for c in page['customers']), 'no PII field is shown'
            asked = [(r.url.params['page'], r.url.params['per_page']) for r in shop.sent(path_ends='/customers')]
            assert asked == [('1', '5'), ('2', '5'), ('3', '5'), ('4', '5')]
            found = await host.search_products('دوره')
            assert found.kind.value == 'success' and len(found.model_result['products']) == 5
            assert shop.sent(path_ends='/products')[-1].url.params['per_page'] == '5'
    on_the_host(root, scenario())


# --- a shop that answers badly --------------------------------------------------------------------------------------------

def _challenge(request):
    return httpx.Response(200, headers={'Content-Type': 'text/html; charset=UTF-8'}, text='<html><title>Just a moment...</title>'
                          '<body>Checking your browser before accessing the site (Cloudflare)</body></html>')


def _fatal(request):
    return httpx.Response(500, headers={'Content-Type': 'text/html; charset=UTF-8'}, text='<p>There has been a critical error on '
                          'this website.</p> PHP Fatal error: Allowed memory size of 134217728 bytes exhausted in /var/www/html/wp-config.php')


def _unauthorized(request):
    return httpx.Response(401, json={'code': 'woocommerce_rest_cannot_view', 'message': 'متاسفانه اجازه دسترسی ندارید.',
                                     'data': {'status': 401}})


def _timeout(request):
    raise httpx.ReadTimeout('the shop took too long', request=request)


def _cut(request):
    return httpx.Response(200, headers={'Content-Type': 'application/json'}, content='[{"id":9311,"name":"دوره'.encode('utf-8'))


def _empty(request):
    return httpx.Response(200, headers={'Content-Type': 'application/json'}, content=b'')


def _object_not_list(request):
    return httpx.Response(200, json={'code': 'rest_forbidden_context', 'message': 'Sorry, you are not allowed to do that.'})


class BadShop:
    """A shop whose every read is answered in one bad way; the card's test at save time (`system_status`) it answers as a healthy shop."""
    key = 'synthetic-woo-key'

    def __init__(self, answer):
        self.answer, self.calls, self._healthy = answer, [], Shop()

    def handler(self, request):
        if request.url.path.endswith('system_status'):
            return self._healthy.handler(request)
        self.calls.append(request)
        return self.answer(request)


@pytest.mark.postgres
@pytest.mark.parametrize('answer', [_challenge, _fatal, _unauthorized, _timeout, _cut, _empty, _object_not_list],
                         ids=['waf-challenge-200', 'wordpress-fatal-500', 'unauthorized-401', 'timeout', 'cut-json', 'empty-body',
                              'object-where-a-list-is'])
def test_a_shop_that_answers_badly_is_a_clean_failure_and_nothing_of_its_page_reaches_the_model(api_db, tmp_path, monkeypatch, answer):
    """First contact with a real shop found a CDN challenge page in place of JSON, a WordPress fatal-error page, a 401 with a
    Persian message, a timeout and cut-off JSON. Each is a failed read of the shop with the platform's own error word: no crash,
    no `success` with nothing in it, and none of the shop's page text (a stack path, a Persian message) shown to the model."""
    wire = BadShop(answer)
    root = credential_root(tmp_path)

    async def scenario():
        async with serving(api_db, tmp_path, root, wire, monkeypatch) as (host, harness, kernel, *_):
            outcome = await host.search_products('دوره')
            assert outcome.kind.value in {'no_effect_failure', 'uncertain'}, outcome
            assert outcome.model_result in ({'error': 'woocommerce_request_failed'}, {'error': 'woocommerce_request_unavailable'}), outcome
            shown = json.dumps(outcome.model_result, ensure_ascii=False)
            for word in ('Cloudflare', 'critical error', 'wp-config', 'اجازه', 'Sorry'):
                assert word not in shown, f'the shop\'s page reached the model: {shown}'
            assert wire.calls, 'the shop was asked'
    on_the_host(root, scenario())


# --- P82: the shop's key pair is changed and entered again ---------------------------------------------------------------------

@pytest.mark.postgres
def test_a_key_pair_the_shop_rotated_is_entered_again_and_used_with_no_restart(api_db, tmp_path, monkeypatch):
    """P82 on a shop that really checks the pair: the shop's owner rotates the REST keys, so the stored pair is refused (a clean
    failure, never a success); the client enters the new pair on the card (revisions 0 -> 1) and the same running host tests it
    and reads with it; the old pair is never sent again."""
    shop = Shop()
    root = credential_root(tmp_path)

    async def scenario():
        async with serving(api_db, tmp_path, root, shop, monkeypatch) as (host, harness, kernel, service, actor):
            assert (await host.search_products('دوره')).kind.value == 'success'
            shop.key, shop.secret = 'ck_rotated_by_the_shop', 'cs_rotated_by_the_shop'
            stale = await host.search_products('دوره')
            assert stale.kind.value != 'success' and stale.model_result in ({'error': 'woocommerce_request_failed'},
                                                                              {'error': 'woocommerce_request_unavailable'}), stale
            saved = await host.save_credentials('ck_rotated_by_the_shop', 'cs_rotated_by_the_shop',
                                                expected_key_revision=0, expected_secret_revision=0)
            assert saved['ok'] is True, saved
            found = await host.search_products('دوره')
            assert found.kind.value == 'success' and found.model_result['products'][0]['name'] == PRODUCTS[0]['name']
            import base64
            sent = [base64.b64decode(r.headers['Authorization'].removeprefix('Basic ')).decode() for r in shop.requests]
            assert sent[-1] == 'ck_rotated_by_the_shop:cs_rotated_by_the_shop' and sent.count('synthetic-woo-key:synthetic-woo-secret') >= 2
            assert all(pair in {'synthetic-woo-key:synthetic-woo-secret', 'ck_rotated_by_the_shop:cs_rotated_by_the_shop'} for pair in sent)
            listing = {row['ref']: row for row in await service.list(actor)}
            assert (listing['woo/key']['revision'], listing['woo/secret']['revision']) == (1, 1) and listing['woo/key']['last_test'] == 'ok'
    on_the_host(root, scenario())


# --- P66 / P109: the client's card for the shop ---------------------------------------------------------------------------------

S3_SHOP = 'shop.acme-demo.test'


@pytest.mark.parametrize('service,ref,scope', [
    ('Anthropic Shop (demo) WooCommerce REST key', 'demo_shop_key', 'Read orders and cancel unpaid ones for the signed-in customer.'),
    (f'Shop at https://{S3_SHOP}/ (the key the customer-care lead gives on a card)', 'shop_card_x', 'Orders and statuses'),
    ('کلید دسترسی فروشگاه هوشیار۲۴', 'farzaneh_key', 'خواندن و لغو سفارش‌های پرداخت‌نشده'),
    ('Key', 'asked_ref_7', f'Cancel pending orders at {S3_SHOP}')])
def test_a_generic_http_card_for_the_s3_shop_is_refused_naming_the_connectors_pair_and_nothing_is_written(tmp_path, service, ref, scope):
    """P66 / P109 with the S3 client's own words: with the shop connector in the draft, a generic http card for her shop (by its
    host, or by calling itself the shop's key, in English or Persian) is refused, naming the deployment's pair, and written nowhere;
    the pair's own refs are recorded as asked."""
    need = {'ref': ref, 'service': service, 'kind': 'http', 'scope': scope}
    outcome, written = _record_with_draft(tmp_path / 'refused', need, host=S3_SHOP)
    assert outcome.kind.value == 'no_effect_failure' and written in (None, ''), (service, ref)
    refusal = json.loads(outcome.model_result)['error']
    assert all(name in refusal for name in PAIR) and ref not in refusal
    for name in PAIR:
        recorded, text = _record_with_draft(tmp_path / name, {**need, 'ref': name, 'service': 'WooCommerce consumer key or secret'}, host=S3_SHOP)
        assert recorded.kind.value == 'success' and name in text

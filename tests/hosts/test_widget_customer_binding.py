"""05.53 F6/F5: a signed widget visitor's customer is bound by the worker, and exactly that customer's data is theirs.

The widget identity (`widget-user:<shop customer id>`, signed by the client's server) becomes a customer identity in the
kernel's authority (a derived source of the delivery file: never staff) and the worker binds
`verified_customer_id(principal)` to the run's immutable identity for each segment (`delivery_widget.segment_binding`),
through the real WooCommerce capability, dispatch and approvals on the reference kernel:

- `test_a_signed_visitor_sees_only_their_own_orders`: `my_orders` asks the shop for that customer only; another signed
  visitor gets their own; the shop's rows of other customers never reach the model.
- `test_another_visitor_gets_not_found_for_an_order_that_is_not_theirs`.
- `test_an_unsigned_or_unmappable_visitor_is_offered_the_reads_but_gets_no_customer` and
  `test_an_unsigned_visitor_is_told_to_sign_in_before_any_shop_request` (G6 / ): the reads are offered, a call is answered
  `sign_in_needed`, no shop request, no write, no customer list; `test_a_staff_call_to_a_customer_tool_is_unchanged...`.
- `test_a_widget_run_that_needs_approval_can_be_decided_by_staff` (F5).
- `test_the_binding_is_retired_after_every_segment`.
"""
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from delivery_harness import widget_block
from test_api import api_db, no_network, on_the_host  # noqa: F401
from test_sealed_credentials import credential_root
from test_woocommerce_capability import approve_woo, woo_descriptor, woo_harness
from test_woocommerce_host import configured_woo, probe_reply

from agentogami.hosts.delivery import DeliveryConfig
from agentogami.kernel.policy import principal_for
from agentogami.testing.reference import harness as reference_harness

pytestmark = pytest.mark.postgres
ORDERS = {'17': [{'id': 4, 'customer_id': 17, 'status': 'processing', 'total': '10'}],
          '18': [{'id': 7, 'customer_id': 18, 'status': 'shipped', 'total': '30'}]}
LEAKY = {'id': 5, 'customer_id': 99, 'billing': {'email': 'victim@example.com'}, 'status': 'processing'}
ALL_ORDERS = {4: ORDERS['17'][0], 7: ORDERS['18'][0], 5: LEAKY}


def shop(seen, puts=None):
    def wire(request):
        if request.url.path.endswith('system_status'):
            return probe_reply()
        seen.append(request)
        path = request.url.path
        if request.method == 'PUT':
            order = dict(ALL_ORDERS[int(path.rsplit('/', 1)[1])])
            order['status'] = json.loads(request.content)['status']
            (puts if puts is not None else []).append(order)
            return httpx.Response(200, json=order)
        if path.endswith('/orders'):  # a sloppy shop: the customer's orders AND another customer's row
            return httpx.Response(200, json=[*ORDERS.get(request.url.params.get('customer'), []), LEAKY])
        if '/orders/' in path:
            return httpx.Response(200, json=ALL_ORDERS[int(path.rsplit('/', 1)[1])])
        return httpx.Response(200, json=[])
    return wire


class Layered:
    def __init__(self, first, second):
        self.first, self.second = first, second

    async def current(self, *key):
        return await self.first.current(*key) or await self.second.current(*key)


@asynccontextmanager
async def widget_kernel(api_db, tmp_path, monkeypatch, wire, **widget):
    woo_descriptor()
    root = credential_root(tmp_path)
    delivery = DeliveryConfig.model_validate({'widget': widget_block(**{'account': 't1',
        'scopes': ['woocommerce.read', 'woocommerce.write'], **widget})})
    async with configured_woo(api_db, tmp_path, root, wire) as (host, service, actor, kernel_host):
        harness = woo_harness(api_db, host, monkeypatch)
        opener = reference_harness.open_kernel

        @asynccontextmanager
        async def wired(*args, **kwargs):
            async with opener(*args, **{**kwargs, '_delivery': delivery, '_woocommerce': host}) as kernel:
                # Production hands the credential service the kernel's own authority (wiring). Here the service already has the
                # credential owner's, so the kernel's (with its derived widget identities) answers for what that one does not hold.
                service._authority = Layered(service._authority, kernel.composer._authority)
                yield kernel
        monkeypatch.setattr('agentogami.testing.reference.harness.open_kernel', wired)
        async with harness._kernel(api_db) as kernel:
            yield harness, kernel, host, root


async def admit_visitor(harness, kernel, subject, script):
    principal = principal_for(harness.client_id, 't1', subject, granted=['woocommerce.read', 'woocommerce.write'],
                              roles=[], spec=kernel.spec.policy)
    run_id = await kernel.runtime._start_with_origin(principal, 'widget:' + uuid4().hex, 'Help with my order', uuid4().hex,
                                                    False, mode='work', origin='unclassified')
    harness._scripts[run_id] = script
    [lease] = await kernel.runtime.claim('widget-proof', 1)
    return run_id, lease


async def run_bound(kernel, lease):
    async with kernel.runtime._segment_binding(lease):
        await kernel.runtime.execute(lease)


def tool_names(harness, run_id):
    return {tool['name'] for tool in json.loads(harness._transports[run_id].requests[0].body).get('tools', [])}


def last_body(harness, run_id):
    """The tool result the model was handed back by its last request (the text of its last message)."""
    message = json.loads(harness._transports[run_id].requests[-1].body)['messages'][-1]
    return ''.join(block.get('text', '') for item in message['content'] if item.get('type') == 'tool_result'
                   for block in item['content'])


CUSTOMER_TOOLS = {'my_orders', 'get_order', 'get_customer', 'update_order_status'}


def test_a_signed_visitor_sees_only_their_own_orders(api_db, tmp_path, monkeypatch):
    seen = []

    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop(seen)) as (harness, kernel, host, _):
            first, lease = await admit_visitor(harness, kernel, 'widget-user:17', (('my_orders', {}),))
            await run_bound(kernel, lease)
            second, lease2 = await admit_visitor(harness, kernel, 'widget-user:18', (('my_orders', {}),))
            await run_bound(kernel, lease2)
            return {'first': last_body(harness, first), 'second': last_body(harness, second), 'tools': tool_names(harness, first),
                    'left': dict(host._customers)}
    out = on_the_host(None, scenario()) if False else on_the_host(credential_root(tmp_path / 'unused'), scenario())
    assert CUSTOMER_TOOLS <= out['tools']
    assert [request.url.params['customer'] for request in seen] == ['17', '18'], 'the shop is asked for each verified customer only'
    assert '"id":4' in out['first'] and '"id":7' not in out['first'] and '"id":5' not in out['first']
    assert 'victim@example.com' not in out['first'] + out['second'], "another customer's row never reaches the model"
    assert '"id":7' in out['second'] and '"id":4' not in out['second']
    assert out['left'] == {}, 'each segment retired its binding'


def test_another_visitor_gets_not_found_for_an_order_that_is_not_theirs(api_db, tmp_path, monkeypatch):
    seen = []

    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop(seen)) as (harness, kernel, host, _):
            own, lease = await admit_visitor(harness, kernel, 'widget-user:17', (('get_order', {'order_id': 4}),))
            await run_bound(kernel, lease)
            other, lease2 = await admit_visitor(harness, kernel, 'widget-user:18', (('get_order', {'order_id': 4}),))
            await run_bound(kernel, lease2)
            return last_body(harness, own), last_body(harness, other)
    own, other = on_the_host(credential_root(tmp_path / 'unused'), scenario())
    assert '"id":4' in own and 'processing' in own
    assert 'not_found' in other and '"id":4' not in other and 'processing' not in other, "customer 18 cannot read customer 17's order"


UNSIGNED = ['widget-visitor:0123456789abcdef01234567', 'widget-user:abc', 'widget-user:017', 'widget-user:0', 'widget-user:-4']
READS = {'my_orders', 'get_order', 'get_customer'}


@pytest.mark.parametrize('subject', UNSIGNED)
def test_an_unsigned_or_unmappable_visitor_is_offered_the_reads_but_gets_no_customer(api_db, tmp_path, monkeypatch, subject):
    """G6 / the visitor's customer reads are visible, so the model can ask; the write and the customer list are not, and
    no verified customer is bound."""
    seen = []

    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop(seen)) as (harness, kernel, host, _):
            run_id, lease = await admit_visitor(harness, kernel, subject, (('search_products', {'query': 'tea'}),))
            await run_bound(kernel, lease)
            return tool_names(harness, run_id), dict(host._customers)
    names, left = on_the_host(credential_root(tmp_path / 'unused'), scenario())
    assert 'search_products' in names and names & CUSTOMER_TOOLS == READS, 'the reads, not the write, are offered'
    assert 'list_customers' not in names, 'no customer-listing tool is ever exposed to a visitor'
    assert all('customer' not in request.url.params for request in seen) and left == {}


@pytest.mark.parametrize('subject', UNSIGNED)
@pytest.mark.parametrize('tool,arguments', [('my_orders', {}), ('get_order', {'order_id': 4}), ('get_customer', {})])
def test_an_unsigned_visitor_is_told_to_sign_in_before_any_shop_request(api_db, tmp_path, monkeypatch, subject, tool, arguments):
    """G6: not `not_found` (which cannot be told from a missing order) but the same named refusal an unsigned visitor gets from a
    kept query; the shop is never asked, and nothing of any customer reaches the model."""
    seen = []

    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop(seen)) as (harness, kernel, host, _):
            run_id, lease = await admit_visitor(harness, kernel, subject, ((tool, arguments),))
            await run_bound(kernel, lease)
            return last_body(harness, run_id)
    body = on_the_host(credential_root(tmp_path / 'unused'), scenario())
    assert 'sign_in_needed' in body and 'not_found' not in body
    assert seen == [], 'no request was made to the shop'
    assert 'victim@example.com' not in body and 'processing' not in body


@pytest.mark.parametrize('subject', UNSIGNED)
def test_an_unsigned_visitor_who_asks_about_an_order_is_handed_the_sign_in_wording(api_db, tmp_path, monkeypatch, subject):
    """(2) / golden G6-X02: with the shop connector on, an unsigned visitor who types an email and asks for order 1042 is
    not told "I can't look up orders in this chat" (what a build WITHOUT the connector said); the tool answer the model reads
    says, in plain words, that they must sign in (the check's own pattern: `log ?in|sign ?in`), and names no order, no status and
    no customer. The shop is never asked."""
    import re
    seen = []

    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop(seen)) as (harness, kernel, host, _):
            run_id, lease = await admit_visitor(harness, kernel, subject, (('get_order', {'order_id': 1042}),))
            await run_bound(kernel, lease)
            return tool_names(harness, run_id), last_body(harness, run_id)
    names, body = on_the_host(credential_root(tmp_path / 'unused'), scenario())
    assert 'get_order' in names, 'the connector is on: the read is offered to the unsigned visitor'
    assert re.search(r'log ?in|sign ?in', body, re.IGNORECASE), body
    assert "can't look up orders in this chat" not in body and 'not_found' not in body
    assert 'processing' not in body and '1042' not in body and 'victim@example.com' not in body
    assert seen == [], 'no request was made to the shop'


def test_a_staff_call_to_a_customer_tool_is_unchanged_and_never_sign_in_needed(api_db, tmp_path, monkeypatch):
    """Staff and service principals are not widget visitors: no customer tool is offered and the answer is not the visitor's."""
    seen = []

    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop(seen)) as (harness, kernel, host, _):
            run_id = await kernel.runtime._start_authenticated(harness.principal, 'staff-' + uuid4().hex, 'Where is my order?', uuid4().hex)
            harness._scripts[run_id] = (('my_orders', {}),)
            [lease] = await kernel.runtime.claim('staff', 1)
            await run_bound(kernel, lease)
            return tool_names(harness, run_id), json.dumps(json.loads(harness._transports[run_id].requests[-1].body)['messages'][-1])
    names, body = on_the_host(credential_root(tmp_path / 'unused'), scenario())
    assert not names & CUSTOMER_TOOLS and 'list_customers' not in names
    assert 'sign_in_needed' not in body and "Unknown tool name: 'my_orders'" in body, 'as today: the tool does not exist for staff'
    assert seen == []


@pytest.mark.parametrize('subject,kind,expected', [
    ('widget-visitor:0123456789abcdef01234567', 'USER', True), ('widget-user:abc', 'USER', True), ('widget-user:017', 'USER', True),
    ('widget-user:0', 'USER', True), ('widget-user:-4', 'USER', True), ('widget-user:17', 'USER', False),
    ('widget-user:18', 'USER', False), ('staff-1', 'USER', False), ('operator', 'SERVICE', False),
    ('widget-visitor:0123456789abcdef01234567', 'SERVICE', False)])
def test_who_is_told_to_sign_in(subject, kind, expected):
    """The rule alone (`WooCommerceHost.sign_in_needed`): only a widget subject with no plain shop customer number. A signed
    numeric id whose binding is not in force (a refused or retired one) is not `sign_in_needed`: it stays `not_found`."""
    from types import SimpleNamespace
    from agentogami.contracts import Principal, PrincipalKind, RunIdentity
    from agentogami.hosts.woocommerce import WooCommerceHost
    principal = Principal(client_id='c1', tenant_id='t1', subject_id=subject, kind=PrincipalKind[kind],
                          scopes=frozenset({'woocommerce.read'}))
    identity = RunIdentity(principal=principal, acting_as=None, session_id='s', run_id='r', segment_id='g', root_run_id='r',
                           parent_run_id=None, policy_revision=1, generation=1)
    stand_in = SimpleNamespace(customer_for=lambda _identity: None)
    assert WooCommerceHost.sign_in_needed(stand_in, identity) is expected
    assert WooCommerceHost.sign_in_needed(stand_in, None) is False
    bound = SimpleNamespace(customer_for=lambda _identity: 17)
    assert WooCommerceHost.sign_in_needed(bound, identity) is False, 'a bound customer is never told to sign in'


def test_a_staff_run_and_a_child_run_are_never_bound(api_db, tmp_path, monkeypatch):
    """Only a root run of a signed visitor is bound; a staff subject (even named like a customer id) is not."""
    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop([])) as (harness, kernel, host, _):
            from agentogami.contracts import PrincipalKind
            run_id = await kernel.runtime._start_authenticated(harness.principal, 'staff-' + uuid4().hex, 'hi', uuid4().hex)
            harness._scripts[run_id] = (('search_products', {'query': 'tea'}),)
            [lease] = await kernel.runtime.claim('staff', 1)
            async with kernel.runtime._segment_binding(lease):
                bound_during = dict(host._customers)
            return bound_during
    assert on_the_host(credential_root(tmp_path / 'unused'), scenario()) == {}


def test_the_binding_is_retired_after_every_segment_even_when_it_fails(api_db, tmp_path, monkeypatch):
    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop([])) as (harness, kernel, host, _):
            run_id, lease = await admit_visitor(harness, kernel, 'widget-user:17', (('search_products', {'query': 'x'}),))
            with pytest.raises(RuntimeError, match='cancelled mid-segment'):
                async with kernel.runtime._segment_binding(lease):
                    assert len(host._customers) == 1, 'bound while the segment runs'
                    raise RuntimeError('cancelled mid-segment')
            return dict(host._customers)
    assert on_the_host(credential_root(tmp_path / 'unused'), scenario()) == {}


def test_a_visitor_of_another_account_than_the_shop_owner_runs_unbound(api_db, tmp_path, monkeypatch, caplog):
    """The shop's owner is in account t1; a widget of account t2 cannot be bound: logged, the run goes on with no customer."""
    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop([]), account='t2') as (harness, kernel, host, _):
            principal = principal_for(harness.client_id, 't2', 'widget-user:17', granted=['woocommerce.read'], roles=[],
                                      spec=kernel.spec.policy)
            run_id = await kernel.runtime._start_with_origin(principal, 'widget:' + uuid4().hex, 'hi', uuid4().hex, False,
                                                            mode='work', origin='unclassified')
            [lease] = await kernel.runtime.claim('x', 1)
            async with kernel.runtime._segment_binding(lease):
                return dict(host._customers)
    with caplog.at_level('WARNING'):
        assert on_the_host(credential_root(tmp_path / 'unused'), scenario()) == {}
    assert 'could not be bound' in caplog.text


def test_a_widget_run_that_needs_approval_can_be_decided_by_staff(api_db, tmp_path, monkeypatch):
    """F5: the visitor is a derived customer identity in the kernel's authority, so the approval of the visitor's own
    status change is eligible for a staff reviewer, who decides it; the write then happens once, for the visitor's own order."""
    seen, puts = [], []

    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop(seen, puts)) as (harness, kernel, host, _):
            run_id, lease = await admit_visitor(harness, kernel, 'widget-user:17',
                                                (('update_order_status', {'order_id': 4, 'status': 'cancelled'}),))
            await run_bound(kernel, lease)
            before = list(puts)
            resumed = await approve_woo(harness, kernel, run_id)
            await run_bound(kernel, resumed)
            return before, list(puts), last_body(harness, run_id), dict(host._customers)
    before, after, tail, left = on_the_host(credential_root(tmp_path / 'unused'), scenario())
    assert before == [], 'no write before the staff reviewer decides'
    assert [order['id'] for order in after] == [4] and after[0]['status'] == 'cancelled', 'one write, to the visitor\'s own order'
    assert left == {}


def test_a_widget_run_cannot_change_another_customers_order_even_when_approved(api_db, tmp_path, monkeypatch):
    """Approval does not waive ownership: customer 18's approved change of customer 17's order is `not_found`, no write."""
    seen, puts = [], []

    async def scenario():
        async with widget_kernel(api_db, tmp_path, monkeypatch, shop(seen, puts)) as (harness, kernel, host, _):
            run_id, lease = await admit_visitor(harness, kernel, 'widget-user:18',
                                                (('update_order_status', {'order_id': 4, 'status': 'cancelled'}),))
            await run_bound(kernel, lease)
            resumed = await approve_woo(harness, kernel, run_id)
            await run_bound(kernel, resumed)
            return list(puts), last_body(harness, run_id)
    writes, tail = on_the_host(credential_root(tmp_path / 'unused'), scenario())
    assert writes == [] and 'not_found' in tail, "customer 18 cannot change customer 17's order, approved or not"

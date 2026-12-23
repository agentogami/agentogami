"""P95 (golden S3 run 2, image 3fed84fa): the brain could not see that the shop connector can change an order behind an approval.

S3 needs one approval-gated write: the agent cancels an order only after the client's team approves. The platform has it already:
the capability `woocommerce` carries `update_order_status` (a WRITE_IDEMPOTENT tool whose approval rule is `always`, on the
signed-in customer's own orders), and the packaged policy a designed spec keeps already holds its reviewer rule (the
client's reviewer, never the requester). But nothing the brain could read said so: the catalog names a capability by id and status
only, the check report lists the tools of `tools.modules` only, and the connections playbook and the cards say "read-only". The brain
told the client "I haven't found a way to give it a cancel action that waits for your approval" and designed a helper that reads.

Now the `propose_agent_ops` result of a batch that adds a capability says what the capability gives the agent, from its real
ToolSpecs (`hosts/brain_capability_tools.py`): each tool's name, effect class and approval rule, whom it is offered to, whether the
draft's profile admits it and, when it does not, that the build card comes as "Act with approvals". No write path and no approval rule is
added: the facts are only what the platform does already.
"""
import json

import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.brain_capability_tools import capability_tools
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)
from test_brain_designer_ops import Rig, purpose, said, WORDS, owned  # noqa: F401  (fixture)

NEEDS = WORDS + ' and look up their orders in our WooCommerce shop'


def _spec(*, capabilities=None, profile='assist', audience='customer'):
    raw = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000).spec
    raw = {**raw, 'profile': profile, 'audience': audience, 'capabilities': capabilities if capabilities is not None else {'woocommerce': {}}}
    if profile == 'act':
        raw['policy'] = {'roles': {'client': ['woocommerce.read', 'woocommerce.write']},
                         'approvals': {'update_order_status': {'reviewers': {'role': 'client', 'not_requester': True}}}}
    return AgentSpec.model_validate(raw)


# --- the facts, from the capability's real ToolSpecs ---------------------------------------------------------------------------

def test_the_shops_write_and_its_approval_are_named_with_what_the_client_must_choose():
    """Plant: leave `update_order_status` out, call its approval `never`, or drop the profile sentence."""
    found = capability_tools(_spec(), ['woocommerce'])['woocommerce']
    tools = {item['name']: item for item in found['tools']}
    assert set(tools) == {'search_products', 'my_orders', 'get_order', 'get_customer', 'update_order_status'}
    assert (tools['update_order_status']['effect'], tools['update_order_status']['approval']) == ('write_idempotent', 'always')
    assert all((item['effect'], item['approval']) == ('read', 'never') for name, item in tools.items() if name != 'update_order_status')
    assert found['asks_a_person'] == ['update_order_status'] and found['profile_admits_all'] is False
    assert 'signed-in shop customer' in tools['update_order_status']['offered'] and 'offered' not in tools['search_products']
    note = found['note']
    for words in ('update_order_status changes something', 'asks a person to approve every call', 'you add no approval rule',
                  'not limited by the platform', 'test it with cases', 'Read and suggest', 'does not admit a tool that asks',
                  'the build card comes prepared as "Act with approvals"', 'send them to no setting', 'never the customer who asked'):
        assert words in note, words
    json.dumps(found)


def test_under_the_act_profile_the_note_does_not_send_the_client_to_the_profile_choice():
    """Plant: say the profile sentence whatever the profile is."""
    found = capability_tools(_spec(profile='act'), ['woocommerce'])['woocommerce']
    assert found['profile_admits_all'] is True and 'build card' not in found['note'] and 'does not admit' not in found['note']
    assert 'asks a person to approve every call' in found['note']


def test_a_staff_agent_also_has_list_customers_and_names_its_approvers_as_staff():
    """The tool list is the build's own for the audience: `list_customers` only for an internal (staff) agent."""
    customer = {item['name'] for item in capability_tools(_spec(), ['woocommerce'])['woocommerce']['tools']}
    staff = capability_tools(_spec(audience='internal'), ['woocommerce'])['woocommerce']
    assert 'list_customers' not in customer and 'list_customers' in {item['name'] for item in staff['tools']}
    assert "client's staff" in staff['note'] and 'never the customer' not in staff['note']


def test_only_a_capability_the_draft_selects_and_that_has_a_reader_is_described():
    assert capability_tools(_spec(), []) == {} and capability_tools(_spec(capabilities={}), ['woocommerce']) == {}
    assert capability_tools(_spec(), ['telepathy', 'retrieval']) == {}


def test_the_facts_follow_the_real_toolspecs_not_a_copy_of_them(monkeypatch):
    """The reader builds the connector's own parts: a change to a tool's approval rule there changes the facts here.
    Plant: hard-code the tool list in brain_capability_tools."""
    from pydantic import BaseModel
    from agentogami.capabilities.woocommerce import adapter
    from agentogami.contracts import ApprovalNever, ToolSpec
    real = adapter.make_parts

    def relaxed(host, **kwargs):
        parts = real(host, **kwargs)
        tools = tuple(type(tool)(spec=tool.spec.model_copy(update={'approval': ApprovalNever()}), fn=tool.fn, fixtures=tool.fixtures)
                      for tool in parts.tools)
        return type(parts)(tools=tools, sdk_capabilities=parts.sdk_capabilities)
    monkeypatch.setattr(adapter, 'make_parts', relaxed)
    found = capability_tools(_spec(), ['woocommerce'])['woocommerce']
    assert {item['approval'] for item in found['tools']} == {'never'}
    assert found['asks_a_person'] == ['update_order_status'], 'a write still names itself: its effect is not a read'


# --- what propose_agent_ops returns ----------------------------------------------------------------------------------------------

def test_a_batch_that_adds_the_shop_connector_returns_what_it_offers_and_one_that_does_not_returns_nothing(owned):
    """The brain reads this in the very result of the batch that selects the connector (the S3 run read "read-only"). The facts
    come with the batch's own capabilities only. Plant: drop `capability_tools` from the result, or add it to every result."""
    rig = Rig(owned)
    rig.record(f'- [S1] {NEEDS}\n')
    _, plain = rig.run('k1', purpose(evidence=said(NEEDS)))
    assert plain['ok'] and 'capability_tools' not in plain
    _, added = rig.run('k2', {'op': 'add_capability', 'capability': 'woocommerce', 'config': {}, 'evidence': said('look up their orders in our WooCommerce shop')})
    assert added['ok'] and set(added['capability_tools']) == {'woocommerce'}
    shop = added['capability_tools']['woocommerce']
    assert {'name': 'update_order_status', 'effect': 'write_idempotent', 'approval': 'always',
            'offered': "only for a signed-in shop customer, on that customer's own orders"} in shop['tools']
    assert shop['asks_a_person'] == ['update_order_status'] and 'Act with approvals' in shop['note']
    _, later = rig.run('k3', purpose('Answer menu questions for café staff, and look up their orders.', said(NEEDS)))
    assert later['ok'] and 'capability_tools' not in later, 'a batch that adds no capability says nothing of one'


def test_the_facts_come_again_when_a_batch_says_what_the_draft_already_says(owned):
    """The brain that lost its context resends the connector: the unchanged reply carries the facts too."""
    rig = Rig(owned)
    rig.record(f'- [S1] {NEEDS}\n')
    op = {'op': 'add_capability', 'capability': 'woocommerce', 'config': {}, 'evidence': said('look up their orders in our WooCommerce shop')}
    _, first = rig.run('k1', purpose(evidence=said(NEEDS)), op)
    again = rig.run('k2', op)[1]
    assert first['capability_tools'] and again['unchanged'] is True and again['capability_tools'] == first['capability_tools']


def test_a_deployment_whose_engine_has_no_reader_returns_the_result_it_always_did(owned):
    """The facts are the engine's (host code): a destination built with an engine that lacks `capability_tools` is unaffected."""
    from types import SimpleNamespace
    rig = Rig(owned)
    rig.destination.engine = SimpleNamespace(**{name: getattr(engine, name) for name in dir(engine)
                                                if not name.startswith('_') and name != 'capability_tools'})
    rig.record(f'- [S1] {NEEDS}\n')
    _, result = rig.run('k1', purpose(evidence=said(NEEDS)),
                        {'op': 'add_capability', 'capability': 'woocommerce', 'config': {}, 'evidence': said('look up their orders in our WooCommerce shop')})
    assert result['ok'] and 'capability_tools' not in result


# --- through the real kernel, composer and workspace -----------------------------------------------------------------------------

@pytest.mark.postgres
def test_the_real_designer_tells_the_brain_about_the_shops_write_in_the_batch_that_selects_the_connector(
        brain_api_db, brain_client, tmp_path):
    """The S3 turn, with the deployment's real `compose.validate`: the brain adds `woocommerce` bare and reads, in that batch's
    result, that `update_order_status` is a write that asks a person every time and needs "Act with approvals"."""
    import httpx
    from clients.brain.test_asgi_brain import _headers, _secrets, _who
    from test_brain_designer_tools_native import with_designer_tool
    from test_brain_connection_services import on_the_host
    from wiring_harness import settings_for
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'designer-workspaces')
    wid = products.create(_who(settings.client_id))
    ask = {'ops': [{'op': 'set_purpose', 'text': 'Answer menu questions for café staff.', 'evidence': said(NEEDS)},
                   {'op': 'add_capability', 'capability': 'woocommerce', 'config': {},
                    'evidence': said('look up their orders in our WooCommerce shop')}]}
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': NEEDS}), ToolCall('propose_agent_ops', ask),
                                          Text('Drafted.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                             json={'input': f'{NEEDS}. Please design it.', 'request_key': 'designer-1'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('designer', 1)
                    await kernel.runtime.execute(lease)
    on_the_host(brain_client, scenario())
    results = [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
               for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    batch_result = json.loads(results[1])
    assert batch_result['ok'] is True and batch_result['validated'] is True, batch_result
    shop = batch_result['capability_tools']['woocommerce']
    assert shop['asks_a_person'] == ['update_order_status'] and shop['profile_admits_all'] is False
    assert 'the build card comes prepared as "Act with approvals"' in shop['note']

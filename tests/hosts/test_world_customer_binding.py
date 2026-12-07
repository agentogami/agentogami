"""ladder: a 04.98 evaluation world gives a customer agent's shop tools their made-up customer.

The world's runs are the owner's, not a signed visitor's, and a customer agent's order tools exist only for a bound customer (05.53 F6).
Unbound, the pause case of an agent with a shop write could never produce its evidence (the ladder's rung 3: indeterminate). The worker
binds the demo fixture's customer for each segment of a root run; nothing outside a world kernel does, and an internal agent has none."""
import httpx
import pytest
from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401
from test_quality_test_world import _world_client, _world_identity, _world_parts, owned_world_resources  # noqa: F401
from wiring_harness import edit_yaml, key_secrets, settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.delivery_widget import EVALUATION_WORLD_CUSTOMER
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = pytest.mark.postgres


def test_a_customer_agents_world_binds_the_demo_customer_for_a_segment_and_retires_it(api_db, tmp_path, owned_world_resources):
    root = _world_client(tmp_path, writing=True)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    assert client.spec.audience == 'customer'
    model = CensusTransport('anthropic', [Text('Nothing to do')])

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, _ = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                auth = await authenticator_for(kernel)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)), base_url='http://test') as api:
                    started = await api.post('/api/sessions/world-bind/runs', headers=ALICE,
                        json={'input': 'Where is my order?', 'request_key': 'world-bind'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('world-bind', 1)
                    identity = await _world_identity(kernel, lease)
                    assert world.woocommerce.customer_for(identity) is None
                    binder = getattr(kernel.runtime, '_segment_binding', None)
                    assert binder is not None, 'a customer agent in a world has its shop customer bound by the worker'
                    async with binder(lease):
                        assert world.woocommerce.customer_for(identity) == EVALUATION_WORLD_CUSTOMER == 17
                    assert world.woocommerce.customer_for(identity) is None, 'retired with the segment'
    on_the_host(root, scenario())


def test_an_internal_agents_world_has_no_customer_to_bind(api_db, tmp_path, owned_world_resources):
    root = _world_client(tmp_path, writing=True)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(audience='internal'))
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    model = CensusTransport('anthropic', [Text('Nothing to do')])

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, _ = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                assert getattr(kernel.runtime, '_segment_binding', None) is None, 'staff-only: list_customers, never a customer'
    on_the_host(root, scenario())

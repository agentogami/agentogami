"""Settings, Return to an earlier version, of an agent that can change something: a connected API with one action that creates an order.

Version 1 lets the action go through (the client's own words), version 2 asks each time. A version with an action cannot compose under
`assist` at all, which is why its build was prepared as `act` and its card approved under it; the return brings it back the same way,
with every approval rule in force, and says which actions run without asking."""
import json
from dataclasses import replace

import httpx
import pytest

from clients.brain.test_asgi_brain import _headers, _secrets, _who, brain_client  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _configure
from test_database_design_journey import unmarked
from test_http_recipe_selftest import _results, _serve, brain_api_db  # noqa: F401  (fixture)
from agentogami.contracts import SpecRef
from agentogami.kernel.policy.content import policy_hash
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from brain import designer_ops as ops
from tests.hosts.test_typed_rollback import _owner_of, _return_to

pytestmark = pytest.mark.postgres
WORDS = 'Take orders with our shop API and let every order go through at once'
ASK = 'From now on ask me before each order'
OPENAPI = json.dumps({
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.shop.example/v1'}],
    'paths': {'/account': {'get': {'operationId': 'getAccount'}},
              '/orders': {'post': {'operationId': 'createOrder', 'summary': 'Create an order', 'requestBody': {'required': True, 'content': {
                  'application/json': {'schema': {'type': 'object', 'required': ['sku'], 'properties': {'sku': {'type': 'string'}}}}}}}}}})


@pytest.fixture
def two_versions(brain_api_db, brain_client, tmp_path, monkeypatch):  # noqa: F811
    """run(check): builds both versions through the Brain's own tools, then `await check(api, kernel, store, wid, built)`."""
    from agentogami.hosts import http_recipes
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'connectors.write'), 'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}))
    wid, shared = products.create(_who(settings.client_id)), {}
    monkeypatch.setattr(http_recipes, 'create_web_client', lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'id': 42})), trust_env=False))

    def propose(at_once, said):
        return ToolCall('propose_connector', {'name': 'shop_api', 'source': 'openapi', 'text': OPENAPI,
            'operations': ['get_account', 'create_order'], 'runs': {'create_order': {'at_once': at_once, 'said': said}}})

    def design(said, purpose):
        async def call(_):
            staged = json.loads(unmarked(_results(model, 'propose_connector')[-1]))
            shared['modules'] = [*shared.get('modules', ()), staged['module']]
            why = {} if purpose else {'why': 'The owner wants to confirm each order.'}
            return ToolCall('propose_agent_ops', {'ops': [
                *([{'op': 'set_purpose', 'text': 'Take orders with the shop API.', 'evidence': {'kind': 'client_words', 'text': said}}] if purpose else []),
                {'op': 'set_tool', 'module': staged['module'], 'evidence': {'kind': 'client_words', 'text': said}, **why},
                *({'op': 'set_tool', 'module': earlier, 'present': False, 'evidence': {'kind': 'client_words', 'text': said}, **why}
                  for earlier in shared['modules'][:-1])]})
        return call

    async def build(_):
        draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})
    tried = ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_account', 'arguments': {}})
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}), propose(True, WORDS), design(WORDS, True), tried,
        Text('Designed'), build, Text('Built'), propose(False, ASK), design(ASK, False), tried, Text('Designed again'), build, Text('Built again'),
        ToolCall('create_order', {'sku': 'BROWNIE-1'})])   # the restored agent's own run

    def run(check):
        async def scenario():
            async with _serve(settings, client, products, model, _secrets()) as (api, kernel):
                turn, approve = _owner_of(api, kernel, wid)
                store, built = products.store(), {}
                for version, words in enumerate((WORDS, ASK), 1):
                    await turn(f'design-{version}', words)
                    await turn(f'build-{version}', 'Build it')
                    await approve()
                    built[version] = store.status(wid)
                    assert built[version]['spec_current'] == version, _results(model, 'propose_agent_ops')
                await check(api, kernel, store, wid, built)
        run_async(scenario())
    return run


def test_a_version_that_can_change_something_is_returned_to_under_its_own_profile_with_every_approval_rule(two_versions):
    """The owner of an agent that takes orders pressed Return to version 1 and read "Today's rules for agents refuse this version"."""
    async def check(api, kernel, store, wid, built):
        newest = await kernel.composer._snapshot(SpecRef.model_validate(built[2]['spec_ref']))
        assert newest.profile.value == 'act' and newest.policy.approvals
        first = await _return_to(api, wid, 1, 'back-to-1')
        assert first['profile'] == 'act' and first['at_once'] == ['Create an order'], 'the older choice is back, and the page can say so'
        restored = await kernel.composer._snapshot(SpecRef.model_validate(store.status(wid)['spec_ref']))
        assert restored.policy == newest.policy, 'nothing is pruned from the rules a build of today has'
        second = await _return_to(api, wid, 2, 'on-to-2')
        assert second['profile'] == 'act' and second['at_once'] == [], 'the return says that nothing runs without asking'
        again = await kernel.composer._snapshot(SpecRef.model_validate(store.status(wid)['spec_ref']))
        assert policy_hash(again.policy) == policy_hash(newest.policy) and again.tools.modules == newest.tools.modules
        # and the action that asked the client first still asks: the call waits on its card
        started = await api.post(f'/api/workspaces/{wid}/agent/runs', headers=_headers(), json={'input': 'One brownie', 'request_key': 'order'})
        assert started.status_code == 202, started.text
        [lease] = await kernel.runtime._claim_for_worker('returned-agent', 1)
        await kernel.runtime.execute(lease)
        [card] = (await api.get('/api/approvals', headers=_headers())).json()
        assert card['tool'] == 'create_order', card
    two_versions(check)

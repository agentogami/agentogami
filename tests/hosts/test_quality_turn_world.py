"""04.98-T: a later scripted turn of one session reaches the SAME scratch world, and only it.

A conversation's turns are separate runs of one session; the world stays bound to the first turn's run.
A later turn's lease reattaches the fixed resource (`continue_world`), its governed write is authorised
against ITS OWN run, a run of any other session is refused, and the world is dropped only when every
turn of the session has ended. Real host, real approval, real world effect; the provider is the only fake.
"""
import httpx
import pytest

from test_api import ALICE, api_db, no_network, on_the_host
from test_quality_test_world import (_world_client, _world_identity, _world_parts, owned_world_resources)
from wiring_harness import key_secrets, settings_for
from test_api import token_values

from agentogami.contracts import GuardViolation
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


@pytest.mark.postgres
def test_a_later_turn_of_the_same_session_reaches_the_same_world_and_no_other_run_does(
        api_db, tmp_path, monkeypatch, owned_world_resources):
    from test_api import BOB
    root = _world_client(tmp_path, writing=True)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    model = CensusTransport('anthropic', [Text('Noted: the first turn.'), Text('Another session.'),
        ToolCall('update_order_status', {'order_id': 1, 'status': 'cancelled'}),
        Text('The synthetic order is cancelled')])
    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, store = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                auth = await authenticator_for(kernel)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)), base_url='http://test') as api:
                    async def turn(session, text, key):
                        started = await api.post(f'/api/sessions/{session}/runs', headers=ALICE,
                            json={'input': text, 'request_key': key})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        return lease
                    first = await turn('world-turns', 'First question', 'turn-1')
                    record = await world.prepare_demo(first)
                    await kernel.runtime.execute(first)
                    # A run of ANOTHER session is no turn of this world, nor is its own first run again.
                    other = await turn('another-session', 'Unrelated question', 'other-1')
                    with pytest.raises(GuardViolation, match='not a turn of its own session'):
                        await world.continue_world(other, record)
                    with pytest.raises(GuardViolation):
                        await world.continue_world(first, record)
                    await kernel.runtime.execute(other)
                    # The next scripted turn: the same session, a new run, the same ready world.
                    second = await turn('world-turns', 'Cancel my synthetic order1', 'turn-2')
                    assert second.run_id != first.run_id
                    again = await world.continue_world(second, record)
                    assert (again.world_id, again.run_id, again.resource_name) == (
                        record.world_id, record.run_id, record.resource_name)
                    with world.woocommerce._bind_verified_customer(await _world_identity(kernel, second), 17):
                        await kernel.runtime.execute(second)
                    async with world.resources.connection(record.resource_name) as connection:
                        assert await (await connection.execute(
                            f'SELECT status FROM "{record.resource_name}".orders WHERE id=1')).fetchone() == ('pending',)
                    # A turn that is still paused keeps the whole world, though the first run ended.
                    assert not await world.close(record)
                    [pending] = (await api.get('/api/approvals', headers=BOB)).json()
                    approved = await api.post('/api/approvals/' + pending['approval_id'], headers=BOB,
                        json={'decision': 'approve', 'revision': pending['revision']})
                    assert approved.status_code == 200, approved.text
                    [resumed] = await kernel.runtime._claim_for_worker('turn-2-resumed', 1)
                    assert resumed.run_id == second.run_id and resumed.generation > second.generation
                    assert await world.continue_world(resumed, record) == again
                    with world.woocommerce._bind_verified_customer(await _world_identity(kernel, resumed), 17):
                        await kernel.runtime.execute(resumed)
                    async with world.resources.connection(record.resource_name) as connection:
                        assert await (await connection.execute(
                            f'SELECT id,status FROM "{record.resource_name}".orders ORDER BY id')).fetchall() == [
                            (1, 'cancelled'), (2, 'pending')]
                        assert await (await connection.execute(
                            f'SELECT count(*) FROM "{record.resource_name}"._agentogami_effects')).fetchone() == (1,)
                    assert await world.close(record)
                    assert await store.unfinished_worlds(world.scope) == ()
    on_the_host(root, scenario())

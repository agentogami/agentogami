"""05.37 native wiring: the designer router on the real kernel, owner-only, reading engine records.

The unit file (test_brain_designer_review) proves the card's rules over a real evaluation journal; this one proves the
production binding (`designer_cards_router`, mounted by create_app) answers on the real app with the real authenticator, and that a
workspace with a confirmed purpose and no build reads honestly: no spec, no draft, nothing approvable.
"""
import httpx
import pytest
from test_api import ALICE, BOB, api_client, api_db, no_network, on_the_host  # noqa: F401
from test_purpose_confirmation import purpose_ref, seed_needs
from wiring_harness import settings_for

from fastapi.routing import iter_route_contexts
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport
from test_api import key_secrets, token_values


@pytest.mark.postgres
def test_designer_router_serves_the_owner_only_and_reads_engine_records(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [])

    async def scenario():
        products = ProductServices(tmp_path / 'workspaces')
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, products=products) as kernel:
                auth = await authenticator_for(kernel)
                app = create_app(kernel, auth, products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as client:
                    from starlette.requests import Request
                    actor = auth.authenticate(Request({'type': 'http', 'query_string': b'',
                        'headers': [(b'authorization', ALICE['Authorization'].encode())]}))
                    wid = products.create(actor)
                    store = products.owned(actor, wid)
                    seed_needs(store, wid, 'Help café staff answer menu questions.')
                    path = f'/api/workspaces/{wid}/designer/review'
                    assert (await client.get(path)).status_code == 401
                    assert (await client.get(path, headers=BOB)).status_code in (403, 404)
                    read = await client.get(path, headers=ALICE)
                    assert read.status_code == 200, read.text
                    body = read.json()
                    assert body['spec'] is None and body['gates'] is None and body['draft'] is None
                    assert body['can_approve'] is False and body['deliver']['available'] is False
                    # The purpose is confirmed on the build card, so Learn does not wait for it
                    assert body['blockers'] == ['Ask the designer for a design']
                    assert [(item['phase'], item['status']) for item in body['phases']][:3] == [
                        ('understand', 'passed'), ('learn', 'passed'), ('design', 'open')]
                    assert body['current_phase'] == 'design' and body['sources'] == []
                    # the client confirms the purpose through its own card: Learn passes, Design is now what is open
                    ref = 'sha256:' + __import__('hashlib').sha256('Help café staff answer menu questions.'.encode()).hexdigest()
                    assert (await client.post(f'/api/workspaces/{wid}/purpose', headers=ALICE,
                        json={'subject_ref': ref, 'request_id': 'native-purpose'})).status_code == 200
                    after = (await client.get(path, headers=ALICE)).json()
                    assert [(item['phase'], item['status']) for item in after['phases']][:4] == [
                        ('understand', 'passed'), ('learn', 'passed'), ('design', 'open'), ('build', 'blocked')]
                    assert after['blockers'] == ['Ask the designer for a design'] and after['current_phase'] == 'design'
                    # the same read after the purpose text changes: Learn still holds (it never waits for the purpose
                    # card); the confirmation of the old text no longer counts
                    seed_needs(store, wid, 'Help café staff answer menu questions.\nAlso bookings.')
                    changed = (await client.get(path, headers=ALICE)).json()
                    assert changed['phases'][1]['status'] == 'passed' and changed['current_phase'] == 'design'
                    # with no build there is nothing a click could be bound to: both clicks are refused, nothing is written
                    for route, extra in (('review/approval', {'decision': 'confirm'}), ('deliver', {})):
                        refused = await client.post(f'/api/workspaces/{wid}/designer/{route}', headers=ALICE,
                            json={'spec_hash': 'f' * 64, 'request_id': 'native-1', **extra})
                        assert refused.status_code == 409, refused.text
                    assert [e['subject'] for e in store._events(wid) if e['type'].startswith('user_')] == ['needs']   # only the purpose answer
                    assert not model.requests
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_create_app_itself_serves_the_designer_routes(api_db, tmp_path):
    """The router is mounted by create_app (api.py), not by the test: an owner-only 401/404 proves the route exists."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        products = ProductServices(tmp_path / 'workspaces')
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, products=products) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                paths = {route.path for route in iter_route_contexts(app.routes)}
                assert {'/api/workspaces/{ws_id}/designer/review', '/api/workspaces/{ws_id}/designer/deliver',
                        '/api/workspaces/{ws_id}/designer/review/approval', '/api/workspaces/{ws_id}/designer/knowledge',
                        '/api/workspaces/{ws_id}/designer/pages/propose'} <= paths
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as client:
                    assert (await client.get('/api/workspaces/ws_000000000000/designer/review')).status_code == 401
    on_the_host(root, scenario())

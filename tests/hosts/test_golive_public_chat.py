"""The live view gives a client the agent's PUBLIC chat page and widget snippet (`<AGENTOGAMI_PUBLIC_URL>/agents/<slug>/chat`,
`.../widget.js`), only when the platform's gateway serves them (hosts/agent_gateway.py, the visitor's door) and the agent is a customer
agent that is live by the host's one live fact (hosts/live_fact.py). Never a loopback address for a client.

The deployer is the real one (golive_deployer.py) with Docker and HTTP stand-ins, as in test_golive.py; the address is a real row in
Postgres. Each refusal is asserted with the reason Studio shows (`public_chat`)."""
from __future__ import annotations

import json

import pytest
from developer_harness import PUBLIC, SECRET, kernel_of
from tests.hosts.test_golive import Exporter, click, golive_of, requests_of, serve_with_deployer
from tests.hosts.test_golive_deployer import SPEC
from tests.hosts.test_quality_named_risk import principal
from tests.kernel.state.conftest import state_db  # noqa: F401 (fixture)

from starlette.exceptions import HTTPException

from agentogami.hosts.developer_keys import GatewayConfig
from agentogami.hosts.golive import PublicLinkBody
from agentogami.hosts.golive_spool import ServeRequest, atomic_write
from agentogami.hosts.product import ProductServices

pytestmark = pytest.mark.postgres
CONFIG = GatewayConfig(secret=SECRET.encode(), public_url=PUBLIC)
INGRESS = 'agentogami-ingress'


def served(state_db, tmp_path, *, gateway=CONFIG, audience='customer', provider='openrouter', ingress=INGRESS, operator=False,
           edit_state=None, write=True, link=True):
    """Go live on a platform (or not), the deployer serves it, then the live view as the owner (or the operator) reads it."""
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    wid = products.create(alice)
    store = products.owned(alice, wid)

    async def go(engine):
        golive = golive_of(tmp_path, products, alice, audience=audience, exporter=Exporter())
        golive.kernel, golive.gateway = kernel_of(engine, alice.client_id), gateway
        click(store, wid, alice)
        await golive.after_deliver(alice, wid)
        serve_with_deployer(tmp_path, provider_label=provider, **({'ingress_network': ingress} if ingress else {}))
        if edit_state is not None:
            path = tmp_path / 'spool' / 'state' / f'{wid}.json'
            atomic_write(path, json.dumps(edit_state(json.loads(path.read_text()))))
        actor = alice.model_copy(update={'scopes': frozenset({'operator'})}) if operator else alice
        if operator:
            golive.authority.actors[(actor.client_id, actor.tenant_id, actor.subject_id)] = actor
        if link and audience == 'customer' and gateway is not None:
            # The owner turns the public link on (off until then: test_team_chat_platform.py)
            try:
                await golive.set_public_link(actor, wid, PublicLinkBody(request_id='pl-1', on=True))
            except HTTPException:
                pass     # (an agent the platform does not publish now has no link to turn on)
        first = await golive.view(actor, wid, write=write)
        again = await golive.view(actor, wid, write=write)
        async with engine.connect() as conn:
            from sqlalchemy import text
            rows = (await conn.execute(text('SELECT slug FROM agent_addresses WHERE workspace_id = :w'), {'w': wid})).all()
        sent = [ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / 'done' / name).read_text()))
                for name in requests_of(tmp_path, 'done')] or [
                ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))
                for name in requests_of(tmp_path)]
        return first, again, [row[0] for row in rows], sent

    return state_db.run(go)


def test_a_live_customer_agent_on_the_platform_gives_its_owner_the_public_chat_link_and_snippet_never_a_loopback(state_db, tmp_path):
    view, again, slugs, sent = served(state_db, tmp_path)
    [slug] = slugs
    base = f'{PUBLIC}/agents/{slug}'
    assert (view.status, view.public_chat, view.local) == ('live', 'ready', False)
    assert view.chat_url == f'{base}/chat'
    assert view.snippet == f'<script src="{base}/widget.js" data-key="{view.public_key}" data-host="{base}" async></script>'
    assert '127.0.0.1' not in view.model_dump_json() and 'localhost' not in view.model_dump_json()
    assert PUBLIC not in view.allowed_origins, "the platform's own page is not one of the person's websites"
    assert again.chat_url == view.chat_url, "the address is made once and kept"
    assert [request.allowed_origins for request in sent] == [(PUBLIC,)], "the agent is told the platform's page may open sessions"


def test_the_operator_is_given_the_public_link_too_and_keeps_the_servers_own_api_address(state_db, tmp_path):
    view, _, [slug], _ = served(state_db, tmp_path, operator=True)
    assert view.chat_url == f'{PUBLIC}/agents/{slug}/chat' and view.api_url.startswith('http://127.0.0.1:')
    assert f'src="{PUBLIC}/agents/{slug}/widget.js"' in view.snippet and PUBLIC not in view.allowed_origins


def test_an_agent_served_before_the_public_chat_says_restart_needed_and_gives_no_link(state_db, tmp_path):
    def before(state):
        return {**state, 'allowed_origins': [item for item in state['allowed_origins'] if item != PUBLIC]}

    view, _, _, _ = served(state_db, tmp_path, edit_state=before)
    assert (view.status, view.public_chat, view.chat_url, view.snippet) == ('live', 'restart_needed', None, None)


def test_an_agent_started_with_another_gateway_secret_or_off_the_ingress_says_restart_needed(state_db, tmp_path):
    rotated = served(state_db, tmp_path / 'r', edit_state=lambda state: {**state, 'gateway_sha256': '0' * 64})[0]
    off_ingress = served(state_db, tmp_path / 'i', ingress=None)[0]
    for view in (rotated, off_ingress):
        assert (view.status, view.public_chat, view.chat_url, view.snippet) == ('live', 'restart_needed', None, None)


def test_a_server_without_the_platforms_gateway_settings_says_off_and_gives_no_link(state_db, tmp_path):
    view, _, slugs, sent = served(state_db, tmp_path, gateway=None, ingress=None)
    assert (view.status, view.public_chat, view.chat_url, view.snippet, slugs) == ('live', 'off', None, None, [])
    assert '127.0.0.1' not in view.model_dump_json() and [request.allowed_origins for request in sent] == [()]


def test_a_stand_in_model_an_internal_agent_and_a_stopped_one_get_no_public_chat(state_db, tmp_path):
    local = served(state_db, tmp_path / 'l', provider='offline-smoke')[0]
    assert (local.status, local.local, local.public_chat, local.chat_url, local.snippet) == ('live', True, None, None, None)
    internal, _, slugs, sent = served(state_db, tmp_path / 'n', audience='internal')
    assert (internal.public_chat, internal.chat_url, internal.snippet, slugs) == ('internal', None, None, [])
    assert [request.allowed_origins for request in sent] == [(PUBLIC,)], \
        "an internal agent opens a session only to the platform's own page (its team chat), no website"
    stopped = served(state_db, tmp_path / 's', edit_state=lambda state: {**state, 'status': 'stopped', 'serving': None})[0]
    assert (stopped.public_chat, stopped.chat_url, stopped.snippet) == (None, None, None)


def before_the_click(state_db, tmp_path, *, gateway, audience='customer'):
    """The live view the Go live card reads before the person clicks (nothing is serving yet)."""
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    wid = products.create(alice)

    async def go(engine):
        golive = golive_of(tmp_path, products, alice, audience=audience, exporter=Exporter())
        golive.kernel, golive.gateway = kernel_of(engine, alice.client_id), gateway
        return await golive.view(alice, wid)

    return state_db.run(go)


def test_before_go_live_the_card_is_told_whether_this_server_has_a_public_link_switch(state_db, tmp_path):
    """A server without the developer gateway has no public-link switch: the agent's chat page answers as soon as it is live, so the
    Go live card must not promise "off until you turn on the link". `public_chat='off'` is that fact, given before the click too."""
    without = before_the_click(state_db, tmp_path / 'a', gateway=None)
    assert (without.public_chat, without.public_link_notice) == ('off', None)
    with_gateway = before_the_click(state_db, tmp_path / 'b', gateway=CONFIG)
    assert (with_gateway.public_chat, with_gateway.public_link_notice is not None) == (None, True)
    team = before_the_click(state_db, tmp_path / 'c', gateway=None, audience='internal')
    assert team.public_chat is None, 'a team agent has no public link to speak of'

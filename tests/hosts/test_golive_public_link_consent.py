"""Go live of a customer agent also turns its public link on, when the click carried the person's consent to the notice the
Go live card showed (`PUBLIC_LINK_NOTICE`: anyone who has the link can use the agent without signing in).

- The consent is the digest of the notice (`public_link_notice`, offered by the live view before the click) sent with the person's
  own Go live request. It is recorded on the workspace ledger as a `user_confirmed` of its own subject (`public-link`), bound to the
  exact build and the notice's digest, and the address is switched on with who and when.
- No consent (an older Studio), another notice's digest, a team agent, a service principal: the agent goes live, the link stays off,
  nothing is recorded.
- The person's own choice wins: once they switched the link themselves, a later Go live never switches it back. Stop and Start keep it.
"""
from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import pytest
from developer_harness import PUBLIC, SECRET, kernel_of
from starlette.exceptions import HTTPException
from tests.hosts.test_golive import Exporter, click, golive_of, serve_with_deployer
from tests.hosts.test_golive_deployer import SPEC, export_zip
from tests.hosts.test_quality_named_risk import principal
from tests.kernel.state.conftest import state_db  # noqa: F401 (fixture)

from agentogami.contracts import PrincipalKind
from agentogami.hosts.developer_keys import GatewayConfig
from agentogami.hosts.golive import PUBLIC_LINK_NOTICE, PUBLIC_LINK_NOTICE_SHA256, PublicLinkBody, StartBody, StopBody
from agentogami.hosts.product import ProductServices
from agentogami.hosts.spec_approval import PUBLIC_LINK_SUBJECT, public_link_ref, spec_approval_state

pytestmark = pytest.mark.postgres
CONFIG = GatewayConfig(secret=SECRET.encode(), public_url=PUBLIC)
INGRESS = 'agentogami-ingress'
ROOT = Path(__file__).resolve().parents[2]


def go_live(state_db, tmp_path, *, audience='customer', consent=PUBLIC_LINK_NOTICE_SHA256, who=None, after=None):
    """The view before the click, the person's Go live click (with or without the link's consent), the deployer serves it,
    then `after(golive, alice, wid)` and the owner's view; the address rows and the link's ledger state."""
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    wid = products.create(alice)
    store = products.owned(alice, wid)

    async def go(engine):
        data = export_zip(audience=audience, knowledge=False) if audience == 'internal' else None
        golive = golive_of(tmp_path, products, alice, audience=audience, exporter=Exporter() if data is None else Exporter(data=data))
        golive.kernel, golive.gateway = kernel_of(engine, alice.client_id), CONFIG
        before = await golive.view(alice, wid)
        click(store, wid, alice)
        refused = None
        if consent is not None:
            try:
                await golive.link_at_golive(who or alice, wid, consent, 'd1')
            except HTTPException as error:
                refused = error.status_code
        await golive.after_deliver(alice, wid)
        serve_with_deployer(tmp_path, provider_label='openrouter', ingress_network=INGRESS)
        if after is not None:
            await after(golive, alice, wid)
        view = await golive.view(alice, wid)
        async with engine.connect() as conn:
            from sqlalchemy import text
            rows = [dict(row) for row in (await conn.execute(text(
                'SELECT slug, public_chat, public_chat_by FROM agent_addresses WHERE workspace_id = :w'), {'w': wid})).mappings()]
        ledger = spec_approval_state(store, wid, alice, public_link_ref(alice, SPEC, PUBLIC_LINK_NOTICE_SHA256),
                                     subject=PUBLIC_LINK_SUBJECT)
        return before, view, rows, ledger, refused

    return state_db.run(go)


def test_the_notice_digest_is_the_sha256_of_the_notice_studio_shows_in_english():
    import json
    assert PUBLIC_LINK_NOTICE_SHA256 == hashlib.sha256(PUBLIC_LINK_NOTICE.encode('utf-8')).hexdigest()
    shown = json.loads((ROOT / 'ui/src/i18n/messages/redesign.en.json').read_text(encoding='utf-8'))['card.golive.givesPublic']
    assert shown == PUBLIC_LINK_NOTICE, 'the sentence on the Go live card is the notice the consent is bound to'
    persian = json.loads((ROOT / 'ui/src/i18n/messages/redesign.fa.json').read_text(encoding='utf-8'))['card.golive.givesPublic']
    assert persian and persian != shown


def test_go_live_with_the_shown_notice_turns_the_public_link_on_and_records_the_consent(state_db, tmp_path):
    before, view, rows, ledger, refused = go_live(state_db, tmp_path)
    assert before.public_link_notice == PUBLIC_LINK_NOTICE_SHA256, 'the card is offered the notice before the click'
    assert refused is None
    [row] = rows
    assert (view.status, view.public_chat, view.public_link) == ('live', 'ready', 'on')
    assert view.chat_url == f'{PUBLIC}/agents/{row["slug"]}/chat' and view.snippet
    assert row['public_chat'] is True and row['public_chat_by'] == 'u1', 'switched on with the person who clicked'
    assert ledger.approved and ledger.event_id, 'the consent is a user_confirmed of its own subject, bound to the build and notice'
    assert view.public_link_notice is None, 'once live, nothing more to consent to'


def test_go_live_without_the_consent_goes_live_with_the_link_off(state_db, tmp_path):
    """An older Studio sends no consent: no silent one is assumed."""
    _, view, rows, ledger, _ = go_live(state_db, tmp_path, consent=None)
    assert (view.status, view.public_link, view.chat_url, view.snippet) == ('live', 'off', None, None)
    assert [row['public_chat'] for row in rows] == [False] and not ledger.approved and ledger.event_id is None


def test_a_consent_to_another_notice_turns_nothing_on(state_db, tmp_path):
    other = hashlib.sha256(b'Something else was shown.').hexdigest()
    _, view, rows, ledger, refused = go_live(state_db, tmp_path, consent=other)
    assert refused is None, 'the Go live itself stands'
    assert (view.status, view.public_link, view.chat_url) == ('live', 'off', None)
    assert [row['public_chat_by'] for row in rows] == [None] and not ledger.approved


def test_a_team_agent_gets_no_public_link_from_go_live(state_db, tmp_path):
    before, view, rows, ledger, refused = go_live(state_db, tmp_path, audience='internal')
    assert before.public_link_notice is None, 'a team agent is offered no public link'
    assert refused is None and view.status == 'live' and view.public_link is None and view.chat_url is None
    assert rows == [] and not ledger.approved


def test_a_service_principal_cannot_turn_the_link_on_at_go_live(state_db, tmp_path):
    """Invariant 1: a model's or a tool's principal is refused, and nothing is recorded."""
    service = principal().model_copy(update={'kind': PrincipalKind.SERVICE})
    _, view, rows, ledger, refused = go_live(state_db, tmp_path, who=service)
    assert refused == 403
    assert view.public_link == 'off' and [row['public_chat'] for row in rows] == [False] and not ledger.approved


def test_the_person_turns_it_off_and_a_later_go_live_does_not_turn_it_back_on(state_db, tmp_path):
    async def off_then_again(golive, alice, wid):
        await golive.set_public_link(alice, wid, PublicLinkBody(request_id='pl-off', on=False))
        await golive.link_at_golive(alice, wid, PUBLIC_LINK_NOTICE_SHA256, 'd2')    # a repeated Go live click
    _, view, rows, _, _ = go_live(state_db, tmp_path, after=off_then_again)
    assert (view.public_link, view.chat_url, view.snippet) == ('off', None, None)
    assert [row['public_chat'] for row in rows] == [False]


def test_stop_and_start_keep_the_link_on(state_db, tmp_path):
    async def stop_start(golive, alice, wid):
        await golive.stop(alice, wid, StopBody(request_id='s1'))
        serve_with_deployer(tmp_path, provider_label='openrouter', ingress_network=INGRESS)
        await golive.start(alice, wid, StartBody(request_id='g1'))
        serve_with_deployer(tmp_path, provider_label='openrouter', ingress_network=INGRESS)
    _, view, rows, _, _ = go_live(state_db, tmp_path, after=stop_start)
    assert (view.status, view.public_link) == ('live', 'on') and view.chat_url
    assert [row['public_chat'] for row in rows] == [True]


def test_only_host_routes_for_a_persons_click_switch_the_public_chat():
    """No model, tool or spool path reaches the switch: its one writer is called only from golive.py (the person's switch and
    the Go live consent)."""
    callers = []
    for base in ('agentogami', 'clients'):
        for path in (ROOT / base).rglob('*.py'):
            if 'tests' in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and getattr(node.func, 'id', getattr(node.func, 'attr', None)) == 'set_public_chat':
                    callers.append(path.relative_to(ROOT).as_posix())
    assert sorted(set(callers)) == ['agentogami/hosts/golive.py']

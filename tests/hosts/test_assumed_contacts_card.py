"""The build card lists, under "I assumed", a phone number or an address the Brain wrote into the instructions and nobody gave; approved with
the card, it is what the self-test's checker reads as approved. On the real host with a scripted Brain (Postgres, offline)."""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401
from test_invited_person_journey import NEWCOMER, WORDS, _design_script, _prepare, journey

from agentogami.capabilities.knowledge.ingest import chunk_document
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore
from agentogami.contracts import TenantScope
from agentogami.hosts import assumed_contacts
from agentogami.hosts.brain_knowledge_cards import DEFAULT_INDEX
from agentogami.hosts.quality_judge import approved_assumptions
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.policy import scope_of
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

TYPED = f'{WORDS}. Our phone is (020) 7946-0123.'
# The first number is typed above and the second is on the agent's page, each written another way; that page's own address is given too
STATED = (f'{WORDS}. People can call +44 20 7946 0123, for returns call +44 20 7946 0555, or 020 7946 0999 at night. They can write to '
          'help@shop.example, or to sales@shop.example. All contacts: https://www.shop.example/contact.')
LISTED = [{'kind': 'phone', 'value': '020 7946 0999'}, {'kind': 'email', 'value': 'sales@shop.example'}]


async def _page(engine, scope, wid, address, body, *, create=False):
    store, name = KnowledgeStore(engine), f'https://{address}'
    if create:
        await store.create_index(DEFAULT_INDEX, scope=scope, model_id='embed-test', dimensions=768)
    vector = EmbeddingVector('embed-test', 768, (1.0,) + (0.0,) * 767)
    await store.replace_source(DEFAULT_INDEX, f'{wid}-page', scope=scope, kind='page', source=name, content_sha256='7' * 64, workspace_id=wid,
                               chunks=[KnowledgeChunk(f'{wid}-{n}', text, vector) for n, text in enumerate(chunk_document(name, body), 1)])


@pytest.mark.postgres
def test_the_card_lists_the_contacts_nobody_gave_and_its_approval_covers_them(brain_api_db, brain_client, tmp_path, monkeypatch):  # noqa: F811
    settings, client, products = _prepare(monkeypatch, brain_api_db, brain_client, tmp_path)
    shared = {'email': NEWCOMER}
    needs, recorded, _, drafted, build = _design_script(shared, products, settings)[:5]
    draft = ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': STATED, 'evidence': {'kind': 'client_words', 'text': WORDS}}]})
    model = CensusTransport('anthropic', [needs, recorded, draft, drafted, build, Text('Built'), Text('Noted')])

    async def scenario():
        async with journey(settings, client, products, model) as run:
            browser = await run.browser(NEWCOMER)
            wid = shared['wid'] = await run.workspace(browser)
            shared['actor'] = principal = await run.principal(NEWCOMER)
            scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
            await _page(run.host.engine, scope, wid, 'shop.example/contact', 'Write to HELP@shop.example. Returns: ۰۲۰-۷۹۴۶ (۰۵۵۵).', create=True)
            # the attack: another agent of the same person knows the address; this one does not
            await _page(run.host.engine, scope, 'ws-another', 'other.example/contact', 'Write to sales@shop.example.')
            await run.turn(browser, wid, 'needs', TYPED)
            await run.turn(browser, wid, 'design')
            await run.turn(browser, wid, 'build')
            [card] = [item for item in (await browser.get('/api/approvals')).json() if item['tool'] == 'brain.build_agent']
            shown = json.loads(card['description'])['card']
            assert shown['assumed_contacts'] == LISTED and 'assumed' not in shown

            # the client goes on writing while the card waits, also the very number: the card is still theirs to approve
            wrote = await browser.post(f'/api/sessions/brain:{wid}/runs', json={'input': 'At night it is 020 7946 0999.', 'request_key': 'more'})
            assert wrote.status_code in (202, 409), wrote.text
            decided = await browser.post(f"/api/approvals/{card['approval_id']}", json={'decision': 'approve', 'revision': card['revision']})
            assert decided.status_code == 200, decided.text
            for lease in await run.kernel.runtime.claim('invited-journey', 2):
                await run.kernel.runtime.execute(lease)
            assert products.store().status(wid)['spec_ref'], 'the approved build was made'
            async with run.kernel.host.units(scope_of(principal)) as uow:
                assert await approved_assumptions(uow.session, scope, card['approval_id']) == (
                    'People can call 020 7946 0999.', 'People can write to sales@shop.example.')
                assert await approved_assumptions(uow.session, scope, 'another-approval') == ()
    run_async(scenario())


@pytest.mark.postgres
def test_a_check_that_cannot_be_made_lists_nothing_and_never_holds_the_build(brain_api_db, brain_client, tmp_path, monkeypatch):  # noqa: F811
    settings, client, products = _prepare(monkeypatch, brain_api_db, brain_client, tmp_path)
    shared, asked = {'email': NEWCOMER}, []
    needs, recorded, _, drafted, build = _design_script(shared, products, settings)[:5]
    draft = ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': STATED, 'evidence': {'kind': 'client_words', 'text': WORDS}}]})
    model = CensusTransport('anthropic', [needs, recorded, draft, drafted, build])

    async def unreadable(*args):
        asked.append(args)
        raise RuntimeError('the knowledge cannot be read')
    monkeypatch.setattr(assumed_contacts, '_not_in_the_knowledge', unreadable)

    async def scenario():
        async with journey(settings, client, products, model) as run:
            browser = await run.browser(NEWCOMER)
            wid = shared['wid'] = await run.workspace(browser)
            shared['actor'] = await run.principal(NEWCOMER)
            for text in ('needs', 'design', 'build'):
                await run.turn(browser, wid, text)
            [card] = [item for item in (await browser.get('/api/approvals')).json() if item['tool'] == 'brain.build_agent']
            assert asked and 'assumed_contacts' not in json.loads(card['description'])['card']
    run_async(scenario())

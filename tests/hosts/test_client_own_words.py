"""Words shown as the client's are words the client typed.

The brief of a "Start building" card is the Brain's text, sent as the agent's first message (`platform_text`). It was read as the
person's: "You said" stood above it, and the self-test took its sentences as their requests. Real Postgres, scripted model.
"""
import pytest
from clients.brain.test_asgi_brain import _headers, brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_home_conversation import drive, home_api, person

from agentogami.hosts.brain_designer_facts import KernelLearnFacts
from agentogami.hosts.improvement_history import read_history
from agentogami.hosts.quality_client_requests import own_words, platform_marks, typed_until
from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async
from brain import designer_ops as ops

HOME = 'I run a watch workshop. Customers ask what a repair costs; they send a photo of the watch.'
BRIEF = 'Customer chat for a workshop. Visitors attach a photo or PDF of the watch. Flag an address that is not a public one.'
TYPED = 'Please also answer in Spanish.'


@pytest.mark.postgres
def test_the_brains_brief_is_never_the_clients_words_and_what_they_typed_here_or_at_home_is(brain_api_db, brain_client, tmp_path):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Ok.')] * 4) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            store = products.owned(alice, wid)
            runs = []
            for who, path, body in (
                    ('alice', '/api/home/runs', {'input': HOME}),
                    ('bob', '/api/home/runs', {'input': 'Words of another person of the same account.'}),
                    ('alice', f'/api/sessions/brain:{wid}/runs', {'input': BRIEF, 'platform_text': BRIEF}),
                    ('alice', f'/api/sessions/brain:{wid}/runs', {'input': TYPED})):
                started = await api.post(path, headers=_headers(who), json={**body, 'request_key': f'k-{len(runs)}'})
                assert started.status_code == 202, started.text
                runs.append(started.json()['run_id'])
                await drive(kernel)
            marks = platform_marks(store, wid)
            # a message the platform wrote whole is kept as a blank, which nothing can be quoted from
            assert await own_words(kernel.host.units, alice, wid, marks) == (HOME, '', TYPED)
            # what the self-test's cases are written from and graded against: the brief is not the person's request
            assert await typed_until(kernel, products, alice, wid, runs[-1]) == ('', TYPED)

            quotes = {'typed at Home': 'they send a photo of the watch', 'typed here': 'also answer in Spanish',
                      'the brief': 'Flag an address that is not a public one', 'another person': 'Words of another person'}
            with store.writer(wid):
                path = store._proposal_path(wid, ops.DRAFT_PATH)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(ops.dumps(_draft(wid, quotes)), encoding='utf-8')
            rows = await KernelLearnFacts(kernel, products, None).evidence(alice, wid)
            assert {row.setting: row.not_exact for row in rows} == {
                'typed at Home': False, 'typed here': False, 'the brief': True, 'another person': True}
            [block] = (await read_history(kernel, store, alice, wid)).versions
            assert {change.why: change.not_exact for change in block.changes} == {row.setting: row.not_exact for row in rows}
    run_async(scenario())


def _draft(wid, quotes):
    from agentogami.hosts.brain_designer_ops import new_draft
    draft = new_draft(wid, model='m:main', max_output_tokens=1000, currency='USD', per_run=1.0)
    return draft.model_copy(update={'evidence': tuple(
        ops.EvidenceEntry(setting=name, value='v', kind='client_words', evidence=quote, tile='purpose') for name, quote in quotes.items()),
        'history': tuple(ops.HistoryEntry(seq=n, batch=n, part='prompt', setting='purpose', what='changed', why=name, kind='client_words',
                                          evidence=quote, before='a', after='b') for n, (name, quote) in enumerate(quotes.items(), 1))})


def test_words_that_cannot_be_checked_are_not_said_to_be_the_clients():
    from agentogami.hosts.brain_designer_facts import not_typed
    entry = ops.EvidenceEntry(setting='purpose', value='v', kind='client_words', evidence=HOME, tile='purpose')
    page = ops.EvidenceEntry(setting='tone', value='v', kind='page', evidence='a page', tile='purpose')
    assert run_async(not_typed(None, None, None, 'w', (entry, page))) == frozenset({HOME})


@pytest.mark.parametrize('part', ['visitor_documents', 'self_test_rigour'])
def test_the_build_card_says_whether_the_client_typed_the_words_it_shows(monkeypatch, part):
    """Off the event loop, as the card is made (a worker thread asks the loop the messages are read on)."""
    import asyncio

    from agentogami.hosts import buildspec_destination as module
    from agentogami.hosts import client_words, quality_client_requests
    from brain.client_words import Said

    async def typed(units, principal, workspace_id, marks):
        return Said(HOME), Said(TYPED), Said('Test it thoroughly', 'How should I test it?', chose=True)
    monkeypatch.setattr(client_words, 'client_said', typed)
    monkeypatch.setattr(quality_client_requests, 'platform_marks', lambda store, wid: {})

    def card(words):
        return {part: {'value': 'on', 'from_words': words}, 'purpose': 'p'}

    async def scenario():
        from types import SimpleNamespace
        me = SimpleNamespace(_loop=asyncio.get_running_loop(), store=None, workspace_id='w', principal=None, routes=SimpleNamespace(units=None))
        own = await asyncio.to_thread(module._own_words, me, card('They send a photo of the watch.'))
        brief = await asyncio.to_thread(module._own_words, me, card(BRIEF))
        clicked = await asyncio.to_thread(module._own_words, me, card('test it thoroughly'))
        assert clicked[part]['own_words'] is True and clicked[part]['chose'] is True and 'chose' not in own[part] and 'chose' not in brief[part]
        unread = module._own_words(me, card(HOME))   # on the loop itself nothing can be read: not said to be theirs
        assert (own[part]['own_words'], brief[part]['own_words'], unread[part]['own_words']) == (True, False, False)
        assert own[part]['from_words'] == 'They send a photo of the watch.' and own['purpose'] == 'p'
        assert module._own_words(me, {'purpose': 'p', part: None}) == {'purpose': 'p', part: None}
    run_async(scenario())

"""A person can start a new Home conversation (brain-first-studio §3.1 amended, BF.6).

The Home session is `home:<h>` for generation 0 (every existing conversation, unchanged) and `home:<h>:<n>` for generation n >= 1.
The generation is one row per person in `home_generations` (migration 0049), written only by `hosts/home_conversation.py`. A new
conversation bumps it by compare-and-set on the session the person is leaving, so a double click or a second tab makes one bump.
Real Postgres, the packaged brain client, a scripted model (no live call).
"""
from __future__ import annotations

import asyncio

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_home_conversation import drive, home_api, person, runs_of
from sqlalchemy import text

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts import home_conversation
from agentogami.hosts.home_conversation import home_session_id, is_home_session, refuse_reserved_session
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async

GEN0 = 'home:4f58bd68f8fee9af86c1377ebbbf05e6'   # sha256("home|dev|t1|u1")[:32]: today's id, computed outside the code


def user(client_id='dev', tenant='t1', subject='u1', kind=PrincipalKind.USER):
    return Principal(client_id=client_id, tenant_id=tenant, subject_id=subject, kind=kind, scopes=frozenset())


def test_generation_zero_keeps_todays_exact_id_and_later_generations_stay_under_home():
    alice = user()
    assert home_session_id(alice) == GEN0 and home_session_id(alice, 0) == GEN0
    assert home_session_id(alice, 1) == GEN0 + ':1' and home_session_id(alice, 12) == GEN0 + ':12'
    # still the reserved namespace: a caller naming any generation is the foreign 404
    for n in (0, 1, 12):
        with pytest.raises(Exception, match='no owned session'):
            refuse_reserved_session(home_session_id(alice, n))
        assert is_home_session(alice, home_session_id(alice, n))
    # one canonical spelling per generation, and never another person's, another tenant's or a non-person's
    for wrong in (GEN0 + ':0', GEN0 + ':01', GEN0 + ':x', GEN0 + ':', GEN0 + ':1:2', GEN0 + ':-1', GEN0[:-1], 'home:' + 'a' * 32):
        assert not is_home_session(alice, wrong), wrong
    for other in (user(subject='u2'), user(tenant='t2'), user(client_id='other')):
        assert not is_home_session(other, home_session_id(alice, 3))
    assert not is_home_session(user(kind=PrincipalKind.SERVICE), home_session_id(user(kind=PrincipalKind.SERVICE), 1))


async def generation(kernel, alice):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(text('SELECT generation FROM home_generations WHERE client_id = :c AND tenant_id = :t '
                                        'AND subject_id = :s'), {'c': alice.client_id, 't': alice.tenant_id, 's': alice.subject_id})).scalar_one_or_none()


async def say(api, kernel, text_in, key, who='alice'):
    started = await api.post('/api/home/runs', headers=_headers(who), json={'input': text_in, 'request_key': key})
    assert started.status_code == 202, started.text
    await drive(kernel)
    return started.json()['run_id']


def test_a_new_conversation_shows_a_fresh_home_and_the_old_runs_stay_in_the_database(brain_api_db, brain_client, tmp_path):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Old answer.'), Text('New answer.')]) as (api, kernel, _, _, s):
            alice = person(s.client_id)
            await say(api, kernel, 'old question', 'n-1')
            saved = (await api.get('/api/home/transcript', headers=_headers())).json()
            assert saved['session_id'] == home_session_id(alice, 0)
            made = await api.post('/api/home/conversations', headers=_headers(), json={'session_id': saved['session_id']})
            assert made.status_code == 200, made.text
            assert made.json() == {'session_id': home_session_id(alice, 1)} and await generation(kernel, alice) == 1
            fresh = (await api.get('/api/home/transcript', headers=_headers())).json()
            assert fresh['messages'] == [] and fresh['latest_run_id'] is None and fresh['session_id'] is None
            run_id = await say(api, kernel, 'new question', 'n-2')
            [row] = await runs_of(kernel, home_session_id(alice, 1))
            assert row['run_id'] == run_id and row['mode'] == 'chat'
            assert len(await runs_of(kernel, home_session_id(alice, 0))) == 1, 'the old conversation is kept, unlisted'
            now = (await api.get('/api/home/transcript', headers=_headers())).json()
            texts = [p['text'] for m in now['messages'] for p in m['parts'] if p['kind'] == 'text']
            assert texts == ['new question', 'New answer.'] and now['session_id'] == home_session_id(alice, 1)
            # the person's own home reads and layer-7 count follow the new session (is_home_session accepts the generation)
    run_async(scenario())


def test_a_later_generation_session_still_gets_the_home_reads(brain_api_db, brain_client, tmp_path):
    script = [Text('one.'), ToolCall('list_my_agents', {}), Text('two.')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, _, model, s):
            await say(api, kernel, 'first', 'g-1')
            await api.post('/api/home/conversations', headers=_headers(), json={'session_id': home_session_id(person(s.client_id), 0)})
            await say(api, kernel, 'second', 'g-2')
            body = model.requests[-1].body.decode()
            assert '## Workspace home' in body, 'the generation-1 run is still a Home run (layer 7)'
            assert 'Agents: 0 (drafts 0, being built 0, built and not live 0, live 0, needing the client 0, unavailable 0)' in body
    run_async(scenario())


def test_a_new_conversation_is_refused_while_a_home_run_is_not_finished(brain_api_db, brain_client, tmp_path):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Done.')]) as (api, kernel, _, _, s):
            alice = person(s.client_id)
            started = await api.post('/api/home/runs', headers=_headers(), json={'input': 'working', 'request_key': 'b-1'})
            assert started.status_code == 202, 'admitted, never driven: still nonterminal (I10)'
            refused = await api.post('/api/home/conversations', headers=_headers(), json={'session_id': home_session_id(alice, 0)})
            assert refused.status_code == 409, refused.text
            assert await generation(kernel, alice) in (None, 0)
            await drive(kernel)
            done = await api.post('/api/home/conversations', headers=_headers(), json={'session_id': home_session_id(alice, 0)})
            assert done.status_code == 200 and done.json() == {'session_id': home_session_id(alice, 1)}
    run_async(scenario())


def test_another_person_can_neither_bump_nor_name_a_home_generation(brain_api_db, brain_client, tmp_path):
    """Attack: B (same tenant) and C (another tenant, the same subject id) post A's session id; nothing moves."""
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('A.')]) as (api, kernel, _, _, s):
            alice = person(s.client_id)
            await say(api, kernel, 'mine', 'x-1')
            for who in ('bob', 'carol'):
                for body in ({'session_id': home_session_id(alice, 0)}, {'session_id': home_session_id(alice, 1)}):
                    refused = await api.post('/api/home/conversations', headers=_headers(who), json=body)
                    assert refused.status_code == 404, (who, body, refused.text)
            for body in ({'session_id': 'brain:ws_000000000000'}, {'session_id': 'report:x'}, {'session_id': 'home:' + '0' * 32}):
                assert (await api.post('/api/home/conversations', headers=_headers(), json=body)).status_code == 404, body
            for body in ({}, {'session_id': 5}, {'session_id': GEN0, 'extra': 1}):
                assert (await api.post('/api/home/conversations', headers=_headers(), json=body)).status_code == 422, body
            assert (await api.post('/api/home/conversations', json={'session_id': GEN0})).status_code == 401
            assert await generation(kernel, alice) in (None, 0), 'no generation moved'
            assert (await api.get('/api/home/transcript', headers=_headers())).json()['session_id'] == home_session_id(alice, 0)
    run_async(scenario())


def test_a_double_new_conversation_makes_one_generation(brain_api_db, brain_client, tmp_path):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('A.')]) as (api, kernel, _, _, s):
            alice = person(s.client_id)
            await say(api, kernel, 'mine', 'd-1')
            body = {'session_id': home_session_id(alice, 0)}
            first, second = await asyncio.gather(*(api.post('/api/home/conversations', headers=_headers(), json=body) for _ in range(2)))
            assert (first.status_code, second.status_code) == (200, 200), (first.text, second.text)
            assert first.json() == second.json() == {'session_id': home_session_id(alice, 1)}
            assert await generation(kernel, alice) == 1
            again = await api.post('/api/home/conversations', headers=_headers(), json=body)   # a stale tab
            assert again.status_code == 200 and again.json() == {'session_id': home_session_id(alice, 1)}
            assert await generation(kernel, alice) == 1
    run_async(scenario())


def test_a_new_conversation_with_nothing_to_leave_changes_nothing(brain_api_db, brain_client, tmp_path):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, []) as (api, kernel, _, _, s):
            alice = person(s.client_id)
            made = await api.post('/api/home/conversations', headers=_headers(), json={'session_id': home_session_id(alice, 0)})
            assert made.status_code == 200 and made.json() == {'session_id': home_session_id(alice, 0)}
            assert await generation(kernel, alice) in (None, 0)
    run_async(scenario())


def test_the_home_transcript_is_the_newest_runs_with_a_cursor_to_the_earlier_ones(brain_api_db, brain_client, tmp_path, monkeypatch):
    monkeypatch.setattr(home_conversation, 'HOME_TRANSCRIPT_RUNS', 2)

    async def scenario():
        script = [Text(f'answer {n}') for n in range(1, 6)]
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, _, _, s):
            runs = [await say(api, kernel, f'question {n}', f'c-{n}') for n in range(1, 6)]

            def texts(body):
                return [p['text'] for m in body['messages'] for p in m['parts'] if p['kind'] == 'text']
            newest = (await api.get('/api/home/transcript', headers=_headers())).json()
            assert texts(newest) == ['question 4', 'answer 4', 'question 5', 'answer 5']
            assert newest['latest_run_id'] == runs[4] and newest['earlier'] == runs[3], 'the cursor is the oldest run shown'
            middle = (await api.get('/api/home/transcript', headers=_headers(), params={'before': newest['earlier']})).json()
            assert texts(middle) == ['question 2', 'answer 2', 'question 3', 'answer 3'] and middle['earlier'] == runs[1]
            oldest = (await api.get('/api/home/transcript', headers=_headers(), params={'before': middle['earlier']})).json()
            assert texts(oldest) == ['question 1', 'answer 1'] and oldest['earlier'] is None
            # a conversation inside the cap has no cursor
            assert (await api.get('/api/home/transcript', headers=_headers(), params={'before': runs[1]})).json()['earlier'] is None
            # attack: a cursor that is not this person's Home run (a foreign one, one of a past generation, garbage) is a 404
            assert (await api.get('/api/home/transcript', headers=_headers('bob'), params={'before': runs[3]})).status_code == 404
            assert (await api.get('/api/home/transcript', headers=_headers(), params={'before': 'run_nope'})).status_code == 404
            await api.post('/api/home/conversations', headers=_headers(), json={'session_id': newest['session_id']})
            assert (await api.get('/api/home/transcript', headers=_headers(), params={'before': runs[3]})).status_code == 404
    run_async(scenario())


def test_the_home_transcript_says_when_its_newest_run_started_so_the_page_can_greet_afresh(brain_api_db, brain_client, tmp_path):
    """Quick win 9 (UI review 2026-11-29): Home does not replay a conversation from days ago as if it were now. The page needs the age
    of the last turn; the host gives it as the newest run's creation time (never a model's claim), null for an empty conversation."""
    from datetime import datetime, timedelta, timezone

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Answer one.')]) as (api, kernel, _, _, s):
            empty = (await api.get('/api/home/transcript', headers=_headers())).json()
            assert empty['latest_at'] is None
            run_id = await say(api, kernel, 'a question', 'age-1')
            saved = (await api.get('/api/home/transcript', headers=_headers())).json()
            stamp = datetime.fromisoformat(saved['latest_at'].replace('Z', '+00:00'))
            assert stamp.tzinfo is not None and abs(datetime.now(timezone.utc) - stamp) < timedelta(minutes=5)
            async with kernel.host.engine.connect() as conn:
                created = (await conn.execute(text('SELECT created_at FROM runs WHERE run_id = :r'), {'r': run_id})).scalar_one()
            assert stamp == created.replace(tzinfo=created.tzinfo or timezone.utc), 'the stored creation time of the newest run'
            assert saved['latest_run_id'] == run_id
    run_async(scenario())


def test_the_cap_is_a_documented_net_new_parameter():
    assert home_conversation.HOME_TRANSCRIPT_RUNS == 20
    from pathlib import Path
    rows = (Path(__file__).parents[2] / 'docs' / 'REFERENCE-PARAMETERS.md').read_text(encoding='utf-8')
    assert 'HOME_TRANSCRIPT_RUNS' in rows


def test_a_new_conversation_cannot_slip_between_a_home_start_reading_the_generation_and_admitting_its_run(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """F5 (review): two tabs. Tab 1 reads generation 0 and is about to admit a run; tab 2 asks for a new conversation in between.
    Without the lock, tab 2 bumped to 1 and tab 1's run landed in generation 0: paid, stored and invisible. Now the start holds the
    generation row (FOR SHARE) across admission, so the bump waits for it and then, finding an unfinished run, is refused 409."""
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Before.'), Text('During.')]) as (api, kernel, _, _, s):
            alice = person(s.client_id)
            await say(api, kernel, 'first', 'i-1')
            reached, release = asyncio.Event(), asyncio.Event()
            real = kernel.runtime._start_authenticated

            async def paused(*args, **kwargs):
                reached.set()
                await release.wait()
                return await real(*args, **kwargs)
            monkeypatch.setattr(kernel.runtime, '_start_authenticated', paused)
            start = asyncio.ensure_future(api.post('/api/home/runs', headers=_headers(), json={'input': 'second', 'request_key': 'i-2'}))
            await asyncio.wait_for(reached.wait(), 10)   # tab 1 has read generation 0 and not yet admitted its run
            bump = asyncio.ensure_future(api.post('/api/home/conversations', headers=_headers(), json={'session_id': home_session_id(alice, 0)}))
            done, _ = await asyncio.wait({bump}, timeout=1.0)
            assert not done, f'the new conversation did not wait for the start in flight: {[t.result().text for t in done]}'
            release.set()
            started, bumped = await asyncio.gather(start, bump)
            assert started.status_code == 202, started.text
            assert bumped.status_code == 409, bumped.text
            assert await generation(kernel, alice) in (None, 0)
            assert len(await runs_of(kernel, home_session_id(alice, 0))) == 2, 'the second run is in the conversation on screen'
            await drive(kernel)
            seen = (await api.get('/api/home/transcript', headers=_headers())).json()
            texts = [p['text'] for m in seen['messages'] for p in m['parts'] if p['kind'] == 'text']
            assert texts == ['first', 'Before.', 'second', 'During.']
    run_async(scenario())


def test_a_home_start_completes_with_a_pool_of_one_connection(brain_api_db, brain_client, tmp_path, monkeypatch):
    """R2-1 (review; S4a, F05.10): the pin must not hold a connection of the pool that admission needs. A start whose operational
    pool has ONE connection and no overflow completes: the generation row is held on the separate binding pool, as binding_guard does."""
    from sqlalchemy.ext.asyncio import create_async_engine
    from agentogami.hosts import bootstrap as bootstrap_module
    from agentogami.kernel.state.namespace_schemas import configure_test_namespaces
    made = []

    def finite_engine(url, **_pool_sizing):
        engine = create_async_engine(url, pool_size=2 if made else 1, max_overflow=0, pool_timeout=3, pool_pre_ping=True,
                                     isolation_level='READ COMMITTED')
        made.append(engine)
        return configure_test_namespaces(engine, url)
    monkeypatch.setattr(bootstrap_module, 'make_engine', finite_engine)

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Hello.')]) as (api, kernel, _, _, s):
            assert made[0].pool.size() == 1, 'the operational pool has one connection'
            started = await asyncio.wait_for(api.post('/api/home/runs', headers=_headers(), json={'input': 'hi', 'request_key': 'p-1'}), 60)
            assert started.status_code == 202, started.text
            again = await asyncio.wait_for(api.post('/api/home/runs', headers=_headers(), json={'input': 'hi', 'request_key': 'p-1'}), 60)
            assert again.json() == started.json(), 'a replay is the same run'
            refused = await asyncio.wait_for(api.post('/api/home/conversations', headers=_headers(),
                json={'session_id': home_session_id(person(s.client_id), 0)}), 60)
            assert refused.status_code == 409, 'the run just admitted is not finished'
            # the two-tab case on the same pool: a bump waiting for a start must not hold the operational connection that start needs
            reached, release = asyncio.Event(), asyncio.Event()
            real = kernel.runtime._start_authenticated

            async def paused(*args, **kwargs):
                reached.set()
                await release.wait()
                return await real(*args, **kwargs)
            monkeypatch.setattr(kernel.runtime, '_start_authenticated', paused)
            start = asyncio.ensure_future(api.post('/api/home/runs', headers=_headers(), json={'input': 'two', 'request_key': 'p-2',
                                                                                              'supersede': True}))
            await asyncio.wait_for(reached.wait(), 10)
            bump = asyncio.ensure_future(api.post('/api/home/conversations', headers=_headers(),
                json={'session_id': home_session_id(person(s.client_id), 0)}))
            await asyncio.sleep(0.5)   # the bump is waiting on the generation row
            release.set()
            second, bumped = await asyncio.wait_for(asyncio.gather(start, bump), 60)
            assert second.status_code in (202, 409) and bumped.status_code == 409, (second.text, bumped.text)
            assert second.status_code != 503 and 'unavailable' not in second.text, 'the start was not starved of a connection'
    run_async(scenario())


def test_home_transcript_keeps_the_design_transcripts_fields_without_importing_it_at_module_level() -> None:
    """The served host loads home_conversation (is_home_session); its allow-list keeps workspace_transcripts out, so
    HomeTranscript writes BrainTranscript's fields itself. They must not drift apart (release-gate catch on ccd5255c)."""
    from agentogami.hosts.home_conversation import HomeTranscript
    from agentogami.hosts.workspace_transcripts import BrainTranscript
    for name, field in BrainTranscript.model_fields.items():
        assert name in HomeTranscript.model_fields, name
        assert HomeTranscript.model_fields[name].annotation == field.annotation, name
    assert HomeTranscript.model_config == BrainTranscript.model_config
    source = __import__("pathlib").Path(__import__("agentogami.hosts.home_conversation", fromlist=["x"]).__file__).read_text()
    top = [line for line in source.splitlines() if line.startswith(("from agentogami.hosts", "import agentogami.hosts"))]
    assert top == [], f"home_conversation imports host modules at module level: {top}"

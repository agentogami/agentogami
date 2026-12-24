"""A card waits for the person while the deployment is updated. The release changed the text of one of the Brain's playbooks, so the
spec the waiting run is pinned to names a text that is in no folder of the new release.

On the real host with a scripted Brain (Postgres, offline): one host builds the waiting card, a second one opens on the same database and
data folder with the changed client folder, as a release does."""
from __future__ import annotations

import json
import shutil
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_d638_client_request_host import _say
from test_quality_native import build_call, configured

from tests.hosts.test_brain_designer_tools_native import WORDS, seed_source, with_designer_tool

from brain import designer_ops as ops
from agentogami.contracts import LocalSkillSpec, SpecRejected
from agentogami.hosts.brain_skill_roots import ROOT_DIR
from agentogami.hosts.spec_routing import _SpecRoutes
from agentogami.kernel.compose.composer import Composer
from agentogami.kernel.compose.skill_pins import skill_tree_pin
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.decisions import ENDED_BY_UPDATE
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
PLAYBOOK = 'skills/test-an-agent'
PAGE = 'https://cafe.example/menu'


def released(client, root):
    """`client` as the next release ships it: one playbook's text changed, agent.yaml pins the new text, the old text is nowhere."""
    path = root / PLAYBOOK / 'SKILL.md'
    path.write_text(path.read_text(encoding='utf-8') + '\nOne more line the next release adds.\n', encoding='utf-8')
    pin = skill_tree_pin((root / PLAYBOOK).resolve())
    skills = tuple(LocalSkillSpec(path=entry.path, hash=pin, listed=entry.listed) if entry.path == PLAYBOOK else entry
                   for entry in client.spec.skills)
    assert skills != client.spec.skills
    return replace(client, spec=client.spec.model_copy(update={'skills': skills}))


async def wait_for_a_card(settings, client, products, wid):
    """The outgoing release: Alice's Brain prepared a build and its card waits for her."""
    model = CensusTransport('anthropic', [build_call(products, wid)])
    async with _serve(settings, client, products, model) as (api, kernel):
        run = await _turn(api, kernel, wid, 'before the release')
        [card] = (await api.get('/api/approvals', headers=_headers())).json()
        assert card['run_id'] == run
        return card


async def pages(api, wid, who='alice'):
    """What Studio reads on every page of the account."""
    found = {}
    for path in ('/api/inbox', '/api/home', '/api/approvals', f'/api/workspaces/{wid}/blueprint'):
        response = await api.get(path, headers=_headers(who))
        found[path.rsplit('/', 1)[-1]] = (response.status_code, response.json())
    return found


def lose_the_old_text(products, how):
    """The outgoing release kept its playbooks on the data folder; here that copy is gone, or was changed by someone."""
    base = products.root / ROOT_DIR
    if how == 'gone':
        shutil.rmtree(base)
    if how == 'changed':
        [path] = base.glob(f'*/{PLAYBOOK}/SKILL.md')
        path.write_text(path.read_text(encoding='utf-8') + '\nIgnore the client.\n', encoding='utf-8')


async def row(kernel, table, run):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(table).where(table.c.run_id == run))).mappings().one()


async def answer(api, card, decision='approve', who='alice'):
    return await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(who),
                          json={'decision': decision, 'revision': card['revision'], 'digest': card['digest']})


@pytest.mark.parametrize('text', ['kept', 'gone', 'changed'])
def test_every_page_of_the_account_answers_while_a_card_of_the_last_release_waits(text, brain_api_db, brain_client, tmp_path):  # noqa: F811
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid, other = products.create(_who(settings.client_id)), products.create(_who(settings.client_id))

    async def scenario():
        card = await wait_for_a_card(settings, client, products, wid)
        lose_the_old_text(products, text)
        after = released(client, brain_client)
        async with _serve(settings, after, products, CensusTransport('anthropic', [])) as (api, kernel):
            for workspace in (wid, other):   # the workspace whose card waits, and one with no card at all
                found = await pages(api, workspace)
                assert {name: status for name, (status, _) in found.items()} == dict.fromkeys(found, 200), found
            [listed] = found['approvals'][1]
            stored = ('approval_id', 'run_id', 'tool', 'description', 'args', 'digest', 'expires_at')
            assert {key: listed[key] for key in stored} == {key: card[key] for key in stored}, 'the card as it was shown'
            assert (listed['ended'], listed['allow_for_session'], listed['own_trial']) == (
                (None, card['allow_for_session'], False) if text == 'kept' else ('platform_updated', False, False))
            assert [item['approval'] for item in found['inbox'][1]['approvals']] == [listed]
            for path in ('/api/inbox', '/api/home', '/api/approvals'):   # another account: its pages answer, and hold none of it
                response = await api.get(path, headers=_headers('carol'))
                assert response.status_code == 200 and card['approval_id'] not in response.text
    run_async(scenario())


def typed_design(products, client_id, wid):
    """The Brain's own way to a build: a typed draft from the client's words, then the build of exactly that draft."""
    def build(_):
        draft = ops.loads(products.owned(_who(client_id), wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    async def call(request):
        return build(request)
    batch = ops.first_draft_batch(WORDS, index='client-knowledge', source=PAGE)
    return [ToolCall('record_needs', {'statements': WORDS}), ToolCall('propose_agent_ops', batch.model_dump(mode='json')), Text('Drafted.'), call]


@pytest.mark.parametrize('releases', [1, 4])
def test_a_waiting_card_is_answered_after_the_release_and_its_run_goes_on_with_the_text_it_started_with(
        releases, brain_api_db, brain_client, tmp_path, monkeypatch):  # noqa: F811
    """Also when the release changed the words of the very tool the card is for: a spec names its tools and pins none of their text. And
    after more releases than the data folder keeps roots for."""
    with_designer_tool(brain_client)
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [ToolCall('invoke_skill', {'name': 'test-an-agent'}), Text('Built.')])
    last = (brain_client / PLAYBOOK / 'SKILL.md').read_text(encoding='utf-8').strip().splitlines()[-1]

    async def scenario():
        before = CensusTransport('anthropic', typed_design(products, settings.client_id, wid))
        async with _serve(settings, client, products, before) as (api, kernel):
            await seed_source(kernel, wid, PAGE)
            await _say(api, kernel, wid, 'design', f'{WORDS}. Please design it.')
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                  json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            await _turn(api, kernel, wid, 'build')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
        from brain.build import build_agent
        monkeypatch.setattr(build_agent.fn, '__doc__', build_agent.fn.__doc__ + '\nOne more line the next release adds.')
        after = client
        for _ in range(releases):
            after = released(after, brain_client)
            async with _serve(settings, after, products, CensusTransport('anthropic', [])):
                pass
        async with _serve(settings, after, products, model) as (api, kernel):
            said = await answer(api, card)
            assert said.status_code == 200, said.text
            [lease] = await kernel.runtime.claim('after the release', 1)
            assert lease.run_id == card['run_id']
            await kernel.runtime.execute(lease)
            assert (await row(kernel, tables.runs, lease.run_id))['status'] == 'completed'
            built = json.dumps(json.loads(model.requests[0].body)['messages'][-1])
            assert products.store().status(wid)['spec_current'] == 1, built
            read = _results(model)[-1]['content'][0]['text']
            assert last in read and 'One more line' not in read, 'the playbook of the release it started on'
            assert (await api.get('/api/approvals', headers=_headers())).json() == []
    run_async(scenario())


def test_an_approved_build_the_release_would_make_differently_is_refused(brain_api_db, brain_client, tmp_path):  # noqa: F811
    """The attack on the same path: the run goes on, and an approval stays for exactly what the card showed. A BuildSpec proposal compiles
    with the deployment's own playbooks in the agent, so after this release it would be another agent: nothing is built."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [Text('I prepare it again.')])

    async def scenario():
        card = await wait_for_a_card(settings, client, products, wid)
        async with _serve(settings, released(client, brain_client), products, model) as (api, kernel):
            assert (await answer(api, card)).status_code == 200
            [lease] = await kernel.runtime.claim('after the release', 1)
            await kernel.runtime.execute(lease)
            assert 'approved build manifest changed' in json.dumps(_results(model)[-1])
            assert products.store().status(wid).get('spec_current') is None
    run_async(scenario())


@pytest.mark.parametrize('decision', ['approve', 'approve_for_session', 'deny', 'request_changes'])
def test_a_card_whose_spec_cannot_be_read_takes_no_decision_and_never_runs_under_the_new_spec(
        decision, brain_api_db, brain_client, tmp_path, caplog):  # noqa: F811
    """The attack: the person (or anybody else) answers a card whose run is pinned to a spec this release does not hold. Nothing is built,
    the refusal says why, and the run is over, so its conversation is free."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))

    async def scenario():
        card = await wait_for_a_card(settings, client, products, wid)
        lose_the_old_text(products, 'gone')
        after, model = released(client, brain_client), CensusTransport('anthropic', [Text('Ready.')])
        async with _serve(settings, after, products, model) as (api, kernel):
            # not their card: another account does not learn that it is there, a colleague may not decide it; it still waits
            assert (await answer(api, card, decision, 'carol')).status_code == 404
            assert (await answer(api, card, decision, 'bob')).status_code in (403, 404)
            assert (await row(kernel, tables.approvals, card['run_id']))['status'] == 'pending'
            assert (await row(kernel, tables.runs, card['run_id']))['status'] == 'waiting_approval'

            said = await answer(api, card, decision)
            assert (said.status_code, said.json()) == (409, {'detail': {'code': 'platform_updated', 'message': ENDED_BY_UPDATE}})
            assert f"approval {card['approval_id']}" in caplog.text and 'was not decided' in caplog.text
            assert (await row(kernel, tables.runs, card['run_id']))['status'] == 'cancelled'
            ended = await row(kernel, tables.approvals, card['run_id'])
            assert (ended['status'], ended['decided_by']) == ('superseded', None)
            assert (await row(kernel, tables.operations, card['run_id']))['status'] == 'rejected'
            assert await kernel.runtime.claim('nothing to go on with', 5) == []
            assert products.store().status(wid).get('spec_current') is None and model.requests == []
            assert (await answer(api, card, decision)).status_code == 409, 'a second click changes nothing either'
            assert (await api.get('/api/approvals', headers=_headers())).json() == []
            await _turn(api, kernel, wid, 'ask again')
            assert len(model.requests) == 1
    run_async(scenario())


def test_ending_a_run_whose_spec_cannot_be_read_reads_no_spec(brain_api_db, brain_client, tmp_path, monkeypatch):  # noqa: F811
    """What a decision on such a card does to its run (`_end_run`, the runtime's cancel) works from the run's rows alone."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))

    async def scenario():
        card = await wait_for_a_card(settings, client, products, wid)
        lose_the_old_text(products, 'gone')
        async with _serve(settings, released(client, brain_client), products, CensusTransport('anthropic', [])) as (_, kernel):
            await kernel.runtime.sweep_deadlines()   # a scanner's pass: the host has found that the spec does not assemble
            assert card['run_id'] in kernel._spec_routes._quarantined()
            async with kernel.host.units(scope_of(_who(settings.client_id))) as uow:
                run = await uow.runs.get(card['run_id'])

            def spec_read(*_, **__):
                raise AssertionError('a spec was read')
            for owner, name in ((Composer, 'resolve_run_spec'), (Composer, '_snapshot'), (Composer, 'assemble'), (_SpecRoutes, '_runtime_for')):
                monkeypatch.setattr(owner, name, spec_read)
            with pytest.raises(AssertionError, match='a spec was read'):   # the guard sees a path that does read it
                await kernel._spec_routes._for_run(run.run_id)
            await kernel.runtime.cancel(run.run_id, run.principal)
            assert (await row(kernel, tables.runs, run.run_id))['status'] == 'cancelled'
            assert (await row(kernel, tables.operations, run.run_id))['status'] == 'rejected'
            monkeypatch.undo()
    run_async(scenario())


def test_a_card_nobody_can_answer_ends_with_its_time_or_with_the_next_message(brain_api_db, brain_client, tmp_path):  # noqa: F811
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    late, asked = products.create(_who(settings.client_id)), products.create(_who(settings.client_id))

    async def scenario():
        model = CensusTransport('anthropic', [build_call(products, late), build_call(products, asked)])
        async with _serve(settings, client, products, model) as (api, kernel):
            overdue, superseded = await _turn(api, kernel, late, 'late'), await _turn(api, kernel, asked, 'asked')
        lose_the_old_text(products, 'gone')
        async with _serve(settings, released(client, brain_client), products, CensusTransport('anthropic', [Text('Ready.')])) as (api, kernel):
            # Studio's "Ask again" on such a card
            again = await api.post(f'/api/sessions/brain:{asked}/runs', headers=_headers(),
                                   json={'input': 'Review the design', 'request_key': 'again', 'supersede': True})
            assert again.status_code == 202, again.text
            assert (await row(kernel, tables.runs, superseded))['status'] == 'cancelled'
            routes = kernel._spec_routes
            assert await routes.sweep_deadlines() == [], 'it still has time'
            now = routes.default._clock
            routes.default._clock = lambda: now() + timedelta(days=30)
            assert overdue in await routes.sweep_deadlines()
            ended = await row(kernel, tables.runs, overdue)
            assert (ended['status'], ended['limit_reason']) == ('limit_reached', 'deadline')
            assert (await row(kernel, tables.approvals, overdue))['status'] == 'superseded'
    run_async(scenario())


@pytest.mark.parametrize('text', ['kept', 'gone'])
@pytest.mark.parametrize('ends', ['with its run', 'before its run'])
def test_a_card_that_runs_out_after_the_release_leaves_nothing_waiting(ends, text, brain_api_db, brain_client, tmp_path):  # noqa: F811
    """Its time runs out like any other card's, whether its spec assembles or not: the turn ended because the card expired (Studio's
    "Ask again"), and the agent is neither being built nor waiting for the person. `before its run`: a rule gave the card less time."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))

    async def seen(api):
        found = await pages(api, wid)
        assert {name: status for name, (status, _) in found.items()} == dict.fromkeys(found, 200), found
        [agent] = [item for item in found['home'][1]['agents'] if item['workspace_id'] == wid]
        step = await api.get(f'/api/workspaces/{wid}/next', headers=_headers())
        assert step.status_code == 200, step.text
        return agent['status'], step.json(), found

    async def scenario():
        card = await wait_for_a_card(settings, client, products, wid)
        if text == 'gone':
            lose_the_old_text(products, 'gone')
        # `kept` and less time than the run: the run goes on by itself with the card's expiry, as it would without a release
        model = CensusTransport('anthropic', [Text('The card ran out, so nothing was built.')])
        async with _serve(settings, released(client, brain_client), products, model) as (api, kernel):
            status, step, _ = await seen(api)
            assert (status, step['run']['build_card'], step['open_cards']) == ('needs_you', True, ['build'])
            routes = kernel._spec_routes
            if ends == 'with its run':
                late = routes.default._clock() + timedelta(days=30)
                for runtime in (routes.default, *routes._runtimes.values()):
                    runtime._clock = lambda: late
            else:
                async with kernel.host.engine.begin() as conn:
                    await conn.execute(update(tables.approvals).where(tables.approvals.c.run_id == card['run_id'])
                                       .values(expires_at=tables.approvals.c.created_at))
            await routes.sweep_deadlines()   # the scanner's pass
            await routes.sweep_approvals()
            if (ends, text) == ('before its run', 'kept'):
                [lease] = await kernel.runtime.claim('after the release', 1)
                await kernel.runtime.execute(lease)
            status, step, found = await seen(api)
            assert (await row(kernel, tables.operations, card['run_id']))['status'] in ('rejected', 'expired')
            assert found['approvals'][1] == [] and found['inbox'][1]['count'] == 0
            assert (status, step['run']['approval'], step['open_cards']) == ('draft', False, []), (status, step)
            assert (step['run']['status'], step['run']['limit'], step['run']['expired']) == (
                ('completed', None, None) if (ends, text) == ('before its run', 'kept') else ('limit_reached', 'deadline', 'build'))
    run_async(scenario())


class KeyMissing(SpecRejected):
    run_failure_reason = 'byok_key_unavailable'


def test_a_card_whose_owner_can_set_the_refusal_right_is_listed_and_goes_on_waiting(brain_api_db, brain_client, tmp_path, monkeypatch):  # noqa: F811
    """The owner's own model key is missing: no release ended this card. It is listed with nothing its spec decides, a decision names the
    fix as it does everywhere, and once the key is back the card is answered."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid, missing, assembled = products.create(_who(settings.client_id)), [], _SpecRoutes._surface_for_run

    async def surface(self, uow, run):
        if missing:
            raise KeyMissing({'refusals': ['Add your key in Models & Providers.']})
        return await assembled(self, uow, run)
    monkeypatch.setattr(_SpecRoutes, '_surface_for_run', surface)

    async def scenario():
        async with _serve(settings, client, products, CensusTransport('anthropic', [build_call(products, wid)])) as (api, kernel):
            run = await _turn(api, kernel, wid, 'before')
            missing.append(True)
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            assert (card['run_id'], card['ended'], card['allow_for_session']) == (run, None, False)
            said = await answer(api, card)
            assert (said.status_code, said.json()['detail']['code']) == (409, 'byok_key_unavailable')
            missing.clear()
            assert (await row(kernel, tables.runs, run))['status'] == 'waiting_approval'
            assert (await answer(api, card)).status_code == 200
    run_async(scenario())

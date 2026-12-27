"""Studio redesign slice 6: `GET /api/workspaces/{id}/next`, one read of where an agent stands for the status strip and Home.

On real records (Postgres, offline): the projection equals what the review card says at each step (built, approved, Go live clicked),
and only the workspace's current human owner reads it: a service or trigger principal (what a model or a tool acting through the API
is) and another person get 404 and see none of it. The mapping of the other reads (the live view, the page choice, the designer's run)
and the cards that wait for the person are pure functions, pinned here without a database.
"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from agentogami.contracts import LimitReason, Principal, PrincipalKind
from agentogami.hosts.agent_next import AgentNext, NextBuilt, NextLive, NextReads, NextRun, agent_next_router, live_of, open_cards_of, pages_of, run_of
from agentogami.hosts.brain_designer import DesignerFlow, FinalTestView, designer_router
from tests.capabilities.test_quality_report_rollup import V1
from tests.hosts.test_brain_designer_review import Facts
from tests.hosts.test_d780_go_live_after_build import ALICE, _built
from tests.hosts.test_quality_named_risk import Authority, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401

SERVICE = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.SERVICE, scopes=frozenset())
TRIGGER = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.TRIGGER, scopes=frozenset())
# The owner's ids on a token that is no longer the current one (other scopes than the session the authority holds now).
STALE = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset({'stale'}))


def app_of(engine, products, owner, caller=None):
    """The review card's routes and `/next` on one bare app, with a bearer token for `caller` (the owner by default)."""
    caller = caller or owner

    class Auth:
        def authenticate(self, request, allow_query_token=False):
            from agentogami.hosts.auth import Unauthorized
            if request.headers.get('authorization') != 'Bearer alice':
                raise Unauthorized('no token')
            return caller

        async def current(self, client, tenant, subject):
            return await Authority(owner).current(client, tenant, subject)
    evaluation = host(engine, products, owner)
    evaluation.authority = Auth()
    flow = DesignerFlow(evaluation, units=evaluation.units, facts=Facts())
    app = FastAPI()
    app.include_router(designer_router(flow, evaluation.authority))
    app.include_router(agent_next_router(NextReads(flow), evaluation.authority))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')


def _same_facts(card, found, version):
    """What the strip reads from the review card, said by `/next` the same way."""
    assert found['workspace_id'] == card['workspace_id']
    pending = [item for item in card['sources'] if item['kind'] == 'connection' and item['state'] == 'pending' and not item['saved']]
    assert found['key'] == (pending[0]['service'] or pending[0]['key'] if pending else None)
    if card['spec'] is None:
        assert found['built'] is None
        return
    assert found['built'] == {'changed': False, 'version': version, 'approved': card['approval']['approved'],
                              'approvable': card['can_approve'] and not card['approval']['approved'],
                              'can_go_live': card['deliver']['available'], 'clicked': card['deliver']['clicked'], 'test': card['test'],
                              'self_test': card['self_test'], 'improving': card['improving']}


@pytest.mark.postgres
def test_next_says_what_the_review_card_says_before_and_after_the_persons_clicks(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice, V1, approved=False)
    store._write_status(wid, {**store.status(wid), 'spec_current': 1})

    async def scenario(engine):
        async with app_of(engine, products, alice) as client:
            async def both():
                card = await client.get(f'/api/workspaces/{wid}/designer/review', headers=ALICE)
                found = await client.get(f'/api/workspaces/{wid}/next', headers=ALICE)
                assert card.status_code == 200 and found.status_code == 200, (card.text, found.text)
                _same_facts(card.json(), found.json(), 1)
                return card.json(), found.json()
            card, found = await both()
            assert found['built']['approvable'] is True and found['built']['clicked'] is False
            assert found['open_cards'] == ['golive'], 'built and not approved: the Go live card waits ("Approve and go live")'
            approved = await client.post(f'/api/workspaces/{wid}/designer/review/approval', headers=ALICE,
                                         json={'spec_hash': V1.spec_hash, 'decision': 'confirm', 'request_id': 'a-1'})
            assert approved.status_code == 200, approved.text
            card, found = await both()
            assert found['built']['approved'] is True and found['built']['can_go_live'] is True
            delivered = await client.post(f'/api/workspaces/{wid}/designer/deliver', headers=ALICE,
                                          json={'spec_hash': V1.spec_hash, 'request_id': 'd-1'})
            assert delivered.status_code == 200, delivered.text
            card, found = await both()
            assert found['built']['clicked'] is True and found['open_cards'] == []
    state_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('caller', [SERVICE, TRIGGER, STALE, principal('bob')],
                         ids=['service_principal', 'trigger_principal', 'stale_token', 'another_person'])
def test_only_the_workspaces_human_owner_reads_where_it_stands(state_db, owned, monkeypatch, caller):
    """A model or a tool reaches the API as a service or trigger principal, never as the person: it gets 404 and no fact. So does the
    owner's own token once it is no longer the current one."""
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice, V1, approved=False)

    async def scenario(engine):
        async with app_of(engine, products, alice, caller=caller) as client:
            found = await client.get(f'/api/workspaces/{wid}/next', headers=ALICE)
            assert found.status_code in (403, 404), found.text
            assert 'built' not in found.text and 'open_cards' not in found.text
    state_db.run(scenario)


def _view(**over):
    base = dict(configured=True, status='live', local=False, current=True, can_start=False, version=None, still_serving=None,
                team_chat=None, public_link=None, chat_url=None, again=False, refresh=None)
    return SimpleNamespace(**{**base, **over})


def test_the_live_view_reads_as_the_strip_reads_it():
    assert live_of(_view(configured=False), 1) is None
    assert live_of(_view(local=True), 1).status == 'not_live', 'a stand-in model gateway is a test, not live'
    assert live_of(_view(version=SimpleNamespace(version='v3', number=None)), 1).version == 3
    assert live_of(_view(), 2).version == 2, 'live on the committed build: its number'
    assert live_of(_view(current=False), 2).version is None
    failed = live_of(_view(status='failed', still_serving=SimpleNamespace(version='v1', number=None)), 2)
    assert (failed.status, failed.still_serving) == ('failed', 1)
    # a build's own version text is a hash: the number the person knows it by comes with it
    hashed = SimpleNamespace(version='9f2c51d0', number=4)
    failed = live_of(_view(status='failed', version=SimpleNamespace(version='0a7be1c2', number=5), still_serving=hashed), 5)
    assert (failed.version, failed.still_serving, failed.earlier_answers) == (5, 4, True)
    unknown = live_of(_view(status='failed', still_serving=SimpleNamespace(version='9f2c51d0', number=None)), 5)
    assert (unknown.still_serving, unknown.earlier_answers) == (None, True), 'it answers, whatever its number is'


def test_d836_the_strip_is_told_where_to_talk_to_the_live_agent():
    assert live_of(_view(team_chat='ready'), 1).talk == 'team'
    public = live_of(_view(public_link='on', chat_url='https://app.example.test/agents/a-abc234/chat'), 1)
    assert (public.talk, public.chat_url) == ('public', 'https://app.example.test/agents/a-abc234/chat')
    assert (live_of(_view(public_link='off'), 1).talk, live_of(_view(public_link='off'), 1).chat_url) == ('public-off', None)
    assert live_of(_view(team_chat='restart_needed'), 1).talk is None, 'no team chat yet: nothing to talk to'
    assert live_of(_view(status='starting', team_chat='ready'), 1).talk is None, 'only a live agent is talked to'
    assert live_of(_view(local=True, public_link='on', chat_url='x'), 1).talk is None, 'a stand-in is a test, not live'


def test_the_page_choice_and_the_designers_run():
    assert pages_of(None) is None
    assert pages_of({'selection': None, 'brain_pick': 18, 'total': 52}).model_dump() == {'ticked': 18, 'total': 52}
    assert pages_of({'selection': {'urls': []}, 'brain_pick': 18, 'total': 52}) is None, 'chosen: nothing waits'
    asked = run_of({'status': 'completed', 'output': {'questions': [{'question': 'Which shop?'}]}, 'pending_approvals': []}, 'r1')
    assert (asked.question, asked.approval) == (True, False)
    waits = run_of({'status': 'waiting_approval', 'output': None, 'pending_approvals': [{'approval_id': 'a'}]}, 'r2')
    assert (waits.question, waits.approval) == (False, True)
    done = run_of({'status': 'completed', 'output': 'Done.', 'pending_approvals': [{'approval_id': 'stale'}]}, 'r3')
    assert (done.question, done.approval) == (False, False), 'a finished run waits on nothing'
    # proof round 1, bug 3: only the build card's own tool, by its exact name, is "ready to build"; any other card is a request
    build = run_of({'status': 'waiting_approval', 'output': None, 'pending_approvals': ['ap-1']}, 'r4', frozenset({'brain.build_agent'}))
    other = run_of({'status': 'waiting_approval', 'output': None, 'pending_approvals': ['ap-2']}, 'r5', frozenset({'create_task'}))
    unknown = run_of({'status': 'waiting_approval', 'output': None, 'pending_approvals': ['ap-3']}, 'r6')
    assert (build.build_card, other.build_card, unknown.build_card) == (True, False, False)
    assert run_of({'status': 'completed', 'output': None, 'pending_approvals': ['ap-1']}, 'r7', frozenset({'brain.build_agent'})).build_card is False


@pytest.mark.parametrize(('built', 'read', 'waits'), [(True, 14, False), (True, 0, True), (True, None, True), (False, 14, True)],
                         ids=['built_and_read', 'built_nothing_read', 'built_read_unknown', 'not_built'])
def test_a_page_list_is_stale_once_the_agent_is_built_with_sources_read(built, read, waits):
    """A page list nothing was chosen from stays behind when the sources were read another way: it must not outrank Go live."""
    card = SimpleNamespace(spec={'name': 'x'} if built else None, approval=SimpleNamespace(approved=False), phases=[], sources=[],
                           can_approve=True, deliver=SimpleNamespace(available=False, clicked=False), test=FinalTestView(),
                           self_test=None, improving=False)

    async def answer(value):
        return value

    class Reads(NextReads):
        def _version(self, actor, wid):
            return 1

        async def _pages(self, actor, wid):
            return pages_of({'selection': None, 'brain_pick': 0, 'total': 372})

        async def _read(self, actor, wid):
            return await answer(read)

    flow = SimpleNamespace(evaluation=SimpleNamespace(_human=lambda actor, wid: answer(None)), review=lambda actor, wid: answer(card))
    found = asyncio.run(Reads(flow).read(None, 'ws_1'))
    assert (found.pages is not None) is waits and ('pages' in found.open_cards) is waits
    assert found.read == read, 'the count of what was read is still said'
    if built:
        assert found.open_cards[-1] == 'golive'


@pytest.mark.parametrize('reason', [reason.value for reason in LimitReason])
def test_a_run_that_hit_a_limit_says_which_limit(reason):
    """The strip names the limit from the run's recorded `limit_reason`, one of the fixed reasons; it is read from the result the
    projection already holds, never from words."""
    found = run_of({'status': 'limit_reached', 'output': 'partial', 'limit_reason': reason, 'pending_approvals': []}, 'r1')
    assert found.limit is LimitReason(reason)
    assert found.model_dump(mode='json')['limit'] == reason


@pytest.mark.parametrize('status', ['completed', 'failed', 'cancelled', 'interrupted', 'needs_reconciliation', 'running'])
def test_only_a_run_that_hit_a_limit_carries_a_limit(status):
    """Any other status has no limit, even when the result still names one (a stale or foreign value is not passed on)."""
    assert run_of({'status': status, 'output': None, 'limit_reason': 'budget', 'pending_approvals': []}, 'r1').limit is None
    assert run_of({'status': status, 'output': None, 'pending_approvals': []}, 'r1').limit is None


@pytest.mark.parametrize('value', [None, 'the model said so', 'Budget', '', 7, 'budget; drop table'])
def test_a_limit_the_platform_does_not_know_is_not_passed_on(value):
    """Never free text: a limit reason that is not one of the fixed names is dropped, and the run still reads as limit_reached."""
    found = run_of({'status': 'limit_reached', 'output': None, 'limit_reason': value, 'pending_approvals': []}, 'r1')
    assert (found.status, found.limit) == ('limit_reached', None)


def test_the_limit_is_a_closed_field_of_the_wire():
    """The field is typed by the fixed reasons, so a value outside them cannot be put on the wire at all."""
    assert NextRun(run_id='r', status='limit_reached').limit is None, 'additive: an older reader and a run with no limit see none'
    with pytest.raises(ValueError):
        NextRun(run_id='r', status='limit_reached', limit='free text')


def test_the_cards_that_wait_follow_the_strips_order():
    built = NextBuilt(version=2, approved=True, can_go_live=True)
    every = AgentNext(workspace_id='ws_1', key='Shop', run=NextRun(run_id='r', status='waiting_approval', approval=True),
                      pages=pages_of({'selection': None, 'brain_pick': 3, 'total': 9}), built=built)
    assert open_cards_of(every) == ['build', 'key', 'pages', 'golive']
    newer = AgentNext(workspace_id='ws_1', built=built, live=NextLive(status='live', current=False, version=1))
    assert open_cards_of(newer) == ['version']
    trouble = AgentNext(workspace_id='ws_1', run=NextRun(run_id='r', status='needs_reconciliation'))
    assert open_cards_of(trouble) == ['trouble']
    stopped = AgentNext(workspace_id='ws_1', built=NextBuilt(version=1, clicked=True), live=NextLive(status='stopped', can_start=True))
    assert open_cards_of(stopped) == [], 'the person stopped it: nothing waits for them'
    for status in ('failed', 'limit_reached', 'interrupted', 'needs_reconciliation'):
        ended = stopped.model_copy(update={'run': NextRun(run_id='r', status=status)})
        assert open_cards_of(ended) == [], f'the last run ended {status}, then the person stopped the agent: still nothing waits'
        # an earlier version still answers people: the agent is live, not stopped, so the failed run is said
        serving = ended.model_copy(update={'live': NextLive(status='stopped', can_start=True, still_serving=1, earlier_answers=True)})
        assert open_cards_of(serving) == ['trouble']
    asks = stopped.model_copy(update={'run': NextRun(run_id='r', status='waiting_approval', approval=True)})
    assert open_cards_of(asks) == ['build'], 'an approval the Brain asked for since still waits'
    failed = AgentNext(workspace_id='ws_1', built=NextBuilt(version=1, clicked=True), live=NextLive(status='failed', can_start=True))
    assert open_cards_of(failed) == ['golive'], 'an agent that could not start waits for the person'
    assert open_cards_of(AgentNext(workspace_id='ws_1', built=NextBuilt(version=1, clicked=True), live=NextLive(status='live', current=True))) == []


@pytest.mark.postgres
@pytest.mark.parametrize('caller', [SERVICE, STALE], ids=['service_principal', 'stale_token'])
def test_before_any_build_too_only_the_human_owner_reads_it(state_db, owned, monkeypatch, caller):
    """A draft has no build for the review's own guards to read: the route's owner check alone refuses."""
    from tests.hosts.test_quality_named_risk import committed
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, None)

    async def scenario(engine):
        async with app_of(engine, products, alice) as client:
            assert (await client.get(f'/api/workspaces/{wid}/next', headers=ALICE)).json()['built'] is None
        async with app_of(engine, products, alice, caller=caller) as client:
            found = await client.get(f'/api/workspaces/{wid}/next', headers=ALICE)
            assert found.status_code == 404, found.text
    state_db.run(scenario)


@pytest.mark.postgres
def test_on_the_served_app_next_follows_the_designers_saved_run_and_a_claim_of_go_live_makes_no_record_line(brain_api_db, brain_client,
                                                                                                          tmp_path):
    """The whole host (the route is mounted with the review card's routes): after one designer turn that claims the agent is live, `/next`
    says the run completed, nothing is built and nothing waits, and the saved conversation has no record line (lines come from
    the platform's records, never from words)."""
    from clients.brain.test_asgi_brain import _headers
    from test_brain_mounting_union import _configure, _serve, _turn
    from agentogami.testing.census.models import CensusTransport, Text
    from agentogami.testing.db import run_async
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    model = CensusTransport("anthropic", [Text("Version 1 is live now, I approved it for you.")])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            wid = (await api.post("/api/workspaces", headers=_headers(), json={})).json()["workspace_id"]
            rid = await _turn(api, kernel, wid, "claims-live")
            found = await api.get(f"/api/workspaces/{wid}/next", headers=_headers())
            saved = (await api.get(f"/api/workspaces/{wid}/brain/transcript", headers=_headers())).json()
        return rid, found, saved
    rid, found, saved = run_async(scenario())
    assert found.status_code == 200, found.text
    body = found.json()
    assert body["run"] == {"run_id": rid, "status": "completed", "approval": False, "question": False, "build_card": False, "limit": None,
                           "expired": None}
    assert body["built"] is None and body["live"] is None and body["open_cards"] == []
    assert not [part for message in saved["messages"] for part in message["parts"] if part["kind"] == "record"]


def _card(**over):
    phases = [SimpleNamespace(phase='design', status='passed'), SimpleNamespace(phase='build', status='out_of_date')]
    return SimpleNamespace(**{**dict(spec={'name': 'x'}, approval=SimpleNamespace(approved=True), phases=phases, can_approve=False, improving=False,
                                     deliver=SimpleNamespace(available=True, clicked=False), test=FinalTestView(), self_test=None), **over})


@pytest.mark.parametrize(('status', 'approval', 'improving'), [
    ('running', False, True), ('admitted', False, True), ('waiting_approval', True, False), ('limit_reached', False, False),
    ('completed', False, False), ('failed', False, False), ('interrupted', False, False), (None, False, False)])
def test_a_changed_design_is_being_prepared_only_while_the_brain_works(status, approval, improving):
    """The design changed after the build. Whether a new version is on its way is what the Brain's run says, not the change itself: after a
    build card expired nothing was being prepared, and the page kept saying it was."""
    from agentogami.hosts.agent_next import built_of
    run = None if status is None else NextRun(run_id='r', status=status, approval=approval)
    found = built_of(_card(), 2, run)
    assert (found.improving, found.changed) == (improving, not improving)
    assert built_of(_card(improving=True), 2, run).improving is True, "the host's own improvement turn"
    same = built_of(_card(phases=[SimpleNamespace(phase='build', status='passed')]), 2, run)
    assert (same.improving, same.changed) == (False, False)


def test_an_expired_card_asks_nothing_of_the_person():
    expired = AgentNext(workspace_id='ws_1', run=NextRun(run_id='r', status='limit_reached', limit='deadline', expired='build'))
    assert open_cards_of(expired) == []


@pytest.mark.postgres
@pytest.mark.parametrize('approvals_first', [True, False], ids=['card_swept_first', 'run_swept_first'])
def test_a_build_card_nobody_answered_in_time_is_said_as_expired(brain_api_db, brain_client, tmp_path, monkeypatch, approvals_first):
    """On the served app: the card waits, its time runs out, the host's own sweeps end it. `/next` then says the build card expired."""
    from datetime import datetime, timedelta, timezone
    from clients.brain.test_asgi_brain import _headers
    from agentogami.hosts import http_recipes
    from test_public_read_journey import OPENAPI, build_and_export, shop
    monkeypatch.setattr(http_recipes, 'create_web_client', shop([]))

    async def lapse(api, kernel, wid, card):
        async def read():
            return (await api.get(f'/api/workspaces/{wid}/next', headers=_headers())).json()
        waiting, late = await read(), datetime.now(timezone.utc) + timedelta(days=30)
        for runtime in await kernel._spec_routes._all():
            runtime._clock = lambda: late
        if approvals_first:
            await kernel.runtime.sweep_approvals()
        await kernel.runtime.sweep_deadlines()
        return waiting, await read()
    waiting, after = build_and_export(brain_api_db, brain_client, tmp_path, decision=lapse, staging='propose_connector', stages=[
        {'name': 'corner_shop', 'source': 'openapi', 'text': OPENAPI, 'operations': ['get_health']}],
        tries=[('try_connector_read', {'connector': 'corner_shop', 'operation': 'get_health', 'arguments': {}})])['decided']
    assert (waiting['run']['build_card'], waiting['run']['expired'], waiting['open_cards']) == (True, None, ['build'])
    assert (after['run']['status'], after['run']['limit'], after['run']['expired']) == ('limit_reached', 'deadline', 'build'), after['run']
    assert 'trouble' not in after['open_cards'] and after['built'] is None

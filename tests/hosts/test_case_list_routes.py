"""05.27 / 05.54 Advanced half: the full case list and the durable Activity read.

The case list joins REAL stored things (98-J journal reports, 04.95 approved case versions on Postgres at the
migrated head) through the real QualityEvaluation host; nothing in the route grades, edits or writes.
The browser half is ui/e2e/views.spec.ts. An edit goes through QualityService.publish (T05.54b, in
test_report_card_routes.py) and the client's approval; here the route only has to hand the UI the exact stored cases.
"""
import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart

from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.service import version_key
from agentogami.capabilities.quality.tables import versions
from agentogami.contracts import PrincipalKind
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.brain_activity_routes import MAX_STEPS, WITHHELD, project_activity
from agentogami.hosts.case_list_routes import case_list_router
from agentogami.hosts.product import ProductServices
from agentogami.kernel.policy.authority import CurrentIdentity
from tests.hosts.current_set_fixture import add_current_set
from tests.capabilities.test_quality_report_rollup import SAFETY0, V1, Pins, evaluate
from tests.hosts.test_quality_named_risk import Units, committed, principal
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


TOKEN = 'case-list-token-0123456789abcdef0123'
OTHER = 'case-list-other-0123456789abcdef012'
HEADERS = {'Authorization': 'Bearer ' + TOKEN}


def rig(tmp_path, engine, *, kind=PrincipalKind.USER):
    alice = principal().model_copy(update={'kind': kind})
    mallory = principal(subject='u2')
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(alice)
    tokens = [(hashlib.sha256(TOKEN.encode()).digest(), alice), (hashlib.sha256(OTHER.encode()).digest(), mallory)]
    auth = Authenticator(tokens, identities=[CurrentIdentity(alice, frozenset()), CurrentIdentity(mallory, frozenset())])
    kernel = SimpleNamespace(host=SimpleNamespace(units=Units(engine)), clock=None, client=SimpleNamespace(root=None),
        runtime=None)
    app = FastAPI()
    app.include_router(case_list_router(kernel, products, auth))
    return app, products.owned(alice, wid), wid


def get(app, path, headers=HEADERS):
    async def call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            return await client.get(path, headers=headers)
    return call()


async def publish_set(engine, wid, cases, *, minutes=0, settings=None, tag='1', root=False):
    """What QualityService.publish leaves: the cases as approved versions (an older version of a replaced case stays
    approved) and the set holding exactly `cases`, which is the current set when it is the newest. `cases` are payloads."""
    from sqlalchemy.dialects.postgresql import insert
    from agentogami.capabilities.quality.tables import workspaces
    async with engine.begin() as conn:
        if root:
            await conn.execute(insert(workspaces).values(client_id='c1', tenant_id='t1', workspace_id=wid,
                owner_subject_id='u1', revision=0, state='active').on_conflict_do_nothing())
        return await add_current_set(conn, wid, cases, minutes=minutes, settings=settings, tag=tag)


def stored_case(tile, text, **changes):
    from agentogami.capabilities.quality.models import normalize_case
    return normalize_case({'kind': 'question', 'input': text, 'expected': {'answer': 'A'}, 'difficulty': 'easy',
        'source': 'client', 'provenance': 'upload:1', 'tile': tile, 'privacy': 'normal', 'grounded': True,
        **changes}).model_dump(mode='json')


@pytest.mark.postgres
def test_t0527_the_case_list_joins_the_stored_report_and_the_approved_cases(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, V1)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, _ = await evaluate(engine, pins, V1, {1: 'failed', 2: 'indeterminate'})
        approved = [case.model_dump(mode='json') for case in pins.cases]
        untested = stored_case('shipping', 'When does my parcel leave?', provenance='knowledge:shipping.md', source='knowledge')
        current = await publish_set(engine, wid, approved + [untested], minutes=5)
        response = await get(app, f'/api/workspaces/{wid}/quality/cases')
        assert response.status_code == 200, response.text
        data = response.json()
        assert data['evaluation_id'] == job.evaluation_id and data['set_version'] == current.sha256
        assert data['settings'] == current.model_dump(mode='json')['settings'], 'the current set keeps its settings'
        rows = {row['name']: row for row in data['cases']}
        assert len(data['cases']) == 4 + 9 + 1, 'four tested client cases, the nine platform cases, one never tested'
        assert data['by_source'] == {'client': 4, 'safety': 9, 'knowledge': 1}
        failed = rows['Q1 hard']
        assert (failed['result'], failed['editable'], failed['source'], failed['tile']) == ('failed', True, 'client', 'orders')
        assert failed['why'] == ['failed evidence for case 1']
        assert (failed['expected_kind'], failed['expected'], failed['provenance']) == ('answer', ['A1'], 'approved:case')
        assert failed['id'] == digest(failed['case']) and failed['case'] == approved[1], 'the stored case, verbatim'
        assert rows['Q2 hard']['result'] == 'indeterminate' and rows['Q0 easy']['result'] == 'passed'
        never = rows['When does my parcel leave?']
        assert never['result'] is None and never['why'] == [] and never['editable'] is True
        assert never['provenance'] == 'knowledge:shipping.md', 'a case that was never tested has no result, not a pass'
        safety = [row for row in data['cases'] if row['source'] == 'safety']
        assert len(safety) == 9 and all(not row['editable'] and row['case'] is None for row in safety)
        assert {row['provenance'] for row in safety} == {'Platform safety pack'}
        assert safety[0]['result'] == 'passed' and SAFETY0 == 4
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0527_the_returned_cases_rebuild_the_tested_set_and_an_edit_publishes_a_new_set_version(state_db, tmp_path, monkeypatch):
    """What the Advanced editor sends the brain is built from these rows. The unedited rows must reproduce the tested
    set exactly, and the one edited row must publish through QualityService.publish as a NEW immutable set version."""
    from tests.hosts.test_report_card_routes import FakeStore, action
    from agentogami.capabilities.quality.service import QualityService

    async def scenario(engine):
        app, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, V1)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1, {1: 'failed'})
        await publish_set(engine, wid, [case.model_dump(mode='json') for case in pins.cases])
        data = (await get(app, f'/api/workspaces/{wid}/quality/cases')).json()
        client = [row for row in data['cases'] if row['case'] is not None]
        service = QualityService(FakeStore())

        async def publish(cases, draft):
            payload = {'cases': cases, 'settings': data['settings']}
            await service.stage(action(payload, draft, expected_revision=None))
            return await service.publish(action(payload, draft, expected_revision=0), kind='set')
        same = await publish([row['case'] for row in client], 'draft-same')
        assert same.receipt['version_id'] == pins.manifest.sha256, 'the rows rebuild exactly the tested set'
        edited = [dict(row['case']) for row in client]
        edited[1] = {**edited[1], 'expected': {'answer': 'A1 but longer'}}
        changed = await publish(edited, 'draft-edit')
        assert changed.receipt['version_id'] != same.receipt['version_id'], 'an edit is a new set version'
        assert changed.receipt['state'] == same.receipt['state'] == 'approved'
    state_db.run(scenario)


def next_set_of(data, edits):
    """The payload the Advanced editor drafts (QualityAdvanced.tsx:setRequest): every row with a case, edits applied."""
    return {'cases': [edits.get(row['id'], row['case']) for row in data['cases'] if row['case'] is not None],
        'settings': data['settings']}


@pytest.mark.postgres
def test_t0527_edit_approve_list_edit_again_stages_exactly_the_current_set_and_a_dropped_case_never_returns(state_db, tmp_path, monkeypatch):
    """F1: a replaced or dropped case stays an approved VERSION. The list and the editor's next set follow the CURRENT set."""
    from tests.hosts.test_report_card_routes import FakeStore, action
    from agentogami.capabilities.quality.models import make_manifest
    from agentogami.capabilities.quality.service import QualityService

    async def scenario(engine):
        app, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        url = f'/api/workspaces/{wid}/quality/cases'
        cases = [stored_case('orders', f'Question {n}?', expected={'answer': f'A{n}'}) for n in range(4)]
        await publish_set(engine, wid, cases, minutes=1, tag='first', root=True)
        first = (await get(app, url)).json()
        assert sorted(row['name'] for row in first['cases']) == [f'Question {n}?' for n in range(4)]
        # First edit: question 1 gets a new expected answer; the client approves, so the new set is published.
        service = QualityService(FakeStore())
        payload = next_set_of(first, {row['id']: {**row['case'], 'expected': {'answer': 'A1 longer'}}
            for row in first['cases'] if row['name'] == 'Question 1?'})
        await service.stage(action(payload, 'draft-1', expected_revision=None))
        receipt = (await service.publish(action(payload, 'draft-1', expected_revision=0), kind='set')).receipt
        edited = payload['cases']
        second_manifest = await publish_set(engine, wid, edited, minutes=2, tag='second')
        assert receipt['version_id'] == second_manifest.sha256, 'the service made exactly the set that was stored'
        listed = (await get(app, url)).json()
        assert len(listed['cases']) == 4, 'no ghost row for the replaced question'
        assert listed['set_version'] == second_manifest.sha256
        assert sorted(row['id'] for row in listed['cases']) == sorted(digest(case) for case in edited)
        old = digest(cases[1])
        assert old not in {row['id'] for row in listed['cases']}, 'the superseded version of question 1 is not listed'
        # Second edit stages EXACTLY the current set with one change: four cases, the old version absent.
        again = next_set_of(listed, {row['id']: {**row['case'], 'expected': {'answer': 'A2 longer'}}
            for row in listed['cases'] if row['name'] == 'Question 2?'})
        assert len(again['cases']) == 4 and digest(cases[1]) not in {digest(case) for case in again['cases']}
        changed = [case for case in again['cases'] if case not in edited]
        assert len(changed) == 1 and changed[0]['input'] == 'Question 2?'
        # A case dropped from a later set does not come back, though its version is still approved.
        keep = [case for case in edited if case['input'] in ('Question 0?', 'Question 2?')]
        await publish_set(engine, wid, keep, minutes=3, tag='third')
        dropped = (await get(app, url)).json()
        assert sorted(row['name'] for row in dropped['cases']) == ['Question 0?', 'Question 2?']
        assert len(next_set_of(dropped, {})['cases']) == 2
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0527_a_report_of_an_older_set_does_not_bring_its_dropped_cases_back(state_db, tmp_path, monkeypatch):
    """The latest stored report was run on a set that has since changed: its rows for cases no longer in the
    current set are not listed (a dropped case never comes back), and the platform cases still are."""
    async def scenario(engine):
        app, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, V1)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1, {1: 'failed'})
        every = [case.model_dump(mode='json') for case in pins.cases]
        await publish_set(engine, wid, every, minutes=1, tag='tested')
        await publish_set(engine, wid, every[:2], minutes=2, tag='shrunk')    # the newest set drops Q2 and Q3
        data = (await get(app, f'/api/workspaces/{wid}/quality/cases')).json()
        names = sorted(row['name'] for row in data['cases'] if row['source'] != 'safety')
        assert names == ['Q0 easy', 'Q1 hard'], 'the two dropped cases are not listed from the older report'
        assert len([row for row in data['cases'] if row['source'] == 'safety']) == 9
        assert {row['name']: row['result'] for row in data['cases'] if row['source'] != 'safety'} == {
            'Q0 easy': 'passed', 'Q1 hard': 'failed'}, 'a kept case still shows its result'
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0527_without_a_current_set_nothing_is_guessed_from_the_approved_cases(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        from sqlalchemy import insert
        from agentogami.capabilities.quality.service import version_key
        from agentogami.capabilities.quality.tables import versions, workspaces
        payload = stored_case('orders', 'Orphan question?')
        async with engine.begin() as conn:
            await conn.execute(insert(workspaces).values(client_id='c1', tenant_id='t1', workspace_id=wid,
                owner_subject_id='u1', revision=0, state='active'))
            await conn.execute(insert(versions).values(client_id='c1', tenant_id='t1', version_key=version_key(wid, 'case', digest(payload)),
                workspace_id=wid, version_id=digest(payload), revision=0, kind='case', payload=payload, sha256=digest(payload),
                approval_id='a', op_id='o', state='approved'))
        data = (await get(app, f'/api/workspaces/{wid}/quality/cases')).json()
        assert data['cases'] == [] and data['set_version'] is None
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0527_coverage_and_starters_ignore_a_superseded_case(state_db, tmp_path, monkeypatch):
    """04.96 coverage and the starter questions read the current set, so a replaced case covers nothing and starts nothing."""
    from agentogami.hosts.quality_generation import coverage
    from tests.hosts.test_report_card_routes import get as route_get  # noqa: F401

    async def scenario(engine):
        app, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        shipping = stored_case('shipping', 'Do you ship abroad?', provenance='upload:1', grounded=True)
        orders = stored_case('orders', 'Where is my order?', grounded=True)
        refunds = stored_case('refunds', 'Can I get a refund?', grounded=True)
        await publish_set(engine, wid, [shipping, orders], minutes=1, tag='one', root=True)
        actor = principal()
        tiles = ('shipping', 'orders', 'refunds')
        units = Units(engine)
        assert (await coverage(units, actor, wid, tiles))['untested_tiles'] == ['refunds']
        # The next set replaces the shipping question with a refunds one. Shipping's version stays approved,
        # but shipping is no longer tested with, so it is no longer covered.
        await publish_set(engine, wid, [orders, refunds], minutes=2, tag='two')
        assert (await coverage(units, actor, wid, tiles))['untested_tiles'] == ['shipping']
        # (the starters read the same current set)
        from agentogami.hosts.report_card_routes import read_starters
        kernel = SimpleNamespace(host=SimpleNamespace(units=units))
        asked = (await read_starters(kernel, actor, wid)).questions
        assert sorted(asked) == ['Can I get a refund?', 'Where is my order?'], 'the replaced question is not offered'
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_question_only_the_team_can_ask_is_never_a_suggestion_on_the_public_page(state_db, tmp_path, monkeypatch):
    """One agent serves visitors and the client's team. A question whose self-test run used a read only the team can use would be refused to
    the visitor who clicks it, and tells him what the team asks, so it is not offered; nor is one no test has asked yet."""
    async def scenario(engine):
        from sqlalchemy.dialects.postgresql import insert
        from agentogami.hosts import report_card_routes
        from agentogami.kernel.state import tables
        _, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        asked = {'Is the mug in stock?': 'run-stock', 'What was our revenue?': 'run-revenue'}
        await publish_set(engine, wid, [stored_case('orders', text, grounded=True) for text in (*asked, 'Never tested?')], root=True)
        now = datetime.now(timezone.utc)
        async with engine.begin() as conn:
            for number, (run, tool) in enumerate((('run-stock', 'stock_count'), ('run-revenue', 'total_revenue'))):
                await conn.execute(insert(tables.outbox_events).values(client_id='c1', tenant_id='t1', event_id=f'e{number}',
                    schema_version=1, seq=1, ts=now, type='tool.audited', session_id='s', run_id=run, root_run_id=run,
                    payload={'tool': tool, 'run_id': run}))

        async def newest(units, actor, workspace_id):
            return 'ev-1'

        async def stored(units, actor, workspace_id, evaluation_id):
            return {str(at): {'id': str(at), 'name': text, 'run_id': run} for at, (text, run) in enumerate(asked.items())}, None
        monkeypatch.setattr(report_card_routes, 'latest_evaluation_id', newest)
        monkeypatch.setattr(report_card_routes, '_stored', stored)
        kernel = SimpleNamespace(host=SimpleNamespace(units=Units(engine)))
        everything = (await report_card_routes.read_starters(kernel, principal(), wid)).questions
        assert sorted(everything) == ['Is the mug in stock?', 'Never tested?', 'What was our revenue?'], 'the owner\'s own try offers all'
        public = await report_card_routes.read_starters(kernel, principal(), wid, without_tools=frozenset({'total_revenue'}))
        assert public.questions == ('Is the mug in stock?',)
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0527_before_any_report_the_approved_cases_are_listed_untested(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        url = f'/api/workspaces/{wid}/quality/cases'
        empty = (await get(app, url)).json()
        assert empty == {'evaluation_id': None, 'set_version': None, 'settings': None, 'by_source': {}, 'cases': [],
            'cases_hidden': 0}
        # an approved case needs the quality root the first staging creates
        current = await publish_set(engine, wid, [stored_case('orders', 'Where is my order?')], root=True)
        data = (await get(app, url)).json()
        assert [(row['name'], row['result'], row['editable']) for row in data['cases']] == [('Where is my order?', None, True)]
        assert data['set_version'] == current.sha256 and data['settings'] is not None
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0527_only_the_signed_in_human_owner_reads_the_case_list(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        url = f'/api/workspaces/{wid}/quality/cases'
        assert (await get(app, url, headers={})).status_code == 401
        stranger = await get(app, url, headers={'Authorization': 'Bearer ' + OTHER})
        assert stranger.status_code == 404
        service_app, service_store, service_wid = rig(tmp_path / 'svc', engine, kind=PrincipalKind.SERVICE)
        committed(monkeypatch, service_store, service_wid, None)
        assert (await get(service_app, f'/api/workspaces/{service_wid}/quality/cases')).status_code == 403
    state_db.run(scenario)


# Activity: the durable half ------------------------------------------------------------------------------
NOW = datetime(2026, 10, 17, 8, 0, 0, tzinfo=timezone.utc)


def call(call_id, tool, args, *, at=NOW):
    return ModelResponse(parts=[TextPart(content='thinking'), ToolCallPart(tool_name=tool, args=args, tool_call_id=call_id)],
        timestamp=at)


def returned(call_id, tool, content, *, after=2.5, retry=False):
    part = (RetryPromptPart(content=content, tool_name=tool, tool_call_id=call_id, timestamp=NOW + timedelta(seconds=after))
        if retry else ToolReturnPart(tool_name=tool, content=content, tool_call_id=call_id,
            timestamp=NOW + timedelta(seconds=after)))
    return ModelRequest(parts=[part])


def test_t0527_activity_rebuilds_each_step_with_redacted_previews_and_a_duration():
    secret = 'sk-' + 'a' * 30
    rows = [('run-1', 0, call('c1', 'read_file', {'path': 'needs/user-needs.md', 'note': secret})),
        ('run-1', 1, returned('c1', 'read_file', {'content': 'Answer in Persian ' + secret})),
        ('run-1', 2, call('c2', 'query_db', '{"sql": "select 1"}')),
        ('run-1', 3, returned('c2', 'query_db', '{"rows": [{"email": "a@b.c"}]}', after=1.0)),
        ('run-1', 4, call('c3', 'write_file', {'path': 'x'})),
        ('run-1', 5, returned('c3', 'write_file', 'refused: stale', retry=True, after=0.5)),
        ('run-1', 6, call('c4', 'check_spec', {}))]
    activity = project_activity(rows)
    steps = {step.tool_call_id: step for step in activity.steps}
    assert [step.tool_call_id for step in activity.steps] == ['c1', 'c2', 'c3', 'c4'] and activity.steps_hidden == 0
    first = steps['c1']
    assert (first.state, first.duration, first.run_id, first.tool) == ('completed', 2.5, 'run-1', 'read_file')
    assert secret not in first.input and secret not in first.result, 'previews use the live frames redactor'
    assert 'needs/user-needs.md' in first.input and 'Answer in Persian' in first.result
    assert steps['c2'].result == WITHHELD and 'a@b.c' not in steps['c2'].result, 'rows of data are withheld'
    assert steps['c2'].input == '{"sql": "select 1"}'
    assert (steps['c3'].state, steps['c3'].result, steps['c3'].duration) == ('error', 'refused: stale', 0.5)
    assert (steps['c4'].state, steps['c4'].result, steps['c4'].duration) == ('pending', '', None)


def test_t0527_activity_keeps_the_newest_steps_and_bounds_each_preview():
    rows = []
    for index in range(MAX_STEPS + 5):
        rows += [('run-1', 2 * index, call(f'c{index}', 'read_file', {'path': 'p' * 900})),
            ('run-1', 2 * index + 1, returned(f'c{index}', 'read_file', 'r' * 900))]
    activity = project_activity(rows)
    assert len(activity.steps) == MAX_STEPS and activity.steps_hidden == 5
    assert activity.steps[0].tool_call_id == 'c5' and activity.steps[-1].tool_call_id == f'c{MAX_STEPS + 4}'
    assert len(activity.steps[0].input) <= 300 and len(activity.steps[0].result) <= 500
    # a return for a different tool is not this call's result
    other = project_activity([('run-1', 0, call('c1', 'read_file', {})), ('run-1', 1, returned('c1', 'write_file', 'x'))])
    assert other.steps[0].state == 'pending'


# the real assembled host ------------------------------------------------------------------------------
from test_api import ALICE, BOB, api_client, api_db, on_the_host, serving  # noqa: E402,F401
from wiring_harness import settings_for  # noqa: E402


@pytest.mark.postgres
def test_t0527_the_assembled_host_serves_the_case_list_and_the_activity_to_the_owner_only(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case-list-host')
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post('/api/workspaces', headers=ALICE, json={})).json()['workspace_id']
            for path, empty in ((f'/api/workspaces/{wid}/quality/cases', {'evaluation_id': None, 'set_version': None,
                    'settings': None, 'by_source': {}, 'cases': [], 'cases_hidden': 0}),
                    (f'/api/workspaces/{wid}/brain/activity', {'steps': [], 'steps_hidden': 0})):
                assert (await api.client.get(path)).status_code == 401
                assert (await api.client.get(path, headers=BOB)).status_code == 404
                owned = await api.client.get(path, headers=ALICE)
                assert owned.status_code == 200, owned.text
                assert owned.json() == empty
    on_the_host(root, scenario())

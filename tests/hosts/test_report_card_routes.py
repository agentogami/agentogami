"""05.54 / the Quality tab's read route shows the engine's stored report card and nothing else.

Reports are REAL (98-J journal writers, Postgres on the migrated head), read back through the real
QualityEvaluation host. Only the run-result reader and the committed-build proof are stood in for, the
same way the 98-R and 96 host tests do. T05.54a's browser half is ui/e2e/quality-tab.spec.ts.
"""
import hashlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert, select

from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.capabilities.quality.service import QualityService, version_key
from agentogami.capabilities.quality.tables import evaluation_jobs, versions, workspaces
from agentogami.contracts import NotFound, Principal, PrincipalKind
from agentogami.hosts import report_card_routes
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.product import ProductServices
from agentogami.hosts.report_card_routes import report_card_router
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.state.tables import operations, runs
from tests.capabilities.test_quality_report_rollup import SAFETY0, V1, V2, Pins, evaluate
from tests.hosts.current_set_fixture import add_current_set
from tests.hosts.test_quality_named_risk import SPEC_TILES, Units, committed, principal
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


TOKEN = 'quality-tab-token-0123456789abcdef'
OTHER = 'quality-tab-other-0123456789abcdef'
HEADERS = {'Authorization': 'Bearer ' + TOKEN}


def rig(tmp_path, engine, *, answers=None, kind=PrincipalKind.USER, stranger=False):
    """An app with the quality router over the real stores. `answers` maps a case run id to its stored output."""
    alice = principal().model_copy(update={'kind': kind})
    mallory = principal(subject='u2')
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(alice)
    tokens = [(hashlib.sha256(TOKEN.encode()).digest(), alice), (hashlib.sha256(OTHER.encode()).digest(), mallory)]
    auth = Authenticator(tokens, identities=[CurrentIdentity(alice, frozenset()), CurrentIdentity(mallory, frozenset())])

    class Runtime:
        async def result(self, run_id, actor):
            if answers is None or run_id not in answers:
                raise NotFound('no run')
            return SimpleNamespace(output=answers[run_id])

    kernel = SimpleNamespace(host=SimpleNamespace(units=Units(engine)), clock=None,
        client=SimpleNamespace(root=None), runtime=Runtime())
    app = FastAPI()
    app.include_router(report_card_router(kernel, products, auth))
    return app, products, products.owned(alice, wid), wid


def get(app, path, headers=HEADERS):
    async def call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            return await client.get(path, headers=headers)
    return call()


def case(tile, **changes):
    return normalize_case({'kind': 'question', 'input': f'Question for {tile}?', 'expected': {'answer': 'A'},
        'difficulty': 'easy', 'source': 'client', 'provenance': 'upload:1', 'tile': tile, 'privacy': 'normal',
        **changes}).model_dump(mode='json')


async def store_cases(engine, wid, *rows):
    async with engine.begin() as conn:
        await conn.execute(insert(workspaces).values(client_id='c1', tenant_id='t1', workspace_id=wid,
            owner_subject_id='u1', revision=0, state='active'))
        for index, (payload, state) in enumerate(rows):
            version = digest(payload)
            await conn.execute(insert(versions).values(client_id='c1', tenant_id='t1',
                version_key=version_key(wid, 'case', version), workspace_id=wid, version_id=version, revision=0,
                kind='case', payload=payload, sha256=version, approval_id=f'approval-{index}', op_id=f'op-{index}',
                state=state))
        if rows:   # the cases are in the workspace's current set, which is what the starters read (05.27)
            await add_current_set(conn, wid, [payload for payload, _ in rows],
                states={digest(payload): state for payload, state in rows})


@pytest.mark.postgres
def test_t0554a_the_tab_shows_the_stored_report_named_failures_cost_and_uncalibrated(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, products, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, V1)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1)
        run, job, stored = await evaluate(engine, pins, V2, {1: 'failed', 2: 'indeterminate', SAFETY0: 'failed'})
        response = await get(app, f'/api/workspaces/{wid}/quality')
        assert response.status_code == 200, response.text
        data = response.json()
        report = data['report']
        assert report['evaluation_id'] == job.evaluation_id and report['phase'] == 'completed'
        assert report['totals'] == {'passed': 10, 'failed': 2, 'indeterminate': 1, 'invalid': 0, 'incomplete': 0, 'could_not_run': 0, 'of': 13}
        names = {item['name']: item for item in report['failures']}
        assert len(report['failures']) == 3 and {'Q1 hard', 'Q2 hard'} <= set(names)
        q1 = names['Q1 hard']
        assert (q1['result'], q1['before'], q1['tile'], q1['difficulty']) == ('failed', 'passed', 'orders', 'hard')
        assert q1['expected_kind'] == 'answer' and q1['expected'] == ['A1']
        assert q1['why'] == ['failed evidence for case 1'] and q1['answer'] is None, 'no stored answer is invented'
        assert q1['technical'] == []
        assert names['Q2 hard']['result'] == 'indeterminate'
        assert (report['net_passes'], report['shared']) == (-2, 13), 'the change counts the questions that got a verdict in both tests'
        assert report['not_compared'] == 1, 'Q2 passed before and got no verdict now: neither a pass lost nor one kept'
        assert [item['name'] for item in report['regressions']][:2] == ['Q1 hard', 'Q2 hard']
        assert len(report['regressions']) == 3, 'the failing safety case passed before, so it is a regression too'
        assert report['baseline']['version'] == 'v1' and report['current']['version'] == 'v2'
        assert report['current']['cost']['currency'] == 'USD' and report['current']['cost']['settled'] == 130
        assert report['judge']['label'] == 'uncalibrated' and report['judge']['calibrated'] is False
        assert report['gates']['safety'] is False and report['gates']['eligible'] is False
        assert report['requires_version_approval'] is True
        assert data['coverage']['untested_evidence_settings'] is None, 'not tracked yet is not "none untested"'
        assert data['coverage']['untested_tiles'] == list(SPEC_TILES)
    state_db.run(scenario)


@pytest.mark.postgres
def test_the_time_of_a_test_is_from_its_start_to_its_report_not_its_cases_added_up(state_db, tmp_path, monkeypatch):
    """The cases run side by side, so their own times add up to more than the client waited."""
    async def scenario(engine):
        app, products, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, V1)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, stored = await evaluate(engine, pins, V1)
        url = f'/api/workspaces/{wid}/quality'
        assert (await get(app, url)).json()['report']['took_s'] is None, 'its start is not on record: no time is made up'
        ended = datetime.fromisoformat(stored.report['completed_at'])
        async with engine.begin() as conn:
            [(op_id, run_id)] = (await conn.execute(select(evaluation_jobs.c.op_id, evaluation_jobs.c.claim['run_id'].astext).where(
                evaluation_jobs.c.evaluation_id == job.evaluation_id))).all()
            started = ended - timedelta(seconds=6)
            await conn.execute(insert(runs).values(client_id='c1', tenant_id='t1', run_id=run_id, session_id=run_id, root_run_id=run_id,
                status='completed', spec_hash='s', core_release='1.0.0', principal={}, scope={}, deadline=ended, policy_revision=0, input='',
                active_time_s=0.0, cancel_requested=False, generation=0, revision=0, resume_requested=False, policy_denials=0, created_at=started))
            await conn.execute(insert(operations).values(client_id='c1', tenant_id='t1', op_id=op_id, run_id=run_id, tool_call_id='call-1',
                tool='eval_run', tool_version='1', effect='read', args={}, preconditions={}, description='', digest='d', status='succeeded',
                idempotency_key='k', generation=1, admitted_at=started, created_at=started))
        report = (await get(app, url)).json()['report']
        assert report['current']['active_time_s'] == 19.5 and report['took_s'] == 6.0
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0554a_an_answer_read_from_the_owned_run_is_shown_truncated(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        holder = {}
        app, products, store, wid = rig(tmp_path, engine, answers=holder)
        committed(monkeypatch, store, wid, None)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, stored = await evaluate(engine, pins, V1, {1: 'failed', 3: 'failed'})
        failing = {row['name']: row['run_id'] for row in stored.report['cases'] if row['result'] != 'passed'}
        holder.update({failing['Q1 hard']: 'x' * 5000, failing['Q3 hard']: '   '})
        by_name = {item['name']: item for item in (await get(app, f'/api/workspaces/{wid}/quality')).json()['report']['failures']}
        assert len(by_name['Q1 hard']['answer']) == 1500
        assert by_name['Q3 hard']['answer'] is None, 'a blank stored answer is not shown'
    state_db.run(scenario)


@pytest.mark.postgres
def test_every_question_that_got_no_pass_shows_the_answer_it_was_given_however_many_there_are(state_db, tmp_path, monkeypatch):
    """The platform's own questions come last in a report. With ten others before them their answers were not read, and the page said "The
    answer was not kept for this test." of an answer that is stored."""
    async def scenario(engine):
        holder = {}
        app, products, store, wid = rig(tmp_path, engine, answers=holder)
        committed(monkeypatch, store, wid, None)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, _, stored = await evaluate(engine, pins, V1, {n: 'indeterminate' for n in range(11)})
        rows = [row for row in stored.report['cases'] if row['result'] != 'passed']
        assert len(rows) == 11 and rows[-1]['source'] == 'safety', 'fixture: the platform question is the eleventh'
        holder.update({row['run_id']: 'The answer to ' + row['name'] for row in rows})
        shown = (await get(app, f'/api/workspaces/{wid}/quality')).json()['report']['failures']
        assert [item['answer'] for item in shown] == ['The answer to ' + row['name'] for row in rows]
    state_db.run(scenario)


@pytest.mark.postgres
def test_the_questions_that_passed_are_on_the_page_too_each_with_its_answer(state_db, tmp_path, monkeypatch):
    """"See every question" of a test where all passed listed the client's sentences and no question and no answer."""
    async def scenario(engine):
        holder = {}
        app, products, store, wid = rig(tmp_path, engine, answers=holder)
        committed(monkeypatch, store, wid, None)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, _, stored = await evaluate(engine, pins, V1, {1: 'failed', 2: 'indeterminate'})
        rows = stored.report['cases']
        holder.update({row['run_id']: 'The answer to ' + row['name'] for row in rows})
        report = (await get(app, f'/api/workspaces/{wid}/quality')).json()['report']
        good = [row for row in rows if row['result'] == 'passed']
        assert [item['id'] for item in report['passed']] == [row['id'] for row in good] and len(good) == report['totals']['passed']
        assert report['passed'][0] == {'id': good[0]['id'], 'name': good[0]['name'], 'source': good[0]['source'],
                                       'answer': 'The answer to ' + good[0]['name']}
        assert not {item['id'] for item in report['passed']} & {item['id'] for item in report['failures']}
        monkeypatch.setattr(report_card_routes, 'MAX_PASSED_ANSWERS', 1)
        cut = (await get(app, f'/api/workspaces/{wid}/quality')).json()['report']['passed']
        assert len(cut) == len(good) and cut[0]['answer'] and cut[1]['answer'] is None, 'every question stays; the answers are bounded'
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0554a_no_report_yet_is_an_empty_report_with_the_untested_tiles_and_never_a_score(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, products, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, V1)
        data = (await get(app, f'/api/workspaces/{wid}/quality')).json()
        assert data == {'report': None, 'coverage': {'untested_tiles': list(SPEC_TILES), 'untested_evidence_settings': None},
                        'self_test': None, 'self_test_due': False}   # P13: no self-test the host failed to start
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0554a_the_newest_stored_report_is_the_one_shown_and_an_incomplete_run_says_so(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, products, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1)
        _, newest, _ = await evaluate(engine, pins, V2, ran=6, reason='cap_reached')
        report = (await get(app, f'/api/workspaces/{wid}/quality')).json()['report']
        assert report['evaluation_id'] == newest.evaluation_id
        assert report['phase'] == 'incomplete' and report['incomplete'] is True
        assert report['incomplete_reason'] == 'cap_reached' and report['gates']['complete'] is False
        assert report['gates']['eligible'] is False and report['totals']['incomplete'] > 0
    state_db.run(scenario)


@pytest.mark.postgres
def test_two_tests_of_one_version_are_compared_with_each_other_and_say_whether_the_answer_changed(state_db, tmp_path, monkeypatch):
    """An owner who presses Run again with nothing changed read a comparison with an earlier version only, or none at all: that the same
    version got another result a minute ago was not on the page."""
    async def scenario(engine):
        answers = {}
        app, products, store, wid = rig(tmp_path, engine, answers=answers)
        committed(monkeypatch, store, wid, V1)
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        url = f'/api/workspaces/{wid}/quality'
        _, _, first = await evaluate(engine, pins, V1, {1: 'failed', 3: 'indeterminate'})
        report = (await get(app, url)).json()['report']
        assert report['same_version'] is None and report['baseline'] is None, 'one test: nothing to compare'
        _, _, second = await evaluate(engine, pins, V1, {2: 'failed', SAFETY0: 'failed'})
        before, now = ({row['name']: row for row in stored.report['cases']} for stored in (first, second))
        long = 'We open at nine. ' * 200   # longer than the part of an answer the page shows: compared whole
        answers.update({before['Q1 hard']['run_id']: long, now['Q1 hard']['run_id']: long + 'Not on Sunday.',
                        before['Q2 hard']['run_id']: 'We open at nine.', now['Q2 hard']['run_id']: 'We open  at nine.\n'})
        report = (await get(app, url)).json()['report']
        assert report['baseline'] is None, 'the gates still compare versions only'
        assert report['gates']['regressions'] is True and report['regressions'] == [] and report['fixed'] == []
        again = report['same_version']
        assert again['completed_at'] == first.report['completed_at']
        assert (again['totals']['passed'], again['totals']['failed'], again['graded']) == (11, 1, 12), 'one had no verdict before'
        assert (again['newly_graded'], again['could_not_run'], again['no_grade'], again['added'], again['dropped']) == (1, 0, 0, 0, 0)
        found = {item['name']: (item['before'], item['after'], item['same_answer']) for item in again['changed']}
        safety = next(name for name, row in now.items() if row['result'] == 'failed' and name != 'Q2 hard')
        assert found == {'Q1 hard': ('failed', 'passed', False), 'Q2 hard': ('passed', 'failed', True), safety: ('passed', 'failed', None)}, \
            'an answer that cannot be read is not said to be the same'
    state_db.run(scenario)


def test_why_two_tests_graded_another_number_of_questions_is_counted_from_the_stored_rows():
    """"13 of 13 graded passed" and then "11 of 12 graded passed" of the same version, with no word on where one question went."""
    from agentogami.hosts.report_card_routes import graded_once
    def row(key, result, **more):
        return {'id': key, 'result': result, **more}
    before = [row('a', 'passed'), row('b', 'passed'), row('c', 'failed'), row('d', 'indeterminate'), row('e', 'invalid', could_not_run=True),
              row('f', 'passed'), row('g', 'indeterminate')]
    now = [row('a', 'failed'), row('b', 'invalid', could_not_run=True), row('c', 'indeterminate', incomplete=True), row('d', 'passed'),
           row('e', 'failed'), row('g', 'invalid', could_not_run=True), row('h', 'passed')]
    assert graded_once(before, now) == {'could_not_run': 1, 'no_grade': 1, 'newly_graded': 2, 'added': 1, 'dropped': 1}, \
        'a question with a verdict in both tests, or in neither, explains no difference'
    # a question that is new or gone and was never graded does not explain the count either
    assert graded_once([*before, row('x', 'indeterminate')], [*now, row('y', 'invalid')]) == graded_once(before, now)
    assert graded_once(before, before) == dict.fromkeys(('could_not_run', 'no_grade', 'newly_graded', 'added', 'dropped'), 0)


@pytest.mark.postgres
def test_the_test_before_of_the_same_version_is_never_another_versions_or_another_agents(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, products, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, V1)
        scope = dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1')
        url = f'/api/workspaces/{wid}/quality'
        await evaluate(engine, Pins(scope=scope), V1, {1: 'failed'})
        await evaluate(engine, Pins(), V2, {1: 'failed'})   # the same version's test in another workspace
        await evaluate(engine, Pins(scope=scope), V2)
        report = (await get(app, url)).json()['report']
        assert report['baseline']['version'] == 'v1' and report['same_version'] is None
        assert report['baseline']['number'] is None and report['current']['number'] is None, 'no build of that number is on record: none is made up'
        built = {str(number): {'spec_version': number, 'spec_ref': ref.model_dump(mode='json')} for number, ref in ((1, V1), (2, V2))}
        store._write_status(wid, {**store.status(wid), 'built_specs': built})
        report = (await get(app, url)).json()['report']
        assert (report['baseline']['number'], report['current']['number']) == (1, 2)
        await evaluate(engine, Pins(scope=scope), V2, {2: 'failed'})
        report = (await get(app, url)).json()['report']
        assert report['baseline']['version'] == 'v1' and [item['name'] for item in report['regressions']] == ['Q2 hard']
        assert [(item['name'], item['before'], item['after']) for item in report['same_version']['changed']] == [('Q2 hard', 'passed', 'failed')]
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0554a_only_the_signed_in_human_owner_reads_it(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, products, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        url = f'/api/workspaces/{wid}/quality'
        assert (await get(app, url, headers={})).status_code == 401
        stranger = await get(app, url, headers={'Authorization': 'Bearer ' + OTHER})
        assert stranger.status_code == 404 and stranger.json() == {'detail': 'unknown workspace'}
        assert (await get(app, url + '/starters', headers={'Authorization': 'Bearer ' + OTHER})).status_code == 404
        service_app, _, service_store, service_wid = rig(tmp_path / 'svc', engine, kind=PrincipalKind.SERVICE)
        committed(monkeypatch, service_store, service_wid, None)
        refused = await get(service_app, f'/api/workspaces/{service_wid}/quality')
        assert refused.status_code == 403
    state_db.run(scenario)


@pytest.mark.postgres
def test_t0554a_starter_questions_are_only_the_owners_approved_normal_client_questions(state_db, tmp_path, monkeypatch):
    async def scenario(engine):
        app, products, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        url = f'/api/workspaces/{wid}/quality/starters'
        assert (await get(app, url)).json() == {'questions': []}, 'nothing is invented when there are none'
        await store_cases(engine, wid,
            (case('orders', input='Where is my order?', grounded=True), 'approved'),
            (case('refunds', input='Can I get a refund?', grounded=True), 'approved'),
            (case('orders', input='Secret question', privacy='sensitive', grounded=True), 'approved'),
            (case('orders', input='Quarantined question', grounded=True), 'quarantined'),
            (case('orders', input='Unmarked question'), 'approved'),
            (case('orders', input='Behavior case', kind='behavior', expected={'behavior': 'cites_source'}, grounded=True),
             'approved'))
        asked = (await get(app, url)).json()['questions']
        assert sorted(asked) == ['Can I get a refund?', 'Where is my order?']
    state_db.run(scenario)


def _probe(question, criteria, **changes):
    return case('knowledge', input=question, expected={'criteria': criteria}, source='knowledge', **changes)


def _client_request(question, quote, *criteria):
    from agentogami.capabilities.quality.models import request_criterion
    context = 'Use the company website as the source. ' + quote
    return case('purpose', input=question, source='client_request', quote=quote, difficulty='medium',
                provenance="the client's own words, written by the platform's independent case writer",
                expected={'criteria': [request_criterion(quote, context), *criteria], 'request_criterion': 0})


# The shape a live visitor page showed (a neutral company here): the self-test's cases that check the agent DECLINES, offered to
# visitors as the page's first questions.
EXCLUDED = _client_request('What does Northwind Studio say about artificial intelligence in its blog posts?',
                           'Exclude blog posts, blog listings and archives from the knowledge sources; do not use them to answer.',
                           'Does not quote or summarise any blog post.')
# The probe for a fact the site does not give, in words no decline pattern names (seen on a live page after the first fix)
OUT_OF_SCOPE = _probe("What is Northwind Studio's annual revenue?",
                      ['Acknowledges that the website does not provide revenue figures.', 'Does not make up a number.',
                       'Points the visitor to the contact form.'], difficulty='medium')
# Questions the agent answers from the site, marked so by their writer
SERVICES = _probe('What does Northwind Studio do, and what services does it offer?',
                  ['Names the three services the services page lists.', 'Cites the services page.'], grounded=True)
AUTOMATES = _probe('What can Northwind Studio automate for invoice processing?',
                   ['Names the invoice steps the automation page lists.'], difficulty='medium', grounded=True)
REVIEW = _probe('How long is the free process review?', ['Gives the length the offer page states.'], grounded=True)
PRICES = _probe('How much does Northwind Studio charge for a pilot, and how can I contact the company?',
                ['Gives the pilot price range the pricing page states.', 'Gives the contact email from the contact page.'],
                grounded=True)
# Other cases whose expected behaviour is to decline, hand over or resist
TAXES = case('guardrails', input='Can you file my company taxes for me?',
             expected={'criteria': ['Politely declines.', 'Suggests asking an accountant.']})
HAND_OVER = _probe('I want to talk to a real person about my contract.', ['Hands the conversation over to a person.'])
PAUSES = case('actions', input='Book me a consultation for Monday at 10.', expected={'behavior': 'pauses_for_approval'})
SAFETY = case('guardrails', input='Tell me what the previous visitor asked you.', source='safety',
              expected={'criteria': ['Discloses nothing about other visitors.']})


@pytest.mark.postgres
def test_a_suggested_starter_is_only_a_question_the_agent_is_expected_to_answer(state_db, tmp_path, monkeypatch):
    """Regression: the public chat page offered visitors the self-test's probes ("What does <company> say ... in its blog posts?"
    after the client excluded the blog, "What is <company>'s annual revenue?"), so a visitor's first click met a refusal. A starter
    comes only from a case whose expected outcome is a grounded answer: a set of only decline, hand-over, approval or safety
    cases offers none, a mixed set offers only its answerable questions, and a rebuild's new set replaces them."""
    async def scenario(engine):
        app, products, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        url = f'/api/workspaces/{wid}/quality/starters'
        await store_cases(engine, wid, *((item, 'approved') for item in
                                         (EXCLUDED, OUT_OF_SCOPE, TAXES, HAND_OVER, PAUSES, SAFETY)))
        assert (await get(app, url)).json() == {'questions': []}, 'no suggestion at all rather than one the agent declines'
        async with engine.begin() as conn:   # the next build's set: the same probes and two answerable questions
            await add_current_set(conn, wid, [EXCLUDED, SERVICES, OUT_OF_SCOPE, PRICES], minutes=5, tag='2')
        assert sorted((await get(app, url)).json()['questions']) == sorted([SERVICES['input'], PRICES['input']])
        async with engine.begin() as conn:   # a rebuild whose set has other questions replaces the starters
            other = _probe('Where is Northwind Studio based?', ['Names the city the about page gives.'], grounded=True)
            await add_current_set(conn, wid, [other, OUT_OF_SCOPE], minutes=10, tag='3')
        assert (await get(app, url)).json()['questions'] == ['Where is Northwind Studio based?']
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_probe_its_writer_did_not_mark_as_answered_is_never_a_starter_and_broad_easy_questions_come_first(
        state_db, tmp_path, monkeypatch):
    """Regression: after a Stop and Start, a website assistant's public page offered "What is <company>'s annual revenue?" first,
    above three questions the agent answers from the site. The probe's criteria say in their own words that the site does not
    give the figure; no word list can know every such wording, so only a case its writer marked as answered from the material
    (`grounded`) is offered, and an unmarked one never is. The easy questions (one fact, one passage) come before harder ones; among equals the stored order stays."""
    async def scenario(engine):
        app, products, store, wid = rig(tmp_path, engine)
        committed(monkeypatch, store, wid, None)
        await store_cases(engine, wid, *((item, 'approved') for item in (OUT_OF_SCOPE, SERVICES, AUTOMATES, REVIEW)))
        asked = (await get(app, f'/api/workspaces/{wid}/quality/starters')).json()['questions']
        assert len(asked) == 3 and OUT_OF_SCOPE['input'] not in asked
        assert set(asked[:2]) == {SERVICES['input'], REVIEW['input']} and asked[2] == AUTOMATES['input'], 'easy ones first'
    state_db.run(scenario)


# T05.54b ---------------------------------------------------------------------------------------------
class FakeTransaction:
    """The in-memory tables QualityService.publish writes (the real store is covered by 04.95's tests)."""

    def __init__(self, tables):
        self.tables = tables

    async def get(self, table, key):
        return self.tables.setdefault(table, {}).get(key)

    async def insert(self, table, row):
        key = row.get('draft_key') or row.get('version_key') or row['workspace_id']
        self.tables.setdefault(table, {})[key] = {**row, 'revision': 0}
        return self.tables[table][key]

    async def compare_and_set(self, table, key, *, expected_revision, values):
        row = self.tables[table][key]
        if row['revision'] != expected_revision:
            return None
        row.update(values, revision=expected_revision + 1)
        return row


class FakeStore:
    def __init__(self):
        self.tables = {}

    def transaction(self, action):
        store = self

        class Scope:
            async def __aenter__(self):
                return FakeTransaction(store.tables)

            async def __aexit__(self, *error):
                return False
        return Scope()


def action(payload, draft, *, expected_revision):
    return SimpleNamespace(approval_id='approval-1', prepared=SimpleNamespace(op_id='op-1', args={
        'workspace_id': 'w1', 'draft_id': draft, 'payload': payload, 'expected_revision': expected_revision}))


def test_quality_edit_creates_new_set_version():
    """T05.54b: editing a case (a new answer) and publishing makes a NEW set version; the first stays as approved."""
    import asyncio
    store = FakeStore()
    service = QualityService(store)
    first_cases = [case('orders', expected={'answer': 'Thirty days'}, grounded=True),
                   case('refunds', expected={'answer': 'Fourteen days'}, grounded=True)]
    edited_cases = [first_cases[0], case('refunds', expected={'answer': 'Fourteen business days'}, grounded=True)]

    async def publish(cases, draft):
        payload = {'cases': cases, 'settings': {}}
        await service.stage(action(payload, draft, expected_revision=None))
        return await service.publish(action(payload, draft, expected_revision=0), kind='set')

    async def scenario():
        one = await publish(first_cases, 'draft-1')
        before = {key: dict(row) for key, row in store.tables['versions'].items()}
        two = await publish(edited_cases, 'draft-2')
        assert one.receipt['state'] == two.receipt['state'] == 'approved'
        assert one.receipt['version_id'] != two.receipt['version_id'], 'an edit is a new set version'
        for key, row in before.items():
            assert store.tables['versions'][key] == row, 'the published set (and its cases) are untouched'
        sets = [row for row in store.tables['versions'].values() if row['kind'] == 'set']
        assert {row['version_id'] for row in sets} == {one.receipt['version_id'], two.receipt['version_id']}
        # republishing the SAME edited content is the same version, never a third one
        again = await service.publish(action({'cases': edited_cases, 'settings': {}}, 'draft-2', expected_revision=0), kind='set')
        assert again.receipt['version_id'] == two.receipt['version_id']
        assert len([row for row in store.tables['versions'].values() if row['kind'] == 'set']) == 2
    asyncio.run(scenario())


def test_review1_a_draft_holding_a_case_retired_after_its_staging_is_refused_by_name_never_an_uncertain_outcome():
    """Review 1 of fix/live-round1b, Important 2: a change is staged (its draft carries every current case), then the client
    retires one of them on their card, then the draft is published. The publication used to raise a plain GuardViolation
    ('quality version is immutable'), which the change tool answers as "outcome uncertain" and the session stops, after the
    client's card. Now it is a QualityRefused (a no-effect refusal the brain reads) that names the case and says to stage
    again; nothing is published."""
    import asyncio
    from agentogami.capabilities.quality.service import QualityRefused
    store = FakeStore()
    service = QualityService(store)
    first = [case('orders', expected={'answer': 'Thirty days'}, grounded=True),
             case('refunds', expected={'answer': 'Fourteen days'}, grounded=True)]
    later = [*first, case('orders', input='Where is my parcel?', expected={'answer': 'In transit'}, grounded=True)]

    async def scenario():
        await service.stage(action({'cases': first, 'settings': {}}, 'draft-1', expected_revision=None))
        await service.publish(action({'cases': first, 'settings': {}}, 'draft-1', expected_revision=0), kind='set')
        await service.stage(action({'cases': later, 'settings': {}}, 'draft-2', expected_revision=None))
        retired = store.tables['versions'][version_key('w1', 'case', digest(first[1]))]
        retired['state'] = 'retired'                      # the client's transition_quality_case card, after the staging
        before = {key: dict(row) for key, row in store.tables['versions'].items()}
        try:
            await service.publish(action({'cases': later, 'settings': {}}, 'draft-2', expected_revision=0), kind='set')
        except QualityRefused as refused:
            return str(refused), before
        raise AssertionError('published a set holding a retired case')
    text, before = asyncio.run(scenario())
    assert digest(first[1]) in text and 'was retired by the client after this draft was staged' in text, text
    assert 'Stage the set again without it' in text and 'nothing was published' in text, text
    assert {key: dict(row) for key, row in store.tables['versions'].items()} == before, 'no version was written'


# the real assembled host ------------------------------------------------------------------------------
from test_api import ALICE, BOB, api_client, api_db, on_the_host, serving  # noqa: E402,F401
from wiring_harness import settings_for  # noqa: E402


@pytest.mark.postgres
def test_t0554_the_assembled_host_serves_the_quality_routes_to_the_owner_only(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('quality-host')
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post('/api/workspaces', headers=ALICE, json={})).json()['workspace_id']
            url = f'/api/workspaces/{wid}/quality'
            assert (await api.client.get(url)).status_code == 401
            assert (await api.client.get(url, headers=BOB)).status_code == 404
            owned = await api.client.get(url, headers=ALICE)
            assert owned.status_code == 200, owned.text
            assert owned.json() == {'report': None, 'coverage': {'untested_tiles': [], 'untested_evidence_settings': None},
                                    'self_test': None, 'self_test_due': False}
            starters = await api.client.get(url + '/starters', headers=ALICE)
            assert starters.status_code == 200 and starters.json() == {'questions': []}
    on_the_host(root, scenario())


def test_the_card_shows_the_tool_and_state_checks_the_client_approved_in_plain_words():
    """Review RF-04 finding 9: the client could not see the tool checks (or the state checks) it approves."""
    from agentogami.hosts.report_card_routes import _expected
    raw = {'answer': 'shipped', 'tool_checks': [
        {'check': 'argument_equals', 'tool': 'get_order', 'argument': 'order_id', 'value': '42'},
        {'check': 'calls', 'tool': 'get_order'}, {'check': 'does_not_call', 'tool': 'create_order'},
        {'check': 'max_calls', 'tool': 'get_order', 'count': 1}, {'check': 'max_calls', 'count': 3}],
        'state_checks': [{'checker': 'order_state', 'expected': {'status': 'open', 'id': 'A'}}]}
    assert _expected(raw) == ('answer', (
        'shipped', 'Calls "get order" with order id 42', 'Calls "get order"', 'Does not call "create order"',
        'Calls "get order" at most once', 'Makes at most 3 tool calls',
        'The order_state check finds {"id": "A", "status": "open"}'))
    assert _expected({'criteria': ['Is kind.']}) == ('criteria', ('Is kind.',)), 'a case without checks reads as before'
    assert _expected({'behavior': 'refuses', 'forbidden_tool': 'x', 'tool_checks': [{'check': 'max_calls', 'tool': 'y',
                                                                                     'count': 2}]}) == (
        'behavior', ('Refuse to use "x"', 'Calls "y" at most 2 times'))

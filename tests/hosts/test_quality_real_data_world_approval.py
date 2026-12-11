"""Real customer data reaches the judge model only after the client approved that
test world on a card.

Before: `stage_quality_fixture` took `provenance` and `allowed_judge_providers` as the brain's own text, and a build's first test
world needs no card, so a world that only said it was not made up let the set's judge read a case of real words the
PLATFORM recorded (a propose_cases case pinned to an approved real source, a confirmed feedback case) without the client ever
being asked (fix 5's finding, `hosts/test_world.judge_providers`).

Now a case the platform recorded as real (`test_world.recorded_real`) is judged only in a test world whose version the client
approved on its card (publish_quality_change kind fixture, the consumed approval of exactly that call, `client_approved_world`).
Without it the self-test still runs: those cases are not judged ("not judged: the client has not approved this test world for
real data"), never counted as passed, and the report counts them. The attacks:
- the brain stages a world claiming any provenance and any judge list: the cases are still not judged (no judge request holds them);
- a world the client approved, then a different content under the same approval: not approved (content binding, invariant 3);
- another workspace's approved world: not approved here.
No live model: the designer, the target and the judge are scripted (CensusTransport); Postgres is the real store.
"""
from dataclasses import replace
import hashlib
import json

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve, _turn
from test_quality_driver import _target
from test_quality_judge_native import judge_pin, verdict
from test_quality_native import configured
from test_quality_starter import _approve
from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.generation import source_provenance
from agentogami.capabilities.quality.models import QualityScope, digest, normalize_case
from agentogami.capabilities.quality.tables import evaluation_jobs, versions
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.test_world import demo_fixture
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

PIN = source_provenance('src_orders', 'a' * 64, 'get_order sample')   # the generation's own source pin (propose_cases)
REAL = {'kind': 'question', 'input': 'What did order 7 cost in total?', 'expected': {'criteria': ['States the total of order 7']},
        'difficulty': 'medium', 'source': 'real_data', 'tile': 'status', 'privacy': 'sensitive', 'provenance': PIN,
        'grounded': True}
REAL_NORMAL = {**REAL, 'input': 'Which way of paying did order 8 use?', 'expected': {'criteria': ['Names the payment of order 8']},
               'privacy': 'normal'}
NOT_JUDGED = 'not judged: the client has not approved this test world for real data'


def _world(client, wid, **changes):
    """A world the brain stages, CLAIMING not to be made up and listing the judge (both are its own text)."""
    world = demo_fixture(QualityScope(client_id=client, tenant_id='t1', subject_id='u1', workspace_id=wid)
                         ).model_dump(mode='json', by_alias=True)
    return {**world, 'provenance': 'upload:clients-own-export', **changes}


def _rig(brain_api_db, tmp_path, brain_client, *, card):
    """The build, a self-test task, the test world (published under the build approval; with `card`, a changed world published
    on the client's own card after it) and then the set, and eval_run naming the newest world."""
    settings_, client, products = configured(brain_api_db, tmp_path, brain_client)
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'), 'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client': (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))
    pin = judge_pin(client)
    wid = products.create(_who(settings_.client_id))
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case.', 'dials': {'max_cost_usd': 0.5}})
    products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    world = _world(settings_.client_id, wid, allowed_judge_providers=[pin['judge']['provider']])
    changed = {**world, 'provenance': 'upload:clients-own-export-2'}
    shared = {}

    async def evaluate(_):
        async with shared['kernel'].host.engine.connect() as conn:
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == settings_.client_id,
                                                           tasks.c.objective == 'self-test'))).mappings().one()
            rows = (await conn.execute(select(versions).where(versions.c.workspace_id == wid))).mappings().all()
        [named] = [row for row in rows if row['kind'] == 'fixture' and row['version_id'] == digest(changed if card else world)]
        [published] = [row for row in rows if row['kind'] == 'set']
        return ToolCall('eval_run', dict(workspace_id=wid, task=task['task_id'], set_version=published['version_id'],
            set_sha256=published['sha256'], fixture_version=named['version_id'], fixture_sha256=named['sha256'],
            agent_version=products.store().status(wid)['spec_ref'],
            total_limits=dict(model_requests=200, tool_calls=200, active_time_s=1800., policy_denials=80, spend=500000),
            case_limits=dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)))
    base = {'workspace_id': wid, 'draft_id': 'world'}
    turns = [('build', True), ('task', True), ('world-draft', False), ('world-publish', False)]
    replies = [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built'),
        ToolCall('create_task', {'objective': 'self-test', 'constraints': ['the cap'], 'done_criteria': ['a report'],
                                 'limits': {'spend': 500000, 'max_runs': 80}, 'scope': ['eval_run']}), Text('Created'),
        ToolCall('stage_quality_fixture', {**base, 'payload': world, 'expected_revision': None}), Text('Draft'),
        ToolCall('approve_quality_fixture', {**base, 'payload': world, 'expected_revision': 0}), Text('Published')]
    if card:
        turns += [('world-change-draft', False), ('world-change', True)]
        replies += [ToolCall('stage_quality_fixture', {**base, 'payload': changed, 'expected_revision': 1}), Text('Draft'),
                    ToolCall('publish_quality_change', {**base, 'payload': changed, 'expected_revision': 2, 'kind': 'fixture'}),
                    Text('Changed')]
    payload = {'cases': [CASE, REAL, REAL_NORMAL], 'settings': pin}
    turns += [('set-draft', False), ('set-publish', False), ('eval', False)]
    replies += [ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'set', 'payload': payload,
                                               'expected_revision': None}), Text('Draft'),
                ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'set', 'payload': payload,
                                                 'expected_revision': 0}), Text('Published'),
                evaluate, Text('Admitted')]
    return settings_, client, products, wid, shared, CensusTransport('anthropic', replies), turns


async def _run_turns(api, kernel, wid, turns):
    """The turns in order, a card approved where `turns` says so (test_quality_starter._published, with these turns)."""
    response = await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                             json={'selected_mode': 'work'})
    assert response.status_code == 200, response.text
    response = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                             json={'profile': 'act', 'expected_revision': 0})
    assert response.status_code == 200, response.text
    for name, approval in turns:
        if name == 'task':
            response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                      json={'input': 'self-test', 'request_key': 'real-task'})
            assert response.status_code == 202, response.text
            [lease] = await kernel.runtime.claim('real-task', 1)
            run = lease.run_id
            await kernel.runtime.execute(lease)
        else:
            run = await _turn(api, kernel, wid, 'real-' + name)
        if approval:
            await _approve(api, kernel, run, name)
    async with kernel.host.engine.connect() as conn:
        row = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).mappings().one()
    return evaluation_rows._job(row)


def _judge():
    """Every judge request is answered passed; the requests are kept, so a test can say what reached the judge."""
    async def judging():
        return verdict(('passed', 'The answer says "Done".'), sent=target.requests[-1])
    target = _target({'untrusted-evaluation': judging}, count=120)
    return target


def _judged_inputs(target):
    return [sent.body.decode() for sent in target.requests if 'untrusted-evaluation' in sent.body.decode()]


@pytest.mark.postgres
def test_a_world_the_brain_published_without_a_card_never_lets_the_judge_read_real_data(brain_api_db, brain_client, tmp_path):
    """The attack: the brain's world claims it holds the client's real rows and lists the judge. It is a build's first world,
    published under the build approval (no card). The self-test runs; the two real-data cases (one sensitive, one normal) are not
    judged and never counted as passed, no judge request holds their words, and the report counts them by name.
    Plant: drop the check in the judge starter and the judge reads both, and passes them."""
    from agentogami.hosts.brain_home import current_set_view
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    settings, client, products, wid, shared, source, turns = _rig(brain_api_db, tmp_path, brain_client, card=False)
    target = _judge()

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _run_turns(api, kernel, wid, turns)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            rows = {row['name']: row for row in report.report['cases']}
            for case in (REAL, REAL_NORMAL):
                row = rows[case['input']]
                assert (row['result'], row['evidence']) == ('indeterminate', [NOT_JUDGED]), row
            judged = _judged_inputs(target)
            assert judged, 'the other cases were judged'
            assert not [body for body in judged if REAL['input'] in body or REAL_NORMAL['input'] in body], 'no judge read real data'
            assert report.report['real_data_not_judged'] == {
                'count': 2, 'ids': sorted(digest(normalize_case(case)) for case in (REAL, REAL_NORMAL)),
                'text': '2 real-data cases were not judged: the client has not approved this test world for real data'}
            assert report.report['gates']['raw']['overall'] is False, 'a case left unjudged is never counted as passed'
            # read_agent_quality's current set marks them, and they are not "never judged": they wait for the client
            view = await current_set_view(kernel, _who(settings.client_id), wid)
            marked = {item['id'] for item in view['cases'] if item.get('waits_for_world_approval')}
            assert marked == set(report.report['real_data_not_judged']['ids']) and view['waits_for_world_approval'] == 2
            assert view['never_judged'] == 0
            # the brain's status line carries it, from the host's bounded facts
            from agentogami.hosts.brain import _latest_evaluation
            from brain.phases import _evaluation_fact
            facts = await _latest_evaluation(kernel, products, _who(settings.client_id), wid)
            assert facts['real_data_not_judged'] == 2, facts
            assert ('2 real-data cases were not judged: the client has not approved this test world for real data '
                    '(publish_quality_change, kind fixture, asks them); not counted as passed.') in _evaluation_fact(facts)
    run_async(scenario())


@pytest.mark.postgres
def test_a_world_the_client_approved_on_its_card_lets_the_judge_read_real_data_and_only_that_exact_version(
        brain_api_db, brain_client, tmp_path):
    """The client approves the changed world on its own card (publish_quality_change kind fixture): its real-data cases are
    judged. The approval binds that version only: the first world (the build approval's), a version planted under the card's
    approval with other content, and the approved world copied into another workspace are not approved."""
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    from agentogami.hosts.test_world import client_approved_world
    settings, client, products, wid, shared, source, turns = _rig(brain_api_db, tmp_path, brain_client, card=True)
    target = _judge()

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _run_turns(api, kernel, wid, turns)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            rows = {row['name']: row for row in report.report['cases']}
            for case in (REAL, REAL_NORMAL):
                assert (rows[case['input']]['result'], rows[case['input']]['mode']) == ('passed', 'judge'), rows[case['input']]
            assert any(REAL['input'] in body for body in _judged_inputs(target))
            assert 'real_data_not_judged' not in report.report
            scope = QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1', workspace_id=wid)
            async with kernel.host.engine.begin() as conn:
                fixtures = (await conn.execute(select(versions).where(versions.c.workspace_id == wid,
                                                                      versions.c.kind == 'fixture'))).mappings().all()
                [approved] = [row for row in fixtures if row['version_id'] == job.claim.request.fixture_version]
                [first] = [row for row in fixtures if row['version_id'] != approved['version_id']]
                assert await client_approved_world(conn, scope, approved['version_id'], approved['sha256'])
                assert not await client_approved_world(conn, scope, first['version_id'], first['sha256']), 'build approval'
                assert not await client_approved_world(conn, scope, approved['version_id'], first['sha256']), 'another sha'
                # the brain changes the world: other content can never ride on the card the client gave for this version
                other = {**dict(approved['payload']), 'provenance': 'changed after the card'}
                await conn.execute(versions.insert().values(**{**dict(approved), 'version_key': digest([wid, 'fixture', digest(other)]),
                    'version_id': digest(other), 'payload': other, 'sha256': digest(other)}))
                assert not await client_approved_world(conn, scope, digest(other), digest(other))
                # another workspace of the same client: the approval is this workspace's card, not that one's
                elsewhere = products.create(_who(settings.client_id))
                from agentogami.capabilities.quality.tables import workspaces
                root = (await conn.execute(select(workspaces).where(workspaces.c.workspace_id == wid))).mappings().one()
                await conn.execute(workspaces.insert().values(**{**dict(root), 'workspace_id': elsewhere}))
                await conn.execute(versions.insert().values(**{**dict(approved), 'workspace_id': elsewhere,
                    'version_key': digest([elsewhere, 'fixture', approved['version_id']])}))
                there = scope.model_copy(update={'workspace_id': elsewhere})
                assert not await client_approved_world(conn, there, approved['version_id'], approved['sha256'])
    run_async(scenario())

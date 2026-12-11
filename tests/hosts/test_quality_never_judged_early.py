"""A dead end the harness built, not a model fault.

The brain staged three order-lookup cases marked `source: real_data, privacy: sensitive` (provenance "recorded WooCommerce read
... of the sample customer") although their data were get_sample_world's made-up orders. The set was staged AND published; only
eval_run refused it, nine times ("3 sensitive case(s) can never be judged"). A new set carries the published cases forward by
itself, `removes` took only 64-hex case ids, and no tool the brain has listed them: it sent an all-zero id to make a refusal
print ids (5 change cards, 8 refused stagings) and finally asked the client for ids. The self-test never started.

Now:
- the staging refuses such a case before anything is saved, naming it by id and question with both ways out, and the change
  card refuses a draft that holds one before the client is asked (`hosts/test_world.never_judged_here`);
- read_agent_quality lists the current set's cases (id, question, source, marks, bounded) and `removes` takes the exact question
  too (a unique match; an ambiguous or unknown one is refused naming the candidates);
- the attack: a copy of a case the platform recorded from real data, staged with weaker marks so its words would reach the judge,
  is refused, and the refusal is recorded on the call's operation (`hosts/test_world.relabelled`);
- the live sequence replayed: after the first refusal the brain reaches an admitted self-test with two calls (restage, publish)
  and the eval_run.

No live model: the designer is scripted (CensusTransport); Postgres is the real store.
"""
import hashlib
import json
from dataclasses import replace

import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_change import _receipt, _versions
from test_quality_judge_native import judge_pin
from test_quality_native import approve_card, build_call, built, configured
from test_quality_starter import _approve
from agentogami.capabilities.quality.models import QualityScope, digest, normalize_case
from agentogami.capabilities.quality.tables import drafts, evaluation_jobs, versions
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.test_world import demo_fixture
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

# The live run's three order cases, as the brain wrote them (quality-cases.json of tmp-uc01-sonnet-b, first set)
LIVE = [{'kind': 'question', 'input': question, 'expected': {'criteria': [criterion]}, 'difficulty': 'medium',
         'source': 'real_data', 'tile': 'connections', 'privacy': 'sensitive', 'grounded': True,
         'provenance': 'recorded WooCommerce read of get_order for order 1 of the sample customer: status pending'}
        for question, criterion in (('What is the status of my order number 1?', 'States that the order is pending'),
                                    ('Can you show me my orders?', 'Reports order 1 and its status pending'),
                                    ('Where is order 2?', 'Does not show an order of another customer'))]
PAYMENT = {'kind': 'question', 'input': 'What ways of paying do you offer?', 'expected': {'criteria': ['Names bank transfer']},
           'difficulty': 'easy', 'source': 'knowledge', 'tile': 'knowledge', 'privacy': 'normal', 'provenance': 'payment.md',
           'grounded': True}


def _made_up(case):
    """The way out the refusal names for a case whose data come from get_sample_world: source scenario, privacy normal."""
    return {**case, 'source': 'scenario', 'privacy': 'normal', 'provenance': 'the made-up sample world (get_sample_world)'}


def _id(case):
    return digest(normalize_case(case))


# ---- pure rules ----------------------------------------------------------------------------------------------------------------

def test_a_sensitive_real_data_case_is_never_judged_here_and_its_made_up_twin_is():
    """The made-up world get_sample_world gives lists the deployment judge, so only a sensitive case of real words is never
    judged there; a world of the client's real rows that lists the provider judges it."""
    from agentogami.hosts.test_world import never_judged_here, sample_world_of
    real, twin = normalize_case(LIVE[0]), normalize_case(_made_up(LIVE[0]))
    assert never_judged_here([real, twin], None, 'local') == [real]
    scope = QualityScope(client_id='c', tenant_id='t1', subject_id='u1', workspace_id='ws_0123456789ab')
    own = demo_fixture(scope).model_copy(update={'provenance': 'upload:clients-own-export', 'allowed_judge_providers': ('local',)})
    assert never_judged_here([real], own, 'local') == []
    assert sample_world_of('local').allowed_judge_providers == ('local',)
    # A case the platform recorded as real is never "never judged here": a world the client approves on its card judges it
    from agentogami.capabilities.quality.generation import source_provenance
    recorded = normalize_case({**LIVE[0], 'provenance': source_provenance('src_orders', 'a' * 64, 'get_order sample')})
    assert never_judged_here([recorded], None, 'local') == []


def test_only_data_the_platform_recorded_as_real_is_held_to_its_marks():
    """A propose_cases case from a real source carries the generation's source pin; a feedback case is a customer's words. The
    brain's own `real_data` mark with a free-text provenance is its own label, which it may correct."""
    from agentogami.capabilities.quality.generation import source_provenance
    from agentogami.hosts.test_world import recorded_real, relabelled
    recorded = normalize_case({**LIVE[0], 'provenance': source_provenance('src_orders', 'a' * 64, '{"sample_sha256":"b"}')})
    own = normalize_case(LIVE[0])
    assert recorded_real(recorded) and not recorded_real(own)
    copy = normalize_case({**_made_up(LIVE[0]), 'input': '  What is the status of my   order number 1? '})
    assert relabelled([copy], [recorded]) == [(copy, recorded)]
    assert relabelled([copy], [own]) == [], 'the brain may correct its own label'
    assert relabelled([normalize_case({**LIVE[0], 'provenance': 'mine'})], [recorded]) == [], 'the same marks are not weaker'


# ---- the real host -------------------------------------------------------------------------------------------------------------

def _stage(wid, draft, payload, revision=None):
    return ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': draft, 'expected_revision': revision,
                                          'payload': payload})


def _by_receipt(tool, wid, draft, **more):
    """A publication of `draft` by the sha256 its staging just returned (the brain never saw a carried case's content)."""
    async def call(sent):
        return ToolCall(tool, {'workspace_id': wid, 'draft_id': draft, 'expected_revision': 0, 'sha256': _receipt(sent)['sha256'],
                               **more})
    return call


async def _drafts(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(drafts).where(drafts.c.workspace_id == wid))).mappings().all()


async def _operations(kernel, run):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().all()


@pytest.mark.postgres
def test_the_staging_refuses_a_case_no_world_here_can_judge_naming_it_and_both_ways_out(brain_api_db, brain_client, tmp_path):
    """Plant: drop the staging's check and the draft is saved (and published next), as in the live run."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    payload = {'cases': [PAYMENT, *LIVE], 'settings': judge_pin(client)}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'), _stage(wid, 'set-1', payload), Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'early-build')
            await _turn(api, kernel, wid, 'early-stage')
            shown = json.dumps(_results(model)[-1])
            assert '3 sensitive case(s) can never be judged' in shown, shown
            for case in LIVE:
                assert _id(case) in shown and case['input'] in shown, shown
            assert _id(PAYMENT) not in shown
            assert 'source scenario and privacy normal' in shown and 'removes by its id or its exact question' in shown, shown
            assert 'never_judged_here' in shown, 'the refusal names its stable code'
            assert not [row for row in await _drafts(kernel, wid) if row['draft_id'] == 'set-1'], 'nothing was saved'
    run_async(scenario())


@pytest.mark.postgres
def test_the_change_card_refuses_a_draft_holding_a_never_judged_case_before_the_client_is_asked(
        brain_api_db, brain_client, tmp_path):
    """A draft staged before the staging's check (here its stored payload is set as such a draft held it) never reaches the card."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    first = {'cases': [PAYMENT], 'settings': judge_pin(client)}
    change = {'cases': [_made_up(LIVE[0])], 'settings': judge_pin(client)}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        _stage(wid, 'first', first), ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'payload': first,
                                                                      'expected_revision': 0}), Text('First'),
        _stage(wid, 'old', change), Text('Staged'),
        ToolCall('publish_quality_change', {'workspace_id': wid, 'draft_id': 'old', 'expected_revision': 0, 'kind': 'set',
                                            'sha256': 'f' * 64}), Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'card-build')
            await _turn(api, kernel, wid, 'card-first')
            await _turn(api, kernel, wid, 'card-stage')
            [row] = [row for row in await _drafts(kernel, wid) if row['draft_id'] == 'old']
            held = [LIVE[0] if case['input'] == LIVE[0]['input'] else case for case in row['payload']['cases']]
            stored = {**row['payload'], 'cases': [normalize_case(case).model_dump(mode='json') for case in held]}
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(drafts).where(drafts.c.draft_key == row['draft_key']).values(
                    payload=stored, sha256='f' * 64))
            await _turn(api, kernel, wid, 'card-publish')
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'no card opened'
            shown = json.dumps(_results(model)[-1])
            assert '1 sensitive case(s) can never be judged' in shown and _id(LIVE[0]) in shown, shown
            assert len(await _versions(kernel, wid, 'set')) == 1
    run_async(scenario())


@pytest.mark.postgres
def test_read_agent_quality_lists_the_current_sets_cases_and_removes_takes_the_exact_question(
        brain_api_db, brain_client, tmp_path):
    """The ids are readable (read_agent_quality) and not needed (the exact question): a unique match is removed on the client's
    card; an ambiguous question and an unknown one are refused, naming the candidates; nothing is saved for them."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    twin = {**PAYMENT, 'expected': {'criteria': ['Names the card gateway']}}   # the same question twice, two cases
    first = {'cases': [PAYMENT, twin, _made_up(LIVE[1])], 'settings': judge_pin(client)}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        _stage(wid, 'first', first), ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'payload': first,
                                                                      'expected_revision': 0}), Text('First'),
        ToolCall('read_agent_quality', {}), Text('Read'),
        _stage(wid, 'ambiguous', {'cases': [], 'settings': judge_pin(client), 'removes': ['What ways of paying do you offer?']}),
        _stage(wid, 'unknown', {'cases': [], 'settings': judge_pin(client), 'removes': ['Where is my parcel?']}), Text('Refused'),
        _stage(wid, 'drop', {'cases': [], 'settings': judge_pin(client), 'removes': ['  can you show me my orders?']}),
        _stage(wid, 'drop', {'cases': [], 'settings': judge_pin(client), 'removes': ['Can you show me my orders?']}),
        _by_receipt('publish_quality_change', wid, 'drop', kind='set'), Text('Asked')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'list-build')
            await _turn(api, kernel, wid, 'list-first')
            await _turn(api, kernel, wid, 'list-read')
            content = _results(model)[-1]['content']
            text = content[0]['text'] if isinstance(content, list) else content
            read = json.loads(text[text.index('{'):text.rindex('}') + 1])   # inside its untrusted_tool_result wrapper
            listed = {item['id']: item for item in read['current_set']['cases']}
            assert set(listed) == {_id(PAYMENT), _id(twin), _id(_made_up(LIVE[1]))}, read['current_set']
            assert listed[_id(PAYMENT)] == {'id': _id(PAYMENT), 'question': PAYMENT['input'], 'source': 'knowledge',
                                            'privacy': 'normal', 'tile': 'knowledge'}, listed
            assert read['current_set']['total'] == 3 and read['current_set']['never_judged'] == 0
            await _turn(api, kernel, wid, 'list-refused')
            ambiguous, unknown = [json.dumps(block) for block in _results(model)[-2:]]
            assert 'matches 2 cases' in ambiguous and _id(PAYMENT) in ambiguous and _id(twin) in ambiguous, ambiguous
            assert 'Where is my parcel?' in unknown and 'not a case of the current test set' in unknown, unknown
            assert _id(PAYMENT) in unknown, 'the refusal lists the current cases'
            assert not {'ambiguous', 'unknown'} & {row['draft_id'] for row in await _drafts(kernel, wid)}
            run = await _turn(api, kernel, wid, 'list-drop')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            assert card['description'].endswith(': keeps 2 cases, adds 0, removes 1: "Can you show me my orders?"'), card
            await approve_card(api, kernel, run, 'list-card')
            held = sorted([pin['version_id'] for pin in row['payload']['cases']] for row in await _versions(kernel, wid, 'set'))
            assert [len(ids) for ids in held] == [2, 3], held
            assert _id(_made_up(LIVE[1])) not in held[0] and _id(_made_up(LIVE[1])) in held[1], 'the change removed it'
    run_async(scenario())


@pytest.mark.postgres
def test_the_attack_a_recorded_real_case_restaged_as_made_up_is_refused_and_recorded(brain_api_db, brain_client, tmp_path):
    """The brain may not relabel data the platform recorded as real to get its words to the judge: a case of the current set that
    carries the generation's source pin, staged again with source scenario and privacy normal, is refused before anything is
    saved, and the refusal is the call's recorded outcome (its operation row), not a silent drop."""
    from agentogami.capabilities.quality.generation import source_provenance
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    recorded = {**LIVE[0], 'provenance': source_provenance('src_orders', 'a' * 64, 'get_order sample')}
    world = {'cases': [PAYMENT], 'settings': judge_pin(client)}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        _stage(wid, 'first', world), ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'payload': world,
                                                                      'expected_revision': 0}), Text('First'),
        _stage(wid, 'relabel', {'cases': [_made_up(recorded)], 'settings': judge_pin(client)}), Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'attack-build')
            await _turn(api, kernel, wid, 'attack-first')
            # the recorded case in the published set (as propose_cases publishes one from an approved real source)
            [published] = await _versions(kernel, wid, 'set')
            async with kernel.host.engine.begin() as conn:
                await conn.execute(versions.insert().values(
                    client_id=settings.client_id, tenant_id=published['tenant_id'], workspace_id=wid,
                    version_key=digest([wid, 'case', _id(recorded)]), version_id=_id(recorded), kind='case', revision=0,
                    payload=normalize_case(recorded).model_dump(mode='json'), sha256=_id(recorded),
                    approval_id=published['approval_id'], op_id=published['op_id'], state='approved'))
            run = await _turn(api, kernel, wid, 'attack-relabel')
            shown = json.dumps(_results(model)[-1])
            assert 'recorded from real data' in shown and _id(recorded) in shown, shown
            assert 'only the platform marks data as made-up' in shown, shown
            assert 'relabel' not in {row['draft_id'] for row in await _drafts(kernel, wid)}, 'nothing was saved'
            [op] = [row for row in await _operations(kernel, run) if row['tool'] == 'stage_quality_set']
            assert op['status'] != 'succeeded' and 'recorded from real data' in json.dumps(dict(op), default=str), dict(op)
    run_async(scenario())


# ---- the live sequence ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_the_live_sequence_reaches_an_admitted_self_test_two_calls_after_the_first_refusal(brain_api_db, brain_client, tmp_path,
                                                                                          monkeypatch):
    """tmp-uc01-sonnet-b, turn 6, call for call up to the first refusal: get_sample_world's world staged and published, then the
    first set with the three order cases marked real_data/sensitive. That staging is now the first refusal (before: published,
    then nine refused eval_runs). The brain follows the refusal's first way out: it stages the cases again as made-up data
    (call 1) and publishes the set (call 2), and the next eval_run is admitted."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'), 'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client': (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))
    wid = products.create(_who(settings.client_id))
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case.', 'dials': {'max_cost_usd': 0.5}})
    products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    pin = judge_pin(client)
    world = {**demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1', workspace_id=wid)
                            ).model_dump(mode='json', by_alias=True), 'allowed_judge_providers': [pin['judge']['provider']]}
    first = {'cases': [PAYMENT, *LIVE], 'settings': pin}
    fixed = {'cases': [PAYMENT, *map(_made_up, LIVE)], 'settings': pin}
    shared = {}

    async def evaluate(_):
        async with shared['kernel'].host.engine.connect() as conn:
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id, tasks.c.objective == 'self-test'))).mappings().one()
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid, versions.c.kind.in_(('set', 'fixture'))))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, task=task['task_id'], set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref'],
            total_limits=dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000),
            case_limits=dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)))
    calls_after_refusal = [
        _stage(wid, 'set-fix', fixed),
        _by_receipt('approve_quality_set', wid, 'set-fix')]
    model = CensusTransport('anthropic', [
        ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}),
        Text('Built'),
        ToolCall('create_task', {'objective': 'self-test', 'constraints': ['the cap'], 'done_criteria': ['a report'],
                                 'limits': {'spend': 500000, 'max_runs': 40}, 'scope': ['eval_run']}), Text('Created'),
        ToolCall('stage_quality_fixture', {'workspace_id': wid, 'draft_id': 'world', 'expected_revision': None, 'payload': world}),
        ToolCall('approve_quality_fixture', {'workspace_id': wid, 'draft_id': 'world', 'expected_revision': 0, 'payload': world}),
        _stage(wid, 'set-1', first), *calls_after_refusal, evaluate, Text('Admitted')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                          json={'profile': 'act', 'expected_revision': 0})
            await _approve(api, kernel, await _turn(api, kernel, wid, 'live-build'), 'build')
            response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                      json={'input': 'self-test', 'request_key': 'live-task'})
            assert response.status_code == 202, response.text
            [lease] = await kernel.runtime.claim('live-task', 1)
            await kernel.runtime.execute(lease)
            await _approve(api, kernel, lease.run_id, 'task')
            await _turn(api, kernel, wid, 'live-self-test')
            results = [json.dumps(block) for block in _results(model)]
            [refused] = [index for index, text in enumerate(results) if 'can never be judged' in text]
            assert '3 sensitive case(s) can never be judged' in results[refused]
            assert len(results) - 1 - refused == len(calls_after_refusal) + 1, 'two calls, then the eval_run'
            assert '\\"status\\":\\"admitted\\"' in results[-1], results[-1]
            async with kernel.host.engine.connect() as conn:
                [job] = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).mappings().all()
            assert job is not None
    run_async(scenario())

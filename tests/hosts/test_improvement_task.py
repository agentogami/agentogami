"""P20 and (live s-gate8-faq on 583de775): the improvement loop could not start, and its refusals killed runs.

(a) improvement_step (a READ) raised the host's GuardViolation (no finished baseline yet, the self-test task named as the
improvement task), which ended the whole run `failed`; (b) edit_candidate raised one before its commit and ended
`uncertain`, so the run stuck in needs_reconciliation and the brain repeated the call; (c) nothing made or named an
improvement task: list_tasks showed only the self-test task, on which the critic refused.

Now every refusal of the improvement tools is a no-effect tool error with its named reason, and the client's build
approval also authorizes ONE host-made improvement task for the build (hosts/improvement_task.py): made beside the
self-test task at its admission, never started on its own, named on the brain's status line with its rounds.

No live model: the designer and the agent are scripted.
"""
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_starter import _fixture
from test_rebuild_selftest import _jobs
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded mechanics (as test_selftest_evicted): 's deployment judge is switched off here."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


async def _tasks(kernel):
    from agentogami.hosts.task_schema import links, tasks
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(tasks))).mappings().all()
        linked = {row.task_id: row.target for row in (await conn.execute(select(links.c.task_id, links.c.target)))}
    return {(row['source_message'] or {}).get('origin'): {**dict(row), 'link': linked.get(row['task_id'])} for row in rows}


async def _claims(kernel, task_id):
    from agentogami.hosts.task_start_schema import starts
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(starts).where(starts.c.task_id == task_id))).mappings().all()


def _last_result(source):
    """The last tool result the brain was shown, as text."""
    messages = json.loads(source.requests[-1].body)['messages']
    [block] = [block for message in messages for block in message.get('content', [])
               if isinstance(block, dict) and block.get('type') == 'tool_result'][-1:]
    content = block['content']
    return content if isinstance(content, str) else ''.join(part.get('text', '') for part in content)


async def _status(api, run_id):
    return (await api.get(f'/api/runs/{run_id}', headers=_headers())).json()


@pytest.mark.postgres
def test_the_build_approval_makes_one_improvement_task_that_never_starts_alone_and_the_status_line_names_it(
        brain_api_db, brain_client, tmp_path):
    from agentogami.capabilities.quality.improvement import MAX_ROUNDS
    from agentogami.hosts.improvement_task import IMPROVEMENT_TOOLS
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), Text('Status read')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            found = await _tasks(kernel)
            selftest, improvement = found['self-test'], found['improvement']
            assert job.claim.request.task == selftest['task_id']
            # under the same build approval, owner, conversation and cap as the self-test task
            assert improvement['source_message']['approval_id'] == selftest['source_message']['approval_id']
            assert improvement['owner_subject_id'] == selftest['owner_subject_id']
            assert improvement['link'] == selftest['link'] == f'brain:{wid}'
            # review 1 (2): one claim more than the loop's rounds, the case writer's, which is never counted as a round
            from agentogami.hosts.improvement_task import LOOK_CLAIMS, WRITER_CLAIMS
            assert improvement['spend_limit'] == selftest['spend_limit'] and improvement['max_runs'] == MAX_ROUNDS + WRITER_CLAIMS + LOOK_CLAIMS   # And the second looks'
            assert set(improvement['scope_snapshot']['allowed_tools']) <= set(IMPROVEMENT_TOOLS)
            assert improvement['state'] == 'open' and improvement['creation_key'].startswith('improvement:')
            # it has no work of its own: the task scan never starts an initial run for it (that run would be the brain)
            await kernel.runtime.default._task_starts.scan()
            assert await _claims(kernel, improvement['task_id']) == []
            await _turn(api, kernel, wid, 'status')
            body = source.requests[-1].body.decode('utf-8')
            assert f"Improvement task: {improvement['task_id']}; rounds used 0 of {MAX_ROUNDS}." in body, body[-3000:]
    run_async(scenario())


@pytest.mark.postgres
def test_improvement_refusals_are_named_tool_errors_and_never_end_or_stick_the_run(brain_api_db, brain_client, tmp_path):
    """P20 (a) and (b): the calls the live brain made, each refused by name; every run completes and nothing is pending."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    calls = []

    async def call(sent):
        return calls.pop(0)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
                                           *(call, Text('Read the refusal')) * 4])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            found = await _tasks(kernel)
            selftest, improvement = found['self-test']['task_id'], found['improvement']['task_id']
            ref = products.store().status(wid)['spec_ref']
            edit = {'workspace_id': wid, 'task': selftest, 'base': ref, 'parent': None, 'operations': [
                {'kind': 'instructions', 'text': 'Answer from the page.', 'reason': 'The case failed.'}]}
            for key, made, refused in (
                    # the live turns 7, 8, 10: the self-test task, while the self-test still runs
                    ('step-selftest', ToolCall('improvement_step', {'task': selftest,
                        'baseline_evaluation_id': job.evaluation_id}), 'is the self-test task'),
                    # the build's own improvement task, with a baseline that has no report card
                    ('step-unfinished', ToolCall('improvement_step', {'task': improvement,
                        'baseline_evaluation_id': job.evaluation_id}), None),
                    # the critic on the self-test task (live: "evaluation continuation requires its own exact host")
                    ('critic-selftest', ToolCall('ask_critic', {'task': selftest, 'evaluation_id': job.evaluation_id}),
                     'is the self-test task'),
                    # the live turns 13-16: a candidate edit under the self-test task, refused before its commit
                    ('candidate-selftest', ToolCall('edit_candidate', edit), None)):
                calls.append(made)
                run = await _turn(api, kernel, wid, key)
                status = await _status(api, run)
                assert status['status'] == 'completed', (key, status)
                assert not status.get('unresolved_operations'), (key, status)
                result = _last_result(source)
                assert 'Tool outcome unavailable' not in result, (key, result)
                if refused is not None:
                    assert refused in result, (key, result)
            from agentogami.capabilities.quality.tables import candidates
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(candidates))).all() == [], 'the refused edit wrote nothing'
            assert await _claims(kernel, improvement) == [], 'no refusal spent a round'
    run_async(scenario())


@pytest.mark.postgres
def test_candidate_and_improvement_task_evaluations_are_refused_by_name_and_never_uncertain(brain_api_db, brain_client,
                                                                                           tmp_path):
    """P23 (live gate 10): the brain made a candidate under the build's improvement task (allowed) and evaluated it there:
    "tool 'eval_run' outcome uncertain (error=GuardViolation)" ("execution task is unavailable"), the run stuck in
    needs_reconciliation and the brain repeated it. Under a change is a new build card, so the build's improvement
    task runs no evaluation and its own self-test is of the committed build only: each is a named refusal with no effect,
    and any other guard of the admission (here a task that is not the owner's) is named the same way."""
    from agentogami.capabilities.quality.tables import candidates
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    calls = []

    async def call(sent):
        return calls.pop(0)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
                                           *(call, Text('Read the result')) * 4])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            # RF-21: a build approved WITHOUT the autopilot window (the client turned it off on the card) is as before; inside
            # a window an instructions-only candidate is retested (tests/hosts/test_autopilot_window.py)
            assert (await api.put(f'/api/workspaces/{wid}/composition/autopilot', headers=_headers(),
                json={'autopilot': 'off', 'expected_revision': 0})).status_code == 200
            job = await _built_and_admitted(api, kernel, wid)
            improvement = (await _tasks(kernel))['improvement']['task_id']
            ref = products.store().status(wid)['spec_ref']
            request = job.claim.request.model_dump(mode='json')
            evaluate = {key: request[key] for key in ('workspace_id', 'set_version', 'set_sha256', 'fixture_version',
                                                       'fixture_sha256')}
            # the brain's candidate, made under the build's improvement task (that part works)
            calls.append(ToolCall('edit_candidate', {'workspace_id': wid, 'task': improvement, 'base': ref,
                'parent': None, 'operations': [{'kind': 'instructions', 'text': 'Answer from the page only.',
                                                'reason': 'The case failed.'}]}))
            run = await _turn(api, kernel, wid, 'candidate')
            assert (await _status(api, run))['status'] == 'completed'
            async with kernel.host.engine.connect() as conn:
                [made] = (await conn.execute(select(candidates))).mappings().all()
            candidate = {'client_id': ref['client_id'], 'name': made['payload']['spec']['name'],
                         'version': made['payload']['spec']['version'], 'spec_hash': made['payload']['spec_hash']}
            for key, args, refused in (
                    ('under-improvement', {**evaluate, 'agent_version': candidate, 'task': improvement},
                     f"evaluation task {improvement} is the build's improvement task, which runs no evaluation"),
                    ('candidate-self-test', {**evaluate, 'agent_version': candidate},
                     f"evaluation target {candidate['version']} is a candidate, not the committed build"),
                    ('foreign-task', {**evaluate, 'agent_version': ref, 'task': 'task_' + 'f' * 64},
                     'execution task is unavailable')):
                calls.append(ToolCall('eval_run', args))
                run = await _turn(api, kernel, wid, key)
                status = await _status(api, run)
                assert status['status'] == 'completed', (key, status)
                assert not status.get('unresolved_operations'), (key, status)
                result = _last_result(source)
                assert 'Tool outcome unavailable' not in result and refused in result, (key, result)
            jobs = [item.evaluation_id for item in await _jobs(kernel, wid)]
            assert jobs == [job.evaluation_id], 'no refused evaluation was admitted'
    run_async(scenario())


@pytest.mark.postgres
def test_a_fresh_build_makes_its_improvement_task_and_nothing_says_an_improvement_was_asked_or_begun(brain_api_db, brain_client,
                                                                                                       tmp_path):
    """Live ra1 (2026-11-23): makes the improvement task at the build's commit, so it exists before any self-test or request.
    The brain's status line names the task from the build's first self-test on (as when that self-test's admission made it), and
    the Quality tab's Improve decision never says the client asked: with no self-test it offers nothing and says why."""
    from test_brain_improvement_native import _build_scope
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    script = _script(products, wid, shared, settings)
    source = CensusTransport('anthropic', [*script[:2], Text('Status read'), *script[2:], Text('Status read')])

    async def scenario():
        async with _serve(settings, _build_scope(client, held=True), products, source) as (api, kernel):
            shared['kernel'] = kernel
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            run = await _turn(api, kernel, wid, 'p12-build')
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            assert (await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                json={'decision': 'approve', 'revision': pending['revision']})).status_code == 200
            [lease] = await kernel.runtime.claim('p12-build', 1)
            assert lease.run_id == run
            await kernel.runtime.execute(lease)
            improvement = (await _tasks(kernel))['improvement']
            assert improvement['state'] == 'open'                       # Made with the build, before any self-test
            await _turn(api, kernel, wid, 'status')
            body = source.requests[-1].body.decode('utf-8')
            assert 'Improvement task:' not in body and improvement['task_id'] not in body, body[-3000:]
            state = await api.get(f'/api/workspaces/{wid}/improvement', headers=_headers())
            assert state.status_code == 200, state.text
            improve = state.json()['improve']
            assert improve == {'action': 'nothing', 'reason': 'There is no approved test set yet.'}, improve
            listed = (await api.get('/api/tasks', headers=_headers())).json()
            assert improvement['task_id'] not in json.dumps(listed)     # Studio's task list: an unused task is not shown
            # the build's self-test: from its admission on, the status line names the task and its rounds, as before 
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish', 'eval'):
                await _turn(api, kernel, wid, 'p12-' + name)
            await _turn(api, kernel, wid, 'status-after-self-test')
            body = source.requests[-1].body.decode('utf-8')
            from agentogami.capabilities.quality.improvement import MAX_ROUNDS
            assert f"Improvement task: {improvement['task_id']}; rounds used 0 of {MAX_ROUNDS}." in body, body[-3000:]
    run_async(scenario())

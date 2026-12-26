"""04.99 F6: the brain's improvement tools and the owner's routes call the real 04.99 hosts, on the real native stack.

Real approved design, publication, tasks, evaluation and driver; the provider is the only fake. The brain reads the loop's
next step from stored rows, asks the read-only critic (the one governed judge-role request, nothing stored), and records the
weekly check only while the owner's weekly switch is on."""
import json

import pytest

from clients.brain.test_asgi_brain import brain_client, _headers  # noqa: F401  (fixture)
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_critic_run import (FINDING, IMPROVE, WRONG, _WID, _cap_quality, _evidence, _flow, _improvement_task)
from test_quality_driver import brain_api_db  # noqa: F401  (fixture)
from test_quality_starter import _published
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async


def _tool_result(model):
    """The last tool result the brain was shown, with the untrusted wrapper removed."""
    [block] = _results(model)[-1:]
    content = block['content']
    raw = content if isinstance(content, str) else ''.join(part.get('text', '') for part in content)
    start = raw.index('{')
    return json.loads(raw[start:raw.rindex('}') + 1]), raw


async def _second_task(api, kernel, source):
    """The improvement task, created through the real brain tool from the owner's own message. Unlike the critic tests' it may
    edit candidates, as an improvement task does."""
    from test_quality_starter import _approve
    source._replies.extend([ToolCall('create_task', {'objective': IMPROVE, 'constraints': [],
        'done_criteria': ['Improved.'], 'limits': {'spend': 500000, 'max_runs': 10}, 'scope': ['eval_run', 'edit_candidate']}),
        Text('Created the improvement task')])
    response = await api.post('/api/sessions/brain:' + _WID[0] + '/runs', headers=_headers(),
        json={'input': IMPROVE, 'request_key': 'improvement-task'})
    assert response.status_code == 202, response.text
    [lease] = await kernel.runtime.claim('improvement-task', 1)
    await kernel.runtime.execute(lease)
    await _approve(api, kernel, lease.run_id, 'improvement-task')


async def _loop(api, kernel, source, products, wid, job, target, task=None):
    """The approved design, the finished baseline and an improvement task whose first run is done."""
    await _second_task(api, kernel, source)
    actor, seen, judge = await _evidence(kernel, products, wid, job, target)
    return actor, seen, judge, await _improvement_task(kernel, actor, source)


def _finding(seen, spec):
    """The critic's finding for the failed case: a patch of the instructions the agent has (P97d), applied exactly once."""
    wrong = next(item for item in seen.failed if item.question == WRONG['input'])
    return {**FINDING, 'cases': [wrong.case_version_id], 'evidence': [{
        'case_version_id': wrong.case_version_id, 'event_ids': [], 'quotes': ['Done']}],
        'proposal': {**FINDING['proposal'], 'old': spec.instructions}}


@pytest.mark.postgres
def test_the_brain_reads_the_loop_and_asks_the_critic_through_its_tools(brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor, seen, judge, task = await _loop(api, kernel, source, products, wid, job, target)
            # the loop's next step is read from stored rows: with no candidate yet, the critic comes first
            source._replies.extend([ToolCall('improvement_step', {'task': task, 'baseline_evaluation_id': job.evaluation_id}),
                                    Text('Stepped')])
            await _turn(api, kernel, wid, 'tool-step')
            shown, raw = _tool_result(source)
            assert shown['step']['kind'] == 'critique' and shown['untrusted'] is True
            assert 'untrusted_tool_result' in raw
            # the critic: one governed judge-role request, tools off, reply stored nowhere, quality tables untouched
            finding = _finding(seen, await kernel.composer._snapshot(job.claim.request.agent_version))
            before, build, sent = await _cap_quality(kernel), products.store().status(wid)['spec_ref'], len(source.requests)
            source._replies.extend([ToolCall('ask_critic', {'task': task, 'evaluation_id': job.evaluation_id,
                'baseline_evaluation_id': job.evaluation_id}), Text(json.dumps({'findings': [finding]})), Text('Asked')])
            await _turn(api, kernel, wid, 'tool-critic')
            shown, raw = _tool_result(source)
            [item] = shown['critique']['findings']['findings']
            assert item['proposal']['new'] == finding['proposal']['new'] and shown['no_improvement_found'] is False
            assert 'operations' not in shown['critique'] and shown['untrusted'] is True, 'each finding carries its patch; the whole text is not sent again'
            [critic_request] = [r for r in source.requests[sent:] if b'untrusted-improvement-evidence' in r.body]
            assert b'"tools"' not in critic_request.body
            assert await _cap_quality(kernel) == before and products.store().status(wid)['spec_ref'] == build
    run_async(scenario())


def kernel_host(kernel, products):
    from agentogami.hosts.brain_improvement import ImprovementHost
    return ImprovementHost(kernel, products, kernel.composer._authority)


def _schedule(products, actor, wid, *, on=True, by=None, sid='weekly-1'):
    """The client's weekly switch as the Quality tab's route records it (hosts/quality_weekly_start.record_approval, the
    route's one write); `by` another subject is an approval that is not the owner's."""
    from agentogami.hosts import quality_weekly_start as weekly
    cap = {'amount': 1_000_000, 'currency': 'USD'} if on else None
    from datetime import datetime, timezone
    weekly.record_approval(products.store(), wid, {'request_id': sid, 'on': on, 'cap': cap, 'by': by or actor.subject_id,
        'at': datetime.now(timezone.utc).isoformat(), 'approval_sha256': weekly.approval_sha256(on, cap)})


@pytest.mark.postgres
def test_the_weekly_check_is_allowed_only_by_the_owners_switch_and_alerts_once(brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)

    async def scenario():
        from agentogami.hosts import quality_weekly
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor, seen, judge, task = await _loop(api, kernel, source, products, wid, job, target)
            store = products.owned(actor, wid)
            args = {'task': task, 'evaluation_id': job.evaluation_id}
            assert (await kernel_host(kernel, products).weekly_scheduled(actor, wid)) is False    # off by default
            # No switch at all, a switch that is not the owner's, and a switch turned off: nothing is recorded
            for number, bad in enumerate([None, dict(by='someone-else'), dict(on=False)]):
                if bad is not None:
                    _schedule(products, actor, wid, sid=f'bad-{number}', **bad)
                sent = len(source.requests)
                source._replies.extend([ToolCall('record_weekly_check', args), Text('Tried')])
                await _turn(api, kernel, wid, f'weekly-refused-{number}')
                assert quality_weekly.alerts_of(store, wid) == () and not [
                    e for e in store._events(wid) if e['type'] == quality_weekly.CHECK_EVENT]
                assert b'weekly check was not approved' in source.requests[-1].body
                assert not [r for r in source.requests[sent:] if b'untrusted-improvement-evidence' in r.body]
            # the owner's switch: the check is recorded, a new failure is alerted with the critic's findings
            _schedule(products, actor, wid)
            finding = _finding(seen, await kernel.composer._snapshot(job.claim.request.agent_version))
            source._replies.extend([ToolCall('record_weekly_check', args), Text(json.dumps({'findings': [finding]})),
                                    Text('Recorded')])
            await _turn(api, kernel, wid, 'weekly-ok')
            shown, _ = _tool_result(source)
            [stored] = quality_weekly.alerts_of(store, wid)
            assert shown['alerted'] is True and shown['alert']['evaluation_id'] == job.evaluation_id
            assert stored.findings['findings'][0]['proposal']['new'] == finding['proposal']['new']
            assert WRONG['input'] in {item.name for item in stored.new_failures}
            # the same evaluation again is the same alert: the stored answer, no second event, no second critic run
            first = shown
            sent = len(source.requests)
            source._replies.extend([ToolCall('record_weekly_check', args), Text(json.dumps({'findings': []})), Text('Again')])
            await _turn(api, kernel, wid, 'weekly-again')
            shown, _ = _tool_result(source)
            assert shown == first and shown['alerted'] is True
            assert not [r for r in source.requests[sent:] if b'untrusted-improvement-evidence' in r.body]
            assert quality_weekly.alerts_of(store, wid) == (stored,)
            assert len([e for e in store._events(wid) if e['type'] == quality_weekly.CHECK_EVENT]) == 1
    run_async(scenario())


def _build_scope(client, *, held):
    """The owner's token with or without `workspace.build`, a person's authority to build."""
    from dataclasses import replace
    owner, *others = client.deploy.identity.tokens
    scopes = tuple(scope for scope in owner.scopes if scope != 'workspace.build')
    owner = owner.model_copy(update={'scopes': (*scopes, 'workspace.build') if held else scopes})
    return replace(client, deploy=client.deploy.model_copy(update={
        'identity': client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}))


@pytest.mark.postgres
def test_the_owner_routes_start_a_round_after_the_marker_and_decide_a_version(brain_api_db, brain_client, tmp_path):
    from sqlalchemy import select
    from test_quality_improvement import _candidate
    from agentogami.capabilities.quality import build_task_rows
    from agentogami.hosts.task_start_schema import starts
    from agentogami.capabilities.quality.triggers import READY
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    plain, client = _build_scope(client, held=False), _build_scope(client, held=True)

    async def scenario():
        async with _serve(config, plain, products, source) as (api, kernel):       # a token without build authority
            shared['kernel'] = kernel
            for method, path in (('get', ''), ('get', '/alerts'), ('post', '/task-x/versions/abc/round')):
                response = await getattr(api, method)(f'/api/workspaces/{wid}/improvement{path}', headers=_headers(),
                    **({'json': {'baseline': 'b'}} if method == 'post' else {}))
                assert response.status_code == 403, (path, response.text)
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor, seen, judge, task = await _loop(api, kernel, source, products, wid, job, target)
            base = f'/api/workspaces/{wid}/improvement'
            # nobody signed in, and a workspace that is not the caller's
            assert (await api.get(base)).status_code == 401
            assert (await api.get('/api/workspaces/ws_nobody/improvement', headers=_headers())).status_code == 404
            state = await api.get(base, headers=_headers())
            assert state.status_code == 200, state.text
            assert state.json()['improve']['action'] == 'start_improvement' and state.json()['weekly_scheduled'] is False
            # live ra1: what is true after a self-test nobody asked to improve from, never "The client asked to improve this agent."
            assert state.json()['improve']['reason'] == READY
            assert state.json()['weekly']['action'] == 'nothing' and state.json()['baseline_evaluation_id'] == job.evaluation_id
            assert state.json()['candidates'] == []
            assert (await api.get(base + '/alerts', headers=_headers())).json() == []
            # the brain makes a candidate; a person's click starts its round
            ref = await _candidate(api, kernel, source, products, wid, task)
            host = kernel_host(kernel, products)
            [round_] = await host.improvement.rounds(actor, wid, task)
            path = f'{base}/{task}/versions/{round_.candidate_id}'
            listed = (await api.get(base, headers=_headers())).json()['candidates']
            assert listed == [{'task': task, 'candidate_id': round_.candidate_id}]    # what Try / Approve name

            async def marker():
                async with kernel.host.engine.connect() as conn:
                    return await build_task_rows.read(conn, actor.client_id, actor.tenant_id, task)

            async def round_starts():
                async with kernel.host.engine.connect() as conn:
                    return [dict(row) for row in (await conn.execute(select(starts).where(starts.c.task_id == task,
                        starts.c.wake_key.like('input:round:%')))).mappings()]
            assert await marker() is None and await round_starts() == []
            assert (await api.post(path + '/round', headers=_headers(), json={'baseline': 'no-such'})).status_code in (404, 409)
            assert await marker() is None and await round_starts() == []              # a refused click writes nothing
            started = await api.post(path + '/round', headers=_headers(), json={'baseline': job.evaluation_id})
            assert started.status_code == 200, started.text
            assert (await marker()).candidate == ref and (await marker()).task_id == task    # the marker, then the model run
            [claim] = await round_starts()
            assert claim['status'] == 'admitted' and claim['run_id'] == started.json()['run_id'] is not None
            again = await api.post(path + '/round', headers=_headers(), json={'baseline': job.evaluation_id})
            assert again.status_code == 200 and again.json() == started.json() and len(await round_starts()) == 1
            # the version card: not evaluated, so it cannot be approved; saying no is always allowed and is only a ledger record
            card = await api.get(path, headers=_headers(), params={'baseline': job.evaluation_id})
            assert card.status_code == 200, card.text
            assert card.json()['approvable'] is False and card.json()['approved'] is False
            live = products.store().status(wid)['spec_ref']
            confirmed = await api.post(path, headers=_headers(), json={
                'decision': 'confirm', 'request_id': 'c1', 'baseline': job.evaluation_id})
            assert confirmed.status_code == 409
            rejected = await api.post(path, headers=_headers(), json={
                'decision': 'reject', 'request_id': 'r1', 'baseline': job.evaluation_id})
            assert rejected.status_code == 200 and rejected.json()['rejected'] is True and rejected.json()['approved'] is False
            assert (await api.post(path, headers=_headers(), json={
                'decision': 'reject', 'request_id': 'r1', 'baseline': job.evaluation_id})).json() == rejected.json()
            assert products.store().status(wid)['spec_ref'] == live                  # nothing was promoted or delivered
            assert (await api.post(path, headers=_headers(), json={
                'decision': 'approve', 'request_id': 'x', 'baseline': job.evaluation_id})).status_code == 422
    run_async(scenario())


@pytest.mark.postgres
def test_a_round_click_at_zero_credits_is_a_402_that_writes_nothing_and_a_replay_of_an_admitted_round_is_answered(
        brain_api_db, brain_client, tmp_path):
    """The start gate is asked before the round's marker and claim. At zero credits a fresh click is
    the global 402 and writes no marker and no claim; a retried click of a round that is already running is not a new run and gets the
    same run id, whatever the balance."""
    from sqlalchemy import select
    from test_quality_improvement import _candidate
    from agentogami.capabilities.quality import build_task_rows
    from agentogami.hosts.task_start_schema import starts
    from agentogami.kernel.budget.hooks import StartRefused
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    client = _build_scope(client, held=True)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor, seen, judge, task = await _loop(api, kernel, source, products, wid, job, target)
            await _candidate(api, kernel, source, products, wid, task)
            [round_] = await kernel_host(kernel, products).improvement.rounds(actor, wid, task)
            path = f'/api/workspaces/{wid}/improvement/{task}/versions/{round_.candidate_id}/round'

            async def broke(principal, request_key):
                if request_key.startswith('task:'):    # the admitted run's own key: `Billing._admitted` lets a replay of it through
                    return
                raise StartRefused('insufficient_credits', 'You are out of credits.', upgrade_url='/pricing')

            async def written():
                async with kernel.host.engine.connect() as conn:
                    marker = await build_task_rows.read(conn, actor.client_id, actor.tenant_id, task)
                    rows = (await conn.execute(select(starts.c.run_id).where(starts.c.task_id == task,
                        starts.c.wake_key.like('input:round:%')))).all()
                return marker, rows
            kernel.budget._start_gate = broke
            refused = await api.post(path, headers=_headers(), json={'baseline': job.evaluation_id})
            assert refused.status_code == 402 and refused.json()['detail']['code'] == 'insufficient_credits'
            assert await written() == (None, []), 'no marker, no claim'
            kernel.budget._start_gate = None
            started = await api.post(path, headers=_headers(), json={'baseline': job.evaluation_id})
            assert started.status_code == 200 and started.json()['run_id']
            kernel.budget._start_gate = broke        # out of credits now; the round is already running
            again = await api.post(path, headers=_headers(), json={'baseline': job.evaluation_id})
            assert again.status_code == 200 and again.json() == started.json(), again.text
            assert len((await written())[1]) == 1
    run_async(scenario())


@pytest.mark.postgres
def test_the_brain_gets_the_hosts_invented_world_and_can_stage_exactly_it(brain_api_db, brain_client, tmp_path):
    """05.25: get_sample_world is the platform's own made-up data; the fixture staged from it is that payload, nothing else."""
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.hosts.test_world import demo_fixture
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor = (await kernel.composer._authority.current(kernel.spec_ref.client_id, 't1', 'u1')).principal
            exact = demo_fixture(QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id,
                subject_id=actor.subject_id, workspace_id=wid)).model_dump(mode='json', by_alias=True)
            # The invented world allows the deployment's own judge, its one difference from the demo fixture
            from agentogami.hosts.quality_judge import deployment_judge
            judge = deployment_judge(kernel.client.deploy, kernel.client.spec)
            assert judge is not None and exact['allowed_judge_providers'] == []
            exact['allowed_judge_providers'] = [judge['provider']]
            source._replies.extend([ToolCall('get_sample_world', {}), Text('Looked')])
            await _turn(api, kernel, wid, 'sample-world')
            shown, _ = _tool_result(source)
            assert shown['fixture'] == exact and shown['made_up'] is True
            assert shown['fixture']['provenance'] == 'synthetic:agentogami-demo-v1' and shown['fixture']['sample_rows'] == {}
            # exactly that payload is a valid fixture draft for the client to approve on its card
            source._replies.extend([ToolCall('stage_quality_fixture', dict(workspace_id=wid, draft_id='sample-world',
                expected_revision=None, payload=shown['fixture'])), Text('Staged')])
            await _turn(api, kernel, wid, 'sample-stage')
            staged, _ = _tool_result(source)
            assert staged['state'] == 'draft' and staged['draft_id'] == 'sample-world'
    run_async(scenario())


@pytest.mark.postgres
def test_a_task_that_is_not_this_agents_improvement_task_is_refused_before_anything_runs(brain_api_db, brain_client, tmp_path):
    """F2: the model names `task`; naming the owner's task of ANOTHER agent (or none) spends nothing and appends no critic claim."""
    from sqlalchemy import select
    from agentogami.hosts import quality_weekly
    from agentogami.hosts.task_start_schema import starts
    from test_quality_starter import _approve
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor, seen, judge, mine = await _loop(api, kernel, source, products, wid, job, target)
            store = products.owned(actor, wid)
            # the same owner's task, created from ANOTHER agent's designer session
            other = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
            source._replies.extend([ToolCall('create_task', {'objective': 'ANOTHER_AGENTS_TASK', 'constraints': [],
                'done_criteria': ['Done.'], 'limits': {'spend': 500000, 'max_runs': 10}, 'scope': ['eval_run']}), Text('Created')])
            response = await api.post(f'/api/sessions/brain:{other}/runs', headers=_headers(),
                json={'input': 'ANOTHER_AGENTS_TASK', 'request_key': 'other-task'})
            assert response.status_code == 202, response.text
            [lease] = await kernel.runtime.claim('other-task', 1)
            await kernel.runtime.execute(lease)
            await _approve(api, kernel, lease.run_id, 'other-task')
            from agentogami.hosts.task_schema import tasks
            async with kernel.host.engine.connect() as conn:
                foreign = (await conn.execute(select(tasks.c.task_id).where(tasks.c.objective == 'ANOTHER_AGENTS_TASK'))).scalar_one()

            async def critic_claims(task):
                async with kernel.host.engine.connect() as conn:
                    return (await conn.execute(select(starts).where(starts.c.task_id == task,
                        starts.c.wake_key.like('input:critic:%')))).all()
            _schedule(products, actor, wid)
            for number, bad in enumerate((foreign, 'task_does_not_exist')):
                sent = len(source.requests)
                source._replies.extend([ToolCall('ask_critic', {'task': bad, 'evaluation_id': job.evaluation_id}), Text('Asked')])
                await _turn(api, kernel, wid, f'foreign-critic-{number}')
                assert b'not this agent' in source.requests[-1].body
                assert not [r for r in source.requests[sent:] if b'untrusted-improvement-evidence' in r.body]
                assert await critic_claims(bad) == []
                source._replies.extend([ToolCall('record_weekly_check', {'task': bad, 'evaluation_id': job.evaluation_id}), Text('Tried')])
                await _turn(api, kernel, wid, f'foreign-weekly-{number}')
                assert b'not this agent' in source.requests[-1].body
                assert quality_weekly.alerts_of(store, wid) == () and await critic_claims(bad) == []
            # this agent's own improvement task still works
            source._replies.extend([ToolCall('ask_critic', {'task': mine, 'evaluation_id': job.evaluation_id}),
                                    Text(json.dumps({'findings': []})), Text('Asked')])
            await _turn(api, kernel, wid, 'own-critic')
            shown, _ = _tool_result(source)
            assert shown['no_improvement_found'] is True
    run_async(scenario())


@pytest.mark.postgres
def test_the_improve_state_names_the_round_that_is_running_and_a_second_start_is_refused_by_name(
        brain_api_db, brain_client, tmp_path):
    """The Improve panel reads what the engine recorded: while a round's run has not ended, `running` says so with the run's start
    time, the Improve decision is `nothing`, and a second start (another candidate) is a 409 with the code `already_running`, never
    the generic refusal. A replay of the running round is still its own answer (200)."""
    from test_quality_improvement import FIX, _candidate
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    client = _build_scope(client, held=True)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor, seen, judge, task = await _loop(api, kernel, source, products, wid, job, target)
            base = f'/api/workspaces/{wid}/improvement'
            assert (await api.get(base, headers=_headers())).json().get('running') is None   # nothing runs yet
            await _candidate(api, kernel, source, products, wid, task)
            await _candidate(api, kernel, source, products, wid, task, text=FIX + '2')
            first, second = await kernel_host(kernel, products).improvement.rounds(actor, wid, task)
            body = {'baseline': job.evaluation_id}
            path = lambda item: f'{base}/{task}/versions/{item.candidate_id}/round'
            started = await api.post(path(first), headers=_headers(), json=body)
            assert started.status_code == 200, started.text
            state = (await api.get(base, headers=_headers())).json()
            assert state['running']['kind'] == 'improvement' and state['running']['started_at']
            assert state['improve']['action'] == 'nothing' and state['improve']['reason'] == 'An improvement is already running.'
            refused = await api.post(path(second), headers=_headers(), json=body)
            assert refused.status_code == 409 and refused.json()['detail']['code'] == 'already_running', refused.text
            again = await api.post(path(first), headers=_headers(), json=body)
            assert again.status_code == 200 and again.json() == started.json()
    run_async(scenario())


@pytest.mark.postgres
def test_the_improve_state_never_calls_the_platforms_own_look_at_a_self_test_a_round(brain_api_db, brain_client, tmp_path):
    """After a self-test that missed the gate the platform looks into what failed (quality_diagnosis), and before a promised test its case
    writer runs; both are paid by the build's improvement task. Nobody started a round, so the page must not say so: the kind comes from
    the engine's own claim. A critic the improvement loop asks is still a round, and nothing can be started beside any of them."""
    from agentogami.capabilities.quality.critic_brief import CriticBrief, CriticChild
    from agentogami.hosts.improvement_task import committed_improvement_task
    from agentogami.hosts.quality_diagnosis import diagnose
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    client = _build_scope(client, held=True)
    said = []

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            task = await committed_improvement_task(kernel, products, actor, wid, authority=kernel.composer._authority)
            wrong = next(item for item in seen.failed if item.question == WRONG['input'])
            flagged = {**_finding(seen, await kernel.composer._snapshot(job.claim.request.agent_version)), 'category': 'test_looks_wrong',
                       'proposal': {'kind': 'client_question', 'question': 'Is "Done" a right answer here?'}}

            def reply(text):
                async def looking(_):
                    state = (await api.get(f'/api/workspaces/{wid}/improvement', headers=_headers())).json()
                    assert state['running']['started_at'] and state['improve']['action'] == 'nothing', state
                    said.append(state['running']['kind'])
                    return Text(text)
                return looking
            host = kernel_host(kernel, products)
            source._replies.append(reply(json.dumps({'findings': [flagged]})))
            found = await diagnose(host, products, actor, wid, job.evaluation_id)
            assert 'diagnosis' in found and said == ['diagnosis'], (found, said)
            said.clear()
            source._replies.append(reply(json.dumps({'upheld': True, 'reason': 'The answer does not say Shipped.', 'quote': ''})))
            await host.second_look(actor, wid, task, job.evaluation_id, (wrong.case_version_id,))
            assert said == ['diagnosis'], 'its second look at a flag is the same work'
            said.clear()
            source._replies.append(reply('{"cases": []}'))
            await host.write_cases(actor, task, CriticChild(brief=CriticBrief(instructions='Write.', payload='{}', evidence_sha256='a' * 64, design_sha256='b' * 64), tools=()))
            assert said == ['test_questions']
            said.clear()
            source._replies.append(reply(json.dumps({'findings': [flagged]})))
            await host.critique(actor, wid, task, job.evaluation_id)
            assert said == ['improvement'], 'the loop asks the critic: a round'
    run_async(scenario())


@pytest.mark.postgres
def test_the_improve_state_names_a_self_test_that_is_running(brain_api_db, brain_client, tmp_path):
    """A self-test of the committed build that has been admitted and not finished is `running` of kind `self_test`, from the
    evaluation job row (never a client guess), and nothing can be improved meanwhile."""
    from sqlalchemy import update
    from agentogami.capabilities.quality.tables import evaluation_jobs
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    client = _build_scope(client, held=True)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _loop(api, kernel, source, products, wid, job, target)
            base = f'/api/workspaces/{wid}/improvement'
            assert (await api.get(base, headers=_headers())).json().get('running') is None
            async with kernel.host.engine.begin() as conn:     # the job is open again: admitted, not finished
                await conn.execute(update(evaluation_jobs).where(evaluation_jobs.c.evaluation_id == job.evaluation_id).values(phase='running'))
            state = (await api.get(base, headers=_headers())).json()
            assert state['running']['kind'] == 'self_test', state
            assert state['improve']['action'] == 'nothing' and state['improve']['reason'] == 'A self-test is already running.'
    run_async(scenario())

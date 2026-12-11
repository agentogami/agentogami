"""04.98: real approved design, publication, task and evaluation, then target work.

Hermes claim-before-launch precautions: the provider is the
only fake; no task start, evaluation job, approval or world is seeded.
"""
from dataclasses import replace
import hashlib
import importlib.util
import json

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who
from test_api import no_network
from test_brain_mounting_union import _serve, _turn
from test_quality_native import configured
from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.tables import evaluation_jobs, versions
from agentogami.contracts import PolicyApprovalSpec, ReviewersSpec
from agentogami.hosts.task_schema import tasks
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


async def _approve(api, kernel, run, name):
    pending = (await api.get('/api/approvals', headers=_headers())).json()
    found = [item for item in pending if item['run_id'] == run]
    assert len(found) == 1, (name, pending, await kernel.runtime.result(run, _who(kernel.spec_ref.client_id)))
    [approval] = found
    response = await api.post('/api/approvals/' + approval['approval_id'], headers=_headers(),
        json={'decision': 'approve', 'revision': approval['revision']})
    assert response.status_code == 200, response.text
    [lease] = await kernel.runtime.claim('quality-starter-owner', 1)
    assert lease.run_id == run
    await kernel.runtime.execute(lease)


SOURCE_OBJECTIVE = 'SOURCE_TASK_ORACLE_NEVER_VISIBLE'   # the objective of the source task the scripted brain creates


def _fixture(schema, tmp, root, *, before_eval=None, agent=None, task_tools=('eval_run',)):
    settings, client, products = configured(schema, tmp, root)
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'),
        'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client':
                (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))   # No eval card
    wid = products.create(_who(settings.client_id))
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case.',
        'dials': {'max_cost_usd': 0.5}})
    products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    shared = {}
    from agentogami.hosts.test_world import demo_fixture
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1',
        subject_id='u1', workspace_id=wid)).model_dump(mode='json', by_alias=True)
    async def evaluate(_):
        kernel = shared['kernel']
        async with kernel.host.engine.connect() as conn:
            # the source task is the one the brain's create_task made (review 1: the build also makes its improvement task)
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                tasks.c.objective == SOURCE_OBJECTIVE))).mappings().one()
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        cap = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=500000)
        return ToolCall('eval_run', dict(workspace_id=wid, task=task['task_id'],
            set_version=published['set']['version_id'], set_sha256=published['set']['sha256'],
            fixture_version=published['fixture']['version_id'], fixture_sha256=published['fixture']['sha256'],
            agent_version=products.store().status(wid)['spec_ref'] if agent is None else await agent(kernel, wid),
            total_limits=cap, case_limits=cap))
    replies = [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built'),
        ToolCall('create_task', {'objective': SOURCE_OBJECTIVE,
            'constraints': ['SOURCE_CONSTRAINT_NEVER_VISIBLE'],
            'done_criteria': ['SOURCE_CHECKER_NEVER_VISIBLE'],
            'limits': {'spend': 500000, 'max_runs': 1}, 'scope': list(task_tools)}), Text('Created')]
    for kind, payload in [('set', {'cases': [CASE], 'settings': {}}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='starter', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
            ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [*([] if before_eval is None else before_eval(shared, products, wid)), evaluate, Text('Admitted')]
    return settings, client, products, wid, shared, CensusTransport('anthropic', replies)


async def _published(api, kernel, wid, *, extra=()):
    response = await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode',
        headers=_headers(), json={'selected_mode': 'work'})
    assert response.status_code == 200, response.text
    response = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
        json={'profile': 'act', 'expected_revision': 0})
    assert response.status_code == 200, response.text
    for name, approval in [('build', True), ('task', True), ('set-draft', False),
            ('set-publish', False), ('fixture-draft', False), ('fixture-publish', False), *extra, ('eval', False)]:
        # The set and fixture publications and the self-test are authorized by the build approval (no card)
        if name == 'task':
            response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': 'SOURCE_TASK_ORACLE_NEVER_VISIBLE', 'request_key': 'starter-task'})
            assert response.status_code == 202, response.text
            [lease] = await kernel.runtime.claim('starter-task', 1)
            run = lease.run_id
            await kernel.runtime.execute(lease)
        else:
            run = await _turn(api, kernel, wid, 'starter-' + name)
        if approval:
            await _approve(api, kernel, run, name)
        if name == 'task':
            async with kernel.host.engine.connect() as conn:
                # the task the brain's create_task made (review 1: the build also makes its own improvement task)
                created = (await conn.execute(select(tasks).where(
                    tasks.c.client_id == kernel.spec_ref.client_id, tasks.c.objective == SOURCE_OBJECTIVE))).mappings().all()
            assert len(created) == 1, 'authenticated source task was not created'
            assert created[0]['objective'] == 'SOURCE_TASK_ORACLE_NEVER_VISIBLE'
    async with kernel.host.engine.connect() as conn:
        row = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).mappings().one()
    return evaluation_rows._job(row)


@pytest.mark.postgres
def test_quality_case_real_start_uses_visible_input_and_atomic_task_binding(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    target_model = CensusTransport('anthropic', [Text('Ready')])
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            assert importlib.util.find_spec('agentogami.hosts.quality_starter') is not None, \
                'approved evaluation has no genuine task starter'
            from agentogami.hosts.quality_starter import QualityCaseStarter
            async with httpx.AsyncClient(transport=target_model) as http:
                starter = QualityCaseStarter(kernel, job, products=products)
                async with starter.open(http_client=http) as case:
                    run_id = await case.start()
                    assert await case.start() == run_id
                    evidence = await case.execute()
                    assert evidence.result.run_id == run_id
                    assert evidence.result.status.value == 'completed'
                    assert evidence.result.output == 'Ready'
                    from agentogami.capabilities.quality.grading import grade_case
                    grade = grade_case(case.protected_case, evidence, settings=case.settings)
                    assert grade.result == 'passed', grade
            assert len(target_model.requests) == 1
            body = target_model.requests[0].body.decode()
            assert 'What is the status?' in body
            assert all(secret not in body for secret in ('SOURCE_TASK_ORACLE_NEVER_VISIBLE',
                'SOURCE_CONSTRAINT_NEVER_VISIBLE', 'SOURCE_CHECKER_NEVER_VISIBLE', '"expected"'))
    run_async(scenario())


@pytest.mark.postgres
def test_designed_tools_are_never_composed_while_the_policy_lock_is_held(brain_api_db, brain_client, tmp_path,
                                                                          monkeypatch):
    """Re-look I-1(c) of reference run 9's hang fix: composing the committed build's tools can take seconds (an
    assembly verifies skills and builds models). Done inside a unit holding the client's policy lock SHARED (the set's
    publication, the evaluation admission, the starter's open), it kept a target kernel's EXCLUSIVE register waiting,
    and every reader queued behind that was refused busy. Each composition now runs before its unit takes the lock:
    at every call a publisher could take the lock at once. Plant: the composition inside the locked unit."""
    from agentogami.hosts import quality_applicability
    from agentogami.testing.lock_busy import policy_lock_free
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    real, seen = quality_applicability.designed_tools, []
    async def probed(composer, ref, **kwargs):
        import inspect
        seen.append((inspect.stack()[1].function, await policy_lock_free(shared['kernel'].host.engine, settings.client_id)))
        return await real(composer, ref, **kwargs)
    monkeypatch.setattr(quality_applicability, 'designed_tools', probed)
    target_model = CensusTransport('anthropic', [Text('Ready')])
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            from agentogami.hosts.quality_starter import QualityCaseStarter
            async with httpx.AsyncClient(transport=target_model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http):
                    pass
    run_async(scenario())
    assert len(seen) >= 3 and all(free for _, free in seen), seen   # the set's publication, the admission, the open


def window_on(products, wid):
    """The owner turns fixing by itself on (it is off by default), as the build card's Turn on records it, so the next build card
    binds the autopilot window."""
    store = products.store()
    store.set_build_autopilot(wid, expected_revision=0, autopilot='on', principal=store.status(wid)['principal'])

"""fix 1 (live uc22, 2026-11-20): eleven quality tools required `workspace_id` from the model, an id only the platform knows.

's stop-gap showed the id in the facts block; now the host fills it. Each quality tool's `workspace_id` is optional and left
out of the schema the model reads; the host binds the run's own verified workspace when the call is prepared (its resource and its
hashed preconditions), and every later step reads that binding, never the model's text.

1. The journey: a test world and a set are staged and published and the self-test is admitted with no workspace id in any call.
2. The attack: the person owns two agents; a call in one agent's conversation that names the other's id is refused by name before
   anything is admitted, nothing is written for either agent, and the refusal is the call's recorded result (the run's stored
   messages) and a log line. It never selects the other workspace.

No live model: the designer is scripted (CensusTransport); Postgres is the real store.
"""
import hashlib
import json
import logging
from dataclasses import replace

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_change import _receipt
from test_quality_judge_native import judge_pin
from test_quality_native import build_call, built, configured
from test_quality_starter import _approve
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.tables import drafts, evaluation_jobs, versions
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.test_world import demo_fixture
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres

PAYMENT = {'kind': 'question', 'input': 'What ways of paying do you offer?', 'expected': {'criteria': ['Names bank transfer']},
           'difficulty': 'easy', 'source': 'knowledge', 'tile': 'knowledge', 'privacy': 'normal', 'provenance': 'payment.md',
           'grounded': True}
# The eleven tools whose workspace the host fills (the class test's table holds the same names).
FILLED = ('approve_quality_fixture', 'approve_quality_set', 'edit_candidate', 'eval_run', 'propose_cases', 'publish_quality_change',
          'review_feedback', 'run_agent_test', 'stage_quality_fixture', 'stage_quality_set', 'transition_quality_case')


def _evaluator(client):
    """The owner may start a self-test (as tests/hosts/test_quality_never_judged_early.py's live sequence configures it)."""
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'), 'client_staff': True})
    return replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client': (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))


async def _drafts(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(drafts).where(drafts.c.workspace_id == wid))).mappings().all()


def test_no_quality_tool_offers_the_model_a_workspace_id():
    """The schema the model reads names no workspace for the eleven tools; the field is optional and still validated."""
    from agentogami.capabilities.quality.candidate import CandidateRequest
    from agentogami.capabilities.quality.evaluation import EvaluationRequest
    from agentogami.capabilities.quality.feedback_tools import ReviewRequest
    from agentogami.capabilities.quality.generation import GenerationRequest
    from agentogami.capabilities.quality.tools import ApprovalRequest, CaseTransitionRequest, ChangeRequest, DraftRequest
    for model in (DraftRequest, ApprovalRequest, ChangeRequest, CaseTransitionRequest, EvaluationRequest, ReviewRequest,
                  GenerationRequest, CandidateRequest):
        schema = model.model_json_schema()
        assert 'workspace_id' not in schema['properties'] and 'workspace_id' not in schema.get('required', ()), model
        assert not model.model_fields['workspace_id'].is_required(), model
    with pytest.raises(ValueError):
        ReviewRequest.model_validate({'workspace_id': ''})


def test_the_self_test_starts_with_no_workspace_id_in_any_call(brain_api_db, brain_client, tmp_path):
    """Plant: put `workspace_id` back as a required field and the first staging is refused by validation (the live uc22 turn 7)."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    client = _evaluator(client)
    wid = products.create(_who(settings.client_id))
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case.', 'dials': {'max_cost_usd': 0.5}})
    products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    pin = judge_pin(client)
    world = {**demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1', workspace_id=wid)
                            ).model_dump(mode='json', by_alias=True), 'allowed_judge_providers': [pin['judge']['provider']]}
    first = {'cases': [PAYMENT], 'settings': pin}
    shared = {}

    async def evaluate(_):
        async with shared['kernel'].host.engine.connect() as conn:
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                                                           tasks.c.objective == 'self-test'))).mappings().one()
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid, versions.c.kind.in_(('set', 'fixture'))))).mappings()}
        return ToolCall('eval_run', dict(task=task['task_id'], set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref'],
            total_limits=dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000),
            case_limits=dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)))

    async def publish(sent):
        return ToolCall('approve_quality_set', {'draft_id': 'set-1', 'expected_revision': 0, 'sha256': _receipt(sent)['sha256']})
    model = CensusTransport('anthropic', [
        ToolCall('brain.build_agent', {'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built'),
        ToolCall('create_task', {'objective': 'self-test', 'constraints': ['the cap'], 'done_criteria': ['a report'],
                                 'limits': {'spend': 500000, 'max_runs': 40}, 'scope': ['eval_run']}), Text('Created'),
        ToolCall('stage_quality_fixture', {'draft_id': 'world', 'expected_revision': None, 'payload': world}),
        ToolCall('approve_quality_fixture', {'draft_id': 'world', 'expected_revision': 0, 'payload': world}),
        ToolCall('stage_quality_set', {'draft_id': 'set-1', 'expected_revision': None, 'payload': first}), publish,
        evaluate, Text('Admitted')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                          json={'profile': 'act', 'expected_revision': 0})
            await _approve(api, kernel, await _turn(api, kernel, wid, 'fill-build'), 'build')
            response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                      json={'input': 'self-test', 'request_key': 'fill-task'})
            assert response.status_code == 202, response.text
            [lease] = await kernel.runtime.claim('fill-task', 1)
            await kernel.runtime.execute(lease)
            await _approve(api, kernel, lease.run_id, 'task')
            await _turn(api, kernel, wid, 'fill-self-test')
            results = [json.dumps(block) for block in _results(model)][-5:]   # this turn's: two stagings, two publications, eval_run
            assert not any('refused' in text or '"is_error": true' in text for text in results), results
            assert '\\"status\\":\\"admitted\\"' in results[-1], results[-1]
            async with kernel.host.engine.connect() as conn:
                [job] = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).mappings().all()
                ops = (await conn.execute(select(tables.operations.c.tool, tables.operations.c.resource_key).where(
                    tables.operations.c.tool.in_(FILLED)))).all()
            assert job['workspace_id'] == wid
            # every quality write's resource names the run's own workspace, which the model never sent
            assert ops and all(wid in resource for _, resource in ops), ops
    run_async(scenario())


def test_another_workspace_id_is_refused_by_name_recorded_and_never_selects_that_workspace(
        brain_api_db, brain_client, tmp_path, caplog):
    """The attack: the same person's other agent. Plant: drop the preparation's comparison and the staging writes a draft into the
    named workspace (or, after the host's attribution check, the run stops on an uncertain write instead of a named refusal)."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    other = products.create(_who(settings.client_id))
    first = {'cases': [PAYMENT], 'settings': judge_pin(client)}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_set', {'workspace_id': other, 'draft_id': 'set-1', 'expected_revision': None, 'payload': first}),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'set-2', 'expected_revision': None, 'payload': first}),
        ToolCall('review_feedback', {'workspace_id': other}), Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'attack-build')
            with caplog.at_level(logging.WARNING):
                run = await _turn(api, kernel, wid, 'attack-stage')
            refused, own, review = [json.dumps(block) for block in _results(model)[-3:]]
            for text in (refused, review):
                assert "not this conversation's agent" in text and 'leave it out' in text, text
                assert other not in text, 'the refusal names no other workspace'
            assert '"sha256' in own, 'the run goes on: its own workspace (named, the same id) is staged'
            assert not await _drafts(kernel, other), 'nothing was written for the named workspace'
            assert [row['draft_id'] for row in await _drafts(kernel, wid)] == ['set-2']
            async with kernel.host.engine.connect() as conn:
                ops = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().all()
                status = (await conn.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == run))).scalar_one()
            assert [op['resource_key'] for op in ops if op['tool'] == 'stage_quality_set'] == [
                f'quality:workspace:{wid}:set:set-2'], 'no operation was admitted for the refused call'
            assert status == 'completed', status
            # recorded: the refusal is in the run's stored messages, and the host logged it
            async with kernel.host.engine.connect() as conn:
                stored = json.dumps([row.payload for row in (await conn.execute(select(tables.messages.c.payload).where(
                    tables.messages.c.run_id == run))).all()])
            assert "not this conversation's agent" in stored
            assert any('quality tool named another workspace' in record.getMessage() for record in caplog.records)
    run_async(scenario())

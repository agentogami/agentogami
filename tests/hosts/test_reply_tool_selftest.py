"""in the self-test: a reply tool keeps its flag and its sentence through the test world, and the case is graded on the placed
report, never on the marker.

The live p14 trial lost the flag at the folder's purity gate (tests/hosts/test_reply_tool_paths.py). Here the step after it: the
module the passing test registers from the folder's own manifest (`agent_folder.tool_manifest`, the one `load_agent` scaffolds
with), switched on by the real brain, built on its one card, and run by the real evaluation driver in its test world, where
custom tools are bound by the host again (`test_world.TestWorldHost.bind`, then `CustomTools.bind`; found a wrapper there
that had dropped a tool's description). The case's expected answer is the report itself and the agent writes only the marker, so
the case passes only if the run's saved answer, which the checker and the judge read, holds the report."""
from dataclasses import replace
import json

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client, _headers, _secret_values, _who  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _configure
from test_http_recipe_selftest import _serve
from test_quality_driver import _case, _journal, _index, brain_api_db  # noqa: F401  (fixture)
from test_quality_starter import _published
from wiring_harness import key_secrets
from agentogami import custom_tools
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from brain import agent_folder


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """An exact-answer case and no judge (as tests/hosts/test_custom_tool_write_selftest.py)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


pytestmark = pytest.mark.postgres
WORDS = 'Every Monday I need the weekly report for the managers, exactly as the report tool writes it'
QUESTION = 'The weekly report for 27 July, please.'
TOTAL = dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000)
CAP = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)
MANIFEST = agent_folder.tool_manifest('weekly_report', 1, 'The weekly report, ready to send.')
CODE = ('def weekly_report(week: str) -> Reply:\n'
        '    """The weekly report, ready to send."""\n'
        '    return "Weekly report, " + week + "\\n\\nRevenue: 579.75\\nOrders: 41\\nBest channel: Harbour shop"\n')
REPORT = 'Weekly report, 27 July\n\nRevenue: 579.75\nOrders: 41\nBest channel: Harbour shop'


def test_a_self_test_case_is_graded_on_the_placed_report_and_the_model_saw_the_reply_sentence(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    client = replace(client, spec=client.spec.model_copy(update={
        'capabilities': {**client.spec.capabilities, 'quality': {'idempotency_window_s': 300.0}}}))
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'), 'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client': (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))
    secrets = key_secrets(**_secret_values())
    wid = products.create(_who(settings.client_id))
    shared = {'wid': wid}
    from agentogami.hosts.custom_tools import stage
    module = stage(brain_client, MANIFEST, CODE, 'sha256:' + 'e' * 64)
    assert custom_tools.read_declaration(module, (brain_client / 'src' / module / '__init__.py').read_text('utf-8'))['reply']
    products.owned(_who(settings.client_id), wid).record_event(wid, 'sandbox_tests_passed', {
        'tool': 'weekly_report', 'version': 1, 'op_id': 'engine', 'module': module})
    from agentogami.hosts.test_world import demo_fixture
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
                                        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    case = _case('report', {'answer': REPORT}, kind='question', text=QUESTION)

    async def design(_):
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': 'Write the weekly report; place the report tool\'s text as it is.',
             'evidence': {'kind': 'client_words', 'text': WORDS}},
            {'op': 'set_tool', 'module': module, 'evidence': {'kind': 'client_words', 'text': WORDS}}]})

    async def build(_):
        from brain import designer_ops as ops
        draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    async def evaluate(_):
        kernel = shared['kernel']
        async with kernel.host.engine.connect() as conn:
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                tasks.c.objective == 'SOURCE_TASK_ORACLE_NEVER_VISIBLE'))).mappings().one()
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, task=task['task_id'],
            set_version=published['set']['version_id'], set_sha256=published['set']['sha256'],
            fixture_version=published['fixture']['version_id'], fixture_sha256=published['fixture']['sha256'],
            agent_version=products.store().status(wid)['spec_ref'], total_limits=TOTAL, case_limits=CAP))

    replies = [ToolCall('record_needs', {'statements': WORDS}), design, Text('Designed'), build, Text('Built'),
               ToolCall('create_task', {'objective': 'SOURCE_TASK_ORACLE_NEVER_VISIBLE',
                   'constraints': ['SOURCE_CONSTRAINT_NEVER_VISIBLE'], 'done_criteria': ['SOURCE_CHECKER_NEVER_VISIBLE'],
                   'limits': {'spend': 500000, 'max_runs': 40}, 'scope': ['eval_run']}), Text('Created')]
    for kind, payload in [('set', {'cases': [case], 'settings': {}}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='driver', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [evaluate, Text('Admitted')]
    source = CensusTransport('anthropic', replies)
    offered = []

    async def answer(sent_request):
        body = sent_request.body.decode()
        if QUESTION in body and 'tool_result' not in body:
            offered.extend(tool.get('description', '') for tool in json.loads(body).get('tools', [])
                           if tool.get('name') == 'weekly_report')
            return ToolCall('weekly_report', {'week': '27 July'})
        if QUESTION in body:
            return Text('[[result:weekly_report]]')
        return Text('Done')
    target = CensusTransport('anthropic', [answer] * 40)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(settings, client, products, source, secrets) as (http_api, kernel):
            shared['kernel'] = kernel
            assert (await http_api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            started = await http_api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': WORDS, 'request_key': 'reply-selftest'})
            assert started.status_code == 202, started.text
            [lease] = await kernel.runtime.claim('reply-selftest', 1)
            await kernel.runtime.execute(lease)
            job = await _published(http_api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            [attempt] = [item for item in await _journal(kernel, job) if item.claim.case_index == _index(job, case)]
            async with kernel.host.engine.connect() as conn:
                saved = (await conn.execute(select(tables.runs.c.result).where(
                    tables.runs.c.run_id == attempt.run_id))).scalar_one()
                completed = (await conn.execute(select(tables.outbox_events.c.payload).where(
                    tables.outbox_events.c.run_id == attempt.run_id,
                    tables.outbox_events.c.type == 'run.completed'))).scalar_one()
            return report, job, saved, completed

    report, job, saved, completed = run_async(scenario())
    assert offered and all('[[result:weekly_report]]' in text for text in offered), offered
    assert saved == REPORT, saved
    assert [item['tool'] for item in completed['inserted']] == ['weekly_report']
    result = {item['id']: item['result'] for item in report.report['cases']}
    assert result[job.claim.schedule[_index(job, case)]] == 'passed', report.report['cases']

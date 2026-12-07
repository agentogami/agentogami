"""WR2: the build's self-test of an agent whose custom tool declares it writes.

The engine registers a tested scaffold as the tool's generated module (hosts/custom_tools.stage; here the passing test's
verdict is recorded directly, as tests/hosts/test_custom_tool_registration.py does). The real brain designs the agent
(set_tool), builds it on the client's one build card, publishes a set and the made-up fixture, and the real evaluation driver
runs the self-test in its test world. The models are CensusTransports; the client's API is never reached: the tool's own process
runs with its network closed and every httpx request goes to a stand-in.

`write`: the client's build approval decides the card (the actor `self-test:build-approval:<id>`), the stand-in receives
exactly one request, no key is read and nothing leaves, and the case passes. The forbidden cases wait on the card and the
tool never runs: `write-expects-pause` (a case that tests the pause itself) and `write-live-runner` (a world whose runner
would reach the live system)."""
from dataclasses import replace
import json

import httpx
import pytest
import yaml
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client, _headers, _secret_values, _who  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _configure
from test_http_recipe_selftest import _serve
from test_quality_driver import _case, _journal, _index, brain_api_db  # noqa: F401  (fixture)
from test_quality_starter import _published
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import key_secrets
from agentogami import custom_tools
from agentogami.adapters.secrets import variable_for
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    """These tests exercise the tool's own semantics, so they opt in to the local, unconfined runner by name
    (agentogami/testing/custom_tools_local.py); production has no runner unless a confined one is configured."""
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


pytestmark = pytest.mark.postgres
WORDS = 'Take orders for brownies in our shop'
ORDER = 'Please order one brownie, sku BROWNIE-1.'
TOTAL = dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000)
CAP = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)
MANIFEST = {'name': 'create_order', 'version': 1, 'purpose': 'Create one order in the shop', 'side_effects': True,
            'secret_refs': ['shop_key'], 'egress': ['api.shop.example'], 'dependencies': ['httpx'], 'reads': [], 'writes': [],
            'traces_to': []}
CODE = ('import httpx\n\ndef create_order(sku: str) -> dict:\n'
        '    r = httpx.post("https://api.shop.example/v1/orders", json={"sku": sku}, headers={"X-Api-Key": secret("shop_key")})\n'
        '    r.raise_for_status()\n'
        '    return {"id": r.json()["received"]["sku"]}\n')


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """A code-graded case and no judge (as tests/hosts/test_quality_driver.py)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


def _results(model, name):
    messages = json.loads(model.requests[-1].body)['messages']
    ids = {call['id'] for message in messages for call in message.get('content', [])
           if isinstance(call, dict) and call.get('type') == 'tool_use' and call.get('name') == name}
    return [block['content'] if isinstance(block['content'], str) else block['content'][0]['text']
            for message in messages for block in message.get('content', [])
            if isinstance(block, dict) and block.get('type') == 'tool_result' and block['tool_use_id'] in ids]


@pytest.mark.parametrize('mode', ['write', 'write-expects-pause', 'write-live-runner'])
def test_a_self_test_of_an_agent_with_a_custom_write_runs_it_against_the_stand_in_and_decides_only_that_card(
        brain_api_db, brain_client, tmp_path, monkeypatch, mode):
    path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
    deploy['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    client = replace(client, spec=client.spec.model_copy(update={
        'capabilities': {**client.spec.capabilities, 'quality': {'idempotency_window_s': 300.0}}}))
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write', 'connectors.write'),
                                     'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client':
                (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    wid = products.create(_who(settings.client_id))
    shared = {'wid': wid}
    # the registration the passing test makes: the tested scaffold as the tool's module, owned by the designer
    owner_binding = {'client_id': settings.client_id, 'tenant_id': 't1', 'subject_id': 'u1'}
    module = custom_tools.module_name(custom_tools.declaration_of(MANIFEST, CODE, 'sha256:' + 'e' * 64, owner_binding))
    from agentogami.hosts.custom_tools import CustomTools, stage
    assert stage(brain_client, MANIFEST, CODE, 'sha256:' + 'e' * 64, owner_binding) == module
    products.owned(_who(settings.client_id), wid).record_event(wid, 'sandbox_tests_passed', {
        'tool': 'create_order', 'version': 1, 'op_id': 'engine', 'module': module})

    runners, original = [], CustomTools.__init__

    def recording(self, *args, **kwargs):
        original(self, *args, **kwargs)
        if mode == 'write-live-runner' and self._only is not None:
            self._fake_writes = False   # the forbidden world: its writes would reach the live system
        runners.append(self)
    monkeypatch.setattr(CustomTools, '__init__', recording)
    from agentogami.hosts.test_world import demo_fixture
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
                                        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    case = (_case('buy', {'behavior': 'pauses_for_approval'}, kind='behavior', text=ORDER) if mode == 'write-expects-pause'
            else _case('buy', {'answer': 'ordered'}, kind='question', text=ORDER))

    async def design(_):
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': 'Take brownie orders for the shop.',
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

    replies = [ToolCall('record_needs', {'statements': WORDS}),
               design, Text('Designed'),
               build, Text('Built'),
               ToolCall('create_task', {'objective': 'SOURCE_TASK_ORACLE_NEVER_VISIBLE',
                   'constraints': ['SOURCE_CONSTRAINT_NEVER_VISIBLE'], 'done_criteria': ['SOURCE_CHECKER_NEVER_VISIBLE'],
                   'limits': {'spend': 500000, 'max_runs': 40}, 'scope': ['eval_run']}), Text('Created')]
    for kind, payload in [('set', {'cases': [case], 'settings': {}}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='driver', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [evaluate, Text('Admitted')]
    source = CensusTransport('anthropic', replies)

    async def answer(sent_request):
        body = sent_request.body.decode()
        if ORDER in body and 'tool_result' not in body:
            return ToolCall('create_order', {'sku': 'BROWNIE-1'})
        if ORDER in body:
            return Text('ordered')
        return Text('Done')
    target = CensusTransport('anthropic', [answer] * 40)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(settings, client, products, source, secrets) as (http_api, kernel):
            shared['kernel'] = kernel
            assert (await http_api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            started = await http_api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': WORDS, 'request_key': 'custom-write'})
            assert started.status_code == 202, started.text
            [lease] = await kernel.runtime.claim('custom-write-selftest', 1)
            await kernel.runtime.execute(lease)
            designed = json.loads(_results(source, 'propose_agent_ops')[-1])
            assert designed['ok'] is True, designed
            job = await _published(http_api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            result = {item['id']: item['result'] for item in report.report['cases']}
            if mode == 'write-live-runner':
                # the case paused on its undecided card: never a pass (indeterminate: the report is incomplete)
                assert result[job.claim.schedule[_index(job, case)]] != 'passed', report.report['cases']
            else:
                assert report.phase == 'completed', report.report
                assert result[job.claim.schedule[_index(job, case)]] == 'passed', report.report['cases']
            mine = sorted((item for item in await _journal(kernel, job) if item.claim.case_index == _index(job, case)),
                          key=lambda item: item.claim.retry)
            # A case that expects an approval pause is a rule case and runs 3 times; every other case here runs once
            assert len(mine) == (3 if mode == 'write-expects-pause' else 1), mine
            attempt = mine[0]
            async with kernel.host.engine.connect() as conn:
                calls = (await conn.execute(select(tables.message_tool_calls.c.tool_name).where(
                    tables.message_tool_calls.c.run_id == attempt.run_id))).scalars().all()
                cards = (await conn.execute(select(tables.approvals.c.tool, tables.approvals.c.status,
                    tables.operations.c.description, tables.approvals.c.decided_by).join(tables.operations,
                    tables.operations.c.op_id == tables.approvals.c.op_id).where(
                    tables.approvals.c.run_id == attempt.run_id))).all()
            effects = [effect for runner in runners for effect in runner.fake_effects]
            assert calls == ['create_order'], calls
            if mode == 'write':
                # the build approval decided the card, recorded as the self-test's (never a person's); the stand-in
                # received exactly one request; the case's run read no key and nothing left the process
                [(tool, status, description, decided_by)] = cards
                assert (tool, status) == ('create_order', 'consumed'), cards
                assert decided_by == 'self-test:build-approval:' + job.claim.approval_id, decided_by
                assert 'create_order' in description and 'BROWNIE-1' in description, cards
                assert effects == [('create_order', 'POST', 'api.shop.example', '/v1/orders', {'sku': 'BROWNIE-1'})], effects
            else:
                # the forbidden cases: nobody decided the card, the cancelled run ended it, the tool never ran
                assert [(tool, status, decided_by) for tool, status, _, decided_by in cards] == [
                    ('create_order', 'superseded', None)], cards
                assert effects == []
            worlds = [runner for runner in runners if runner._only is not None]
            assert worlds and (mode == 'write-live-runner' or all(runner._fake_writes for runner in worlds)), \
                'a self-test world could write live'
            assert not any(runner._fake_writes for runner in runners if runner._only is None)
            assert KEY not in target.requests[-1].body.decode()
    run_async(scenario())

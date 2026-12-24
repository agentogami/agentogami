"""W11c (design 10.4): the self-test runs a designed agent with a helper exactly as the delivered agent runs it.

The real brain designs the agent (a connector, set_tool, set_subagent), builds it on the client's one build card, publishes a
set and the made-up fixture, and the real evaluation driver runs the self-test in its test world. The agent hands the case's
question to its helper, the helper reads the client's API through the connector with the client's stored key, and the agent
answers from the helper's report. The helper's run is a child of the case's run, in the same world, inside the case's own
allowance. The models are CensusTransports and the client's API an `httpx.MockTransport`: nothing leaves the process.
(Built from tests/hosts/test_http_recipe_selftest.py, the connector self-test.)"""
from contextlib import asynccontextmanager
from dataclasses import replace
import hashlib
import json

import httpx
import pytest
import yaml
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client, _headers, _secret_values, _who  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _configure
from test_database_design_journey import unmarked
from test_quality_driver import _case, _journal, _index, brain_api_db  # noqa: F401  (fixture)
from test_quality_starter import _published
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import key_secrets
from agentogami.adapters.secrets import variable_for
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
WORDS = 'Answer order questions from our shop API'
API_KEY = 'synthetic-shop-api-key-selftest-not-live'
REF = 'shop_api_x_api_key'
QUESTION = 'Is order 42 shipped?'
OPENAPI = json.dumps({
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.shop.example/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
    'security': [{'key': []}],
    'paths': {'/account': {'get': {'operationId': 'getAccount'}},
              '/orders/{orderId}': {'get': {'operationId': 'getOrder', 'summary': 'One order by its number',
                  'parameters': [{'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}]}}},
})
# The figures of tests/hosts/test_quality_driver.py x 8, as it does for a held request. A helper's allowance is 30% of the case's, and
# its first request's bound (2,000 output tokens at USD 20 per million, `HELPER_RETURN_TOKENS`, and its input at the dearest rate) must fit
# it whole (`kernel/budget/brake.py`: a child run is admitted only if settled + held + bound <= allowance).
TOTAL = dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=8 * 500000)
CAP = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=8 * 40000)


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """A code-graded case and no judge (as tests/hosts/test_quality_driver.py)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


@asynccontextmanager
async def _serve(settings, client, products, model, secrets):
    deps = await host_brain_deps(settings, client, secrets, products=products)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps,
                               _task_sandbox=configured_task_sandbox()) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://selftest.test') as api:
                yield api, kernel


def test_a_self_test_runs_the_agents_helper_as_a_child_of_the_case_in_the_same_world(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
    deploy['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    client = replace(client, spec=client.spec.model_copy(update={
        'capabilities': {**client.spec.capabilities, 'quality': {'idempotency_window_s': 300.0}}}))
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'), 'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client':
                (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    wid = products.create(_who(settings.client_id))
    shared, sent = {'wid': wid}, []

    def api(request):
        sent.append(request)
        if request.headers.get('X-Api-Key') != API_KEY:
            return httpx.Response(401, json={'error': 'unauthorized'})
        return httpx.Response(200, json={'id': 42, 'status': 'shipped'})

    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client',
                        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(api), trust_env=False))
    from agentogami.hosts.test_world import demo_fixture
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
                                        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    case = _case('order', {'answer': 'shipped'}, kind='question', text=QUESTION)

    async def design(_):
        staged = json.loads(unmarked(_results(source, 'propose_connector')[-1]))
        shared['module'] = staged['module']
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': 'Answer order questions with the shop API.',
             'evidence': {'kind': 'client_words', 'text': WORDS}},
            {'op': 'set_tool', 'module': staged['module'], 'evidence': {'kind': 'client_words', 'text': WORDS}},
            {'op': 'set_subagent', 'name': 'order-checker', 'description': 'Checks one order in the shop API.',
             'instructions': 'Read the order you are given with get_order and report its status.',
             'evidence': {'kind': 'client_words', 'text': WORDS}}]})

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
               ToolCall('propose_connector', {'name': 'shop_api', 'source': 'openapi', 'text': OPENAPI}),
               design, Text('Designed'),
               # The connector's reads are tried (the client entered and tested the key) before the build adds them
               ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_account', 'arguments': {}}),
               ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_order', 'arguments': {'order_id': 42}}),
               build, Text('Built'),
               ToolCall('create_task', {'objective': 'SOURCE_TASK_ORACLE_NEVER_VISIBLE',
                   'constraints': ['SOURCE_CONSTRAINT_NEVER_VISIBLE'], 'done_criteria': ['SOURCE_CHECKER_NEVER_VISIBLE'],
                   'limits': {'spend': TOTAL['spend'], 'max_runs': 40}, 'scope': ['eval_run']}), Text('Created')]
    for kind, payload in [('set', {'cases': [case], 'settings': {}}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='driver', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [evaluate, Text('Admitted')]
    source = CensusTransport('anthropic', replies)

    async def answer(sent_request):
        body = sent_request.body.decode()
        if 'You are the sub-agent' in body:            # the helper's own instructions (designed_delegation._CHILD_PREAMBLE)
            return Text('- order 42: shipped') if 'tool_result' in body else ToolCall('get_order', {'order_id': 42})
        if QUESTION in body and 'tool_result' in body:
            return Text('shipped')
        if QUESTION in body:
            [delegate] = [tool for tool in json.loads(body)['tools'] if tool['name'] == 'delegate']
            assert delegate['input_schema']['properties']['helper']['enum'] == ['order-checker']
            return ToolCall('delegate', {'helper': 'order-checker',
                'input': 'Task: read order 42. Context: a customer asked about it. Return: its status.'})
        return Text('Done')
    target = CensusTransport('anthropic', [answer] * 40)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(settings, client, products, source, secrets) as (http_api, kernel):
            shared['kernel'] = kernel
            assert (await http_api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            started = await http_api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': WORDS, 'request_key': 'connect'})
            assert started.status_code == 202, started.text
            [lease] = await kernel.runtime.claim('connector-selftest', 1)
            await kernel.runtime.execute(lease)
            designed = json.loads(_results(source, 'propose_agent_ops')[-1])
            assert designed['ok'] is True, designed
            stored = await http_api.put(f'/api/credentials/{REF}', headers=_headers(),
                json={'value': API_KEY, 'kind': 'http', 'expected_revision': None})
            assert stored.status_code == 204, stored.text
            tested = await http_api.post(f'/api/credentials/{REF}/test', headers=_headers())   # the client tests the key
            assert tested.status_code == 200 and tested.json()['ok'] is True, tested.text
            job = await _published(http_api, kernel, wid)
            tried = len(sent)   # the probe and the two tries; what follows is the self-test's
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            assert report.phase == 'completed', report.report
            result = {item['id']: item['result'] for item in report.report['cases']}
            assert result[job.claim.schedule[_index(job, case)]] == 'passed', report.report['cases']
            # the helper read the client's API with the stored key, as the delivered agent's helper will
            reads = [request for request in sent[tried:] if request.url.path == '/v1/orders/42']
            assert len(reads) == 1 and reads[0].headers['X-Api-Key'] == API_KEY and reads[0].method == 'GET'
            # the case's run handed it over; the helper's run is its child, and its call is the child's
            [attempt] = [item for item in await _journal(kernel, job) if item.claim.case_index == _index(job, case)]
            async with kernel.host.engine.connect() as conn:
                children = (await conn.execute(select(tables.runs).where(
                    tables.runs.c.parent_run_id == attempt.run_id))).mappings().all()
                calls = {row['run_id']: (await conn.execute(select(tables.message_tool_calls.c.tool_name).where(
                    tables.message_tool_calls.c.run_id == row['run_id']))).scalars().all()
                    for row in [*children, {'run_id': attempt.run_id}]}
            [child] = children
            assert child['status'] == 'completed' and child['root_run_id'] == attempt.run_id, (child['limit_reason'], child['scope'])
            assert calls == {attempt.run_id: ['delegate'], child['run_id']: ['get_order']}, calls
            assert API_KEY not in target.requests[-1].body.decode()
    run_async(scenario())


def _results(model, name):
    messages = json.loads(model.requests[-1].body)['messages']
    ids = {call['id'] for message in messages for call in message.get('content', [])
           if isinstance(call, dict) and call.get('type') == 'tool_use' and call.get('name') == name}
    return [block['content'] if isinstance(block['content'], str) else block['content'][0]['text']
            for message in messages for block in message.get('content', [])
            if isinstance(block, dict) and block.get('type') == 'tool_result' and block['tool_use_id'] in ids]




def test_the_test_world_takes_only_the_targets_own_pinned_helpers():
    """W11c: the self-test world binds the target and the helpers pinned from it, nothing else; a hand-pinned delegation (the
    dev research path) is still an unsupported target."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.contracts import AgentSpec, SpecRef, SpecRejected
    from agentogami.hosts import designed_delegation as designed
    from agentogami.hosts.test_world import TestWorldHost
    from agentogami.kernel.compose.load import spec_hash
    from test_designed_delegation import HELPER, _client
    spec = _client().spec
    raw = spec.model_dump(mode='json')
    raw['tools'] = {'modules': []}
    spec = AgentSpec.model_validate(raw)
    scope = QualityScope(client_id='c1', tenant_id='t1', subject_id='u1', workspace_id='w' * 32)
    ref = SpecRef(client_id='c1', name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    async def owner(connection, selected):
        return None
    world = TestWorldHost(QualityHostStore(None, authorize=owner), scope=scope, target_ref=ref)
    world.validate_client(SimpleNamespace(spec=spec))
    assert world.helper_refs == frozenset(designed.designed_children('c1', spec))
    [helper] = world.helper_refs
    world.client = SimpleNamespace(root=None)
    assert world.bind(helper, (), ()) == ()
    with pytest.raises(SpecRejected, match='target spec changed'):
        world.bind(helper.model_copy(update={'spec_hash': '0' * 64}), (), ())
    raw['capabilities']['delegation'] = {'allowed_specs': [helper.model_dump(mode='json')], 'max_concurrent': 1,
        'sublimit': {'model_requests': 1, 'tool_calls': 1, 'active_time_s': 1.0, 'policy_denials': 1, 'spend': 1},
        'helpers': [HELPER]}
    pinned = AgentSpec.model_validate(raw)
    world = TestWorldHost(QualityHostStore(None, authorize=owner), scope=scope,
                          target_ref=ref.model_copy(update={'spec_hash': spec_hash(pinned)}))
    with pytest.raises(SpecRejected, match='unsupported test world target'):
        world.validate_client(SimpleNamespace(spec=pinned))


def test_a_case_counts_a_helper_run_only_as_a_child_of_its_turn():
    """W11c: the evaluation's run check takes a helper's run only with the helper's pinned spec, its own child session, the
    case's principal and its turn as parent and root; anything else differs from the claim."""
    from types import SimpleNamespace
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from agentogami.testing.db import run_async
    case = object.__new__(QualityCaseStarter)
    from agentogami.contracts import SpecRef
    case.world = SimpleNamespace(helper_refs=frozenset({SpecRef(client_id='c1', name='a.helper.b', version='1',
                                                                spec_hash='a' * 64)}))
    case.principal = 'owner'
    turn = SimpleNamespace(run_id='run_turn')
    uow = SimpleNamespace(runs=SimpleNamespace(get=lambda run_id: _ready(turn if run_id == 'run_turn' else None)))
    good = dict(run_id='run_child', spec_hash='a' * 64, parent_run_id='run_turn', root_run_id='run_turn',
                principal='owner', session_id='child_run_child')
    assert run_async(case._helper_turn(uow, SimpleNamespace(**good))) is turn
    other = SimpleNamespace(spec_hash='b' * 64)
    assert run_async(case._helper_turn(uow, other)) is other, 'a turn run is checked as itself'
    for change in ({'parent_run_id': None}, {'parent_run_id': 'run_other'}, {'principal': 'someone-else'},
                   {'session_id': 'session_x'}):
        with pytest.raises(GuardViolation, match='differs from its claim'):
            run_async(case._helper_turn(uow, SimpleNamespace(**{**good, **change})))


async def _ready(value):
    return value

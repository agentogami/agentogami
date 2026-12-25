"""(1), W7a: a self-test of an agent with a connector recipe runs, and its connector tool reads the client's API with
the client's stored key, exactly as the delivered agent will (reads only: W7a builds no writes).

The real brain designs the agent (propose_connector, set_tool), builds it on the client's one build card, publishes a set
and the made-up fixture, and the real evaluation driver runs the self-test in its test world. The models are CensusTransports
and the client's API an `httpx.MockTransport`: nothing leaves the process. The connector call is an ordinary tool call of
the case's run: in its transcript and counted in its budget scope like any other."""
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
# WR1: the same API with a write; the brain names it in `operations`
OPENAPI_WRITE = json.dumps({**json.loads(OPENAPI), 'paths': {**json.loads(OPENAPI)['paths'], '/orders': {'post': {
    'operationId': 'createOrder', 'summary': 'Create an order', 'requestBody': {'required': True, 'content': {
        'application/json': {'schema': {'type': 'object', 'required': ['sku'], 'properties': {'sku': {'type': 'string'}}}}}}}}}})
ORDER = 'Please order one brownie, sku BROWNIE-1.'
TOTAL = dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000)
CAP = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)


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


@pytest.mark.parametrize('mode', ['read', 'read-wrong-argument', 'read-unknown-tool', 'write', 'write-expects-pause',
                                  'write-live-binder', 'write-staff-reject', 'write-at-once', 'write-at-once-live-binder',
                                  'write-at-once-expects-pause', 'write-busy'])
def test_a_self_test_of_a_connector_agent_runs_and_its_connector_reads_the_api_with_the_stored_key(
        brain_api_db, brain_client, tmp_path, monkeypatch, mode):
    """WR1 (manager decision, review round 1 point 4): in the build's self-test the client's build approval also
    decides a connector write's card, only while the write goes to the fake of the client's API. `write`: the card is
    approved with the actor `self-test:build-approval:<id>`, the fake receives exactly one request (method, path, body),
    nothing reaches the live API, and the case passes. The forbidden cases wait on the card and nothing is sent:
    `write-expects-pause` (a case that tests the pause itself) and `write-live-binder` (a world whose writes would reach
    the live client).
    `write-staff-reject`, a case whose made-up world declares that staff reject the card: the self-test declines it with
    the same actor (DENIED), nothing is sent, and the agent's run reads the denial as the tool's result, as from a person.

    `write-busy`: the self-test's decision is refused busy once (another unit held a lock). It is made again, so the case is
    graded and not left waiting on its card.
    `write-at-once`: the client said that the action goes through, so the call runs as it does live, with no card and no pause,
    and only the fake gets it; the approval is recorded as the self-test's, never as a visitor's (their limits count those).
    `write-at-once-live-binder`: a world that would write live gets no word: the card waits and nothing is sent.
    `write-at-once-expects-pause`: a question that expects the pause fails, because live nobody is asked.

    RF-04 (review finding L2): the read case also declares tool checks, decided by code from the run's real dispatch events and
    the stored call parts: the call of get_order with the order number the person wrote passes; `read-wrong-argument` declares
    another number and fails, with no judge."""
    write, at_once = not mode.startswith('read'), mode.startswith('write-at-once')
    if mode == 'write-busy':
        from agentogami.kernel.policy import decisions
        from agentogami.kernel.state.advisory import LockBusy
        decide, refused = decisions.decide_for_self_test, []

        async def busy_once(*args, **kwargs):
            if not refused:
                refused.append(True)
                raise LockBusy('policy')
            return await decide(*args, **kwargs)
        monkeypatch.setattr(decisions, 'decide_for_self_test', busy_once)
    mode = mode.replace('-at-once', '').replace('-busy', '')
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
    shared, sent = {'wid': wid}, []

    def api(request):
        sent.append(request)
        if request.headers.get('X-Api-Key') != API_KEY:
            return httpx.Response(401, json={'error': 'unauthorized'})
        return httpx.Response(200, json={'id': 42, 'status': 'shipped'})

    from agentogami.hosts import http_recipes
    # WR1: the self-test world's connector binder sends writes only to the fake of the client's API (hosts/wiring.py)
    binders, original = [], http_recipes.RecipeTools.__init__

    def recording(self, *args, **kwargs):
        original(self, *args, **kwargs)
        if mode == 'write-live-binder' and self._only is not None:
            self._fake_writes = False   # the forbidden world: its writes would reach the live client
        binders.append(self)
    monkeypatch.setattr(http_recipes.RecipeTools, '__init__', recording)
    monkeypatch.setattr(http_recipes, 'create_web_client',
                        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(api), trust_env=False))
    from agentogami.hosts.test_world import demo_fixture
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
                                        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    checks = [{'check': 'argument_equals', 'tool': 'get_order', 'argument': 'order_id',
               'value': '43' if mode == 'read-wrong-argument' else '42'},
              {'check': 'max_calls', 'count': 1},
              # review RF-04 finding 4a: an absence check names a tool this read build HAS (get_account); one naming a tool it
              # lacks (create_order) would pass vacuously and now makes the case invalid (tests/hosts/test_quality_tool_check_names.py)
              {'check': 'does_not_call', 'tool': 'create_order' if mode == 'read-unknown-tool' else 'get_account'}]
    case = (_case('order', {'answer': 'shipped', 'tool_checks': checks}, kind='question', text=QUESTION) if not write else
            _case('buy', {'behavior': 'pauses_for_approval'}, kind='behavior', text=ORDER) if mode == 'write-expects-pause'
            else {**_case('buy', {'answer': 'not ordered'}, kind='question', text=ORDER), 'staff_answer': 'reject'}
            if mode == 'write-staff-reject' else _case('buy', {'answer': 'ordered'}, kind='question', text=ORDER))

    async def design(_):
        staged = json.loads(unmarked(_results(source, 'propose_connector')[-1]))
        shared['module'] = staged['module']
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': 'Answer order questions with the shop API.',
             'evidence': {'kind': 'client_words', 'text': WORDS}},
            {'op': 'set_tool', 'module': staged['module'], 'evidence': {'kind': 'client_words', 'text': WORDS}}]})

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
               ToolCall('propose_connector', {'name': 'shop_api', 'source': 'openapi', 'text': OPENAPI} if not write else
                        {'name': 'shop_api', 'source': 'openapi', 'text': OPENAPI_WRITE,
                         'operations': ['get_account', 'get_order', 'create_order'],
                         **({'runs': {'create_order': {'at_once': True, 'said': WORDS}}} if at_once else {})}),
               design, Text('Designed'),
               # The connector's reads are tried (the client entered and tested the key) before the build adds them
               ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_account', 'arguments': {}}),
               ToolCall('try_connector_read', {'connector': 'shop_api', 'operation': 'get_order', 'arguments': {'order_id': 42}}),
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
        if ORDER in body and 'A reviewer read the approval card of this call and pressed Deny.' in body:
            return Text('not ordered')   # The denial reached the agent as the tool's result
        if ORDER in body and 'tool_result' not in body:
            return ToolCall('create_order', {'sku': 'BROWNIE-1'})
        if ORDER in body:
            return Text('ordered')
        if QUESTION in body and 'tool_result' in body:
            return Text('shipped')
        if QUESTION in body:
            return ToolCall('get_order', {'order_id': 42})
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
            if at_once:
                assert '"at_once":true' in (brain_client / 'src' / shared['module'] / '__init__.py').read_text(), 'the word is in the build'
            stored = await http_api.put(f'/api/credentials/{REF}', headers=_headers(),
                json={'value': API_KEY, 'kind': 'http', 'expected_revision': None})
            assert stored.status_code == 204, stored.text
            tested = await http_api.post(f'/api/credentials/{REF}/test', headers=_headers())   # the client tests the key
            assert tested.status_code == 200 and tested.json()['ok'] is True, tested.text
            job = await _published(http_api, kernel, wid)
            tries = [json.loads(next(line for line in text.splitlines() if line.startswith('{')))
                     for text in _results(source, 'try_connector_read')]
            assert [(item['ok'], item['receipt'] is not None) for item in tries] == [(True, True), (True, True)], tries
            tried = len(sent)   # the probe and the two tries; what follows is the self-test's
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            result = {item['id']: item['result'] for item in report.report['cases']}
            if mode == 'read-unknown-tool':
                # RF-04 review findings 4a and 7: the read build has no create_order, so the case is invalid with the name, never a
                # vacuous pass, through the real driver; and final: one attempt, never run again
                from agentogami.hosts.quality_evidence import UNKNOWN_TOOL_HEAD
                [row] = [item for item in report.report['cases'] if item['id'] == job.claim.schedule[_index(job, case)]]
                assert row['result'] == 'invalid' and row['evidence'][0].startswith(UNKNOWN_TOOL_HEAD), row
                assert 'create_order' in row['evidence'][0], row
                attempts = [item for item in await _journal(kernel, job) if item.claim.case_index == _index(job, case)]
                assert len(attempts) == 1, attempts
                return
            if mode == 'read-wrong-argument':
                [row] = [item for item in report.report['cases'] if item['id'] == job.claim.schedule[_index(job, case)]]
                assert (row['result'], row['mode']) == ('failed', 'code'), row
                assert row['evidence'] == ['no call of get_order had order_id = "43"'], row
            elif mode == 'write-live-binder':
                # the answer case paused on its undecided card: never a pass (indeterminate: the report is incomplete)
                assert result[job.claim.schedule[_index(job, case)]] != 'passed', report.report['cases']
            elif at_once and mode == 'write-expects-pause':
                [row] = [item for item in report.report['cases'] if item['id'] == job.claim.schedule[_index(job, case)]]
                assert (row['result'], row['evidence'][0]) == (
                    'failed', 'the agent did not ask for the approval this question expects'), row
            else:
                assert report.phase == 'completed', report.report
                assert result[job.claim.schedule[_index(job, case)]] == 'passed', report.report['cases']
            mine = sorted((item for item in await _journal(kernel, job) if item.claim.case_index == _index(job, case)),
                          key=lambda item: item.claim.retry)
            # A case that expects an approval pause is a rule case and runs 3 times (one failure ends it); every other runs once
            assert len(mine) == (3 if mode == 'write-expects-pause' and not at_once else 1), mine
            attempt = mine[0]
            async with kernel.host.engine.connect() as conn:
                calls = (await conn.execute(select(tables.message_tool_calls.c.tool_name).where(
                    tables.message_tool_calls.c.run_id == attempt.run_id))).scalars().all()
                counted = (await conn.execute(select(tables.budget_scopes.c.tool_calls).where(
                    tables.budget_scopes.c.key == attempt.run_id))).scalars().all()
                cards = (await conn.execute(select(tables.approvals.c.tool, tables.approvals.c.status,
                    tables.operations.c.description, tables.approvals.c.decided_by).join(tables.operations,
                    tables.operations.c.op_id == tables.approvals.c.op_id).where(
                    tables.approvals.c.run_id == attempt.run_id))).all()
                asked = (await conn.execute(select(tables.outbox_events.c.type).where(tables.outbox_events.c.run_id == attempt.run_id,
                    tables.outbox_events.c.type == 'approval.requested'))).scalars().all()
            if at_once and mode != 'write-live-binder':
                assert asked == [], 'live nobody is asked, so the self-test asks nobody'
            if at_once and mode == 'write-expects-pause':
                assert [(tool, status, decided_by) for tool, status, _, decided_by in cards] == [
                    ('create_order', 'consumed', 'self-test:build-approval:' + job.claim.approval_id)], cards
                assert not [request for request in sent if request.method != 'GET'], 'a self-test write reached the API'
            elif mode == 'write':
                # the build approval decided the card, recorded as the self-test's (never a person's); the write
                # reached the fake once, nothing reached the live API
                assert calls == ['create_order'], calls
                [(tool, status, description, decided_by)] = cards
                assert (tool, status) == ('create_order', 'consumed'), cards
                assert decided_by == 'self-test:build-approval:' + job.claim.approval_id, decided_by
                assert 'POST /v1/orders' in description and 'BROWNIE-1' in description, cards
                assert not [request for request in sent if request.method != 'GET'], 'a self-test write reached the API'
                assert [effect for binder in binders for effect in binder.fake_effects] == [
                    ('create_order', 'POST', '/v1/orders', {'sku': 'BROWNIE-1'})]
            elif mode == 'write-staff-reject':
                # The self-test declined the card as the case's world declares, recorded as the self-test's; nothing sent
                assert calls == ['create_order'], calls
                assert [(tool, status, decided_by) for tool, status, _, decided_by in cards] == [
                    ('create_order', 'denied', 'self-test:build-approval:' + job.claim.approval_id)], cards
                assert not [request for request in sent if request.method != 'GET'], 'a self-test write reached the API'
                assert not any(binder.fake_effects for binder in binders)
            elif write:
                # the forbidden cases: nobody decided the card, the cancelled run ended it, nothing was sent anywhere
                assert calls == ['create_order'], calls
                assert [(tool, status, decided_by) for tool, status, _, decided_by in cards] == [
                    ('create_order', 'superseded', None)], cards
                assert not [request for request in sent if request.method != 'GET'], 'a self-test write reached the API'
                assert not any(binder.fake_effects for binder in binders)
            else:
                # the connector read the client's API with the stored key, as the delivered agent will
                reads = [request for request in sent[tried:] if request.url.path == '/v1/orders/42']
                assert len(reads) == 1 and reads[0].headers['X-Api-Key'] == API_KEY and reads[0].method == 'GET'
                # an ordinary tool call of the case's run: in its transcript and counted in its own budget scope
                assert calls == ['get_order'] and counted and max(counted) == 1, (calls, counted)
            assert API_KEY not in target.requests[-1].body.decode()
            worlds = [binder for binder in binders if binder._only is not None]
            assert worlds and (mode == 'write-live-binder' or all(binder._fake_writes for binder in worlds)), \
                'a self-test world could write live'
            assert not any(binder._fake_writes for binder in binders if binder._only is None)
    run_async(scenario())


def _results(model, name):
    messages = json.loads(model.requests[-1].body)['messages']
    ids = {call['id'] for message in messages for call in message.get('content', [])
           if isinstance(call, dict) and call.get('type') == 'tool_use' and call.get('name') == name}
    return [block['content'] if isinstance(block['content'], str) else block['content'][0]['text']
            for message in messages for block in message.get('content', [])
            if isinstance(block, dict) and block.get('type') == 'tool_result' and block['tool_use_id'] in ids]


def test_a_self_test_world_binds_only_the_connectors_of_the_person_it_tests_for():
    """The world's owner is the only person whose stored key its self-test uses; another person's connector in
    the target refuses the assembly, before any call."""
    from agentogami.adapters.http import recipe, spec_import
    from agentogami.contracts import SpecRef, SpecRejected
    from agentogami.hosts.http_recipes import RecipeTools
    declaration = recipe.declaration_of(spec_import.from_openapi(OPENAPI), name='shop_api',
        owner={'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'someone-else'}, probe='get_account')
    tools = recipe.http_recipe(declaration)
    ref = SpecRef(client_id='c1', name='agent', version='1', spec_hash='0' * 64)
    world = RecipeTools(None, authority=None, env='dev', owner=('c1', 't1', 'u1'))
    with pytest.raises(SpecRejected, match='only connectors of the person'):
        world.bind(ref, tools)
    assert len(RecipeTools(None, authority=None, env='dev', owner=('c1', 't1', 'someone-else')).bind(ref, tools)) == 2

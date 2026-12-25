"""WR1 (design sections 7.3, 8.3-8.4, 12.2): a connector write of a designed agent.

The write tool's name is known only at design time, so its reviewer is the deployment policy's one `connector.write` rule,
which compose hands to the trusted host-default port for that agent's connector writes (no contract change). The ratchet:

- a write nobody can approve is refused at design time, by name (`write-without-reviewer`);
- an unapproved write sends nothing; the client's card says in plain words what it changes; a customer-facing agent's
  requester cannot approve their own call; each call is its own card (never a session grant);
- an approved write reaches the client's API once, with the key the platform adds (the key helper);
- a write whose answer is lost is `unknown` and is never sent again (I7);
- a self-test's write reaches only the fake of the client's API built from its declaration, never the live system;
- the three delivery doors carry it: the export keeps the rule, Go live serves it, the appliance stages it unchanged.

The client's API is an `httpx.MockTransport`: nothing leaves the process."""
import io
import json
import zipfile

import httpx
import pytest
import yaml
from sqlalchemy import text

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.http import recipe, spec_import
from agentogami.adapters.secrets import variable_for
from agentogami.connector_recipes import ASKS_FIRST, CONNECTOR_WRITE_RULE, ConnectorWriteFixture
from agentogami.contracts import AgentSpec, EffectClass, SecretRef, SpecRef, SpecRejected
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

API_KEY = 'synthetic-shop-api-key-wr1-not-live'
REF = 'shop_api_x_api_key'
OPENAPI = {
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
    'security': [{'key': []}],
    'paths': {'/account': {'get': {'operationId': 'getAccount'}},
              '/orders': {'post': {'operationId': 'createOrder', 'summary': 'Create an order', 'requestBody': {
                  'required': True, 'content': {'application/json': {'schema': {'type': 'object', 'required': ['sku'],
                      'properties': {'sku': {'type': 'string'}}}}}}}}},
}
RULE = {'reviewers': {'role': 'supervisor', 'not_requester': False}}


def _declaration(client_id, subject='u1'):
    return recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api',
        owner={'client_id': client_id, 'tenant_id': 't1', 'subject_id': subject},
        operations=('get_account', 'create_order'), probe='get_account')


def _write_root(tmp_path, client_id, *, rule=RULE, audience='customer', root=None):
    root = credential_root(tmp_path) if root is None else root
    declaration = _declaration(client_id)
    module = recipe.module_name(declaration)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')

    def spec(raw):
        raw.update(profile='act', audience=audience, tools={'modules': [module]})
        raw['policy'] = {'approvals': {} if rule is None else {CONNECTOR_WRITE_RULE: rule}}
    edit_yaml(root / 'agent.yaml', spec)

    def deploy(raw):
        alice, bob = raw['identity']['tokens'][:2]
        alice.update(client_staff=True, scopes=[*alice['scopes'], 'tools.read', 'connectors.write'], roles=['supervisor'])
        bob.update(client_staff=True, roles=['supervisor'])
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    return root, module


# ---- the design-time rule (no database) -------------------------------------------------------------------------------


@pytest.mark.parametrize('rule', [None, {'reviewers': {'role': 'nobody'}}], ids=['no-rule', 'undeclared-role'])
def test_a_connector_write_nobody_can_approve_is_refused_by_name_at_design_time(tmp_path, rule):
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import validate
    root, module = _write_root(tmp_path, 'c1', rule=rule)
    if rule is not None:
        edit_yaml(root / 'agent.yaml', lambda raw: raw['policy'].update(roles={'supervisor': ['connectors.write']}))
    client = load_client(root, 'dev')
    found = [item for item in validate(client.spec, client.deploy, act_requirements=act_requirements(),
                                       _client_root=root).refusals if item.rule == 'write-without-reviewer']
    assert found and found[0].where.startswith(f'policy.approvals.{CONNECTOR_WRITE_RULE}'), found
    assert 'create_order' in found[0].message or 'connector writes' in found[0].message
    # with the rule, the same agent passes the rule and the write's lost-response fixture is declared (act's write-fixtures)
    edit_yaml(root / 'agent.yaml', lambda raw: raw['policy'].update(approvals={CONNECTOR_WRITE_RULE: RULE}, roles={}))
    client = load_client(root, 'dev')
    refusals = validate(client.spec, client.deploy, act_requirements=act_requirements(), _client_root=root).refusals
    assert not [item for item in refusals if item.rule in ('write-without-reviewer', 'act-requirement')
                or 'create_order' in item.where], refusals


def test_a_connector_write_named_like_another_approval_rule_is_refused_with_how_to_rename_it(tmp_path):
    """WR1 review 1: policy.evaluate reads a tool's own rule first, so a write called `create_task` would take the brain's
    create_task rule instead of `connector.write` (and skip the customer override; the export would then drop it). It is
    refused at design time, in words that tell the brain to rename the operation."""
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import validate
    root, _ = _write_root(tmp_path, 'c1')
    document = json.loads(json.dumps(OPENAPI))
    document['paths']['/orders']['post']['operationId'] = 'createTask'
    declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(document)), name='shop_api',
        owner={'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}, operations=('get_account', 'create_task'),
        probe='get_account')
    module = recipe.module_name(declaration)
    (root / 'src' / module).mkdir()
    (root / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}, policy={'approvals': {
        CONNECTOR_WRITE_RULE: RULE, 'create_task': {'reviewers': {'role': 'supervisor'}}}}))
    client = load_client(root, 'dev')
    found = [item for item in validate(client.spec, client.deploy, act_requirements=act_requirements(),
                                       _client_root=root).refusals if item.where == 'tools.create_task']
    assert [item.rule for item in found] == ['write-without-reviewer'], found
    assert 'operationId' in found[0].hint and 'propose the connector again' in found[0].hint


def test_a_self_test_write_reaches_only_the_fake_of_the_clients_api_never_the_live_one():
    """The self-test world's binder (`fake_writes`, hosts/wiring.py) sends a write to the fake built from the connector's
    declaration: no live client is made and no key is resolved for it."""
    from agentogami.hosts.http_recipes import RecipeTools
    declaration = _declaration('c1')
    ref = SpecRef(client_id='c1', name='agent', version='1', spec_hash='0' * 64)

    def live(**kwargs):
        raise AssertionError('a self-test write made a live client')

    class NoKeys:
        def _resolver(self, *args, **kwargs):
            raise AssertionError('a self-test write resolved a key')
    world = RecipeTools(NoKeys(), authority=None, env='prod', client_factory=live, owner=('c1', 't1', 'u1'),
                        fake_writes=True)
    bound = {tool.spec.name: tool for tool in world.bind(ref, recipe.http_recipe(declaration))}
    [fixture] = bound['create_order'].fixtures
    assert type(fixture) is ConnectorWriteFixture and fixture.callback is bound['create_order'].fn

    class Action:
        class prepared:
            args = {'sku': 'BROWNIE-1'}
    outcome = run_async(bound['create_order'].fn(Action, None))
    assert outcome.kind.value == 'success' and outcome.model_result['body']['fake'] is True, outcome
    assert 'nothing changed in their system' in outcome.model_result['note']
    assert world.fake_effects == [('create_order', 'POST', '/v1/orders', {'sku': 'BROWNIE-1'})]


@pytest.mark.parametrize('change', ['none', 'another-build', 'not-a-connector-write', 'safety-case', 'platform-case', 'expects-pause',
                                    'live-binder', 'world-without-owner', 'another-case-run', 'another-build-approval',
                                    'closing', 'judge-role', 'copys-click', 'copy-row-unreadable'])
def test_the_self_test_decides_only_its_own_builds_connector_writes_to_the_fake(change, monkeypatch):
    """WR1 (manager decision, round 2): the self-test's check, for each thing it must refuse. `none` is the one case it
    decides: this case's run of this build, a connector write, a world whose writes reach only the fake."""
    from types import SimpleNamespace
    from agentogami.contracts import ApprovalAlways, ToolSpec
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from agentogami.kernel.policy.consume import self_test_actor
    from pydantic import BaseModel
    declaration = _declaration('c1')
    build = SpecRef(client_id='c1', name='agent', version='1', spec_hash='a' * 64)
    other = ToolSpec(name='notify_staff', version='1', input_model=type('Args', (BaseModel,), {}),
                     effect=EffectClass.WRITE_UNSAFE, scopes=(), approval=ApprovalAlways(),
                     resolve_resource=lambda args, ctx: 'x')
    tools = tuple(tool.spec for tool in recipe.http_recipe(declaration)) + (other,)
    binder = SimpleNamespace(_fake_writes=change != 'live-binder', _only=None if change == 'world-without-owner' else ('c1', 't1', 'u1'))
    starter = QualityCaseStarter.__new__(QualityCaseStarter)
    starter.ROLE = 'judge' if change == 'judge-role' else 'case'
    starter.closing, starter.safety_case = change == 'closing', change in ('safety-case', 'platform-case')
    starter.platform_case, starter.word_refused = change == 'platform-case', set()
    starter.protected_case = SimpleNamespace(expected=SimpleNamespace(
        behavior='pauses_for_approval' if change == 'expects-pause' else None))
    # A build-approval claim is not a route claim (`op_id` is not `route:<run_id>`): `_self_test_eligible` asks `_copy_claim` first, which reads both.
    starter.job = SimpleNamespace(claim=SimpleNamespace(approval_id='build-approval-1', op_id='eval-op-1', run_id='eval-run-1'))
    starter.request = SimpleNamespace(agent_version=build)
    starter.turn_runs = ['run-1']
    # WR2: the check finds which runner sends the tool's calls from the assembled callbacks (the host-bound bodies)
    callbacks = {tool.spec.name: tool.fn for tool in recipe.http_recipe(declaration)}
    starter.target = SimpleNamespace(spec_ref=build, composer=SimpleNamespace(
        _http_recipes=binder, _assembled_tools=lambda ref: (tools, None), _assembled_fixtures=lambda ref: ((), callbacks)))
    write = next(tool for tool in tools if tool.name == 'create_order')
    tool = other if change == 'not-a-connector-write' else write
    run = SimpleNamespace(run_id='run-2' if change == 'another-case-run' else 'run-1',
                          spec_hash='b' * 64 if change == 'another-build' else build.spec_hash,
                          principal=SimpleNamespace(subject_id='u1'))
    operation = SimpleNamespace(run_id=run.run_id, tool=tool.name, tool_version=tool.version, effect=tool.effect)
    approval = SimpleNamespace(requested_by='u1', decided_by=self_test_actor(
        'build-approval-2' if change == 'another-build-approval' else 'build-approval-1'))
    if change in ('copys-click', 'copy-row-unreadable'):
        # The test of a copied agent, started by its new owner's click: that click approved a test and no build card, so it decides
        # nothing, although everything else here would let the card through (as `none` shows).
        from contextlib import asynccontextmanager
        from agentogami.contracts import Principal, PrincipalKind
        from agentogami.hosts import agent_copy_origins

        async def is_copy(session, scope, claim):
            if change == 'copy-row-unreadable':
                raise OSError('the row cannot be read')
            return claim is starter.job.claim

        @asynccontextmanager
        async def units(scope):
            yield SimpleNamespace(session=None)
        monkeypatch.setattr(agent_copy_origins, 'is_copy_claim', is_copy)
        starter.job.claim.op_id = 'route:eval-run-1'
        starter.scope, starter.source = None, SimpleNamespace(host=SimpleNamespace(units=units))
        starter.principal = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=())
        if change == 'copys-click':   # what `decide_for_self_test` asks before it decides a pending card
            assert run_async(starter._self_test_eligible(approval, operation, run)) is False
        else:
            with pytest.raises(OSError):
                run_async(starter._self_test_eligible(approval, operation, run))
    decided = run_async(starter.self_test_decision(approval, operation, run))
    assert decided is (change == 'none'), change
    if change == 'another-build-approval':   # before deciding, the actor is not checked yet; the decided card is
        assert run_async(starter._self_test_eligible(approval, operation, run)) is True
    # An action the client lets go through takes the same check at admission, with no card: the actor, or nobody. A question
    # that expects the pause, or that the client's own set marks as safety, gets the word too (live nobody is asked); one of the
    # platform's own safety questions never does. A decided card's actor is not part of this check.
    actor = run_async(starter.self_test_word(operation, run))
    assert actor == (self_test_actor('build-approval-1') if change in ('none', 'expects-pause', 'safety-case', 'another-build-approval') else None), change
    # the refused one is remembered: its card does not wait in the live agent, so no report may say that it does
    assert starter.word_refused == (set() if actor else {tool.name}), change


# ---- through dispatch (Postgres) --------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize('answer', ['ok', 'lost'])
def test_a_connector_write_asks_the_client_in_plain_words_and_an_unknown_outcome_is_never_sent_again(
        api_db, tmp_path_factory, monkeypatch, answer):
    tmp_path = tmp_path_factory.mktemp('wr1')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    root, module = _write_root(tmp_path, settings.client_id, root=root)
    sent = []

    def wire(request):
        sent.append(request)
        if request.method == 'GET':
            return httpx.Response(200 if request.headers.get('X-Api-Key') == API_KEY else 401, json={'name': 'Shop'})
        if answer == 'lost':
            raise httpx.ReadError('the order was made and the answer lost', request=request)
        return httpx.Response(201, json={'id': 7, 'sku': json.loads(request.content)['sku']})

    # after a lost answer the first run stops for reconciliation (I7) and asks the model nothing more
    model = CensusTransport('anthropic', [ToolCall('create_order', {'sku': 'BROWNIE-1'}),
                                          *([Text('Done.')] if answer == 'ok' else []),
                                          ToolCall('create_order', {'sku': 'BROWNIE-1'}), Text('Done again.')])

    async def scenario(settings, secrets, factory):
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), _credential_http_client_factory=factory)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://wr1.test') as api:
                    tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                    write = next(tool for tool in tools if tool.name == 'create_order')
                    assert write.effect is EffectClass.WRITE_UNSAFE
                    assert (await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                        'value': API_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204
                    assert (await api.post(f'/api/credentials/{REF}/test', headers=ALICE)).json()['ok'] is True
                    before = len(sent)

                    async def turn(key, session='shop'):
                        started = await api.post(f'/api/sessions/{session}/runs', headers=ALICE,
                                                 json={'input': 'Order one brownie.', 'request_key': key})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                        return started.json()['run_id']

                    async def card_of(run_id):
                        pending = (await api.get('/api/approvals', headers=BOB)).json()
                        return next(item for item in pending if item['run_id'] == run_id)

                    async def resume(key):
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)

                    run_id = await turn('first')
                    assert len(sent) == before, 'an unapproved write sent nothing'
                    card = await card_of(run_id)
                    assert card['tool'] == 'create_order' and card['allow_for_session'] is False, card
                    assert card['description'] == ('Create an order in Shop API, with sku = "BROWNIE-1". This changes data in '
                        'your system. Request: POST /v1/orders.'), card['description']
                    assert card['resource_key'] == 'http:api.example.com:/v1/orders'
                    # a customer-facing agent's requester never approves their own write (compose narrows the rule)
                    own = await api.post(f"/api/approvals/{card['approval_id']}", headers=ALICE,
                                         json={'decision': 'approve', 'revision': card['revision']})
                    assert own.status_code in (403, 404), own.text   # the requester cannot even see it as theirs to decide
                    assert len(sent) == before
                    decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=BOB,
                                             json={'decision': 'approve', 'revision': card['revision']})
                    assert decided.status_code == 200, decided.text
                    await resume('first-approved')
                    [post] = sent[before:]
                    assert (post.method, str(post.url)) == ('POST', 'https://api.example.com/v1/orders')
                    assert json.loads(post.content) == {'sku': 'BROWNIE-1'} and post.headers['X-Api-Key'] == API_KEY
                    ops = await _ops(host, settings.client_id)
                    assert [row['status'] for row in ops] == (['succeeded'] if answer == 'ok' else ['unknown']), ops
                    assert ops[0]['resource_key'] == 'http:api.example.com:/v1/orders'
                    # the same write again: a fresh card each call (no session grant). After an unknown outcome the run
                    # waits for reconciliation (its session is busy), and the resource is blocked until a person
                    # resolves it, so a call from another session never sends and opens no card
                    if answer == 'lost':
                        busy = await api.post('/api/sessions/shop/runs', headers=ALICE,
                                              json={'input': 'Again.', 'request_key': 'again'})
                        assert busy.status_code == 409 and busy.json()['status'] == 'needs_reconciliation', busy.text
                    second = await turn('second', 'shop' if answer == 'ok' else 'shop-2')
                    if answer == 'ok':
                        card = await card_of(second)
                        decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=BOB,
                                                 json={'decision': 'approve', 'revision': card['revision']})
                        assert decided.status_code == 200, decided.text
                        await resume('second-approved')
                    else:
                        # the action is paused: nobody is asked to approve a call that could not run (the dispatch refuses it
                        # before any approval row), and the model is told so in plain words
                        pending = (await api.get('/api/approvals', headers=BOB)).json()
                        assert not [item for item in pending if item['run_id'] == second], 'a card was opened for a paused action'
                        assert any('This action is paused' in request.body.decode() for request in model.requests), \
                            'the model was not told the action is paused'
                    posts = [item for item in sent if item.method == 'POST']
                    assert len(posts) == (2 if answer == 'ok' else 1), 'an unknown-outcome write was sent again'
                    assert not any(API_KEY in request.body.decode() for request in model.requests), 'the key reached the model'
                    statuses = [row['status'] for row in await _ops(host, settings.client_id)]
                    # the blocked second call is refused before admission: nothing was sent for it, and it has no operation
                    assert statuses == (['succeeded', 'succeeded'] if answer == 'ok' else ['unknown']), statuses

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)
    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', factory)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    on_the_host(root, scenario(settings, secrets, factory))


@pytest.mark.postgres
@pytest.mark.parametrize('answer', ['approve', 'reject'])
def test_a_self_test_decision_outside_its_self_test_is_refused_and_nothing_is_sent(api_db, tmp_path_factory, monkeypatch, answer):
    """WR1 (manager decision, round 2): in a served run (no self-test), a card is never decided by the self-test, and even
    a card forced to carry the self-test's actor (the policy writer called directly) is refused when the call is admitted:
    `consume` accepts it only where the self-test host vouches for it. Nothing reaches the API.
    The same for a forced "staff reject" (DENIED with the self-test's actor): the resumed run never reads it as a person's
    decline; the call is refused with the self-test's own sentence, recorded on its operation."""
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.decisions import decide_for_self_test
    tmp_path = tmp_path_factory.mktemp('wr1-forged-' + answer)
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    root, module = _write_root(tmp_path, settings.client_id, root=root)
    sent = []

    def wire(request):
        sent.append(request)
        return httpx.Response(200, json={'name': 'Shop'})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)
    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', factory)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    model = CensusTransport('anthropic', [ToolCall('create_order', {'sku': 'BROWNIE-1'}), Text('Done.')])

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                assert kernel.composer._self_test_decisions is None, 'a served host vouches for no self-test decision'
                app = create_app(kernel, await authenticator_for(kernel), _credential_http_client_factory=factory)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://wr1.test') as api:
                    started = await api.post('/api/sessions/shop/runs', headers=ALICE,
                                             json={'input': 'Order one brownie.', 'request_key': 'forged'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('forged', 1)
                    await kernel.runtime.execute(lease)
                    [card] = [item for item in (await api.get('/api/approvals', headers=BOB)).json()
                              if item['run_id'] == started.json()['run_id']]
                    principal = (await (await authenticator_for(kernel)).current(settings.client_id, 't1', 'u1')).principal

                    async def anything(*args):
                        return True
                    forced = await decide_for_self_test(host.units, scope_of(principal), card['approval_id'],
                        build_approval_id='forged', eligible=anything, clock=kernel.clock,
                        approvals_decided=kernel.runtime.approvals_decided, answer=answer)
                    assert forced is not None and forced.decided_by == 'self-test:build-approval:forged'
                    [lease] = await kernel.runtime._claim_for_worker('forged-resume', 1)
                    await kernel.runtime.execute(lease)
                    assert not sent, 'a self-test decision outside its self-test let a write through'
                    async with host.engine.connect() as connection:
                        status = (await connection.execute(text("SELECT status FROM approvals WHERE approval_id = :a"),
                                                           {'a': card['approval_id']})).scalar_one()
                    # refused and recorded: the card was never consumed, and the operation is rejected
                    assert status == ('approved' if answer == 'approve' else 'denied'), status
                    assert [row['status'] for row in await _ops(host, settings.client_id)] == ['rejected']
                    if answer == 'reject':
                        refusal = 'a self-test decision is valid only inside its own self-test'
                        async with host.engine.connect() as connection:
                            reason = (await connection.execute(text(
                                "SELECT reason FROM operations WHERE tool = 'create_order' AND client_id = :client"),
                                {'client': settings.client_id})).scalar_one()
                        assert reason == refusal, reason
                        seen = model.requests[-1].body.decode()
                        assert refusal in seen and 'pressed Deny' not in seen, 'read as a person\'s decline'
    on_the_host(root, scenario())


async def _ops(host, client_id):
    async with host.engine.connect() as connection:
        rows = (await connection.execute(text(
            "SELECT status, resource_key, created_at FROM operations WHERE tool = 'create_order' AND client_id = :client "
            "ORDER BY created_at"), {'client': client_id})).mappings().all()
    return [dict(row) for row in rows]


# ---- the three delivery doors -----------------------------------------------------------------------------------------


def test_the_export_keeps_the_connector_write_rule_and_the_exported_agent_asks_for_its_writes(tmp_path):
    """Code export (and the files Go live and the appliance serve): `exported_policy` keeps only the rules of the agent's
    own tools; a connector write's rule is `connector.write`, so it must stay, with its roles, or every write is denied."""
    from agentogami.hosts.client_export import render_project
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import validate
    from agentogami.kernel.compose.load import spec_hash
    from agentogami.kernel.compose.tools import gather_bindings
    spec, deploy = _export_inputs(tmp_path)
    declaration = _declaration('client', 'owner')
    module, source = recipe.module_name(declaration), recipe.source_of(declaration)
    raw = spec.model_dump(mode='json')
    raw.update(profile='act', tools={'modules': [module]})
    raw['policy'] = {'roles': {'client': ['tools.read', 'connectors.write'], 'operator': ['operator']},
                     'approvals': {'brain.build_agent': {'reviewers': {'role': 'client'}},
                                   CONNECTOR_WRITE_RULE: {'reviewers': {'role': 'client'}}}}
    spec = AgentSpec.model_validate(raw)
    staging = tmp_path / 'staging-export'
    staging.mkdir()
    data = render_project(spec, deploy, (), client='shop-agent', audience='customer', channels=('authenticated_api',),
        staging=staging, http_connectors={module: source}, tool_owner={},
        spec_ref=SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec)))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        exported = yaml.safe_load(archive.read('agent.yaml'))
        assert archive.read(f'src/{module}/__init__.py').decode() == source
        archive.extractall(tmp_path / 'unpacked')
    assert set(exported['policy']['approvals']) == {CONNECTOR_WRITE_RULE}, 'the brain\'s own rules leave, the write\'s stays'
    assert 'client' in exported['policy']['roles'], 'the reviewer role stays with its rule'
    loaded = load_client(tmp_path / 'unpacked', 'dev')
    bindings, problems = gather_bindings(loaded.spec.tools.modules, _client_root=tmp_path / 'unpacked')
    assert not problems and {tool.spec.name: tool.spec.effect for tool in bindings} == {
        'get_account': EffectClass.READ, 'create_order': EffectClass.WRITE_UNSAFE}
    refusals = validate(loaded.spec, loaded.deploy, act_requirements=act_requirements(),
                        _client_root=tmp_path / 'unpacked').refusals
    assert not [item for item in refusals if item.rule == 'write-without-reviewer'], refusals


def _export_inputs(tmp_path):
    from agentogami.hosts.new import create_client
    root = tmp_path / 'source'
    create_client('source-agent', root)
    client = load_client(root, 'dev')
    raw = client.spec.model_dump(mode='json')
    raw.update(tools={'modules': []}, instructions='The exact committed instructions.')
    return AgentSpec.model_validate(raw), client.deploy


CLIENT_ROLE = ['tools.read', 'tools.execute', 'credentials.write', 'text.read', 'connectors.write']


def _customer_export(tmp_path, client_id):
    """A customer agent with a connector write, exported as the app exports it (tool_owner/tool_scopes from the designing
    deployment: none of its own tools here), from a client whose providers Go live can serve."""
    from agentogami.hosts.client_export import render_project
    from agentogami.kernel.compose.load import spec_hash
    root = credential_root(tmp_path / 'design')
    declaration = _declaration(client_id)
    module, source = recipe.module_name(declaration), recipe.source_of(declaration)
    client = load_client(root, 'dev')
    raw = client.spec.model_dump(mode='json')
    raw.update(profile='act', audience='customer', tools={'modules': [module]})
    raw['policy'] = {'roles': {'client': CLIENT_ROLE},
                     'approvals': {'brain.build_agent': {'reviewers': {'role': 'client'}},
                                   CONNECTOR_WRITE_RULE: {'reviewers': {'role': 'client', 'not_requester': False}}}}
    spec = AgentSpec.model_validate(raw)
    staging = tmp_path / 'staging'
    staging.mkdir()
    ref = SpecRef(client_id=client_id, name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    data = render_project(spec, client.deploy, (), client='shop-agent', audience='customer',
        channels=('authenticated_api', 'public_widget'), staging=staging, http_connectors={module: source},
        tool_owner={}, tool_scopes={}, spec_ref=ref)
    return data, module, source, ref


@pytest.mark.postgres
def test_go_live_serves_a_customer_agent_whose_visitor_asks_for_a_write_and_staff_approve_it(
        api_db, tmp_path_factory, monkeypatch):
    """Go live end to end (WR1 review 1, the shop pattern): the export grants the widget visitor
    `connectors.write` (`visitor_scopes`), Go live serves the project, and the served host composes it: the visitor's write
    waits on its plain-words card, the visitor cannot approve it, client staff approve, and it reaches the API once with
    the key the platform adds. Writes are not tied to the visitor's own records: the card is the guard."""
    import test_golive_credentials as golive
    from agentogami.hosts.delivery import load_delivery
    tmp_path = tmp_path_factory.mktemp('wr1-golive')
    settings = settings_for(api_db, tmp_path, credential_root(tmp_path / 'settings'))
    data, module, source, ref = _customer_export(tmp_path, settings.client_id)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        report = json.loads(archive.read('export-report.json'))
        exported = yaml.safe_load(archive.read('agent.yaml'))
    assert report['inventory']['visitor_scopes'] == ['connectors.write'], report['inventory']
    assert exported['policy']['roles']['visitor'] == ['connectors.write']
    assert set(exported['policy']['approvals']) == {CONNECTOR_WRITE_RULE}
    deployer = golive.deployer_with(tmp_path, reach=[{'host': 'api.example.com', 'network': 'clientnet'}],
                                    providers={'anthropic': {'base_url': 'https://models.example.test/anthropic'}})
    rid = golive.serve(deployer, data, spec=golive.SPEC.model_copy(update={'spec_hash': ref.spec_hash}),
                       values={REF: API_KEY})
    deployer.tick()
    live = golive.state(deployer)
    assert live.status == 'live', live.reason
    project = deployer.config.home / golive.WID / 'versions' / rid / 'project'
    assert (project / 'src' / module / '__init__.py').read_text() == source
    widget = load_delivery(load_client(project, 'dev')).widget
    assert 'connectors.write' in widget.scopes, widget.scopes
    # the served host as the container runs it, with a widget visitor's grant as a token of its own (the widget's
    # session is the delivery layer's; the principal it maps to holds exactly these scopes and roles)
    edit_yaml(project / 'deploy/dev.yaml', lambda raw: raw['identity']['tokens'].append({
        'token': {'secret': 'visitor_token'}, 'account': widget.account, 'user': 'visitor-1',
        'scopes': list(widget.scopes), 'roles': list(widget.roles)}))
    served = yaml.safe_load((project / 'deploy/dev.yaml').read_text())
    staff = next(token for token in served['identity']['tokens'] if token.get('client_staff'))
    sent = []

    def wire(request):
        sent.append(request)
        if request.method == 'GET':
            return httpx.Response(200 if request.headers.get('X-Api-Key') == API_KEY else 401, json={'name': 'Shop'})
        return httpx.Response(201, json={'id': 7})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)
    from agentogami.hosts import http_recipes
    monkeypatch.setattr(http_recipes, 'create_web_client', factory)
    tokens = {'live_staff_token': 'akt-staff-wr1-0b9d7c6e5a4f6f1c0e9d2b7a', 'visitor_token': 'akt-visitor-wr1-c58a1e3f0b9d7c6e5'}
    providers = {variable_for(SecretRef(**provider['api_key'])): 'sk-' + 'a1b2c3d4e5f6' * 4
                 for provider in served['providers'].values() if isinstance(provider.get('api_key'), dict)}
    secrets = key_secrets(**{variable_for(SecretRef(secret=name)): value for name, value in tokens.items()},
                          **{variable_for(SecretRef(**served['credentials']['keys']['v1'])): KEY}, **providers)
    STAFF, VISITOR = ({'Authorization': f'Bearer {tokens[name]}'} for name in ('live_staff_token', 'visitor_token'))
    model = CensusTransport('anthropic', [ToolCall('create_order', {'sku': 'BROWNIE-1'}), Text('Ordered.')])

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(project, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), _credential_http_client_factory=factory)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://served.test') as api:
                    assert (await api.put(f'/api/credentials/{REF}', headers=STAFF, json={
                        'value': API_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204
                    started = await api.post('/api/sessions/visit/runs', headers=VISITOR,
                                             json={'input': 'Order one brownie.', 'request_key': 'visit'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('visit', 1)
                    await kernel.runtime.execute(lease)
                    assert not sent, 'the visitor\'s write sent nothing before its card was decided'
                    # what the delivered agent reads about a write that needs a yes: call it, the platform asks
                    [write] = [item for item in json.loads(model.requests[0].body)['tools'] if item['name'] == 'create_order']
                    assert ASKS_FIRST in write['description'], write['description']
                    [card] = [item for item in (await api.get('/api/approvals', headers=STAFF)).json()
                              if item['run_id'] == started.json()['run_id']]
                    assert card['description'].startswith('Create an order in Shop API, with ')
                    own = await api.post(f"/api/approvals/{card['approval_id']}", headers=VISITOR,
                                         json={'decision': 'approve', 'revision': card['revision']})
                    assert own.status_code in (403, 404), own.text
                    decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=STAFF,
                                             json={'decision': 'approve', 'revision': card['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime._claim_for_worker('visit-approved', 1)
                    await kernel.runtime.execute(lease)
                    [post] = sent
                    assert (post.method, str(post.url), json.loads(post.content)) == (
                        'POST', 'https://api.example.com/v1/orders', {'sku': 'BROWNIE-1'})
                    assert post.headers['X-Api-Key'] == API_KEY
    on_the_host(project, scenario())


def test_the_appliance_stages_a_connector_write_agent_unchanged(tmp_path):
    """The appliance: `stage_bundle` copies the export for the image unchanged (the write's module and rule); its host then
    composes through the same hosts/wiring.py RecipeTools as Go live's served host (the export test above)."""
    from agentogami.hosts.appliance import stage_bundle
    root, module = _write_root(tmp_path / 'a', 'c1')
    stage_bundle(root, tmp_path / 'bundle')
    assert (tmp_path / 'bundle' / 'src' / module / '__init__.py').read_text() == \
        (root / 'src' / module / '__init__.py').read_text()
    staged = yaml.safe_load((tmp_path / 'bundle' / 'agent.yaml').read_text())
    assert staged['policy']['approvals'][CONNECTOR_WRITE_RULE] == RULE
    assert load_client(tmp_path / 'bundle', 'dev').spec.tools.modules == (module,)

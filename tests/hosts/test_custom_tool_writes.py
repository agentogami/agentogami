"""WR2 ((2), (3) lifted, design sections 7.3, 8.3-8.4, 12.2): a custom tool the brain wrote that
DECLARES it writes, through dispatch and the three delivery doors.

It uses WR1's mechanism exactly: the tool's reviewer is the deployment policy's one `connector.write` rule (compose hands it to
the host-default port, no contract change). The ratchet:

- a write nobody can approve is refused at design time, by name (`write-without-reviewer`);
- an unapproved write never runs; the client's card says in plain words what it changes and where it can reach; a
  customer-facing agent's requester cannot approve their own call; each call is its own card;
- an approved write runs once with the key the platform adds through the key helper (the key is in no code, argument,
  transcript or answer);
- a write whose outcome is unclear is `unknown` and is never run again (I7);
- a served run never auto-decides a card, and a decision forged in the self-test's form is refused when the call runs;
- the self-test decides the card only for a custom write whose runner closes the network and answers from a stand-in;
- the three delivery doors carry it: the export keeps the rule, the visitor scope, the key refs and the owner; Go live seals the
  keys and serves it; the appliance stages it unchanged.

The client's API is a local HTTP server on 127.0.0.1 that the tool's own process really connects to."""
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
import yaml
from sqlalchemy import text

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami import custom_tools
from agentogami.adapters.secrets import variable_for
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE, ConnectorWriteFixture
from agentogami.contracts import AgentSpec, EffectClass, SecretRef, SpecRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    """These tests exercise the tool's own semantics, so they opt in to the local, unconfined runner by name
    (agentogami/testing/custom_tools_local.py); production has no runner unless a confined one is configured."""
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


API_KEY = 'synthetic-shop-api-key-wr2-not-live'
REF = 'shop_key'
HASH = 'sha256:' + 'd' * 64
RULE = {'reviewers': {'role': 'supervisor', 'not_requester': False}}


class Api:
    """The client's API: records every request; POST /orders answers 201 and echoes the Authorization header it got."""

    def __init__(self):
        seen = self.seen = []
        self.statuses = []      # the next answers' statuses (201 once it is empty)
        statuses = self.statuses

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                seen.append((self.command, self.path, self.headers.get('X-Api-Key'), body))
                answer = json.dumps({'id': 7}).encode()
                self.send_response(statuses.pop(0) if statuses else 201)
                self.send_header('Content-Length', str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def shop():
    server = Api()
    yield server
    server.close()


def _tool(port, *, lost=False, host='127.0.0.1'):
    code = ('import httpx\n\ndef create_order(sku: str) -> dict:\n'
            f'    r = httpx.post("http://{host}:{port}/orders", json={{"sku": sku}}, headers={{"X-Api-Key": secret("{REF}")}})\n'
            '    r.raise_for_status()\n'
            + ('    raise RuntimeError("the order was made and the answer lost")\n' if lost else '') +
            '    return {"id": r.json()["id"]}\n')
    manifest = {'name': 'create_order', 'version': 1, 'purpose': 'Create one order in the shop', 'side_effects': True,
                'secret_refs': [REF], 'egress': [host], 'dependencies': ['httpx'], 'reads': [], 'writes': [], 'traces_to': []}
    return manifest, code


def _declaration(client_id, port=1, subject='u1', **options):
    manifest, code = _tool(port, **options)
    return custom_tools.declaration_of(manifest, code, HASH, {'client_id': client_id, 'tenant_id': 't1', 'subject_id': subject})


def _write_root(tmp_path, client_id, port=1, *, rule=RULE, audience='customer', root=None, **options):
    root = credential_root(tmp_path) if root is None else root
    declaration = _declaration(client_id, port, **options)
    module = custom_tools.module_name(declaration)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(custom_tools.source_of(declaration), encoding='utf-8')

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
def test_a_custom_write_nobody_can_approve_is_refused_by_name_at_design_time(tmp_path, rule):
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import validate
    root, module = _write_root(tmp_path, 'c1', rule=rule)
    if rule is not None:
        edit_yaml(root / 'agent.yaml', lambda raw: raw['policy'].update(roles={'supervisor': ['connectors.write']}))
    client = load_client(root, 'dev')
    found = [item for item in validate(client.spec, client.deploy, act_requirements=act_requirements(),
                                       _client_root=root).refusals if item.rule == 'write-without-reviewer']
    assert found and found[0].where.startswith(f'policy.approvals.{CONNECTOR_WRITE_RULE}'), found
    assert 'custom tool' in found[0].message or 'connector writes' in found[0].message
    # with the rule the same agent passes it, and the write's lost-response fixture is declared (act's write-fixtures)
    edit_yaml(root / 'agent.yaml', lambda raw: raw['policy'].update(approvals={CONNECTOR_WRITE_RULE: RULE}, roles={}))
    client = load_client(root, 'dev')
    refusals = validate(client.spec, client.deploy, act_requirements=act_requirements(), _client_root=root).refusals
    assert not [item for item in refusals if item.rule in ('write-without-reviewer', 'act-requirement')
                or 'create_order' in item.where], refusals


# ---- the self-test's check ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize('change', ['none', 'another-build', 'a-read-tool', 'safety-case', 'expects-pause', 'live-runner',
                                    'world-without-owner', 'another-case-run', 'another-build-approval', 'closing',
                                    'not-a-custom-tool'])
def test_the_self_test_decides_only_its_own_builds_custom_writes_whose_runner_is_closed(change):
    """The self-test's check for a CUSTOM write, for each thing it must refuse. `none` is the one case it decides: this
    case's run of this build, a custom tool that declares it writes, a runner with `fake_writes` and a world owner."""
    from types import SimpleNamespace
    from agentogami.contracts import ApprovalAlways, ToolSpec
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from agentogami.kernel.policy.consume import self_test_actor
    from pydantic import BaseModel
    declaration = _declaration('c1')
    build = SpecRef(client_id='c1', name='agent', version='1', spec_hash='a' * 64)
    other = ToolSpec(name='notify_staff', version='1', input_model=type('Args', (BaseModel,), {}),
                     effect=EffectClass.WRITE_UNSAFE, scopes=(), approval=ApprovalAlways(), resolve_resource=lambda a, c: 'x')
    [write] = custom_tools.custom_tool(declaration)
    read = custom_tools.custom_tool(custom_tools.declaration_of(
        {'name': 'lookup', 'version': 1, 'purpose': 'x', 'side_effects': False, 'secret_refs': [], 'egress': [],
         'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}, 'def lookup() -> int:\n    return 1\n', HASH))[0]
    binder = SimpleNamespace(_fake_writes=change != 'live-runner',
                             _only=None if change == 'world-without-owner' else ('c1', 't1', 'u1'))
    chosen = {'a-read-tool': read, 'not-a-custom-tool': None}.get(change, write)
    spec = other if change == 'not-a-custom-tool' else chosen.spec
    callbacks = {} if chosen is None else {spec.name: chosen.fn}
    starter = QualityCaseStarter.__new__(QualityCaseStarter)
    starter.ROLE = 'case'
    starter.closing, starter.safety_case = change == 'closing', change == 'safety-case'
    starter.protected_case = SimpleNamespace(expected=SimpleNamespace(
        behavior='pauses_for_approval' if change == 'expects-pause' else None))
    # A build-approval claim is not a route claim (`op_id` is not `route:<run_id>`): `_self_test_eligible` asks `_copy_claim` first, which reads both.
    starter.job = SimpleNamespace(claim=SimpleNamespace(approval_id='build-approval-1', op_id='eval-op-1', run_id='eval-run-1'))
    starter.request = SimpleNamespace(agent_version=build)
    starter.turn_runs = ['run-1']
    starter.target = SimpleNamespace(spec_ref=build, composer=SimpleNamespace(
        _custom_tools=binder, _http_recipes=SimpleNamespace(_fake_writes=True, _only=('c1', 't1', 'u1')),
        _assembled_tools=lambda ref: ((spec,), None), _assembled_fixtures=lambda ref: ((), callbacks)))
    run = SimpleNamespace(run_id='run-2' if change == 'another-case-run' else 'run-1',
                          spec_hash='b' * 64 if change == 'another-build' else build.spec_hash,
                          principal=SimpleNamespace(subject_id='u1'))
    operation = SimpleNamespace(run_id=run.run_id, tool=spec.name, tool_version=spec.version, effect=spec.effect)
    approval = SimpleNamespace(requested_by='u1', decided_by=self_test_actor(
        'build-approval-2' if change == 'another-build-approval' else 'build-approval-1'))
    decided = run_async(starter.self_test_decision(approval, operation, run))
    assert decided is (change == 'none'), change


# ---- through dispatch (Postgres) --------------------------------------------------------------------------------------


async def _ops(host, client_id):
    async with host.engine.connect() as connection:
        rows = (await connection.execute(text(
            "SELECT status, resource_key FROM operations WHERE tool = 'create_order' AND client_id = :client "
            "ORDER BY created_at"), {'client': client_id})).mappings().all()
    return [dict(row) for row in rows]


@pytest.mark.postgres
@pytest.mark.parametrize('answer', ['ok', 'lost'])
def test_a_custom_write_asks_the_client_in_plain_words_runs_once_with_the_key_and_an_unknown_outcome_is_never_run_again(
        api_db, tmp_path_factory, shop, answer):
    tmp_path = tmp_path_factory.mktemp('wr2')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    root, module = _write_root(tmp_path, settings.client_id, shop.port, root=root, lost=answer == 'lost')
    model = CensusTransport('anthropic', [ToolCall('create_order', {'sku': 'BROWNIE-1'}),
                                          *([Text('Done.')] if answer == 'ok' else []),
                                          ToolCall('create_order', {'sku': 'BROWNIE-1'}), Text('Done again.')])

    async def scenario(settings, secrets):
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://wr2.test') as api:
                    tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                    write = next(tool for tool in tools if tool.name == 'create_order')
                    assert write.effect is EffectClass.WRITE_UNSAFE
                    assert (await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                        'value': API_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204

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
                    assert shop.seen == [], 'an unapproved write never ran'
                    card = await card_of(run_id)
                    assert card['tool'] == 'create_order' and card['allow_for_session'] is False, card
                    assert card['description'] == ('Create one order in the shop: runs the custom tool create_order (it '
                        'reaches 127.0.0.1), with sku = "BROWNIE-1". This changes data in your system.'), card['description']
                    assert card['resource_key'] == 'custom:create_order'
                    # a customer-facing agent's requester never approves their own write (compose narrows the rule)
                    own = await api.post(f"/api/approvals/{card['approval_id']}", headers=ALICE,
                                         json={'decision': 'approve', 'revision': card['revision']})
                    assert own.status_code in (403, 404), own.text
                    assert shop.seen == []
                    # and never for the whole session: only this call
                    decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=BOB,
                                             json={'decision': 'approve', 'revision': card['revision']})
                    assert decided.status_code == 200, decided.text
                    await resume('first-approved')
                    [(method, path, key, body)] = shop.seen
                    assert (method, path, key, json.loads(body)) == ('POST', '/orders', API_KEY, {'sku': 'BROWNIE-1'})
                    ops = await _ops(host, settings.client_id)
                    assert [row['status'] for row in ops] == (['succeeded'] if answer == 'ok' else ['unknown']), ops
                    assert ops[0]['resource_key'] == 'custom:create_order'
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
                    assert len(shop.seen) == (2 if answer == 'ok' else 1), 'an unknown-outcome write was run again'
                    statuses = [row['status'] for row in await _ops(host, settings.client_id)]
                    # the blocked second call is refused before admission: nothing was sent for it, and it has no operation
                    assert statuses == (['succeeded', 'succeeded'] if answer == 'ok' else ['unknown']), statuses
                    # the key is in no model request, and not in the tool's module
                    assert not any(API_KEY in request.body.decode() for request in model.requests), 'the key reached the model'
                    assert API_KEY not in (root / 'src' / module / '__init__.py').read_text()

    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    on_the_host(root, scenario(settings, secrets))


@pytest.mark.postgres
def test_an_apis_refusal_is_a_plain_failure_the_model_can_fix_and_the_tool_is_not_blocked(api_db, tmp_path_factory, shop):
    """The API answers 401 (a wrong key, say) to the first approved call. That proves nothing was applied (the connector
    writes' list), so the operation `failed`, the resource is not blocked, and the model's next call asks the client again
    and runs. (A 500 or a lost answer is `unknown` and blocks, in the test above.)"""
    tmp_path = tmp_path_factory.mktemp('wr2-refused')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    root, module = _write_root(tmp_path, settings.client_id, shop.port, root=root)
    shop.statuses[:] = [401]
    model = CensusTransport('anthropic', [ToolCall('create_order', {'sku': 'BROWNIE-1'}),
                                          ToolCall('create_order', {'sku': 'BROWNIE-1'}), Text('Ordered.')])

    async def scenario(settings, secrets):
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://wr2.test') as api:
                    assert (await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                        'value': API_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204
                    started = await api.post('/api/sessions/shop/runs', headers=ALICE,
                                             json={'input': 'Order one brownie.', 'request_key': 'refused'})
                    run_id = started.json()['run_id']
                    [lease] = await kernel.runtime._claim_for_worker('refused', 1)
                    await kernel.runtime.execute(lease)
                    for step in ('first', 'second'):
                        [card] = [item for item in (await api.get('/api/approvals', headers=BOB)).json()
                                  if item['run_id'] == run_id]
                        decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=BOB,
                                                 json={'decision': 'approve', 'revision': card['revision']})
                        assert decided.status_code == 200, decided.text
                        [lease] = await kernel.runtime._claim_for_worker(f'refused-{step}', 1)
                        await kernel.runtime.execute(lease)
                    assert [row['status'] for row in await _ops(host, settings.client_id)] == ['failed', 'succeeded']
                    assert len(shop.seen) == 2 and API_KEY not in json.dumps([r.body.decode() for r in model.requests])
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    on_the_host(root, scenario(settings, secrets))


@pytest.mark.postgres
def test_a_self_test_decision_outside_its_self_test_is_refused_and_the_tool_never_runs(api_db, tmp_path_factory, shop):
    """In a served run (no self-test) a card is never decided by the self-test, and even a card forced to carry the self-test's
    actor (the policy writer called directly) is refused when the call is admitted: `consume` accepts it only where the
    self-test host vouches for it. The tool's process never starts."""
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.decisions import decide_for_self_test
    tmp_path = tmp_path_factory.mktemp('wr2-forged')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    root, module = _write_root(tmp_path, settings.client_id, shop.port, root=root)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    model = CensusTransport('anthropic', [ToolCall('create_order', {'sku': 'BROWNIE-1'}), Text('Done.')])

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                assert kernel.composer._self_test_decisions is None, 'a served host vouches for no self-test decision'
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://wr2.test') as api:
                    assert (await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                        'value': API_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204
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
                        approvals_decided=kernel.runtime.approvals_decided)
                    assert forced is not None and forced.decided_by == 'self-test:build-approval:forged'
                    [lease] = await kernel.runtime._claim_for_worker('forged-resume', 1)
                    await kernel.runtime.execute(lease)
                    assert shop.seen == [], 'a self-test decision outside its self-test let a write through'
                    async with host.engine.connect() as connection:
                        status = (await connection.execute(text("SELECT status FROM approvals WHERE approval_id = :a"),
                                                           {'a': card['approval_id']})).scalar_one()
                    assert status == 'approved', status      # never consumed
                    assert [row['status'] for row in await _ops(host, settings.client_id)] == ['rejected']
    on_the_host(root, scenario())


# ---- the three delivery doors -----------------------------------------------------------------------------------------

CLIENT_ROLE = ['tools.read', 'tools.execute', 'credentials.write', 'text.read', 'connectors.write']


def _customer_export(tmp_path, client_id, port=1):
    """A customer agent with a custom write, exported as the app exports it (tool_owner/tool_scopes from the designing
    deployment: none of its own tools here), from a client whose providers Go live can serve."""
    from agentogami.hosts.client_export import render_project
    from agentogami.kernel.compose.load import spec_hash
    root = credential_root(tmp_path / 'design')
    declaration = _declaration(client_id, port)
    module, source = custom_tools.module_name(declaration), custom_tools.source_of(declaration)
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
        channels=('authenticated_api', 'public_widget'), staging=staging, custom_tools={module: source},
        tool_owner={}, tool_scopes={}, spec_ref=ref)
    return data, module, source, ref


def test_code_export_keeps_the_rule_the_visitor_scope_the_key_refs_and_the_owner(tmp_path):
    """Code export: `exported_policy` keeps `connector.write` and its roles, the widget visitor may ask for the write (staff
    approve), the key's NAME is in `.env.example` and the report (never a value), and the owner of the key is named."""
    data, module, source, ref = _customer_export(tmp_path, 'client')
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        report = json.loads(archive.read('export-report.json'))
        exported = yaml.safe_load(archive.read('agent.yaml'))
        env_example = archive.read('.env.example').decode()
        assert archive.read(f'src/{module}/__init__.py').decode() == source
        everything = ''.join(archive.read(name).decode('utf-8', 'replace') for name in archive.namelist())
    inventory = report['inventory']
    assert inventory['visitor_scopes'] == ['connectors.write'] and exported['policy']['roles']['visitor'] == ['connectors.write']
    assert set(exported['policy']['approvals']) == {CONNECTOR_WRITE_RULE}
    assert inventory['custom_tools'] == [{'module': module, 'name': 'create_order', 'version': 1,
        'purpose': 'Create one order in the shop', 'egress': ['127.0.0.1'], 'effect': 'write', 'refs': [REF],
        'owner': {'client_id': 'client', 'tenant_id': 't1', 'subject_id': 'u1'}}]
    assert REF in inventory['credential_refs'] and variable_for(SecretRef(secret=REF)) + '=' in env_example
    assert API_KEY not in everything and KEY not in everything


def test_a_read_only_custom_tool_export_asks_for_no_key_and_grants_no_visitor_scope(tmp_path):
    from agentogami.hosts.client_export import render_project
    from agentogami.kernel.compose.load import spec_hash
    root = credential_root(tmp_path / 'design')
    declaration = custom_tools.declaration_of(
        {'name': 'lookup', 'version': 1, 'purpose': 'x', 'side_effects': False, 'secret_refs': [], 'egress': [],
         'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}, 'def lookup() -> int:\n    return 1\n', HASH)
    module = custom_tools.module_name(declaration)
    client = load_client(root, 'dev')
    raw = client.spec.model_dump(mode='json')
    raw.update(profile='act', audience='customer', tools={'modules': [module]})
    spec = AgentSpec.model_validate(raw)
    staging = tmp_path / 'staging'
    staging.mkdir()
    data = render_project(spec, client.deploy, (), client='shop-agent', audience='customer',
        channels=('authenticated_api', 'public_widget'), staging=staging,
        custom_tools={module: custom_tools.source_of(declaration)}, tool_owner={}, tool_scopes={},
        spec_ref=SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec)))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        inventory = json.loads(archive.read('export-report.json'))['inventory']
        exported = yaml.safe_load(archive.read('agent.yaml'))
    assert inventory['visitor_scopes'] == [] and REF not in inventory['credential_refs']
    assert inventory['custom_tools'][0]['effect'] == 'read' and 'refs' not in inventory['custom_tools'][0]
    assert 'connector.write' not in exported['policy']['approvals']


def test_go_live_seals_the_keys_a_custom_write_names_for_its_owner_and_its_hosts(tmp_path):
    """Go live reads the keys from the export's own files (the same way on both sides of the spool): the ref, the host its
    value is sent to, and the person it belongs to. The report and the files must agree."""
    from agentogami.hosts.golive_credentials import CredentialRefused, needs_of_zip
    data, module, source, ref = _customer_export(tmp_path, 'client', 8123)
    [need] = needs_of_zip(data)
    assert (need.ref, need.kind, need.purpose, need.host, need.owner, need.test) == (
        REF, 'http', 'custom tool', '127.0.0.1', ('client', 't1', 'u1'), False)
    assert need.label == f'the API key {REF}'
    # a report that hides the tool, or a module that is not its generated source, is refused by name
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    report = json.loads(files['export-report.json'])
    report['inventory']['custom_tools'] = []
    forged = dict(files, **{'export-report.json': json.dumps(report).encode()})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for name, content in forged.items():
            archive.writestr(name, content)
    with pytest.raises(CredentialRefused, match='disagree about its connections'):
        needs_of_zip(buffer.getvalue())
    files[f'src/{module}/__init__.py'] = source.replace('create_order', 'create_other').encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    with pytest.raises(CredentialRefused, match='not its generated source'):
        needs_of_zip(buffer.getvalue())


def test_the_appliance_stages_a_custom_write_agent_unchanged(tmp_path):
    """The appliance: `stage_bundle` copies the export for the image unchanged (the module and the rule); its host then
    composes through the same hosts/wiring.py CustomTools as Go live's served host."""
    from agentogami.hosts.appliance import stage_bundle
    root, module = _write_root(tmp_path / 'a', 'c1')
    stage_bundle(root, tmp_path / 'bundle')
    assert (tmp_path / 'bundle' / 'src' / module / '__init__.py').read_text() == \
        (root / 'src' / module / '__init__.py').read_text()
    staged = yaml.safe_load((tmp_path / 'bundle' / 'agent.yaml').read_text())
    assert staged['policy']['approvals'][CONNECTOR_WRITE_RULE] == RULE
    assert load_client(tmp_path / 'bundle', 'dev').spec.tools.modules == (module,)


@pytest.mark.postgres
def test_go_live_serves_a_customer_agent_whose_visitor_asks_for_a_custom_write_and_staff_approve_it(
        api_db, tmp_path_factory, shop):
    """Go live end to end: the export grants the widget visitor `connectors.write`, Go live seals the key and serves the
    project, and the served host composes it: the visitor's write waits on its plain-words card, the visitor cannot approve
    it, client staff approve, and the tool runs once in its own process with the key the platform adds."""
    import test_golive_credentials as golive
    from agentogami.hosts.delivery import load_delivery
    tmp_path = tmp_path_factory.mktemp('wr2-golive')
    settings = settings_for(api_db, tmp_path, credential_root(tmp_path / 'settings'))
    data, module, source, ref = _customer_export(tmp_path, settings.client_id, shop.port)
    # An agent with a custom tool is served with the code-sandbox sidecar, so the server names its pinned image
    deployer = golive.deployer_with(tmp_path, reach=[{'host': '127.0.0.1', 'network': 'clientnet'}],
                                    providers={'anthropic': {'base_url': 'https://models.example.test/anthropic'}},
                                    sandbox_image='agentogami-code-sandbox@sha256:' + 'e' * 64)
    rid = golive.serve(deployer, data, spec=golive.SPEC.model_copy(update={'spec_hash': ref.spec_hash}),
                       values={REF: API_KEY})
    deployer.tick()
    live = golive.state(deployer)
    assert live.status == 'live', live.reason
    project = deployer.config.home / golive.WID / 'versions' / rid / 'project'
    assert (project / 'src' / module / '__init__.py').read_text() == source
    widget = load_delivery(load_client(project, 'dev')).widget
    assert 'connectors.write' in widget.scopes, widget.scopes
    edit_yaml(project / 'deploy/dev.yaml', lambda raw: raw['identity']['tokens'].append({
        'token': {'secret': 'visitor_token'}, 'account': widget.account, 'user': 'visitor-1',
        'scopes': list(widget.scopes), 'roles': list(widget.roles)}))
    served = yaml.safe_load((project / 'deploy/dev.yaml').read_text())
    tokens = {'live_staff_token': 'akt-staff-wr2-0b9d7c6e5a4f6f1c0e9d2b7a', 'visitor_token': 'akt-visitor-wr2-c58a1e3f0b9d7c6e5'}
    providers = {variable_for(SecretRef(**provider['api_key'])): 'sk-' + 'a1b2c3d4e5f6' * 4
                 for provider in served['providers'].values() if isinstance(provider.get('api_key'), dict)}
    secrets = key_secrets(**{variable_for(SecretRef(secret=name)): value for name, value in tokens.items()},
                          **{variable_for(SecretRef(**served['credentials']['keys']['v1'])): KEY}, **providers)
    STAFF, VISITOR = ({'Authorization': f'Bearer {tokens[name]}'} for name in ('live_staff_token', 'visitor_token'))
    model = CensusTransport('anthropic', [ToolCall('create_order', {'sku': 'BROWNIE-1'}), Text('Ordered.')])

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(project, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://served.test') as api:
                    assert (await api.put(f'/api/credentials/{REF}', headers=STAFF, json={
                        'value': API_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204
                    started = await api.post('/api/sessions/visit/runs', headers=VISITOR,
                                             json={'input': 'Order one brownie.', 'request_key': 'visit'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('visit', 1)
                    await kernel.runtime.execute(lease)
                    assert shop.seen == [], 'the visitor\'s write ran before its card was decided'
                    [card] = [item for item in (await api.get('/api/approvals', headers=STAFF)).json()
                              if item['run_id'] == started.json()['run_id']]
                    assert card['description'].startswith('Create one order in the shop: runs the custom tool create_order')
                    own = await api.post(f"/api/approvals/{card['approval_id']}", headers=VISITOR,
                                         json={'decision': 'approve', 'revision': card['revision']})
                    assert own.status_code in (403, 404), own.text
                    decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=STAFF,
                                             json={'decision': 'approve', 'revision': card['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime._claim_for_worker('visit-approved', 1)
                    await kernel.runtime.execute(lease)
                    [(method, path, key, body)] = shop.seen
                    assert (method, path, key, json.loads(body)) == ('POST', '/orders', API_KEY, {'sku': 'BROWNIE-1'})
    on_the_host(project, scenario())

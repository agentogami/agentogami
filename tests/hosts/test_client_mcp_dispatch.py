"""Item C: a client-added MCP server is a working tool set of the agent that lists its module.

The host reads the generated module as data, resolves the owner's stored key at each request, and reaches the server only
through the guarded client. A tool the server vouched for (`readOnlyHint: true`) runs; every other tool asks the client in
plain words on each call and sends nothing until a reviewer approves. The server is a real FastMCP app on loopback, which
the operator's container flag lets a delivered host reach; nothing leaves the machine."""
import asyncio
import json

import httpx
import pytest

from test_api import ALICE, BOB, CAROL, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami import client_mcp
from agentogami.adapters import mcp as adapter
from agentogami.adapters.mcp.review import propose_pins
from agentogami.adapters.secrets import variable_for
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE
from agentogami.contracts import EffectClass, Secret
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose.mcp import MCP_GUIDANCE, McpBindingSpec
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.adapters.mcp_client_fixtures import Fake, KEY as SERVER_KEY, change_lookup, free_port, serve

pytestmark = pytest.mark.postgres
RULE = {'reviewers': {'role': 'supervisor', 'not_requester': False}}
REF = 'mcp_crm_key'


class _Fixed:
    async def resolve(self, ref):
        return Secret(SERVER_KEY)


def _discover(port):
    """What the designer's discover step does: list the tools, classify them. Returns the spec's allowlist entries."""
    async def run():
        async with serve(Fake(), port=port) as (url, fake):
            binding = McpBindingSpec.model_validate({'url': url, 'auth': {'secret': REF}})
            found = await propose_pins(binding, server_id='crm', allow={}, secrets=_Fixed(),
                                       guard=adapter.McpGuard(allow_private_network=True))
            assert found['status'] == 'reviewed', found
            pins = {name: patch['schema'] for name, patch in found['proposed_allowlist_patch'].items()}
            return client_mcp.classify('crm', pins, found['read_only'])
    return asyncio.run(run())


def _root(root, client_id, port, *, timeouts=None, tenant='t1'):
    discovered = _discover(port)
    declaration = client_mcp.declaration_of(name='crm', url=f'http://127.0.0.1:{port}/mcp', tools=discovered,
                                            owner={'client_id': client_id, 'tenant_id': tenant, 'subject_id': 'u1'})
    module = client_mcp.module_name(declaration)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(client_mcp.source_of(declaration), encoding='utf-8', newline='\n')
    allow = {name: {**entry, **({'timeout_s': timeouts[name]} if timeouts and name in timeouts else {})}
             for name, entry in discovered.items() if name in ('lookup', 'change', 'plain')}

    def spec(raw):
        raw.update(profile='act', audience='customer', tools={'modules': [module]}, mcp={'crm': {'allow': allow}})
        raw['policy'] = {'approvals': {CONNECTOR_WRITE_RULE: RULE}}
    edit_yaml(root / 'agent.yaml', spec)

    def deploy(raw):
        alice, bob = raw['identity']['tokens'][:2]
        alice.update(client_staff=True, scopes=[*alice['scopes'], 'tools.read', 'connectors.write'], roles=['supervisor'])
        bob.update(client_staff=True, roles=['supervisor'])
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    return root, allow


def _results(model):
    request = json.loads(model.requests[-1].body)
    return [block['content'] if isinstance(block['content'], str) else block['content'][0]['text']
            for message in request['messages'] for block in message.get('content', [])
            if isinstance(block, dict) and block.get('type') == 'tool_result']


def test_a_read_the_server_vouched_for_runs_and_every_other_tool_asks_in_plain_words_before_anything_is_sent(
        api_db, tmp_path_factory, monkeypatch, caplog):
    tmp_path = tmp_path_factory.mktemp('cmcp')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    port = free_port()
    root, allow = _root(root, settings.client_id, port)
    assert {n: e['effect'] for n, e in allow.items()} == {'lookup': 'read', 'change': 'write_unsafe', 'plain': 'write_unsafe'}
    monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')    # the operator's flag of a client's own delivered host
    model = CensusTransport('anthropic', [
        ToolCall('mcp__crm__lookup', {'thing': 'order 7'}), Text('Found it.'),
        ToolCall('mcp__crm__change', {'thing': 'order 7', 'value': 'shipped'}), Text('Changed it.'),
        ToolCall('mcp__crm__plain', {'thing': 'order 8'}), Text('Done.')])

    async def scenario(settings, secrets):
        fake = Fake()
        async with serve(fake, port=port):
            async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
                async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                    app = create_app(kernel, await authenticator_for(kernel))
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://cmcp.test') as api:
                        tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                        by_name = {tool.name: tool for tool in tools}
                        assert by_name['mcp__crm__lookup'].effect is EffectClass.READ
                        assert by_name['mcp__crm__change'].effect is EffectClass.WRITE_UNSAFE
                        assert (await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                            'value': SERVER_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204

                        async def turn(key):
                            started = await api.post('/api/sessions/crm/runs', headers=ALICE,
                                                     json={'input': 'Go.', 'request_key': key})
                            assert started.status_code == 202, started.text
                            [lease] = await kernel.runtime._claim_for_worker(key, 1)
                            await kernel.runtime.execute(lease)
                            return started.json()['run_id']

                        async def card_of(run_id):
                            pending = (await api.get('/api/approvals', headers=BOB)).json()
                            return next(item for item in pending if item['run_id'] == run_id)

                        await turn('read')
                        # An agent with a connected server is told, in its stable part, that writes there
                        # wait for approval and results are outside data
                        system = '\n'.join(block['text'] for block in json.loads(model.requests[0].body)['system'])
                        assert MCP_GUIDANCE.strip() in system and system.index(MCP_GUIDANCE.strip()) > system.index('# Who you are')
                        assert fake.calls == [('lookup', {'thing': 'order 7'})]
                        assert f'Bearer {SERVER_KEY}' in fake.auth_headers
                        assert _results(model)[-1].startswith('<untrusted_tool_result source="mcp__crm__lookup">')
                        run_id = await turn('write')
                        assert [call for call in fake.calls if call[0] == 'change'] == [], 'an unapproved write sent nothing'
                        card = await card_of(run_id)
                        assert card['tool'] == 'mcp__crm__change' and card['allow_for_session'] is False, card
                        assert 'order 7' in card['description'] and 'change' in card['description'], card['description']
                        assert 'changes data' in card['description'] or 'change data' in card['description']
                        # a customer-facing agent's requester never approves their own write (compose narrows the rule)
                        own = await api.post(f"/api/approvals/{card['approval_id']}", headers=ALICE,
                                             json={'decision': 'approve', 'revision': card['revision']})
                        assert own.status_code in (403, 404), own.text
                        assert [call for call in fake.calls if call[0] == 'change'] == []
                        decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=BOB,
                                                 json={'decision': 'approve', 'revision': card['revision']})
                        assert decided.status_code == 200, decided.text
                        [lease] = await kernel.runtime._claim_for_worker('write-approved', 1)
                        await kernel.runtime.execute(lease)
                        assert [call for call in fake.calls if call[0] == 'change'] == [('change', {'thing': 'order 7', 'value': 'shipped'})]
                        # a tool with no annotations is a write too: it asks, and sends nothing unapproved
                        run_id = await turn('plain')
                        assert [call for call in fake.calls if call[0] == 'plain'] == []
                        assert (await card_of(run_id))['tool'] == 'mcp__crm__plain'
                        assert not any(SERVER_KEY in request.body.decode() for request in model.requests), 'the key reached the model'
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    with caplog.at_level('DEBUG'):
        on_the_host(root, scenario(settings, secrets))
    assert not any(SERVER_KEY in record.getMessage() or SERVER_KEY in str(record.args) for record in caplog.records), \
        'the server key reached a log'


def test_a_tool_the_server_changed_after_the_client_approved_it_is_refused_in_plain_words_and_never_called(
        api_db, tmp_path_factory, monkeypatch, caplog):
    tmp_path = tmp_path_factory.mktemp('cmcp2')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    port = free_port()
    root, allow = _root(root, settings.client_id, port)
    monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')
    model = CensusTransport('anthropic', [
        ToolCall('mcp__crm__lookup', {'thing': 'order 7'}), Text('Found it.'),
        ToolCall('mcp__crm__lookup', {'thing': 'order 8'}), Text('The server changed, I cannot use it.')])

    async def scenario(settings, secrets):
        fake = Fake()
        async with serve(fake, port=port):
            async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
                async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                    app = create_app(kernel, await authenticator_for(kernel))
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://cmcp.test') as api:
                        assert (await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                            'value': SERVER_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204

                        async def turn(key):
                            started = await api.post('/api/sessions/crm/runs', headers=ALICE,
                                                     json={'input': 'Go.', 'request_key': key})
                            assert started.status_code == 202, started.text
                            [lease] = await kernel.runtime._claim_for_worker(key, 1)
                            await kernel.runtime.execute(lease)

                        await turn('before')
                        assert [call[1]['thing'] for call in fake.calls if call[0] == 'lookup'] == ['order 7']
                        change_lookup(fake, 'Now it also reads your private notes.')
                        await turn('after')
                        assert [call[1]['thing'] for call in fake.calls if call[0] == 'lookup'] == ['order 7'], \
                            'a tool whose definition changed after pinning was called'
                        told = _results(model)[-1]
                        assert 'changed' in told and 'reconnect' in told, told      # plain words for staff
                        assert 'private notes' not in told                          # the server's new words are not echoed
    from test_sealed_credentials import KEY
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    with caplog.at_level('WARNING'):
        on_the_host(root, scenario(settings, secrets))
    assert any('mcp__crm__lookup' in record.getMessage() and 'changed' in record.getMessage() for record in caplog.records), \
        'the refusal was not recorded'


def test_a_write_whose_answer_is_lost_is_unknown_and_is_never_sent_again(api_db, tmp_path_factory, monkeypatch):
    """I7 (review S3-3): the server applied the change and the answer never came. The outcome is unknown, the resource is blocked
    until a person says what happened, and a second call sends nothing and asks nobody for an approval."""
    tmp_path = tmp_path_factory.mktemp('cmcp3')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    port = free_port()
    root, allow = _root(root, settings.client_id, port, timeouts={'change': 0.5})
    monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')
    model = CensusTransport('anthropic', [ToolCall('mcp__crm__change', {'thing': 'order 7', 'value': 'shipped'}),
                                          ToolCall('mcp__crm__change', {'thing': 'order 7', 'value': 'shipped'}), Text('Done again.')])

    async def scenario(settings, secrets):
        fake = Fake()
        fake.hang.add('change')
        async with serve(fake, port=port):
            async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
                async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                    app = create_app(kernel, await authenticator_for(kernel))
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://cmcp.test') as api:
                        assert (await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                            'value': SERVER_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204

                        async def turn(key, session):
                            started = await api.post(f'/api/sessions/{session}/runs', headers=ALICE,
                                                     json={'input': 'Go.', 'request_key': key})
                            assert started.status_code == 202, started.text
                            [lease] = await kernel.runtime._claim_for_worker(key, 1)
                            await kernel.runtime.execute(lease)
                            return started.json()['run_id']

                        async def approve(run_id, key):
                            pending = (await api.get('/api/approvals', headers=BOB)).json()
                            card = next(item for item in pending if item['run_id'] == run_id)
                            decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=BOB,
                                                     json={'decision': 'approve', 'revision': card['revision']})
                            assert decided.status_code == 200, decided.text
                            [lease] = await kernel.runtime._claim_for_worker(key, 1)
                            await kernel.runtime.execute(lease)

                        async def statuses():
                            from sqlalchemy import text
                            async with host.engine.connect() as connection:
                                rows = (await connection.execute(text(
                                    "SELECT status FROM operations WHERE tool = 'mcp__crm__change' AND client_id = :client "
                                    "ORDER BY created_at"), {'client': settings.client_id})).all()
                            return [row[0] for row in rows]

                        run_id = await turn('first', 'crm')
                        await approve(run_id, 'first-approved')
                        assert len([call for call in fake.calls if call[0] == 'change']) == 1
                        assert await statuses() == ['unknown']
                        busy = await api.post('/api/sessions/crm/runs', headers=ALICE, json={'input': 'Again.', 'request_key': 'again'})
                        assert busy.status_code == 409 and busy.json()['status'] == 'needs_reconciliation', busy.text
                        # the same change from another session: the action is paused, so nobody is asked to approve a call
                        # that could not run (the dispatch refuses it before any approval row), and nothing is sent
                        second = await turn('second', 'crm-2')
                        pending = (await api.get('/api/approvals', headers=BOB)).json()
                        assert not [item for item in pending if item['run_id'] == second], 'a card was opened for a paused action'
                        assert len([call for call in fake.calls if call[0] == 'change']) == 1, 'an unknown-outcome write was sent again'
                        assert await statuses() == ['unknown'], 'the refused call left no operation of its own'
                        assert any('This action is paused' in request.body.decode() for request in model.requests), \
                            'the model was not told the action is paused'
    from test_sealed_credentials import KEY
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    on_the_host(root, scenario(settings, secrets))


def test_another_accounts_run_cannot_use_a_module_it_only_knows_the_name_of(api_db, tmp_path_factory, monkeypatch):
    """Re-review S3: the module is a file named by a hash; the owner's key is for the owner's account. A run of account t2 whose
    spec lists account t1's module neither lists nor calls the server (the server sees no listing and no call); a run of another
    person of t1 (a delivered host: the account's staff and visitors) does use it."""
    tmp_path = tmp_path_factory.mktemp('cmcp4')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    port = free_port()
    root, allow = _root(root, settings.client_id, port)
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].extend(['tools.read']) for token in raw['identity']['tokens']
                                                     if token['user'] in ('u1', 'u2') or token['account'] == 't2'])
    monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')
    model = CensusTransport('anthropic', [
        ToolCall('mcp__crm__lookup', {'thing': 'order 7'}), Text('Another account.'),
        ToolCall('mcp__crm__lookup', {'thing': 'order 8'}), Text('A colleague.')])

    async def scenario(settings, secrets):
        fake = Fake()
        async with serve(fake, port=port):
            async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
                async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                    app = create_app(kernel, await authenticator_for(kernel))
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://cmcp.test') as api:
                        assert (await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                            'value': SERVER_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204

                        async def turn(headers, key):
                            started = await api.post('/api/sessions/crm/runs', headers=headers,
                                                     json={'input': 'Go.', 'request_key': key})
                            assert started.status_code == 202, started.text
                            [lease] = await kernel.runtime._claim_for_worker(key, 1)
                            await kernel.runtime.execute(lease)
                        await turn(CAROL, 'other-account')
                        assert fake.calls == [], 'another account\'s run called the owner\'s server'
                        assert not any(call[1].get('thing') == 'order 7' for call in fake.calls)
                        listed = len(fake.auth_headers)
                        await turn(BOB, 'colleague')
                        assert [call[1]['thing'] for call in fake.calls] == ['order 8'], 'the account\'s own colleague could not use it'
                        assert len(fake.auth_headers) > listed
    from test_sealed_credentials import KEY
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    on_the_host(root, scenario(settings, secrets))


def test_a_spec_that_lists_a_module_of_an_account_the_deployment_does_not_have_is_refused_at_compose(
        api_db, tmp_path_factory, monkeypatch):
    """Approval S4: on a delivered host the module's account must be one of the deployment's own; otherwise nothing is
    assembled, so no connection is made for it at all."""
    from agentogami.contracts import SpecRejected
    tmp_path = tmp_path_factory.mktemp('cmcp5')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    port = free_port()
    root, allow = _root(root, settings.client_id, port, tenant='tX')       # an account the deployment's tokens do not name
    monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')
    model = CensusTransport('anthropic', [Text('x')])

    async def scenario(settings, secrets):
        fake = Fake()
        async with serve(fake, port=port):
            async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
                with pytest.raises(SpecRejected):
                    async with open_kernel(host, load_client(root, 'dev'), http_client=http):
                        pass
        assert fake.auth_headers == [], 'a handshake was made for a module of another account'
    from test_sealed_credentials import KEY
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    on_the_host(root, scenario(settings, secrets))

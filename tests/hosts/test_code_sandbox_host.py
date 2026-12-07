"""S1 / a built agent's code sandbox through the generic host: the capability, the trusted binding (I14), the
per-conversation folder, execute_code's tool calls through dispatch, and named failures.

The sidecar here is the real server on this machine (agentogami/testing/code_sandbox.py); its container is
tests/adapters/test_code_sandbox_docker.py. The model is the census transport (no live call).
"""
import json
import os
import signal

import httpx
import pytest
from sqlalchemy import select

from test_api import ALICE, api_client, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from wiring_harness import edit_yaml, key_secrets, restored_imports, settings_for
from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import EffectClass
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.requirements import profile_requirements
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose import validate
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.code_sandbox import local_sidecar

SANDBOX_TOOLS = {'terminal': EffectClass.EXECUTE, 'execute_code': EffectClass.EXECUTE,
                 'write_file': EffectClass.EXECUTE, 'patch': EffectClass.EXECUTE,
                 'read_file': EffectClass.READ, 'search_files': EffectClass.READ, 'offer_file': EffectClass.READ}


def _sandbox_client(tmp_path, *, audience='internal', exec_too=False, tasks_too=False):
    root = api_client(tmp_path)

    def agent(raw):
        raw.update(profile='operator', audience=audience, capabilities={'code_sandbox': {}})
        if exec_too:
            raw['capabilities'].update(exec={'timeout_s': 30.0}, tasks={})
        if tasks_too:
            raw['capabilities'].update(tasks={})
    edit_yaml(root / 'agent.yaml', agent)
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].extend(['tools.execute', 'text.read'])
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])
    return root


def _validate(client, binding):
    with restored_imports():
        put_client_on_path(client.root)
        return validate(client.spec, client.deploy, catalog=CATALOG, execution=binding, _client_root=client.root,
                        act_requirements=profile_requirements(client.spec.profile))


def _host(socket_path):
    from agentogami.adapters.code_sandbox.client import UnixSocket
    from agentogami.hosts.code_sandbox import CodeSandboxHost
    return CodeSandboxHost(connector=UnixSocket(socket_path))


# --- the capability and validation ---------------------------------------------------------------------------------


def test_the_capability_is_in_the_catalog_and_its_tools_follow_hermes_names_and_effects():
    from agentogami.capabilities.code_sandbox.tools import make_tools
    assert CATALOG['code_sandbox'] == 'agentogami.capabilities.code_sandbox.descriptor:descriptor'
    tools = {binding.spec.name: binding.spec for binding in make_tools(port=None)}
    assert {name: spec.effect for name, spec in tools.items()} == SANDBOX_TOOLS
    # No approval per call; the sidecar has no network, no key and nothing of the client's systems.
    assert all(spec.approval.kind == 'never' for spec in tools.values())
    assert all(spec.untrusted for spec in tools.values())
    assert all(spec.resolve_resource is not None for spec in tools.values() if spec.effect is EffectClass.EXECUTE)
    schema = tools['terminal'].input_model.model_json_schema()
    assert set(schema['properties']) == {'command', 'timeout'} and schema['required'] == ['command']
    assert set(tools['patch'].input_model.model_json_schema()['required']) == {'path', 'old_string', 'new_string'}


def test_an_internal_operator_agent_with_the_sandbox_and_its_binding_validates(tmp_path):
    client = load_client(_sandbox_client(tmp_path), 'dev')
    binding = _host('/nonexistent/s.sock').bind(None, 'dev')
    report = _validate(client, binding)
    assert report.ok, report.refusals


@pytest.mark.parametrize('case', ['customer', 'with-exec', 'with-tasks', 'no-binding'])
def test_the_sandbox_is_refused_for_customers_beside_exec_and_without_its_trusted_binding(tmp_path, case):
    client = load_client(_sandbox_client(tmp_path, audience='customer' if case == 'customer' else 'internal',
                                         exec_too=case == 'with-exec', tasks_too=case == 'with-tasks'), 'dev')
    binding = None if case == 'no-binding' else _host('/nonexistent/s.sock').bind(None, 'dev')
    report = _validate(client, binding)
    assert not report.ok
    messages = ' | '.join(item.message for item in report.refusals)
    if case == 'customer':
        assert 'code_sandbox requires an explicitly internal audience' in messages
    elif case == 'with-exec':
        assert 'code_sandbox and exec are never enabled together' in messages
    elif case == 'with-tasks':   # review I2: what every delivery door refuses (sandbox_service.refusal), said at design time
        assert 'code_sandbox and tasks are never enabled together' in messages
    else:
        assert 'profile requires a trusted host binding for execution-backend' in messages


# --- through the host ------------------------------------------------------------------------------------------------


def _results(model):
    """The tool results the model was sent, each once, in the order they first appeared, as text."""
    out = {}
    for request in model.requests:
        for message in json.loads(request.body)['messages']:
            for block in message.get('content', []) if isinstance(message.get('content'), list) else []:
                if isinstance(block, dict) and block.get('type') == 'tool_result':
                    out.setdefault(block['tool_use_id'], ''.join(part.get('text', '') for part in block['content']))
    return list(out.values())


async def _turn(kernel, client, session, key, text='go'):
    started = await client.post(f'/api/sessions/{session}/runs', headers=ALICE, json={'input': text, 'request_key': key})
    assert started.status_code == 202, started.text
    [lease] = await kernel.runtime._claim_for_worker(key, 1)
    await kernel.runtime.execute(lease)
    return started.json()['run_id']


async def _rows(kernel, table, *where):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(table).where(*where))).mappings().all()


@pytest.mark.postgres
def test_a_served_agent_runs_code_in_its_conversations_folder_without_asking(api_db, tmp_path):
    root = _sandbox_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('terminal', {'command': 'echo kept > notes.txt; cat notes.txt'}), Text('Saved.'),
        ToolCall('read_file', {'path': 'notes.txt'}), Text('Read.'),
        ToolCall('read_file', {'path': 'notes.txt'}), Text('Not here.')])

    async def scenario():
        with local_sidecar() as sidecar:
            async with httpx.AsyncClient(transport=model) as http, \
                    bootstrap(settings, secrets=key_secrets(**token_values())) as host, \
                    open_kernel(host, load_client(root, 'dev'), http_client=http,
                                _code_sandbox=_host(sidecar.socket)) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as api:
                    first = await _turn(kernel, api, 'chat-one', 'k1')
                    await _turn(kernel, api, 'chat-one', 'k2')
                    await _turn(kernel, api, 'chat-two', 'k3')
                    [terminal] = await _rows(kernel, tables.operations, tables.operations.c.run_id == first)
                    assert terminal['tool'] == 'terminal' and terminal['status'] == 'succeeded'
                    assert terminal['approval_id'] is None, 'a sandbox call never asks'
                    assert terminal['resource_key'].startswith('sandbox:conversation:')
        returned = _results(model)
        assert '"exit_code": 0' in returned[0] or '"exit_code":0' in returned[0]
        assert 'kept' in returned[0]
        assert '1|kept' in returned[1], 'the same conversation sees its own folder again'
        assert 'not_found' in returned[2] and 'kept' not in returned[2], 'another conversation never sees it'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_execute_code_reaches_the_agents_read_tools_through_dispatch_and_a_write_is_refused_and_recorded(api_db,
                                                                                                         tmp_path):
    root = _sandbox_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    code = ("from sandbox_tools import call, ToolError\n"
            "print('words:', call('text.word_count', text='one two three'))\n"
            "try:\n    call('terminal', command='touch rpc-wrote-this')\nexcept ToolError as error:\n"
            "    print('refused:', error)\n")
    model = CensusTransport('anthropic', [ToolCall('execute_code', {'code': code}), Text('Done.'),
                                          ToolCall('terminal', {'command': 'ls'}), Text('Listed.')])

    async def scenario():
        with local_sidecar() as sidecar:
            async with httpx.AsyncClient(transport=model) as http, \
                    bootstrap(settings, secrets=key_secrets(**token_values())) as host, \
                    open_kernel(host, load_client(root, 'dev'), http_client=http,
                                _code_sandbox=_host(sidecar.socket)) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as api:
                    run_id = await _turn(kernel, api, 'chat-rpc', 'k1')
                    await _turn(kernel, api, 'chat-rpc', 'k2')
                    operations = await _rows(kernel, tables.operations, tables.operations.c.run_id == run_id)
                    denied = await _rows(kernel, tables.outbox_events, tables.outbox_events.c.run_id == run_id,
                                         tables.outbox_events.c.type == 'tool.denied')
        assert [(row['tool'], row['status']) for row in operations] == [('execute_code', 'succeeded')], \
            'the refused child never became an operation'
        assert [event['payload']['tool'] for event in denied] == ['terminal'], 'the refusal is recorded'
        returned = _results(model)
        assert 'words: ' in returned[0] and '3' in returned[0].split('words: ')[1][:40]
        assert 'refused: ' in returned[0]
        assert 'rpc-wrote-this' not in returned[1], 'the refused write never ran'
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('when', ['before-the-call', 'during-the-call'])
def test_a_stopped_sandbox_gives_a_named_error_never_an_unknown_outcome(api_db, tmp_path, when):
    root = _sandbox_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    command = 'kill -9 $PPID; sleep 5' if when == 'during-the-call' else 'echo never'
    model = CensusTransport('anthropic', [ToolCall('terminal', {'command': command}), Text('Noted.')])

    async def scenario():
        with local_sidecar() as sidecar:
            if when == 'before-the-call':
                sidecar.stop()
            async with httpx.AsyncClient(transport=model) as http, \
                    bootstrap(settings, secrets=key_secrets(**token_values())) as host, \
                    open_kernel(host, load_client(root, 'dev'), http_client=http,
                                _code_sandbox=_host(sidecar.socket)) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as api:
                    run_id = await _turn(kernel, api, 'chat-crash', 'k1')
                    [operation] = await _rows(kernel, tables.operations, tables.operations.c.run_id == run_id)
        assert operation['status'] != 'unknown'
        returned = _results(model)[0]
        if when == 'before-the-call':
            assert operation['status'] == 'failed', 'a proven no-effect failure'
            assert 'sandbox_unavailable' in returned
        else:
            assert 'sandbox_stopped' in returned
    on_the_host(root, scenario())


def test_offer_file_on_a_host_without_files_routes_answers_plainly_and_sends_nothing():
    """from S2's review: the brain's host (try-out, self-test) launches sidecars and mounts no files routes
    (hosts/api.py mounts them only for a door's socket), so a link from offer_file would 404 there. The tool answers in
    plain words where downloads work and never reaches a sidecar; the guidance follows the tool, which is present."""
    import asyncio
    from agentogami.adapters.code_sandbox.launcher import DockerSidecars, SidecarLimits
    from agentogami.hosts.code_sandbox import CodeSandboxHost

    class Launcher(DockerSidecars):
        async def connector(self, *args, **kwargs):
            raise AssertionError('no sidecar is started for an offer the host cannot serve')
    limits = SidecarLimits(cpus=1.0, memory_bytes=256 << 20, max_processes=64, work_bytes=64 << 20)
    host = CodeSandboxHost(launcher=Launcher(image='sha256:' + 'c' * 64, limits=limits, host_id='h'))
    answer = asyncio.run(host.port().offer('report.csv'))
    assert answer['error']['code'] == 'downloads_after_go_live'
    assert 'once the agent is live' in answer['error']['message'] and '/api/' not in str(answer)

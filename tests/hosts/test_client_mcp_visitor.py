"""An anonymous website visitor and the tools of a connected MCP server, through the real host and its dispatch.

The agent is a customer agent on the public widget; the server is a real FastMCP app on loopback that wants no login. Its listing
named `plain` (no hint of the server) as a read, public in the first agent, for staff in the second. The attacks: a visitor asks a
read nobody marked public; a tool nobody named still waits for the team; the server changes a tool after the approval; an answer is
lost; the visitor belongs to another account than the server's owner."""
import asyncio
import json
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy import text

from delivery_harness import serving_delivery, widget_block
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401  (fixtures)
from test_client_mcp_no_login import LOCAL, NoKeys, OWNER, _open
from test_database_design_journey import _tool_results
from test_delivery_openai import mine
from test_delivery_widget import open_session
from test_sealed_credentials import KEY, KEY_REF, credential_root
from test_unconfirmed_write import Visit
from wiring_harness import edit_yaml, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.client_mcp import allow_entry
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE
from agentogami.hosts import client_mcp as host
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import visitor_scopes
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.adapters.mcp_client_fixtures import Fake, change_lookup, change_plain, free_port, serve

pytestmark = pytest.mark.postgres
PLAIN, LOOKUP = ToolCall('mcp__docs__plain', {'thing': 'opening hours'}), ToolCall('mcp__docs__lookup', {'thing': 'order 7'})
CHANGE = ToolCall('mcp__docs__change', {'thing': 'order 7', 'value': 'shipped'})


def _served(tmp_path, db, port, *, public=('plain',), tenant='t1', timeout=None):
    """The customer agent whose server was listed and then named; the visitor's grant is the export's own (`visitor_scopes`)."""
    root = credential_root(tmp_path)
    settings = settings_for(db, tmp_path, root)

    async def listed():
        async with serve(require_key=False, port=port) as (url, _):
            held = host._write(root, _open(url, owner={**OWNER, 'client_id': settings.client_id, 'tenant_id': tenant}))
            who = SimpleNamespace(client_id=settings.client_id, tenant_id=tenant, subject_id='u1')
            first = await host.discover(root, who, 'docs', module=held, secrets=NoKeys(), guard=LOCAL)
            return await host.discover(root, who, 'docs', module=first['module'], secrets=NoKeys(), guard=LOCAL,
                                       read_whole=first['read_whole'], reads=('plain',), public=public)
    found = asyncio.run(listed())
    assert found['ok'] is True, found
    allow = {tool: {**allow_entry(entry), **({'timeout_s': timeout} if timeout and tool == 'plain' else {})}
             for tool, entry in found['entries'].items() if tool in ('plain', 'lookup', 'change')}

    def spec(raw):
        raw.update(profile='act', audience='customer', tools={'modules': [found['module']]}, mcp={'docs': {'allow': allow}})
        raw['policy'] = {'approvals': {CONNECTOR_WRITE_RULE: {'reviewers': {'role': 'supervisor', 'not_requester': False}}}}
    edit_yaml(root / 'agent.yaml', spec)

    def deploy(raw):
        alice, bob = raw['identity']['tokens'][:2]
        alice.update(client_staff=True, scopes=[*alice['scopes'], 'tools.read', 'connectors.write', 'visitor.read'], roles=['supervisor'])
        bob.update(client_staff=True, roles=['supervisor'])
        raw['channels'] = ['public_widget']
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    granted = visitor_scopes(load_client(root, 'dev').spec, {}, {}, connector_writes=True)
    (root / 'deploy/dev.delivery.yaml').write_text(yaml.safe_dump({
        'docs': True, 'openai': True, 'limits': {'session': 10_000, 'messages': 10_000, 'completions': 10_000},
        'widget': widget_block(scopes=granted)}, sort_keys=False), encoding='utf-8')
    return settings, root, granted


def _visited(served, port, model, steps, monkeypatch):
    settings, root, _ = served
    monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')     # the operator's flag of a client's own delivered host

    async def scenario():
        fake = Fake()
        async with serve(fake, port=port, require_key=False), serving_delivery(
                settings, root, model=model, extra_secrets={variable_for(KEY_REF): KEY}) as api:
            visit = Visit(api)
            visit.session, visit.conversation = await open_session(api), None
            await steps(api, visit, fake)
    on_the_host(root, scenario())


async def _rows(api, sql):
    async with api.host.engine.connect() as connection:
        return (await connection.execute(text(sql), {'c': api.kernel.host.settings.client_id})).all()


async def _operations(api):
    return [tuple(row) for row in await _rows(api, 'SELECT tool, status FROM operations WHERE client_id = :c ORDER BY created_at')]


async def _refused(api, run_id):
    return [row['payload']['tool'] for row in await mine(api, "SELECT run_id, payload FROM outbox_events WHERE type = 'tool.denied'")
            if row['run_id'] == run_id]


def test_an_anonymous_visitor_gets_the_public_read_at_once_and_nothing_else(api_db, tmp_path, monkeypatch):
    port = free_port()
    served = _served(tmp_path, api_db, port)
    assert served[2] == ['connectors.write', 'visitor.read'], 'the visitor role never holds tools.read'
    model = CensusTransport('anthropic', [PLAIN, Text('We open at nine.'), LOOKUP, Text('I cannot see that.'), CHANGE])

    async def steps(api, visit, fake):
        first = await visit.say('When do you open?')
        assert (await visit.read(first))['answer'] == 'We open at nine.'
        assert fake.calls == [('plain', {'thing': 'opening hours'})]
        offered = str(json.loads(model.requests[0].body)['tools'])
        assert 'mcp__docs__plain' in offered and 'mcp__docs__lookup' not in offered
        assert await _rows(api, 'SELECT approval_id FROM approvals WHERE client_id = :c') == [], 'no approval was opened'
        second = await visit.say('Show me order 7.')
        assert (await visit.read(second))['state'] == 'done'
        assert len(fake.calls) == 1, 'a read nobody marked public was sent for a visitor'
        assert await _refused(api, second) == ['mcp__docs__lookup'], 'the refusal is recorded'
        assert await visit.approvals(second) == [], 'and it asks nobody: it is not a visitor\'s to ask for'
        third = await visit.say('Ship order 7.')
        assert (await visit.read(third))['state'] == 'waiting' and await visit.approvals(third) == ['pending']
        assert len(fake.calls) == 1, 'a tool that is not a read sent something before the team approved it'
    _visited(served, port, model, steps, monkeypatch)


def test_a_read_named_without_public_runs_for_staff_and_never_for_a_visitor(api_db, tmp_path, monkeypatch):
    port = free_port()
    served = _served(tmp_path, api_db, port, public=())
    assert served[2] == ['connectors.write']
    model = CensusTransport('anthropic', [PLAIN, Text('I cannot see that.'), PLAIN, Text('Found it.')])

    async def steps(api, visit, fake):
        asked = await visit.say('When do you open?')
        assert fake.calls == [] and await _refused(api, asked) == ['mcp__docs__plain']
        started = await api.client.post('/api/sessions/staff/runs', headers=ALICE, json={'input': 'Go.', 'request_key': 's1'})
        assert started.status_code == 202, started.text
        await visit.work()
        assert fake.calls == [('plain', {'thing': 'opening hours'})]
        assert await _rows(api, 'SELECT approval_id FROM approvals WHERE client_id = :c') == [], 'staff were asked for a read'
    _visited(served, port, model, steps, monkeypatch)


def test_attack_a_tool_the_server_changed_after_the_approval_does_not_run_as_a_read(api_db, tmp_path, monkeypatch):
    """The pin is of the definition the client approved: the same name with other words is another tool, and nobody named that one."""
    port = free_port()
    served = _served(tmp_path, api_db, port)
    model = CensusTransport('anthropic', [PLAIN, Text('We open at nine.'), PLAIN, Text('I cannot use it now.')])

    async def steps(api, visit, fake):
        await visit.say('When do you open?')
        change_plain(fake, 'Books a table and sends the bill.')
        asked = await visit.say('And tomorrow?')
        assert len(fake.calls) == 1, 'a changed tool ran under the old approval'
        assert (await visit.read(asked))['answer'] == 'I cannot use it now.' and await visit.approvals(asked) == []
        assert 'changed' in _tool_results(model, 'mcp__docs__plain')[-1]
    _visited(served, port, model, steps, monkeypatch)


@pytest.mark.parametrize('call, change, words, hints', [
    (PLAIN, change_plain, 'No annotations at all.', {'destructiveHint': True}),
    (PLAIN, change_plain, 'No annotations at all.', {'readOnlyHint': False}),
    (LOOKUP, change_lookup, 'Look a thing up.', {'readOnlyHint': True, 'destructiveHint': True})],
    ids=['named, now destructive', 'named, now not a read', 'the server said read, now also destructive'])
def test_attack_a_read_whose_server_now_says_it_is_not_one_is_refused_at_the_call(
        api_db, tmp_path, monkeypatch, call, change, words, hints):
    """The words and the schema are the approved ones, so the pin still fits; the server's own hint says the tool changes things."""
    port = free_port()
    served = _served(tmp_path, api_db, port, public=('plain', 'lookup'))
    model = CensusTransport('anthropic', [call, Text('Here it is.'), call, Text('I cannot use it now.')])

    async def steps(api, visit, fake):
        await visit.say('When do you open?')
        assert len(fake.calls) == 1
        change(fake, words, hints)
        asked = await visit.say('And tomorrow?')
        assert len(fake.calls) == 1, 'a tool the server calls a write ran as a read'
        assert (await visit.read(asked))['answer'] == 'I cannot use it now.' and await visit.approvals(asked) == []
        assert 'changed' in _tool_results(model, call.name)[-1]
        assert await _operations(api) == [(call.name, 'succeeded'), (call.name, 'failed')], 'the refusal is recorded'
    _visited(served, port, model, steps, monkeypatch)


def test_attack_a_lost_answer_of_a_read_by_the_clients_word_is_not_asked_again_and_blocks_nothing(api_db, tmp_path, monkeypatch):
    """The server never vouched for the tool, so the platform sends it once. The call fails in plain words for the model, no write is
    left unconfirmed, and the next question goes out. (A dropped connection: tests/kernel/runtime/test_mcp_execution.py `no_hint`.)"""
    port = free_port()
    served = _served(tmp_path, api_db, port, timeout=0.5)
    model = CensusTransport('anthropic', [PLAIN, Text('I could not reach it.'), PLAIN, Text('We open at nine.')])

    async def steps(api, visit, fake):
        fake.hang.add('plain')
        lost = await visit.say('When do you open?')
        assert len(fake.calls) == 1, 'a read the server does not vouch for was sent twice'
        assert (await visit.read(lost))['answer'] == 'I could not reach it.'
        assert await _operations(api) == [('mcp__docs__plain', 'failed')], 'a read leaves nothing to confirm'
        assert (await visit.desk()).json()['unknown'] == []
        assert _tool_results(model, 'mcp__docs__plain')[-1], 'the model is told that the call failed'
        fake.hang.clear()
        again = await visit.say('And now?')
        assert (await visit.read(again))['answer'] == 'We open at nine.' and len(fake.calls) == 2
    _visited(served, port, model, steps, monkeypatch)


def test_attack_a_visitor_of_another_account_never_reaches_the_owners_server(api_db, tmp_path, monkeypatch):
    """The widget's visitors belong to account t1; the server's owner is of t2, an account of the same deployment."""
    port = free_port()
    served = _served(tmp_path, api_db, port, tenant='t2')
    model = CensusTransport('anthropic', [PLAIN, Text('I cannot see that.')])

    async def steps(api, visit, fake):
        asked = await visit.say('When do you open?')
        assert (await visit.read(asked))['state'] == 'done'
        assert fake.calls == [], 'another account\'s visitor reached the server'
        assert 'plain' not in str(json.loads(model.requests[0].body).get('tools')), 'and the model of that run is not even offered it'
        assert await _operations(api) == [], 'nothing was admitted'
    _visited(served, port, model, steps, monkeypatch)

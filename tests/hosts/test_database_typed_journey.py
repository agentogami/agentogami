"""D6 (ladder defect): the typed designer can add a named query, and the client's build approval activates it.

The BuildSpec journey (test_database_design_journey) stages its query by hand. Here the DESIGNER does it through its own tools: an owned
connection that passed its read-only test, `propose_named_query` (staged, inert), `propose_agent_ops set_tool` on exactly that
module, the client's approval of the exact query on the build card, and the built support agent reads the client's rows. Before the
query is staged the same `set_tool` is refused, as the ladder report found. the first build is refused because the query was
never tried; the one try the refusal names (try_named_query with the proposed arguments) is enough for the next build."""
from dataclasses import asdict
import json

import httpx
import pytest
from psycopg import sql as pgsql
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network  # noqa: F401
from test_credential_introspection import sql_database  # noqa: F401
from test_database_design_journey import _tool_results, database_journey_client  # noqa: F401
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import PostgresDriver
from agentogami.contracts import EffectClass, SpecRef
from brain import designer_ops as ops
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.credential_schema import sealed
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.kernel.gateway.tool_names import wire_name

pytestmark = [pytest.mark.postgres, pytest.mark.docker]
WORDS = 'Read order totals with a fixed query'
PURPOSE = 'Answer using the approved order totals.'


def evidence(text=WORDS):
    return {'kind': 'client_words', 'text': text}


def test_a_designed_support_agent_ends_with_the_named_query_in_its_spec(
        brain_api_db, database_journey_client, sql_database, tmp_path_factory, monkeypatch):
    tmp = tmp_path_factory.mktemp('dt')
    brain_client = database_journey_client

    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        raw['identity']['tokens'][0].update(client_staff=True, scopes=[
            'tools.read', 'tools.execute', 'tasks.read', 'tasks.write',
            'workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write'])
    edit_yaml(brain_client / 'deploy/dev.yaml', configure)
    sandbox = configured_task_sandbox()
    settings = settings_for(brain_api_db, tmp, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp / 'workspaces')
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    destination = sql_database.binding.destination
    sql_database.admin.execute(pgsql.SQL("UPDATE {}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'")
        .format(pgsql.Identifier(destination.schema)))
    fixed_sql = f'SELECT tenant_id,total FROM {destination.schema}.orders WHERE total > %(floor)s ORDER BY total'
    need = {'ref': 'orders', 'service': 'Order database', 'kind': 'postgresql',
        'scope': 'Read order totals', 'destination': asdict(destination)}
    query_args = {'credential': 'orders', 'name': 'order_totals', 'sql': fixed_sql, 'parameters': {'floor': 'int'},
                  'tenant_column': 'tenant_id', 'row_cap': 2, 'timeout_ms': 2000}
    reads, capture = [], {}

    class LocalDriver(PostgresDriver):
        def __init__(self):
            super().__init__(dev=True)

        async def read(self, destination, credential, query, statement, bound, **kwargs):
            reads.append(query)
            return await super().read(destination, credential, query, statement, bound, **kwargs)
    from agentogami.hosts import kept_query_reads, sql_tools
    monkeypatch.setattr(sql_tools, 'PostgresDriver', LocalDriver)
    monkeypatch.setattr(kept_query_reads, 'PostgresDriver', LocalDriver)

    def staged_module(_):
        return json.loads(_tool_results(model, 'propose_named_query')[-1])['module']

    async def invented_module(_):
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_tool', 'module': 'agentogami_kept_' + 'f' * 64,
                                                       'evidence': evidence()}]})

    async def design(_):
        module = staged_module(_)
        capture['module'] = module
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
                                                      {'op': 'set_tool', 'module': module, 'evidence': evidence()}]})

    async def build(_):
        draft = ops.loads(products.owned(capture['actor'], capture['wid']).read_file(capture['wid'], ops.DRAFT_PATH))
        capture['draft'] = draft
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})

    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('record_connection_need', need), Text('Use the connection card'),
        ToolCall('propose_named_query', query_args), Text('Too early'),                 # stored but never tested
        ToolCall('propose_named_query', {**query_args, 'credential': 'nope'}), Text('Not mine'),
        ToolCall('test_connection', {'ref': 'orders'}), Text('Tested'),
        invented_module, Text('Refused'),                                          # D6: nothing staged yet, so nothing to switch on
        ToolCall('propose_named_query', query_args), Text('Staged'),
        design, Text('Drafted'),
        build, Text('Refused: I try the query first'),                              # Never tried, so no build yet
        ToolCall('try_named_query', {**query_args, 'examples': {'floor': 0}}), Text('Tried'),   # the one try the refusal names
        build, Text('Build complete'),
        ToolCall('order_totals', {'floor': 0}), Text('Customer answer')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=sandbox) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                app.state.credentials._probe_driver = LocalDriver()
                app.state.credential_introspection._driver = LocalDriver()
                actor = capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://typed.test') as api:
                    async def execute(run_id):
                        [lease] = await kernel.runtime.claim('typed-journey', 1)
                        assert lease.run_id == run_id
                        await kernel.runtime.execute(lease)

                    async def turn(key, *, target=False):
                        path = (f"/api/workspaces/{capture['wid']}/agent/runs" if target else
                            f"/api/sessions/brain:{capture['wid']}/runs")
                        response = await api.post(path, headers=_headers(), json={'input': WORDS, 'request_key': key})
                        assert response.status_code == 202, response.text
                        await execute(response.json()['run_id'])
                        return response.json()['run_id']

                    async def rows(table, *where):
                        async with host.engine.connect() as connection:
                            return [dict(row) for row in (await connection.execute(select(table).where(*where))).mappings()]
                    created = await api.post('/api/workspaces', headers=_headers(), json={})
                    wid = capture['wid'] = created.json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                        json={'selected_mode': 'work'})).status_code == 200
                    await turn('need')
                    response = await api.put('/api/credentials/orders', headers=_headers(),
                        json={'value': sql_database.credential.reveal(), 'kind': 'postgresql',
                              'destination': need['destination'], 'expected_revision': None})
                    assert response.status_code == 204
                    for key, words in (('early', 'read-only test'), ('foreign', 'no stored connection')):
                        await turn(key)
                        refusal = json.loads(_tool_results(model, 'propose_named_query')[-1])
                        assert refusal['ok'] is False and words in refusal['error']
                        assert not (products.store()._find(wid) / 'design' / 'kept-queries').exists()
                    await turn('test')
                    assert (await api.get('/api/credentials', headers=_headers())).json()['credentials'][0]['verified_read_only_at']
                    # the ladder's defect: with nothing staged the designer cannot switch a named query on
                    await turn('invent')
                    refused = json.loads(_tool_results(model, 'propose_agent_ops')[-1])
                    assert refused['ok'] is False and 'reviewed modules' in json.dumps(refused)
                    # the designer stages the query on the OWNER's tested connection: inert, nothing live
                    await turn('stage')
                    staged = json.loads(_tool_results(model, 'propose_named_query')[-1])
                    assert staged['ok'] is True and staged['name'] == 'order_totals' and staged['version'] == 1
                    assert staged['module'].startswith('agentogami_kept_') and (brain_client / 'src' / staged['module'] / '__init__.py').exists()
                    assert products.store().status(wid).get('spec_ref') is None
                    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                        json={'profile': 'act', 'expected_revision': 0})).status_code == 200
                    # now exactly that module can be switched on, and the draft validates with it
                    await turn('design')
                    designed = json.loads(_tool_results(model, 'propose_agent_ops')[-1])
                    assert designed['ok'] is True, designed
                    # The build is refused, naming the untried query and its try; nothing is built and no card is asked
                    await turn('untried')
                    refused = _tool_results(model, wire_name('brain.build_agent'))[-1]   # The body holds the wire form
                    assert 'untried_before_build' in refused and 'named query order_totals: try_named_query' in refused, refused
                    assert (await api.get('/api/approvals', headers=_headers())).json() == []
                    await turn('try')
                    tried = json.loads(next(line for line in _tool_results(model, 'try_named_query')[-1].splitlines()
                                            if line.startswith('{')))
                    assert tried['ok'] is True and tried['receipt']['id'], tried
                    build_run = await turn('build')
                    pending = (await api.get('/api/approvals', headers=_headers())).json()
                    [card] = [item for item in pending if item['run_id'] == build_run]
                    [kept] = json.loads(card['description'])['kept_queries']
                    assert kept['module'] == staged['module'] and kept['declaration']['query']['sql'] == fixed_sql
                    assert kept['declaration']['binding']['credential'] == 'orders'
                    assert products.store().status(wid).get('spec_ref') is None, 'nothing is built before the client approves'
                    decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                        json={'decision': 'approve', 'revision': card['revision']})
                    assert decided.status_code == 200, decided.text
                    await execute(build_run)
                    [build_op] = await rows(tables.operations, tables.operations.c.run_id == build_run)
                    assert build_op['status'] == 'succeeded'
                    assert build_op['preconditions']['build_manifest']['kept_queries'] == [kept]
                    bound = products.store().status(wid)['spec_ref']
                    ref = SpecRef.model_validate(bound)
                    target = await kernel.composer._snapshot(ref)
                    assert target.tools.modules == (staged['module'],) and target.instructions == PURPOSE
                    tools, _ = kernel.composer._assembled_tools(ref)
                    named = next(tool for tool in tools if tool.name == 'order_totals')
                    assert named.effect is EffectClass.READ and set(named.input_model.model_fields) == {'floor'}
                    # the delivered support agent answers from the client's rows through the approved query
                    before = len(reads)
                    await turn('customer', target=True)
                    returned = _tool_results(model, 'order_totals')[-1]
                    result = json.loads(next(line for line in returned.splitlines() if line.startswith('{')))
                    assert result['ok'] and result['rows'] == [{'tenant_id': 't1', 'total': 10}, {'tenant_id': 't1', 'total': 20}]
                    assert len(reads) == before + 1
    run_async(scenario())

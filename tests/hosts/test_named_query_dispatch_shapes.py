"""The brain's database tools through the REAL path: a scripted model calls them, the brain host runs, dispatch prepares and freezes
the arguments, and the tool reaches the host with what dispatch hands it (a JSON list arrives as a tuple, an object as a mapping
proxy). Live run bf7-uc08 (2026-11-23): every well-formed free-SQL access list was refused, "public.regions has no column
('region_id', 'name')", because the host tested the frozen list with isinstance(columns, list). The unit tests called the host with
plain lists and never saw it.

Covered here: propose_named_query with `tables` in the documented shape the run sent, the malformed shapes it then tried (each
refused with the sentence that states the right shape), and try_named_query with an optional parameter left out."""
from dataclasses import asdict
import json

import httpx
import pytest
from psycopg import sql as pgsql

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network  # noqa: F401
from test_credential_introspection import sql_database  # noqa: F401
from test_database_design_journey import _tool_results, database_journey_client  # noqa: F401
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import PostgresDriver
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = [pytest.mark.postgres, pytest.mark.docker]   # the brain host's execution backend, as the typed journey's


def _answer(text):
    return json.loads(next(line for line in text.splitlines() if line.startswith('{')))


def test_the_database_tools_accept_what_dispatch_hands_them(brain_api_db, database_journey_client, sql_database,
                                                           tmp_path_factory, monkeypatch):
    tmp = tmp_path_factory.mktemp('ds')
    root = database_journey_client

    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        raw['identity']['tokens'][0].update(client_staff=True, scopes=[
            'tools.read', 'tools.execute', 'tasks.read', 'tasks.write',
            'workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write'])
    edit_yaml(root / 'deploy/dev.yaml', configure)
    settings = settings_for(brain_api_db, tmp, root)
    client = load_client(root, 'dev')
    products = ProductServices(tmp / 'workspaces')
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    destination = sql_database.binding.destination
    schema, admin = destination.schema, sql_database.admin
    quoted = pgsql.Identifier(schema)
    admin.execute(pgsql.SQL("CREATE TABLE {}.regions (region_id integer, name text)").format(quoted))
    admin.execute(pgsql.SQL("INSERT INTO {}.regions VALUES (1, 'north'), (2, 'south')").format(quoted))
    admin.execute(pgsql.SQL("GRANT SELECT ON {}.regions TO {}").format(quoted, pgsql.Identifier(sql_database.role)))
    admin.execute(pgsql.SQL("UPDATE {}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'").format(quoted))

    class LocalDriver(PostgresDriver):   # only the network seam: the local test database, dev TLS rules
        def __init__(self, **options):
            super().__init__(dev=True, strict_grants=options.get('strict_grants', False))
    import agentogami.adapters.sql as sql_adapter
    from agentogami.hosts import kept_query_reads, sql_tools
    for module in (sql_adapter, kept_query_reads, sql_tools):
        monkeypatch.setattr(module, 'PostgresDriver', LocalDriver)

    need = {'ref': 'reports', 'service': 'Reporting database', 'kind': 'postgresql', 'scope': 'Read reports',
            'destination': asdict(destination)}
    # the documented shape the run sent first, then the shapes it tried after the refusals
    tables = {f'{schema}.orders': ['tenant_id', 'total', 'label'], f'{schema}.regions': ['region_id', 'name']}
    free = {'credential': 'reports', 'name': 'ask_database', 'tables': tables}
    nested = {**free, 'name': 'ask_nested', 'tables': {f'{schema}.regions': {'name': True}}}
    flat = {**free, 'name': 'ask_flat', 'tables': {f'{schema}.regions': 'region_id, name'}}
    schemaless = {**free, 'name': 'ask_bare', 'tables': {'regions': ['region_id', 'name']}}
    absent = {**free, 'name': 'ask_absent', 'tables': {f'{schema}.invoices': ['id']}}
    optional = {'credential': 'reports', 'name': 'labels',
                'sql': f'SELECT tenant_id, total, label FROM {schema}.orders WHERE (%(label)s IS NULL OR label = %(label)s) '
                       'AND total >= %(minimum)s',
                'parameters': {'label': 'str?', 'minimum': 'int'}, 'tenant_column': 'tenant_id', 'row_cap': 10,
                'examples': {'minimum': 0}}
    model = CensusTransport('anthropic', [
        ToolCall('record_connection_need', need), Text('Use the card'),
        ToolCall('test_connection', {'ref': 'reports'}), Text('Tested'),
        *[step for args in (free, nested, flat, schemaless, absent)        # one call a turn: each reads the schema afresh
          for step in (ToolCall('propose_named_query', args), Text('Proposed'))],
        ToolCall('try_named_query', optional), Text('Tried')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                app.state.credentials._probe_driver = LocalDriver()
                app.state.credential_introspection._driver = LocalDriver()
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://shapes.test') as api:
                    async def turn(key):
                        response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                                  json={'input': 'Read the reports', 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime.claim('shapes', 1)
                        await kernel.runtime.execute(lease)
                    wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                                          json={'selected_mode': 'work'})).status_code == 200
                    await turn('need')
                    assert (await api.put('/api/credentials/reports', headers=_headers(), json={
                        'value': sql_database.credential.reveal(), 'kind': 'postgresql', 'destination': need['destination'],
                        'expected_revision': None})).status_code == 204
                    await turn('test')
                    assert (await api.post('/api/credentials/reports/dedicated', headers=_headers(), json={
                        'dedicated': True, 'expected_revision': 0, 'expected_mark': 0})).status_code == 204
                    for key in ('free', 'nested', 'flat', 'schemaless', 'absent'):
                        await turn(key)
                    answers = [json.loads(text) for text in _tool_results(model, 'propose_named_query')]
                    staged, nested_, flat_, bare_, absent_ = answers
                    assert staged['ok'] is True and staged['name'] == 'ask_database', staged
                    record = json.loads(next((products.store()._find(wid) / 'design' / 'kept-queries').glob('q-*.json')).read_text())
                    assert record['declaration']['query']['tables'] == {key: tables[key] for key in sorted(tables)}
                    shape = 'tables maps each schema.table to a list of its column names'
                    for refused in (nested_, flat_):
                        assert refused['ok'] is False and shape in refused['error'], refused
                        assert 'has no column' not in refused['error'] and 'mappingproxy' not in refused['error']
                    assert bare_['ok'] is False and f'name it {schema}.regions' in bare_['error'], bare_
                    assert absent_['ok'] is False and f'has no table invoices' in absent_['error'], absent_
                    assert 'regions' in absent_['error'], 'the refusal lists the tables the schema has'
                    await turn('try')
                    tried = _answer(_tool_results(model, 'try_named_query')[-1])
                    assert tried['ok'] is True and tried['rows_read'] is True, tried
                    assert sorted(row['label'] for row in tried['rows']) == ['one', 'three', 'two'], 'the filter left out'
    from test_api import on_the_host
    try:
        on_the_host(root, scenario())
    finally:
        admin.execute(pgsql.SQL("DROP TABLE {}.regions").format(quoted))

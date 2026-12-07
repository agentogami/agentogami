"""at run time: a delivered agent's named query with an optional filter, through dispatch and KeptQueryReads.

Left out, the filter is dropped and the tenant predicate still holds; given, it filters; a missing REQUIRED parameter is refused
by the tool's own input model before any read."""
import json
from dataclasses import asdict

import httpx
import pytest
from psycopg import sql as pgsql

from test_api import ALICE, BOB, api_db, on_the_host, token_values  # noqa: F401
from test_credential_introspection import sql_database  # noqa: F401
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import NamedQuery, PostgresDriver, SqlBinding
from agentogami.contracts import Principal, PrincipalKind, SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.buildspec_candidate import stage_kept_query
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


def _results(model):
    request = json.loads(model.requests[-1].body)
    return [block['content'] if isinstance(block['content'], str) else block['content'][0]['text']
            for message in request['messages'] for block in message.get('content', [])
            if isinstance(block, dict) and block.get('type') == 'tool_result']


@pytest.mark.postgres
def test_a_left_out_optional_filter_reads_the_tenants_rows_and_a_missing_required_one_is_refused(
        api_db, sql_database, tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp('oq')
    root = credential_root(tmp_path)
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('tools.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u2'])
    settings = settings_for(api_db, tmp_path, root)
    owner = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER,
                      scopes=frozenset({'credentials.write'}))
    products = ProductServices(root / 'workspaces')
    wid = products.create(owner)
    destination = sql_database.binding.destination
    schema = destination.schema
    binding = SqlBinding(owner.client_id, owner.tenant_id, owner.subject_id, SecretRef(secret='orders'), '0', destination)
    query = NamedQuery('labels', f'SELECT tenant_id, total, label FROM {schema}.orders '
                       'WHERE (%(label)s IS NULL OR label = %(label)s) AND total >= %(minimum)s',
                       {'label': str, 'minimum': int}, True, 'tenant_id', 10, 5000, optional=frozenset({'label'}))
    record = stage_kept_query(products, owner, wid, root, binding, query, version=1)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [record['module']]}))
    sql_database.admin.execute(pgsql.SQL("UPDATE {}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'").format(
        pgsql.Identifier(schema)))
    import agentogami.adapters.sql as sql_adapter
    from agentogami.hosts import kept_query_reads

    class LocalDriver(PostgresDriver):
        def __init__(self):
            super().__init__(dev=True)
    monkeypatch.setattr(sql_adapter, 'PostgresDriver', LocalDriver)
    monkeypatch.setattr(kept_query_reads, 'PostgresDriver', LocalDriver)
    model = CensusTransport('anthropic', [ToolCall('labels', {'minimum': 0}), ToolCall('labels', {'label': 'two', 'minimum': 0}),
                                          ToolCall('labels', {'label': 'two'}), Text('Read complete')])
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    assert (await client.put('/api/credentials/orders', headers=ALICE, json={
                        'value': sql_database.credential.reveal(), 'kind': 'postgresql', 'expected_revision': None,
                        'destination': asdict(destination)})).status_code == 204
                    response = await client.post('/api/sessions/optional/runs', headers=BOB,
                                                 json={'input': 'Which orders?', 'request_key': 'optional'})
                    assert response.status_code == 202, response.text
                    [lease] = await kernel.runtime._claim_for_worker('optional', 1)
                    await kernel.runtime.execute(lease)
                    every, one, missing = _results(model)
                    rows = lambda text: json.loads(next(line for line in text.splitlines() if line.startswith('{')))['rows']
                    assert sorted(row['label'] for row in rows(every)) == ['one', 'three', 'two'], 'only tenant t1, no filter'
                    assert [row['label'] for row in rows(one)] == ['two']
                    assert 'minimum' in missing and ('missing' in missing.lower() or 'required' in missing.lower()), missing
    on_the_host(root, scenario())

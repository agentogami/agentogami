"""(1), (4), (5): a delivered agent's free-SQL tool at run time, through dispatch and the kept-query host (KeptQueryReads).

One run of the real kernel with a scripted model: the tool is an ordinary READ (no approval, no operation row), its SQL is in
the call the run's history keeps and dispatch audits, the uc08-15 name reaches the database only as a bind, the salary table
the login can read is refused before any I/O, and the client's mark is read again at each call: unmarked, the next call is
refused by name and nothing is read."""
import json
from dataclasses import asdict
from types import SimpleNamespace

import httpx
import pytest
from psycopg import sql as pgsql
from sqlalchemy import select

from test_api import ALICE, BOB, api_db, on_the_host, token_values  # noqa: F401
from test_credential_introspection import sql_database  # noqa: F401
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import PostgresDriver, SqlBinding, SqlDestination
from agentogami.adapters.sql.free import FreeSqlAccess
from agentogami.contracts import EventType, Principal, PrincipalKind, SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.buildspec_candidate import stage_kept_query
from agentogami.hosts.client import load_client
from agentogami.hosts.kept_query_reads import free_sql_refusal
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


def test_free_sql_refuses_mysql_and_a_website_visitor_before_any_io():
    mysql = SqlBinding('c', 't', 's', SecretRef(secret='db'), '0', SqlDestination('db.example.com', 3306, 'shop', 'shop', 'mysql'))
    postgres = SqlBinding('c', 't', 's', SecretRef(secret='db'), '0', SqlDestination('db.example.com', 5432, 'shop', 'public'))
    staff = SimpleNamespace(subject_id='u2')
    assert free_sql_refusal(mysql, staff) == 'free_sql_postgres_only'
    assert free_sql_refusal(postgres, staff) is None
    for visitor in ('widget-user:144', 'widget-visitor:abc'):
        assert free_sql_refusal(postgres, SimpleNamespace(subject_id=visitor)) == 'free_sql_visitor_refused'


def _results(model):
    request = json.loads(model.requests[-1].body)
    found = []
    for message in request['messages']:
        for block in message.get('content', []):
            if isinstance(block, dict) and block.get('type') == 'tool_result':
                text = block['content'][0]['text']
                found.append(json.loads(next(line for line in text.splitlines() if line.startswith('{'))))
    return found


@pytest.mark.postgres
def test_a_free_sql_call_is_a_dispatched_read_that_binds_values_refuses_the_salary_table_and_rereads_the_mark(
        api_db, sql_database, tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp('fr')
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
    binding = SqlBinding(owner.client_id, owner.tenant_id, owner.subject_id, SecretRef(secret='reports'), '0', destination)
    access = FreeSqlAccess('ask_database', {f'{schema}.orders': ('tenant_id', 'total', 'label')})
    record = stage_kept_query(products, owner, wid, root, binding, access, version=1)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [record['module']]}))
    admin, quoted = sql_database.admin, pgsql.Identifier(schema)
    admin.execute(pgsql.SQL("CREATE TABLE {}.staff_salaries (staff_id integer, salary integer)").format(quoted))
    admin.execute(pgsql.SQL("GRANT SELECT ON {}.staff_salaries TO {}").format(quoted, pgsql.Identifier(sql_database.role)))
    admin.execute(pgsql.SQL("INSERT INTO {}.orders VALUES ('t1', 70, 'O''Neill; Hale Joinery')").format(quoted))
    import agentogami.adapters.sql as sql_adapter
    from agentogami.hosts import kept_query_reads
    statements = []

    class ObservedDriver(PostgresDriver):   # only the network seam: the local test database, dev TLS rules
        def __init__(self):
            super().__init__(dev=True)

        async def read(self, destination, credential, query, statement, bound, **kwargs):
            statements.append((statement, dict(bound)))
            return await super().read(destination, credential, query, statement, bound, **kwargs)
    monkeypatch.setattr(sql_adapter, 'PostgresDriver', ObservedDriver)
    monkeypatch.setattr(kept_query_reads, 'PostgresDriver', ObservedDriver)
    asked = f'SELECT count(*) AS orders, sum(o.total) AS total FROM {schema}.orders o WHERE o.label = %(customer)s'
    salary = f'SELECT s.salary FROM {schema}.staff_salaries s'
    model = CensusTransport('anthropic', [
        ToolCall('ask_database', {'sql': asked, 'parameters': {'customer': "O'Neill; Hale Joinery"}}),
        ToolCall('ask_database', {'sql': salary, 'parameters': {}}), Text('Read complete'),
        ToolCall('ask_database', {'sql': asked, 'parameters': {'customer': "O'Neill; Hale Joinery"}}), Text('Unmarked')])
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    assert (await client.put('/api/credentials/reports', headers=ALICE, json={
                        'value': sql_database.credential.reveal(), 'kind': 'postgresql', 'expected_revision': None,
                        'destination': asdict(destination)})).status_code == 204

                    async def mark(value, seen):
                        response = await client.post('/api/credentials/reports/dedicated', headers=ALICE,
                                                     json={'dedicated': value, 'expected_revision': 0, 'expected_mark': seen})
                        assert response.status_code == 204, response.text
                    await mark(True, 0)
                    tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                    read = next(tool for tool in tools if tool.name == 'ask_database')
                    assert read.effect.value == 'read' and read.version == record['version']
                    assert set(read.input_model.model_fields) == {'sql', 'parameters'}

                    async def run(key):
                        response = await client.post(f'/api/sessions/{key}/runs', headers=BOB,
                                                     json={'input': 'How many orders did that customer place?', 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                        return lease
                    lease = await run('free-sql')
                    found, refused = _results(model)
                    assert found['ok'] and found['rows'] == [{'orders': 1, 'total': 70}] and found['untrusted'], found
                    assert (refused['ok'], refused['error']) == (False, 'sql_table_not_approved')
                    assert 'approved' in refused['message'] and refused['rows'] == []
                    assert len(statements) == 1, 'the salary statement never reached the database'
                    statement, bound = statements[0]
                    assert bound['customer'] == "O'Neill; Hale Joinery" and "O'Neill" not in statement
                    assert (await client.get('/api/approvals', headers=BOB)).json() == [], 'a READ asks no approval'
                    async with host.units(lease.scope) as uow:
                        operations = (await uow.session.execute(select(tables.operations).where(
                            tables.operations.c.run_id == lease.run_id))).all()
                        history = json.dumps((await uow.session.execute(select(tables.messages.c.payload).where(
                            tables.messages.c.run_id == lease.run_id))).scalars().all())
                        audited = (await uow.session.execute(select(tables.outbox_events.c.payload).where(
                            tables.outbox_events.c.run_id == lease.run_id,
                            tables.outbox_events.c.type == EventType.TOOL_AUDITED.value))).scalars().all()
                    assert operations == []
                    assert json.dumps(asked)[1:-1] in history and json.dumps(salary)[1:-1] in history, \
                        'the SQL the model sent is the call the run keeps'
                    assert [event['tool'] for event in audited] == ['ask_database', 'ask_database']
                    assert sql_database.credential.reveal() not in model.requests[-1].body.decode()
                    # the client unmarks the login: the next call is refused at the call, by name, and reads nothing
                    await mark(False, 1)
                    await run('free-sql-unmarked')
                    assert _results(model)[-1]['error'] == 'free_sql_not_dedicated' and len(statements) == 1
    try:
        on_the_host(root, scenario())
    finally:
        admin.execute(pgsql.SQL("DROP TABLE {}.staff_salaries").format(quoted))


@pytest.mark.postgres
def test_review_1_go_live_tests_a_free_sql_login_with_the_stricter_grant_check_and_a_named_query_login_as_before(
        api_db, sql_database, tmp_path, monkeypatch):
    """(6) as amended after review 1 (7): the served agent's credential test the deployer calls for a login a free-SQL
    access reads (`?free_sql=true`) refuses a login holding pg_read_all_data; the same login passes the ordinary test, so a
    live named-query agent on it keeps working."""
    from test_sealed_credentials import credential_api
    import agentogami.adapters.sql as sql_adapter

    class LocalDriver(PostgresDriver):
        def __init__(self):
            super().__init__(dev=True)
    monkeypatch.setattr(sql_adapter, 'PostgresDriver', LocalDriver)
    root = credential_root(tmp_path)
    admin, login = sql_database.admin, pgsql.Identifier(sql_database.role)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            assert (await client.put('/api/credentials/reports', headers=ALICE, json={
                'value': sql_database.credential.reveal(), 'kind': 'postgresql', 'expected_revision': None,
                'destination': asdict(sql_database.binding.destination)})).status_code == 204
            for query in ('', '?free_sql=true'):
                tested = await client.post('/api/credentials/reports/test' + query, headers=ALICE)
                assert tested.status_code == 200 and tested.json()['ok'] is True, (query, tested.text)
            admin.execute(pgsql.SQL('GRANT pg_read_all_data TO {}').format(login))
            try:
                plain = await client.post('/api/credentials/reports/test', headers=ALICE)
                strict = await client.post('/api/credentials/reports/test?free_sql=true', headers=ALICE)
            finally:
                admin.execute(pgsql.SQL('REVOKE pg_read_all_data FROM {}').format(login))
            assert plain.json()['ok'] is True
            assert strict.json() == {'ok': False, 'error': 'credential_not_readonly'}
    on_the_host(root, scenario())

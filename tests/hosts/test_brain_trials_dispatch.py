"""RF-18 (review finding B1): try_named_query through real dispatch, the real credential custody and a real read-only database.

Turn 1, on a login not marked as only this client's (review finding 1): the three forged tenant-column forms and an honest
query are checked and none is read. Turn 2, after the client marks it: the scripted model tries draft queries: a right one (real rows of its own tenant, never the
other tenant's), one with a wrong column (named from the real schema, no read), two that try to write (a data-modifying CTE and
FOR UPDATE: refused by the read-only transaction, the table unchanged) and one with a limit of 1 (one row, capped). Every try is
a READ (no operation row) and its result is labelled untrusted data."""
import asyncio
import json
import re

import pytest
from psycopg import sql as pgsql
from sqlalchemy import select

from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401  (fixtures)
from test_brain_connection_services import composed, connection_root, credential
from test_credential_introspection import sql_database as connection_database  # noqa: F401  (fixture)
from wiring_harness import edit_yaml
from agentogami.hosts.product import ProductServices
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.state import tables
from agentogami.testing.census import Text, ToolCall

pytestmark = pytest.mark.postgres

TRY = {'credential': 'orders', 'sql': 'SELECT tenant_id, total, label FROM orders WHERE total > %(floor)s',
       'parameters': {'floor': 'int'}, 'tenant_column': 'tenant_id', 'row_cap': 5, 'examples': {'floor': 5}}


WRITES = ('WITH gone AS (DELETE FROM orders RETURNING tenant_id, total, label) SELECT tenant_id, total, label FROM gone '
          'WHERE total > %(floor)s',
          'SELECT tenant_id, total, label FROM orders WHERE total > %(floor)s FOR UPDATE')


def _forged(schema):
    """Review finding 1: three ways the brain's own SELECT can produce the tenant column the outer filter tests."""
    return ({**TRY, 'sql': f"SELECT total, label, 't1' AS tenant_id FROM {schema}.orders WHERE total > %(floor)s"},
            {**TRY, 'sql': f'SELECT total, label, %(t)s AS tenant_id FROM {schema}.orders WHERE total > %(floor)s',
             'parameters': {'floor': 'int', 't': 'str'}, 'examples': {'floor': 5, 't': 't1'}},
            {**TRY, 'sql': f'SELECT o.total, o.label, m.tenant_id FROM {schema}.orders o, '
                           f'(SELECT DISTINCT tenant_id FROM {schema}.orders) m WHERE o.total > %(floor)s'})


def _returns(model, count):
    request = json.loads(model.requests[-1].body)
    texts = [block['content'][0]['text'] for message in request['messages'] for block in message.get('content', [])
             if isinstance(block, dict) and block.get('type') == 'tool_result'][-count:]
    for text in texts:
        assert text.startswith('<untrusted_tool_result source="try_named_query">'), text[:120]
    return request, [json.loads(next(line for line in text.splitlines() if line.startswith('{'))) for text in texts]


def test_a_try_reads_real_rows_of_its_tenant_refuses_writes_and_names_schema_problems(api_db, connection_database, tmp_path):
    root = connection_root(tmp_path)
    edit_yaml(root / 'agent.yaml', lambda raw: raw['tools'].update(modules=['brain.connection_tools', 'brain.trial_tools']))
    # The test login's search path does not hold the fixture's schema, so the SQL names it, as a client's may
    schema = connection_database.binding.destination.schema
    named = {**TRY, 'sql': TRY['sql'].replace('FROM orders', f'FROM {schema}.orders')}
    forged = _forged(schema)
    shared = (ToolCall('test_connection', {'ref': 'orders'}), *(ToolCall('try_named_query', args) for args in forged),
              ToolCall('try_named_query', named), Text('Tried on the shared login.'))
    dedicated = (ToolCall('try_named_query', named),
                 ToolCall('try_named_query', {**named, 'sql': f'SELECT tenant_id, amount FROM {schema}.orders WHERE total > %(floor)s'}),
                 *(ToolCall('try_named_query', {**named, 'sql': sql.replace('FROM orders', f'FROM {schema}.orders')})
                   for sql in WRITES),
                 ToolCall('try_named_query', {**named, 'limit': 1}),
                 Text('Tried.'))
    table = pgsql.Identifier(schema)

    def rows():
        return connection_database.admin.execute(pgsql.SQL('SELECT * FROM {}.orders ORDER BY total').format(table)).fetchall()

    async def turn(kernel, actor, wid, key):
        attribution = WorkspaceAttribution(workspace_id=wid, client_id=actor.client_id, tenant_id=actor.tenant_id,
                                           subject_id=actor.subject_id, kind='user')
        run_id = await kernel.runtime._start_authenticated(actor, f'brain:{wid}', 'Try the query', key, _workspace=attribution)
        [lease] = await kernel.runtime.claim('trial-host', 1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as conn:
            operations = list((await conn.execute(select(tables.operations).where(
                tables.operations.c.run_id == run_id))).mappings())
        assert operations == [], 'a try is a READ: no write operation exists'
        return run_id

    async def scenario():
        from agentogami.capabilities.web.outbound import client_data_read
        async with composed(api_db, tmp_path, root, (*shared, *dedicated)) as (client, app, kernel, actor, wid, model, metadata):
            assert (await client.put('/api/credentials/orders', headers=ALICE,
                                     json=credential(connection_database))).status_code == 204
            connection_database.admin.execute(pgsql.SQL("INSERT INTO {}.orders VALUES (%s, 15, 'mine'), (%s, 25, 'also mine')")
                                              .format(table), (actor.tenant_id, actor.tenant_id))
            before = rows()
            # Turn 1, the login not marked as only this client's: every form is checked, none is read
            first = await turn(kernel, actor, wid, 'try-shared')
            request, answers = _returns(model, 4)
            for answer in answers:
                assert answer['rows_read'] is False and 'rows' not in answer, answer
                assert answer['note'].startswith('No row was read: this connection is not marked'), answer
            assert not client_data_read(first), 'nothing was read, so the run stayed open'
            shown = json.dumps(answers, ensure_ascii=False)   # no \u20ac: its last character would stand beside a figure
            # 900 as a whole number: the answers also hold random hex ids, and three digits inside one are no row
            for value in ('victim', '(?<![0-9a-f])900(?![0-9a-f])', 'tenant-a', 'mine'):
                assert not re.search(value, shown), f'a row ({value}) of a shared database reached the brain'
            # Turn 2, the client marks the database as theirs alone
            marked = await client.post('/api/credentials/orders/dedicated', headers=ALICE,
                                       json={'dedicated': True, 'expected_revision': 0, 'expected_mark': 0})
            assert marked.status_code == 204, marked.text
            second = await turn(kernel, actor, wid, 'try-dedicated')
            request, (good, wrong, cte, lock, limited) = _returns(model, 5)
            assert good['ok'] is True and good['rows_read'] is True and good['names'] == {'checked': True}, good
            assert good['statement'].startswith('SELECT * FROM (' + named['sql'] + ') AS __agentogami_rows WHERE "tenant_id"')
            assert good['rows'] == [{'tenant_id': actor.tenant_id, 'total': 15, 'label': 'mine'},
                                    {'tenant_id': actor.tenant_id, 'total': 25, 'label': 'also mine'}], good
            assert 'kept in this conversation\'s record until the workspace is deleted' in good['note']
            assert wrong['ok'] is False and 'the table orders has no column amount' in wrong['problems'] and not wrong['rows_read']
            for refused in (cte, lock):
                assert refused['ok'] is False and refused['stage'] == 'read' and refused['rows_read'] is False, refused
            assert limited['row_count'] == 1 and limited['capped'] is True and limited['limit'] == 1
            assert client_data_read(second), 'the host marked the run that read rows (review finding 2)'
            assert connection_database.credential.reveal() not in json.dumps(request)
            assert rows() == before, 'the client database changed'
            # Whoever writes a test question is given the values that answered, from the engine's own record: not the try that was
            # refused or wrote, never for another person's workspace, and nothing new is stored for it
            from agentogami.hosts.tried_values import tried_values
            products = ProductServices(tmp_path / 'connections-workspaces')
            assert await tried_values(kernel, products, actor, wid) == ({'floor': 5},)
            stranger = actor.model_copy(update={'subject_id': 'someone-else'})
            assert await tried_values(kernel, products, stranger, wid) == ()
            # Every try left one receipt in the workspace file store, written by the host from what
            # ran; its id is in the try's result, and the receipts hold no row value and no secret
            ids = [answer['receipt']['id'] for answer in (*answers, good, wrong, cte, lock, limited)]
            from brain.project_record import ProjectRefused
            from agentogami.hosts import trial_receipts
            from agentogami.hosts.project_record import tried_evidence

            def store():   # a new store over the same folder: what a restarted process reads
                return ProductServices(tmp_path / 'connections-workspaces').owned(actor, wid)
            receipts, folded = await asyncio.to_thread(lambda: trial_receipts.read_receipts(store(), wid))
            assert folded == 0 and [receipt['id'] for receipt in receipts] == ids, 'one receipt per try, in order'
            outcomes = [(r['outcome'], r['reason']) for r in receipts]
            assert outcomes[:6] == [('cannot_run_here', 'shared_database')] * 4 + [('passed', None),
                                                                                  ('failed', 'check_problems')], outcomes
            assert [o for o, _ in outcomes[6:8]] == ['failed', 'failed'] and outcomes[8] == ('passed', None), outcomes
            assert receipts[4]['facts'] == {'columns': ['tenant_id', 'total', 'label'], 'row_count': 2, 'capped': False,
                                            'limit': 5}, receipts[4]
            assert receipts[4]['content_hash'] == trial_receipts.named_query_hash(named)
            assert {r['run_id'] for r in receipts[:4]} == {first} and {r['run_id'] for r in receipts[4:]} == {second}
            text = await asyncio.to_thread(
                lambda: (store()._find(wid) / trial_receipts.RECEIPTS_PATH).read_text(encoding='utf-8'))
            for value in ('also mine', '"mine"', connection_database.credential.reveal()):
                assert value not in text, f'a row value or the secret ({value[:4]}...) reached a receipt'

            def lookup(receipt_id):
                return trial_receipts.find_receipt(store(), wid, receipt_id)
            assert await tried_evidence(kernel.host.units, actor, wid, ids[4], receipts=lookup) == ('receipt', ids[4])
            # Review WS-C C1 still holds: the run ids, the call's own words and the dry_run keyword are not evidence, nor is a
            # made-up receipt id
            for raw in ('dry_run', 'dry run', first, second, 'try_named_query', 'tr_' + '0' * 12):
                with pytest.raises(ProjectRefused, match='is in this agent\'s records'):
                    await tried_evidence(kernel.host.units, actor, wid, raw, receipts=lookup)
    on_the_host(root, scenario())

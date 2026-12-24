"""04.88 source acceptance: an owned connection becomes an approved fixed READ.

Reuse the reviewed packaged host, credential card, native sandbox and kept-query
fixtures. stage_kept_query is the existing trusted operator *draft* boundary;
only the subsequent consumed HTTP build approval activates its exact bytes.
No installed-wheel, UI, driver-matrix or crash-acceptance claim is made here.
"""

# test_t0518_consumed_native_approval_builds_and_executes_registered_agent, with
# changes: carry one real connection and native task into its exact kept READ.
from datetime import datetime, timedelta, timezone
from dataclasses import asdict
import hashlib
import inspect
import json

import httpx
import pytest
from psycopg import sql as pgsql
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values
from test_api import no_network
from test_credential_introspection import sql_database
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import NamedQuery, PostgresDriver, SqlBinding
from agentogami.capabilities.exec.journal import journal
from agentogami.capabilities.exec.rpc import rpc
from agentogami.contracts import EffectClass, SecretRef, SpecRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.buildspec_candidate import stage_kept_query
from agentogami.hosts.client import load_client
from agentogami.hosts.credential_schema import sealed
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = [pytest.mark.postgres, pytest.mark.docker]


@pytest.fixture
def database_journey_client(tmp_path_factory, monkeypatch):
    # Reuse the exact reviewed packaged client fixture, under a short Windows
    # path so its generated fixed-query package stays below pathname limits.
    return brain_client.__wrapped__(tmp_path_factory.mktemp('dc'), monkeypatch)


def _tool_results(model, name):
    messages = json.loads(model.requests[-1].body)['messages']
    ids = {call['id'] for message in messages for call in message.get('content', [])
        if isinstance(call, dict) and call.get('type') == 'tool_use' and call.get('name') == name}
    return [block['content'] if isinstance(block['content'], str) else block['content'][0]['text']
        for message in messages for block in message.get('content', [])
        if isinstance(block, dict) and block.get('type') == 'tool_result' and block['tool_use_id'] in ids]


def unmarked(text):
    """A tool's answer without the platform's mark around a stranger's words (`ToolSpec.untrusted`), as it is when it has none."""
    return text.split('\n\n', 1)[1].rsplit('\n</untrusted_tool_result>', 1)[0] if text.startswith('<untrusted_tool_result') else text


def _tool_answers(model, name):
    return [json.loads(unmarked(text)) for text in _tool_results(model, name)]


def test_database_design_journey_binds_original_connection_task_and_approved_fixed_read(
        brain_api_db, database_journey_client, sql_database, tmp_path_factory, monkeypatch, caplog):
    tmp = tmp_path_factory.mktemp('dj')
    brain_client = database_journey_client
    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        raw['identity']['tokens'][0].update(client_staff=True, scopes=[
            'tools.read', 'tools.execute', 'tasks.read', 'tasks.write',
            'workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write'])
    edit_yaml(brain_client / 'deploy/dev.yaml', configure)
    # The existing fixture pins a cached image. This case acquires no image,
    # installs no package, creates no broker and changes no shared lifecycle.
    sandbox = configured_task_sandbox()
    settings = settings_for(brain_api_db, tmp, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp / 'workspaces')
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    destination = sql_database.binding.destination
    sql_database.admin.execute(pgsql.SQL("UPDATE {}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'")
        .format(pgsql.Identifier(destination.schema)))
    fixed_sql = f'SELECT tenant_id,total FROM {destination.schema}.orders WHERE total > %(floor)s ORDER BY total'
    query = NamedQuery('order_totals', fixed_sql, {'floor': int}, True, 'tenant_id', 2, 2000)
    need = {'ref': 'orders', 'service': 'Order database', 'kind': 'postgresql',
        'scope': 'Read order totals', 'destination': asdict(destination)}
    goal = 'Explore order totals through the approved read-only database.'
    execution_scope = {'goal': goal, 'image_digest': sandbox.image_digest,
        'egress_hosts': [f'{destination.host}:{destination.port}'], 'credential_refs': ['orders'],
        'package_index': None, 'packages': [],
        'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    capture, reads = {}, []

    class LocalDriver(PostgresDriver):
        """Only redirect native network policy to the synthetic loopback DB."""
        def __init__(self):
            super().__init__(dev=True)
        async def read(self, destination, credential, query, statement, bound, **kwargs):
            reads.append((destination, query, statement, None if bound is None else dict(bound)))
            return await super().read(destination, credential, query, statement, bound, **kwargs)
    from agentogami.hosts import sql_tools, kept_query_reads
    monkeypatch.setattr(sql_tools, 'PostgresDriver', LocalDriver)
    monkeypatch.setattr(kept_query_reads, 'PostgresDriver', LocalDriver)

    async def create_task(_):
        return ToolCall('create_task', {'objective': goal, 'constraints': [], 'done_criteria': [],
            'limits': {'spend': 1_000_000, 'max_runs': 1}, 'scope': ['run_code', 'sql_explore'],
            'execution_scope': execution_scope})

    async def explore(_):
        code = f"from agentogami_tools import call\nprint(call('sql_explore',ref='orders',sql={fixed_sql!r},parameters={{'floor':0}}))"
        return ToolCall('run_code', {'task': capture['task'], 'code': code})

    async def build(_):
        content = products.store().read_file(capture['wid'], 'design/proposed-spec.json')
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'],
            'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})

    draft = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer using the approved order totals.',
        'dials': {'max_cost_usd': 0.5}, 'registered_tools': [{'name': query.name, 'version': 1}]})
    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': 'Read order totals with a fixed query'}),
        ToolCall('record_connection_need', need), Text('Use the connection card'),
        ToolCall('test_connection', {'ref': 'orders'}),
        ToolCall('introspect_database', {'ref': 'orders'}), Text('Schema inspected'),
        ToolCall('sql_explore', {'ref': 'orders', 'sql': fixed_sql, 'parameters': {'floor': 0}}),
        Text('Rows require an approved execution task'), create_task, Text('Task approved'),
        explore, Text('Exploration complete'), ToolCall('propose_spec', {'spec': draft}),
        Text('Proposal recorded'),
        # The query is tried (the proposed arguments, one example) before the build that adds it
        ToolCall('try_named_query', {'credential': 'orders', 'sql': fixed_sql, 'parameters': {'floor': 'int'},
                                     'tenant_column': 'tenant_id', 'row_cap': 2, 'timeout_ms': 2000, 'examples': {'floor': 0}}),
        Text('Tried'), build, Text('Build complete'),
        ToolCall(query.name, {'floor': 0}), Text('Customer answer'),
        ToolCall(query.name, {'floor': 0, 'sql': 'SELECT 900', 'ref': 'other'}), Text('Override refused')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        # No Composer patch or seeded success/approval can replace this real
        # explicit host activation. Retain the failing missing-port boundary.
        assert '_sql_exploration' in inspect.signature(open_kernel).parameters, \
            '04.88 assembled host has no explicit trusted SQL exploration opt-in'
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=sandbox, _sql_exploration=True) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                app.state.credentials._probe_driver = LocalDriver()
                app.state.credential_introspection._driver = LocalDriver()
                actor = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://journey.test') as api:
                    async def execute(run_id):
                        [lease] = await kernel.runtime.claim('database-journey', 1)
                        assert lease.run_id == run_id
                        await kernel.runtime.execute(lease)
                    async def turn(key, *, target=False):
                        path = (f"/api/workspaces/{capture['wid']}/agent/runs" if target else
                            f"/api/sessions/brain:{capture['wid']}/runs")
                        response = await api.post(path, headers=_headers(), json={'input': goal, 'request_key': key})
                        assert response.status_code == 202, response.text
                        run_id = response.json()['run_id']
                        await execute(run_id)
                        return run_id
                    async def rows(table, *where):
                        async with host.engine.connect() as connection:
                            return [dict(row) for row in (await connection.execute(select(table).where(*where))).mappings()]
                    async def approve(run_id, tool):
                        pending = await api.get('/api/approvals', headers=_headers())
                        [approval] = [item for item in pending.json() if item['run_id'] == run_id]
                        assert approval['tool'] == tool
                        response = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                            json={'decision': 'approve', 'revision': approval['revision']})
                        assert response.status_code == 200, response.text
                        await execute(run_id)
                        [stored] = await rows(tables.approvals, tables.approvals.c.approval_id == approval['approval_id'])
                        assert stored['status'] == 'consumed'
                        return approval

                    created = await api.post('/api/workspaces', headers=_headers(), json={})
                    assert created.status_code == 201, created.text
                    wid = capture['wid'] = created.json()['workspace_id']
                    mode = await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                        json={'selected_mode': 'work'})
                    assert mode.status_code == 200, mode.text
                    need_run = await turn('need')
                    transcript = await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())
                    [card] = [part for message in transcript.json()['messages'] for part in message['parts']
                        if part['kind'] == 'credential_request']
                    assert card['need'] == need
                    assert 'orders' in products.store().read_file(wid, 'connections.md')
                    [need_op] = await rows(tables.operations, tables.operations.c.run_id == need_run,
                        tables.operations.c.tool == 'record_connection_need')
                    assert need_op['status'] == 'succeeded' and need_op['args'] == need
                    response = await api.put('/api/credentials/' + card['need']['ref'], headers=_headers(),
                        json={'value': sql_database.credential.reveal(), 'kind': card['need']['kind'],
                            'destination': card['need']['destination'], 'expected_revision': None})
                    assert response.status_code == 204 and response.content == b''
                    [credential] = await rows(sealed)
                    assert (credential['client_id'], credential['tenant_id'], credential['owner_subject_id'],
                        credential['ref'], credential['revision'], credential['destination']) == (
                        actor.client_id, 't1', 'u1', 'orders', 0, asdict(destination))
                    await turn('metadata')
                    listing = (await api.get('/api/credentials', headers=_headers())).json()['credentials']
                    assert listing[0]['verified_read_only_at'] is not None
                    metadata = json.loads(_tool_results(model, 'introspect_database')[-1])
                    assert metadata['untrusted'] and metadata['ok'], metadata.get('error')
                    [orders] = [table for schema in metadata['metadata']['schemas'] for table in schema['tables']
                        if table['name'] == 'orders']
                    assert orders['row_count'] == 4 and 'rows' not in orders
                    reads.clear()
                    refused = await turn('unapproved')
                    assert reads == [] and not await rows(rpc, rpc.c.run_id == refused)
                    assert 'rows_not_approved' in _tool_results(model, 'sql_explore')[-1]
                    assert not await rows(tasks)
                    created_run = await turn('task')
                    assert not await rows(tasks) and reads == []
                    task_approval = await approve(created_run, 'create_task')
                    [task] = await rows(tasks)
                    [task_op] = await rows(tables.operations, tables.operations.c.run_id == created_run)
                    assert task['execution_scope_operation'] == task_op['op_id']
                    assert task_op['approval_id'] == task_approval['approval_id']
                    assert task_op['digest'] == task_approval['digest']
                    assert task_op['args']['execution_scope'] == execution_scope
                    assert task['owner_subject_id'] == actor.subject_id
                    assert task['source_message'] == {'run_id': created_run, 'idx': 0, 'part': 0}
                    capture['task'] = task['task_id']
                    explored = await turn('explore')
                    [code_op] = await rows(tables.operations, tables.operations.c.run_id == explored,
                        tables.operations.c.tool == 'run_code')
                    assert code_op['status'] == 'succeeded', code_op['status']
                    output = code_op['receipt']['destination']['stdout_excerpt']
                    assert "'total': 10" in output and "'total': 20" in output and "'untrusted': True" in output
                    [nested] = await rows(rpc, rpc.c.run_id == explored)
                    assert nested['tool'] == 'sql_explore' and nested['state'] == 'completed'
                    assert nested['args'] == {'ref': 'orders', 'sql': fixed_sql, 'parameters': {'floor': 0}}
                    assert len(reads) == 1 and reads[0][0] == destination
                    [launch] = await rows(journal, journal.c.op_id == code_op['op_id'])
                    assert launch['network_mode'] == 'none' and launch['request']['egress_hosts'] == []
                    binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id,
                        SecretRef(secret=credential['ref']), str(credential['revision']), destination)
                    candidate = stage_kept_query(products, actor, wid, brain_client, binding, query, version=1)
                    assert products.store().status(wid).get('spec_ref') is None
                    selected = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                        json={'profile': 'act', 'expected_revision': 0})
                    assert selected.status_code == 200, selected.text
                    await turn('propose')
                    proposal_result = json.loads(_tool_results(model, 'propose_spec')[-1])
                    assert 'spec_hash' in proposal_result, proposal_result
                    await turn('try')
                    tried = json.loads(next(line for line in _tool_results(model, 'try_named_query')[-1].splitlines()
                                            if line.startswith('{')))
                    assert tried['ok'] is True and tried['receipt']['id'], tried
                    build_run = await turn('build')
                    assert products.store().status(wid).get('spec_ref') is None
                    pending = (await api.get('/api/approvals', headers=_headers())).json()
                    [build_card] = [item for item in pending if item['run_id'] == build_run]
                    assert json.loads(build_card['description'])['kept_queries'] == [candidate]
                    build_approval = await approve(build_run, 'brain.build_agent')
                    [build_op] = await rows(tables.operations, tables.operations.c.run_id == build_run)
                    assert build_op['status'] == 'succeeded'
                    manifest = build_op['preconditions']['build_manifest']
                    assert manifest['kept_queries'] == [candidate] and build_op['approval_id'] == build_approval['approval_id']
                    bound = products.store().status(wid)['spec_ref']
                    assert bound == manifest['spec_ref']
                    ref = SpecRef.model_validate(bound)
                    target = await kernel.composer._snapshot(ref)
                    assert target.audience == 'customer' and not target.capabilities
                    assert target.tools.modules == (candidate['module'],)
                    tools, _ = kernel.composer._assembled_tools(ref)
                    assert all(tool.effect is EffectClass.READ for tool in tools)
                    kept = next(tool for tool in tools if tool.name == query.name)
                    assert kept.version == candidate['version'] and set(kept.input_model.model_fields) == {'floor'}
                    assert kept.scopes == frozenset({'tools.read'})
                    before = len(reads)
                    customer_run = await turn('customer', target=True)
                    # Inspect the runtime actually selected by authenticated
                    # workspace admission, rather than directly requesting an
                    # unapproved taskless runtime through the private factory.
                    runtime = kernel._spec_routes._runtimes[(ref.client_id, ref.name, ref.version, ref.spec_hash)]
                    assert runtime._task_starts is None
                    returned = _tool_results(model, query.name)[-1]
                    assert returned.startswith('<untrusted_tool_result source="order_totals">')
                    result = json.loads(next(line for line in returned.splitlines() if line.startswith('{')))
                    assert result['ok'] and result['untrusted'] and result['capped']
                    assert result['rows'] == [{'tenant_id': 't1', 'total': 10}, {'tenant_id': 't1', 'total': 20}]
                    assert len(reads) == before + 1 and reads[-1][1] == query
                    assert reads[-1][0] == binding.destination and reads[-1][3]['__row_cap'] == 3
                    [customer] = await rows(tables.runs, tables.runs.c.run_id == customer_run)
                    assert customer['spec_hash'] == bound['spec_hash'] != kernel.spec_ref.spec_hash
                    await turn('override', target=True)
                    assert len(reads) == before + 1 and 'extra_forbidden' in _tool_results(model, query.name)[-1]
                    evidence = json.dumps([json.loads(request.body) for request in model.requests], default=str)
                    evidence += json.dumps(await rows(tables.messages), default=str)
                    evidence += json.dumps(await rows(tables.outbox_events), default=str)
                    evidence += json.dumps(await rows(rpc), default=str) + json.dumps(launch, default=str) + output + caplog.text
                    for value in (sql_database.credential.reveal(), KEY,
                            *json.loads(sql_database.credential.reveal()).values()):
                        assert value not in evidence
    run_async(scenario())

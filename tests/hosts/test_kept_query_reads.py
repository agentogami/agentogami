"""04.88(5): ordinary customer READ uses owner custody, never EXECUTE/task authority."""
import asyncio
import io
import json
import sys
import zipfile
from dataclasses import asdict, replace

import httpx
import pytest
from psycopg import sql as pgsql
from sqlalchemy import select

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values
from test_credential_introspection import sql_database
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import NamedQuery, PostgresDriver, SqlBinding
from agentogami.contracts import AgentSpec, EffectClass, PolicySpec, Principal, PrincipalKind, SecretRef, SpecRef, SpecRejected
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.buildspec_candidate import stage_kept_query
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import render_project
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import record_revision
from agentogami.kernel.compose.load import spec_hash
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


def _stage(tmp_path):
    folder = tmp_path / 'staging'
    folder.mkdir(exist_ok=True)
    return folder


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['none', 'rotation', 'requester', 'owner', 'policy',
    'final-requester', 'after-read-requester', 'writable', 'wrong-spec', 'extra-parameters',
    'foreign-owner', 'foreign-tenant', 'old-version', 'export', 'tampered-source'])
def test_kept_query_customer_read_uses_exact_spec_and_distinct_credential_owner(api_db, sql_database, tmp_path_factory, monkeypatch, change):
    tmp_path = tmp_path_factory.mktemp('kr')
    root = credential_root(tmp_path)
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('tools.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u2'])
    if change == 'policy':
        edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token.update(roles=['staff'])
            for token in raw['identity']['tokens']])
    if change == 'foreign-tenant':
        edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token.update(account='t2')
            for token in raw['identity']['tokens'] if token['user'] == 'u2'])
    settings = settings_for(api_db, tmp_path, root)
    owner = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        kind=PrincipalKind.USER, scopes=frozenset({'credentials.write'}))
    if change == 'foreign-owner':
        owner = owner.model_copy(update={'subject_id': 'u9'})
    products = ProductServices(root / 'workspaces')
    wid = products.create(owner)
    binding = SqlBinding(owner.client_id, owner.tenant_id, owner.subject_id, SecretRef(secret='orders'),
        '0', sql_database.binding.destination)
    query = NamedQuery('orders', f'SELECT tenant_id,total FROM {binding.destination.schema}.orders WHERE label=%(label)s',
        {'label': str}, True, 'tenant_id', 1, 5000)
    record = stage_kept_query(products, owner, wid, root, binding, query, version=1)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [record['module']]}))
    marker = tmp_path / 'unapproved-source-executed'
    if change == 'tampered-source':
        (root / 'src' / record['module'] / '__init__.py').write_text(record['source'] +
            f"\n__import__('pathlib').Path({str(marker)!r}).write_text('unapproved')\n", encoding='utf-8')
    if change == 'export':
        source = load_client(root, 'dev')
        data = render_project(source.spec, source.deploy, (), client='kept-read-export', audience='customer',
            channels=('authenticated_api',), spec_ref=SpecRef(client_id=settings.client_id, name=source.spec.name,
                version=source.spec.version, spec_hash=spec_hash(source.spec)), staging=_stage(tmp_path),
            kept_queries=(record,))
        root = tmp_path / 'exported'
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(root)
        # Explicit operator installation of this project's existing identity
        # and credential-key references; the exported ZIP contains neither.
        (root / 'deploy/dev.yaml').write_text(json.dumps(source.deploy.model_dump(mode='json')), encoding='utf-8')
        settings = replace(settings, client_root=root)
        sys.modules.pop(record['module'], None)
    sql_database.admin.execute(pgsql.SQL("UPDATE {}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'").format(
        pgsql.Identifier(binding.destination.schema)))
    # Only the native driver network seam is redirected to the local test DB;
    # declaration, policy, dispatch, owner custody and SQL checks remain real.
    import agentogami.adapters.sql as sql_adapter
    calls, revoked = [], set()
    class ObservedDriver(PostgresDriver):
        def __init__(self):
            super().__init__(dev=True)
        async def read(self, *args, **kwargs):
            calls.append(args)
            result = await super().read(*args, **kwargs)
            if change == 'after-read-requester':
                revoked.add('u2')
            return result
    monkeypatch.setattr(sql_adapter, 'PostgresDriver', ObservedDriver)
    from agentogami.hosts import kept_query_reads
    _BoundReads = kept_query_reads._BoundReads
    monkeypatch.setattr(kept_query_reads, 'PostgresDriver', ObservedDriver)
    errors, captures, copied = [], [], []
    original_live, original_scope = _BoundReads._live, _BoundReads._scope
    def observed_live(*args, **kwargs):
        try:
            return original_live(*args, **kwargs)
        except Exception as error:
            errors.append((type(error).__name__, str(error)))
            raise
    async def observed_scope(*args, **kwargs):
        try:
            if change == 'none' and not captures:
                captures.append((args[0], args[2]))
                bound, action = captures[0]
                escaped = await asyncio.create_task(bound.read(action, bound.specs[action.prepared.tool]))
                copied.append(escaped)
            if change == 'wrong-spec':
                args[0].ref = args[0].ref.model_copy(update={'spec_hash': 'another-pinned-spec'})
            return await original_scope(*args, **kwargs)
        except Exception as error:
            errors.append((type(error).__name__, str(error)))
            raise
    monkeypatch.setattr(_BoundReads, '_live', observed_live)
    monkeypatch.setattr(_BoundReads, '_scope', observed_scope)
    arguments = {'label': 'one'}
    if change == 'extra-parameters':
        arguments.update(sql='SELECT 900', credential='another-owner', tenant_id='tenant-b')
    script = [ToolCall('orders', arguments), Text('Read complete')]
    if change == 'old-version':
        script += [ToolCall('orders', arguments), Text('Read new version')]
    model = CensusTransport('anthropic', script)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    response = await client.put('/api/credentials/orders', headers=ALICE,
                        json={'value': sql_database.credential.reveal(), 'kind': 'postgresql',
                            'expected_revision': None, 'destination': asdict(binding.destination)})
                    assert response.status_code == 204, response.text
                    trusted = kernel.composer._authority
                    original_current = trusted.current
                    async def current(client_id, tenant_id, subject_id):
                        value = await original_current(client_id, tenant_id, subject_id)
                        if value is not None and subject_id in revoked:
                            value = replace(value, principal=value.principal.model_copy(update={
                                'scopes': value.principal.scopes - {'tools.read', 'credentials.write'}}))
                        return value
                    monkeypatch.setattr(trusted, 'current', current)
                    if change == 'final-requester':
                        revision = kept_query_reads.current_revision
                        revisions = 0
                        async def after_revision(uow):
                            nonlocal revisions
                            value = await revision(uow)
                            revisions += 1
                            if revisions == 2:  # final credential release check, after initial custody check
                                revoked.add('u2')
                            return value
                        monkeypatch.setattr(kept_query_reads, 'current_revision', after_revision)
                    original_key, armed = host.secrets.resolve, True
                    async def key(ref):
                        nonlocal armed
                        value = await original_key(ref)
                        if ref == KEY_REF and armed:
                            armed = False
                            if change in {'requester', 'owner'}:
                                revoked.add('u2' if change == 'requester' else 'u1')
                            elif change == 'rotation':
                                rotated = await client.put('/api/credentials/orders', headers=ALICE,
                                    json={'value': sql_database.credential.reveal(), 'kind': 'postgresql',
                                        'expected_revision': 0, 'destination': asdict(binding.destination)})
                                assert rotated.status_code == 204
                            elif change == 'policy':
                                async with host.units(scope_of(owner)) as uow:
                                    await record_revision(uow, owner.client_id, PolicySpec(roles={'staff': ['credentials.write']}),
                                        author='kept-read-test', effective_at=kernel.clock())
                        return value
                    monkeypatch.setattr(host.secrets, 'resolve', key)
                    if change == 'writable':
                        sql_database.grant('UPDATE')
                    requester = (await authority.current(settings.client_id,
                        't2' if change == 'foreign-tenant' else 't1', 'u2')).principal
                    assert requester.subject_id != binding.subject_id
                    assert 'credentials.write' not in requester.scopes
                    assert not kernel.spec.capabilities and kernel.spec.audience == 'customer'
                    tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                    read = next(tool for tool in tools if tool.name == 'orders')
                    assert read.effect is EffectClass.READ and read.version == record['version']
                    assert set(read.input_model.model_fields) == {'label'}
                    response = await client.post('/api/sessions/customer-orders/runs', headers=BOB,
                        json={'input': 'Read order one', 'request_key': 'customer-orders'})
                    assert response.status_code == 202, response.text
                    if change == 'old-version':
                        changed = replace(query, sql=query.sql.replace('tenant_id,total', 'tenant_id,total+100 AS total'))
                        newer = stage_kept_query(products, owner, wid, root, binding, changed, version=2)
                        new_spec = AgentSpec.model_validate({**kernel.spec.model_dump(mode='json'),
                            'version': 'new-query-version', 'tools': {'modules': [newer['module']]}})
                        new_ref = await kernel._spec_routes.register(new_spec)
                        new_tools, _ = kernel.composer._assembled_tools(new_ref)
                        assert next(tool for tool in new_tools if tool.name == 'orders').version == newer['version']
                        assert new_ref != kernel.spec_ref
                    [lease] = await kernel.runtime._claim_for_worker('kept-read', 1)
                    await kernel.runtime.execute(lease)
                    assert len(calls) == (1 if change in {'none', 'after-read-requester', 'writable', 'old-version', 'export'} else 0), errors
                    request = json.loads(model.requests[-1].body)
                    returns = [block for message in request['messages'] for block in message.get('content', [])
                        if isinstance(block, dict) and block.get('type') == 'tool_result']
                    if change == 'extra-parameters':
                        assert 'extra_forbidden' in json.dumps(returns)
                        return
                    content = returns[-1]['content'][0]['text']
                    assert content.startswith('<untrusted_tool_result source="orders">')
                    returned = json.loads(next(line for line in content.splitlines() if line.startswith('{')))
                    assert returned['untrusted'], returned
                    succeeds = change in {'none', 'old-version', 'export'}
                    assert returned['ok'] is succeeds, returned
                    assert returned['rows'] == ([{'tenant_id': 't1', 'total': 10}] if succeeds else [])
                    assert (await client.get('/api/approvals', headers=BOB)).json() == []
                    async with host.units(lease.scope) as uow:
                        run = await uow.runs.get(lease.run_id)
                        operations = (await uow.session.execute(select(tables.operations).where(
                            tables.operations.c.run_id == lease.run_id))).all()
                    assert run.spec_hash == kernel.spec_ref.spec_hash
                    assert run.principal.subject_id == 'u2' and operations == []
                    assert sql_database.credential.reveal() not in model.requests[-1].body.decode()
                    assert KEY not in model.requests[-1].body.decode()
                    if change == 'none':
                        assert len(copied) == 1 and not copied[0].ok
                        bound, action = captures[0]
                        escaped = await bound.read(action, read)
                        assert not escaped.ok and len(calls) == 1
                    if change == 'old-version':
                        runtime = await kernel._spec_routes.runtime_for(new_ref)
                        new_run = await runtime._start_authenticated(requester, 'new-orders', 'Read new order', 'new-orders')
                        [lease] = await kernel.runtime._claim_for_worker('new-kept-read', 1)
                        assert lease.run_id == new_run
                        await kernel.runtime.execute(lease)
                        request = json.loads(model.requests[-1].body)
                        returns = [block for message in request['messages'] for block in message.get('content', [])
                            if isinstance(block, dict) and block.get('type') == 'tool_result']
                        content = returns[-1]['content'][0]['text']
                        returned = json.loads(next(line for line in content.splitlines() if line.startswith('{')))
                        assert returned['rows'] == [{'tenant_id': 't1', 'total': 110}]
                        assert len(calls) == 2
    if change == 'tampered-source':
        async def damaged():
            async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
                with pytest.raises(SpecRejected):
                    async with open_kernel(host, load_client(root, 'dev'), http_client=http):
                        pass
                assert not marker.exists(), 'modified generated source executed before its hash check'
        on_the_host(root, damaged())
    else:
        on_the_host(root, scenario())

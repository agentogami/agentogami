"""(2), (1), (7): the approved table and column list of governed free SQL, as the host stages it and the build card binds it.

The list is machine truth: the brain proposes it (`propose_named_query` with `tables`), the host keeps it only when every name is
in the connection's schema read just then, and only on a PostgreSQL login the client marked as theirs alone. It is a kept-query
declaration, so it is in the tool version and the manifest the client approves; a changed list is a new hash. A build for
customers that holds it is refused by its own rule, and the mark is read again at every manifest."""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from test_api import ALICE, api_client, api_db, on_the_host, serving  # noqa: F401
from test_sealed_credentials import credential_api, credential_root
from wiring_harness import settings_for
from agentogami.adapters.sql import SqlBinding, SqlDestination
from agentogami.adapters.sql.free import FreeSqlAccess
from agentogami.adapters.sql.kept import _candidate, _query_source, _source_read, decode
from agentogami.contracts import SecretRef
from agentogami.hosts.brain_named_queries import (NamedQueryHost, QueryRefused, customer_free_sql,
                                                customer_free_sql_refusal, free_access_of)

DESTINATION = {'host': 'db.client.test', 'port': 5432, 'database': 'shop', 'schema': 'public', 'driver': 'postgresql'}
SCHEMA = {'engine': 'postgresql', 'schemas': [{'name': 'public', 'tables': [
    {'name': 'orders', 'columns': [{'name': 'id'}, {'name': 'total'}, {'name': 'status'}]},
    {'name': 'customers', 'columns': [{'name': 'id'}, {'name': 'name'}, {'name': 'email'}]},
    {'name': 'staff_salaries', 'columns': [{'name': 'staff_id'}, {'name': 'salary'}]}]}]}
TABLES = {'public.orders': ['id', 'total', 'status'], 'public.customers': ['id', 'name']}
ARGS = {'credential': 'shop_db', 'name': 'ask_database', 'tables': TABLES}


def access_of(args, *, dedicated=True, driver='postgresql'):
    return free_access_of(args, dedicated=dedicated, driver=driver, metadata=SCHEMA, schema='public')


def binding(destination=DESTINATION):
    return SqlBinding('c1', 'acme', 'owner', SecretRef(secret='shop_db'), '0', SqlDestination(**destination))


def test_the_host_keeps_only_a_list_the_schema_holds_on_a_marked_postgresql_login():
    access = access_of(ARGS)
    assert access.tables == {'public.customers': ('id', 'name'), 'public.orders': ('id', 'total', 'status')}
    assert (access.row_cap, access.timeout_ms, access.tenant_scoped) == (100, 30_000, False)
    for dedicated in (False, None, 'yes'):
        with pytest.raises(QueryRefused, match='belonging only to them'):
            access_of(ARGS, dedicated=dedicated)
    with pytest.raises(QueryRefused, match='PostgreSQL connections only'):
        access_of(ARGS, driver='mysql')
    refusals = {
        'a table the schema lacks': {'public.invoices': ['id']},
        'another schema': {'sales.orders': ['id']},
        'a column the model invented': {'public.orders': ['id', 'discount']},
        'columns that are not a list': {'public.orders': 'id'},
        'an empty list': {},
    }
    for case, tables in refusals.items():
        with pytest.raises(QueryRefused, match='not accepted'):
            access_of({**ARGS, 'tables': tables}), case
    for extra in ({'sql': 'SELECT 1'}, {'tenant_column': 'tenant_id'}, {'visitor_parameter': 'id'}, {'parameters': {'x': 'int'}}):
        with pytest.raises(QueryRefused, match='not both'):
            access_of({**ARGS, **extra})
    with pytest.raises(QueryRefused, match='from 1 to 100'):
        access_of({**ARGS, 'row_cap': 500})


def test_the_list_is_in_the_tool_version_so_a_changed_list_is_another_approval():
    one = _candidate(binding(), access_of(ARGS))
    same = _candidate(binding(), access_of({**ARGS, 'tables': dict(reversed(list(TABLES.items())))}))
    wider = _candidate(binding(), access_of({**ARGS, 'tables': {**TABLES, 'public.customers': ['id', 'name', 'email']}}))
    other_login = _candidate(binding({**DESTINATION, 'database': 'other'}), access_of(ARGS))
    assert one == same, 'the order the brain lists them in does not matter'
    assert len({one['version'], wider['version'], other_login['version']}) == 3
    # the inert module reads back as the free-SQL tool, its declaration exactly the staged one
    tool = _source_read('agentogami_kept_' + one['version'], _query_source(one))
    assert tool.spec.name == 'ask_database' and tool.spec.version == one['version']
    assert set(tool.spec.input_model.model_json_schema()['properties']) == {'sql', 'parameters'}
    assert set(tool.spec.scopes) == {'tools.read'} and tool.spec.untrusted is True and tool.spec.effect.value == 'read'
    assert 'public.orders(id, total, status)' in tool.fn.__doc__ and 'email' not in tool.fn.__doc__
    assert decode(one['declaration'])[1] == access_of(ARGS)
    # a source edited to widen the list no longer names its own module, so it is refused
    widened = {**one, 'declaration': wider['declaration']}
    with pytest.raises(ValueError, match='changed'):
        _source_read('agentogami_kept_' + one['version'], _query_source(widened))


def test_an_agent_for_customers_never_carries_free_sql():
    kept = [_candidate(binding(), access_of(ARGS))]
    assert customer_free_sql(kept, 'internal') == []
    assert customer_free_sql(kept, 'customer') == ['ask_database']
    [refusal] = customer_free_sql_refusal(['ask_database'])['refusals']
    assert refusal['rule'] == 'free-sql-customer-agent' and 'ask_database' in refusal['message']
    assert 'an agent for customers may carry a fixed query that only the team can use' in refusal['hint']


@pytest.mark.postgres
def test_the_host_stages_the_list_only_after_the_owner_marked_the_login_and_reads_the_schema_itself(api_db, tmp_path):
    from agentogami.hosts.product import ProductServices
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, 't1', 'u1')).principal
            products = ProductServices(root / 'workspaces')
            wid = products.create(actor)
            (root / 'src').mkdir(exist_ok=True)
            reads = []

            async def tested(who, refs):
                return [{'current_success': True}]

            async def introspect(who, ref, *, expected_revision=None, profile=None):   # The list's profile too
                reads.append((who, ref, expected_revision))
                return SimpleNamespace(ok=True, error=None, metadata=SCHEMA)
            queries = NamedQueryHost(SimpleNamespace(host=host, client=SimpleNamespace(root=root)), products,
                                     SimpleNamespace(current_tests=tested), introspection=SimpleNamespace(introspect=introspect))
            body = {'value': json.dumps({'user': 'reader', 'password': 'pw'}), 'kind': 'postgresql',
                    'expected_revision': None, 'destination': DESTINATION}
            assert (await client.put('/api/credentials/shop_db', headers=ALICE, json=body)).status_code == 204
            with pytest.raises(QueryRefused, match='belonging only to them'):
                await queries.stage(actor, wid, {**ARGS, 'tables': TABLES})
            assert reads == [], 'an unmarked login is refused before its schema is read'
            assert (await client.post('/api/credentials/shop_db/dedicated', headers=ALICE,
                                      json={'dedicated': True, 'expected_revision': 0, 'expected_mark': 0})).status_code == 204
            with pytest.raises(QueryRefused, match='no column'):
                await queries.stage(actor, wid, {**ARGS, 'tables': {'public.staff_salaries': ['salary', 'bonus']}})
            staged = await queries.stage(actor, wid, {**ARGS, 'tables': TABLES})
            assert reads[-1] == (actor, 'shop_db', 0), 'the schema is read for the exact login revision'
            assert staged['name'] == 'ask_database' and staged['module'].startswith('agentogami_kept_')
            # The host names what the kept list leaves out of its own tables (never the tables left off the list)
            assert staged['left_out'] == {'public.customers': ['email']}, staged
            record = json.loads(next((products.store()._find(wid) / 'design' / 'kept-queries').glob('q-*.json')).read_text())
            query = record['declaration']['query']
            assert query['tables'] == {'public.customers': ['id', 'name'], 'public.orders': ['id', 'total', 'status']}
            assert query['tenant_scoped'] is False and 'sql' not in query
            assert (root / 'src' / staged['module'] / '__init__.py').read_text() == record['source']
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_the_build_refuses_free_sql_for_customers_and_once_the_mark_is_gone(api_db, tmp_path_factory):
    """(1) on the build path: an internal build carries the access on its card; a customer build is refused by name, and
    the mark is read again at every manifest, so an unmarked login refuses the card."""
    from agentogami.contracts import RunIdentity, Scope
    from agentogami.hosts import build_checks
    from agentogami.hosts.buildspec_candidate import stage_kept_query
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination, _SpecRefused
    from agentogami.hosts.product import ProductServices
    from agentogami.kernel.dispatch.prepare import prepare_write
    from agentogami.kernel.dispatch.tool_context import ClientToolContext
    from agentogami.testing.build_trials import try_draft_parts
    from brain.build import build_agent
    from tests.hosts.test_dedicated_connection import _seed_login, _set_mark
    tmp_path = tmp_path_factory.mktemp('fs')
    root = api_client(tmp_path)
    (root / 'src').mkdir()

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            started = await api.client.post('/api/sessions/free-owner/runs', headers=ALICE,
                                            json={'input': 'design', 'request_key': 'free-owner'})
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                run = await uow.runs.get(started.json()['run_id'])
            products = ProductServices(root / 'workspaces')
            owned = SqlBinding(run.client_id, run.tenant_id, run.principal.subject_id, SecretRef(secret='client_db'), '0',
                               SqlDestination(**{**DESTINATION, 'database': 'acme', 'schema': 'acme', 'host': 'db.client.test'}))
            owner = {'client_id': run.client_id, 'tenant_id': run.tenant_id, 'subject_id': run.principal.subject_id}
            await _seed_login(api.host, run.principal, dedicated=True)
            access = FreeSqlAccess('ask_database', {'acme.subscriptions': ('user_id', 'plan')})

            async def build(audience, name):
                wid = products.create(run.principal)
                store = products.owned(run.principal, wid)
                stage_kept_query(products, run.principal, wid, root, owned, access, version=1)
                if audience == 'internal':
                    store.set_build_audience(wid, expected_revision=0, audience='internal', principal=owner)
                content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer from the reports database.',
                                      'registered_tools': [{'name': access.name, 'version': 1}]})
                store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
                destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid,
                                                      client=api.kernel.client)
                destination._loop = asyncio.get_running_loop()
                identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                                       root_run_id=run.root_run_id, parent_run_id=None, segment_id=name,
                                       generation=run.generation, policy_revision=run.policy_revision)
                assert await try_draft_parts(destination) == [], 'nothing to try: the access was checked when staged'
                items, _ = await asyncio.to_thread(build_checks.draft_checks, store, wid,
                    (await asyncio.to_thread(destination.preconditions, wid))['build_manifest'], root)
                assert items == [{'kind': 'free_sql', 'name': 'ask_database', 'state': 'cannot_run_here',
                                  'reason': 'checked_against_schema'}], items
                return await prepare_write(identity, build_agent.spec, tool_call_id=name,
                    args={'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
                    context=ClientToolContext(destination))
            prepared = await build('internal', 'free-internal')
            manifest = prepared.model_dump(mode='json')['preconditions']['build_manifest']
            [kept] = manifest['kept_queries']
            assert kept['declaration']['query']['tables'] == {'acme.subscriptions': ['user_id', 'plan']}
            assert manifest['spec']['audience'] == 'internal' and kept['module'] in manifest['spec']['tools']['modules']
            with pytest.raises(_SpecRefused) as refused:
                await build('customer', 'free-customer')
            assert 'free-sql-customer-agent' in refused.value.model_reason and 'ask_database' in refused.value.model_reason
            await _set_mark(api.host, run.principal, False)
            with pytest.raises(_SpecRefused) as unmarked:
                await build('internal', 'free-after-unmark')
            assert 'open-query-not-dedicated' in unmarked.value.model_reason
    on_the_host(root, scenario())


def test_review_1_the_proposals_schema_read_also_refuses_a_login_that_reads_past_its_grants(monkeypatch):
    """(6) as amended: proposing an access reads the schema through a PostgresDriver with the stricter grant check."""
    from agentogami.adapters.sql import PostgresDriver
    from agentogami.hosts import credential_introspection
    from agentogami.testing.db import run_async
    used = []

    class Recording:
        def __init__(self, credentials, *, driver=None):
            used.append(driver)

        async def introspect(self, actor, ref, *, expected_revision=None, profile=None):   # The list's profile too
            return SimpleNamespace(ok=False, error='credential_not_readonly', metadata=None)
    monkeypatch.setattr(credential_introspection, 'CredentialIntrospection', Recording)
    host = NamedQueryHost(SimpleNamespace(), None, SimpleNamespace())
    with pytest.raises(QueryRefused, match='credential_not_readonly'):
        run_async(host._free_access(SimpleNamespace(), binding(), True, ARGS))
    [driver] = used
    assert isinstance(driver, PostgresDriver) and driver.strict_grants is True and driver.dev is False

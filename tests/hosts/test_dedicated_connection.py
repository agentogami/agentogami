"""A database the client marks "this database belongs only to this client" may hold a query with no tenant column.

The rule it amends is the one that every named query carries a tenant predicate (04.88). It still holds on every shared or
unmarked connection. The mark is the OWNER's word, set on the credential card by the authenticated client: no brain tool carries
it, the host reads it from the stored connection (never from the query's arguments), and a re-stored credential loses it. A query
with no tenant filter reads the client's whole database, so an agent for customers may carry one only when it also binds the
signed-in customer; a team-only agent may read the whole dedicated database.

Evidence for the shape: reference run 5 (`e2e-golden/02-acme/run-5/README.md`, S11): the fixture schema had `user_id` but no tenant
column, the brain stopped at turn 12 and no kept query was ever made."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _secrets, _who  # noqa: F401
from test_api import ALICE, BOB, OPS, api_client, api_db, no_network, on_the_host, serving  # noqa: F401
from test_sealed_credentials import VALUE, credential_api, credential_root
from wiring_harness import settings_for
from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination
from agentogami.contracts import SecretRef
from agentogami.testing.build_trials import try_draft_parts
from agentogami.hosts.brain_named_queries import NamedQueryHost, QueryRefused, named_query_of
from brain.connection_destination import ConnectionNeed, DatabaseDestination
from brain.named_query_tools import NamedQueryArgs

SQL = 'SELECT user_id, plan FROM subscriptions WHERE user_id = %(user_id)s'
ARGS = {'credential': 'client_db', 'name': 'my_plan', 'sql': SQL, 'parameters': {'user_id': 'int'},
        'row_cap': 5, 'timeout_ms': 1000}          # no tenant_column: the reference shape (user_id, no tenant column)
DESTINATION = {'host': 'db.client.test', 'port': 5432, 'database': 'acme', 'schema': 'acme', 'driver': 'postgresql'}


# --- the rule, as the host states it ----------------------------------------------------------------------------------------

def test_a_no_tenant_staff_query_is_accepted_on_a_dedicated_connection_and_reads_the_whole_database():
    query = named_query_of({**ARGS, 'sql': 'SELECT user_id, plan FROM subscriptions WHERE plan = %(plan)s',
                            'parameters': {'plan': 'str'}}, dedicated=True)
    assert query.tenant_scoped is False and query.tenant_column is None and query.visitor is None
    statement, bound = query.bind({'plan': 'pro'}, 'any-tenant')
    assert 'WHERE "' not in statement.split(') AS __agentogami_rows')[1] and '__tenant_id' not in bound, 'no tenant predicate is added'
    assert statement.rstrip().endswith('LIMIT %(__row_cap)s') and bound['__row_cap'] == 6, 'the row cap still is'


def test_a_no_tenant_visitor_query_that_binds_the_customer_is_accepted_on_a_dedicated_connection():
    query = named_query_of({**ARGS, 'visitor_parameter': 'user_id'}, dedicated=True)
    assert (query.tenant_scoped, query.tenant_column, query.visitor) == (False, None, 'user_id')
    statement, bound = query.bind({'user_id': 144}, 'any-tenant')
    assert bound['user_id'] == 144 and '__tenant_id' not in bound


def test_a_shared_or_unmarked_connection_still_requires_the_tenant_column():
    for dedicated in (False, None, 'yes', 1):        # only the stored mark `True` counts
        with pytest.raises(QueryRefused, match='not marked as belonging only to this client'):
            named_query_of(ARGS, dedicated=dedicated)
    with pytest.raises(QueryRefused, match='not marked'):
        named_query_of(ARGS)                          # the default is shared
    shared = named_query_of({**ARGS, 'tenant_column': 'tenant_id', 'sql': 'SELECT tenant_id, plan FROM s WHERE user_id = %(user_id)s'})
    assert shared.tenant_scoped is True and shared.tenant_column == 'tenant_id', 'a named column keeps its filter everywhere'
    still = named_query_of({**ARGS, 'tenant_column': 'tenant_id', 'sql': 'SELECT tenant_id, plan FROM s WHERE user_id = %(user_id)s'},
                           dedicated=True)
    assert still.tenant_scoped is True, 'a dedicated database filters when the designer names the column'


@pytest.mark.parametrize('subject,refused', [
    ('widget-visitor:9f3a', True), ('widget-user:144', True), ('widget-user:owner', True),   # signed in or not, whatever id was signed
    ('developer-key:a1b2c3d4e5f6', True),                                                    # the public API: a visitor's grant
    ('owner', False), ('key-7f', False),                                                     # Studio's sign-in, the client's own staff key
    ('widget-user:team.' + 'ab12' * 6, False)])                                              # a team chat's member, on an agent for the team
def test_a_whole_database_query_with_no_mark_is_refused_to_everybody_who_comes_through_a_public_door(subject, refused):
    """The second guard, beside the scope: the read itself refuses them before any connection, even if a grant were widened."""
    from types import SimpleNamespace
    from agentogami.hosts.kept_query_reads import team_query_refusal
    who = SimpleNamespace(subject_id=subject)
    whole = named_query_of(ARGS, dedicated=True)
    assert team_query_refusal(whole, who) == ('team_query_visitor_refused' if refused else None)
    tenant = named_query_of({**ARGS, 'tenant_column': 'tenant_id', 'sql': 'SELECT tenant_id, plan FROM s WHERE user_id = %(user_id)s'})
    for open_to_visitors in (named_query_of({**ARGS, 'visitor_parameter': 'user_id'}, dedicated=True), replace(whole, public=True), tenant):
        assert team_query_refusal(open_to_visitors, who) is None, 'a query with a mark or a tenant filter is decided as before'


# --- only the client sets it: no brain surface carries it -------------------------------------------------------------------

def test_the_brain_cannot_set_the_dedicated_mark():
    from agentogami.kernel.compose.tools import collect_bindings
    from brain import kernel

    def names(schema):
        found = set()
        if isinstance(schema, dict):
            found |= set(schema.get('properties', {}))
            for value in schema.values():
                found |= names(value)
        elif isinstance(schema, list):
            for value in schema:
                found |= names(value)
        return found
    bindings = collect_bindings([kernel.MODULE])
    assert len(bindings) > 20
    for binding in bindings:
        assert 'dedicated' not in names(binding.spec.input_model.model_json_schema()), binding.spec.name
    # the three places a brain describes a connection or a query refuse the word as an argument
    for model, payload in ((NamedQueryArgs, {**ARGS, 'tenant_column': 'tenant_id'}),
                           (ConnectionNeed, {'ref': 'client_db', 'service': 'Client DB', 'kind': 'postgresql', 'scope': 'read',
                                             'destination': DESTINATION}),
                           (DatabaseDestination, DESTINATION)):
        model.model_validate(payload)
        with pytest.raises(ValidationError):
            model.model_validate({**payload, 'dedicated': True})
        with pytest.raises(ValidationError):
            model.model_validate({**payload, 'tenant_scoped': False})
    # an argument that reaches the host anyway is ignored: only the stored mark counts
    with pytest.raises(QueryRefused, match='not marked'):
        named_query_of({**ARGS, 'dedicated': True})
    assert NamedQueryArgs.model_validate(ARGS).tenant_column is None, 'omitting the column is a valid argument; the HOST decides'


# --- the mark is the owner's, on the stored connection ----------------------------------------------------------------------

def _put(client, ref, headers, *, revision=None, kind='postgresql'):
    body = {'value': VALUE, 'kind': kind, 'expected_revision': revision}
    if kind == 'postgresql':
        body['destination'] = DESTINATION
    return client.put('/api/credentials/' + ref, headers=headers, json=body)


@pytest.mark.postgres
def test_only_the_authenticated_owner_marks_their_own_database_and_a_new_value_clears_it(api_db, tmp_path):
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            assert (await _put(client, 'client_db', ALICE)).status_code == 204
            assert (await _put(client, 'api_key', ALICE, kind='http')).status_code == 204

            def listed():
                return client.get('/api/credentials', headers=ALICE)

            async def flag(ref='client_db'):
                return {row['ref']: row['dedicated'] for row in (await listed()).json()['credentials']}[ref]

            async def count(ref='client_db'):
                return {row['ref']: row['dedicated_mark'] for row in (await listed()).json()['credentials']}[ref]

            async def mark(value, *, ref='client_db', who=ALICE, revision=0, seen=None):
                return await client.post(f'/api/credentials/{ref}/dedicated', headers=who, json={
                    'dedicated': value, 'expected_revision': revision, 'expected_mark': await count(ref) if seen is None else seen})
            assert await flag() is False and await flag('api_key') is False, 'nothing is dedicated until the owner says so'
            # a person who is not the owner, and one without the credential scope, cannot
            assert (await mark(True, who=OPS, seen=0)).status_code == 404
            assert (await mark(True, who=BOB, seen=0)).status_code == 404
            assert (await mark(True, revision=3)).status_code == 409, 'at the revision the owner saw'
            assert (await mark(True, ref='api_key')).status_code == 404, 'only a database can be dedicated'
            assert (await mark(True, ref='nothing', seen=0)).status_code == 404
            assert await flag() is False
            for bad in ({'dedicated': 'yes', 'expected_revision': 0, 'expected_mark': 0}, {'dedicated': True, 'expected_revision': 0},
                        {'dedicated': True, 'expected_mark': 0}, {'dedicated': True, 'expected_revision': 0, 'expected_mark': 0, 'kind': 'http'}):
                assert (await client.post('/api/credentials/client_db/dedicated', headers=ALICE, json=bad)).status_code == 422
            # the owner marks it: no value is entered, the revision is untouched
            assert (await mark(True)).status_code == 204
            [row] = [row for row in (await listed()).json()['credentials'] if row['ref'] == 'client_db']
            assert row['dedicated'] is True and row['revision'] == 0 and row['dedicated_mark'] == 1
            assert VALUE not in (await listed()).text
            # the host reads the stored mark itself, for the owner and only the owner
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, 't1', 'u1')).principal
            asked = []

            async def tested(who, refs):
                asked.append(refs)
                return [{'current_success': True}]
            queries = NamedQueryHost(SimpleNamespace(host=host), None, SimpleNamespace(current_tests=tested))
            binding, dedicated = await queries._binding(actor, 'client_db')
            assert dedicated is True and binding.credential == SecretRef(secret='client_db') and binding.credential_version == '0'
            with pytest.raises(QueryRefused, match='not marked as belonging only to this client'):
                named_query_of(ARGS, dedicated=False)
            assert (await mark(False)).status_code == 204 and await flag() is False
            assert (await queries._binding(actor, 'client_db'))[1] is False
            # a new value is a new thing the owner has not vouched for
            assert (await mark(True)).status_code == 204
            assert (await _put(client, 'client_db', ALICE, revision=0)).status_code == 204
            assert await flag() is False
            assert (await queries._binding(actor, 'client_db'))[1] is False
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_stale_mark_replayed_after_a_later_unmark_changes_nothing(api_db, tmp_path):
    """The flag alone cannot tell mark, unmark, mark again from a request replayed out of order (A-B-A): each request names the
    count of marks it saw, and the update applies only at that count."""
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            assert (await _put(client, 'client_db', ALICE)).status_code == 204

            async def flag():
                [row] = (await client.get('/api/credentials', headers=ALICE)).json()['credentials']
                return row['dedicated'], row['dedicated_mark']

            def request(value, seen):
                return client.post('/api/credentials/client_db/dedicated', headers=ALICE,
                                   json={'dedicated': value, 'expected_revision': 0, 'expected_mark': seen})
            first = (True, 0)
            assert (await request(*first)).status_code == 204 and await flag() == (True, 1)
            assert (await request(False, 1)).status_code == 204 and await flag() == (False, 2)
            replay = await request(*first)                                  # the first request again, out of order
            assert replay.status_code == 409 and await flag() == (False, 2), 'a stale request does not re-mark'
            assert (await request(True, 1)).status_code == 409 and (await request(True, 3)).status_code == 409
            assert (await request(True, 2)).status_code == 204 and await flag() == (True, 3)
            assert (await request(True, 2)).status_code == 409, 'and the same request twice is applied once'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_the_owner_does_not_mark_a_login_a_helper_entered(api_db, tmp_path):
    """05.56: a developer who got a link may enter the value, but the owner's word that the database is theirs alone is for a
    credential they entered themselves. A value they store again is theirs."""
    from agentogami.hosts.credential_routes import PutCredential
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, 't1', 'u1')).principal

            async def consumed(uow, now):
                return None
            helper = SimpleNamespace(by='helper:' + 'a' * 32, consume=consumed)
            await service.put(actor, 'client_db', PutCredential(value=VALUE, kind='postgresql', expected_revision=None,
                                                                destination=DESTINATION), entry=helper)
            [row] = (await client.get('/api/credentials', headers=ALICE)).json()['credentials']
            assert row['entered_by'].startswith('helper:') and row['dedicated'] is False

            def mark(revision):
                return client.post('/api/credentials/client_db/dedicated', headers=ALICE,
                                   json={'dedicated': True, 'expected_revision': revision, 'expected_mark': 0})
            refused = await mark(0)
            assert refused.status_code == 403 and 'helper' in refused.text
            assert (await client.get('/api/credentials', headers=ALICE)).json()['credentials'][0]['dedicated'] is False
            assert (await _put(client, 'client_db', ALICE, revision=0)).status_code == 204     # the owner enters it themselves
            assert (await mark(1)).status_code == 204
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_dedicated_connection_stages_a_no_tenant_query_and_a_shared_one_refuses(api_db, tmp_path):
    from agentogami.hosts.product import ProductServices
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, 't1', 'u1')).principal
            products = ProductServices(root / 'workspaces')
            wid = products.create(actor)
            (root / 'src').mkdir(exist_ok=True)

            async def tested(who, refs):
                return [{'current_success': True}]
            queries = NamedQueryHost(SimpleNamespace(host=host, client=SimpleNamespace(root=root)), products,
                                     SimpleNamespace(current_tests=tested))
            assert (await _put(client, 'client_db', ALICE)).status_code == 204
            with pytest.raises(QueryRefused, match='not marked as belonging only to this client'):
                await queries.stage(actor, wid, ARGS)
            assert not (products.store()._find(wid) / 'design' / 'kept-queries').exists(), 'nothing was staged'
            assert (await client.post('/api/credentials/client_db/dedicated', headers=ALICE,
                                      json={'dedicated': True, 'expected_revision': 0, 'expected_mark': 0})).status_code == 204
            staged = await queries.stage(actor, wid, ARGS)
            assert staged['name'] == 'my_plan' and staged['module'].startswith('agentogami_kept_')
            record = json.loads(next((products.store()._find(wid) / 'design' / 'kept-queries').glob('q-*.json')).read_text())
            assert record['declaration']['query']['tenant_scoped'] is False and record['declaration']['query']['tenant_column'] is None
    on_the_host(root, scenario())


async def _seed_login(host, principal, *, dedicated, ref='client_db', destination=DESTINATION):
    """A stored database login of `principal`, as the credential card would leave it (the value is a stand-in)."""
    from datetime import datetime, timezone
    from agentogami.hosts import credential_rows
    from agentogami.kernel.policy import scope_of
    async with host.units(scope_of(principal)) as uow:
        await credential_rows.insert_sealed(uow, dict(client_id=principal.client_id, tenant_id=principal.tenant_id, ref=ref,
            owner_subject_id=principal.subject_id, revision=0, kind='postgresql', key_id='v1', nonce=b'n' * 12,
            ciphertext=b'stand-in', destination=destination, created_by=principal.subject_id,
            created_at=datetime(2026, 10, 20, tzinfo=timezone.utc), dedicated=dedicated))


async def _set_mark(host, principal, value, ref='client_db'):
    from agentogami.hosts import credential_rows
    from agentogami.kernel.policy import scope_of
    async with host.units(scope_of(principal)) as uow:
        row = await credential_rows.owned(uow, ref, principal, lock=True)
        await credential_rows.mark_dedicated(uow, row, value, row['dedicated_mark'])


# --- the build: a whole-database query on an agent for customers is the team's, unless it is marked for visitors -------------

@pytest.mark.postgres
def test_an_agent_for_customers_is_built_with_a_whole_database_query_for_the_team_only_while_the_database_is_the_clients_own(api_db, tmp_path_factory):
    import hashlib
    from agentogami.contracts import AuthorizedAction, OutcomeKind, RunIdentity
    from agentogami.hosts.buildspec_candidate import stage_kept_query
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination, _SpecRefused
    from agentogami.hosts.product import ProductServices
    from agentogami.kernel.dispatch.prepare import prepare_write
    from agentogami.kernel.dispatch.tool_context import ClientToolContext
    from brain.build import build_agent
    tmp_path = tmp_path_factory.mktemp('dc')
    root = api_client(tmp_path)
    (root / 'src').mkdir()

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            started = await api.client.post('/api/sessions/dedicated-owner/runs', headers=ALICE,
                                            json={'input': 'design', 'request_key': 'dedicated-owner'})
            async with api.host.units(__import__('agentogami.contracts', fromlist=['Scope']).Scope.system(api.kernel.spec_ref.client_id)) as uow:
                run = await uow.runs.get(started.json()['run_id'])
            products = ProductServices(root / 'workspaces')
            binding = SqlBinding(run.client_id, run.tenant_id, run.principal.subject_id, SecretRef(secret='client_db'), '0',
                                 SqlDestination(**DESTINATION))   # the stored login's own (stage builds it from the row)
            owner = {'client_id': run.client_id, 'tenant_id': run.tenant_id, 'subject_id': run.principal.subject_id}
            await _seed_login(api.host, run.principal, dedicated=True)

            async def build(query, audience, name, *, keep=None):
                wid = products.create(run.principal)
                store = products.owned(run.principal, wid)
                stage_kept_query(products, run.principal, wid, root, binding, query, version=1)
                if audience == 'internal':
                    store.set_build_audience(wid, expected_revision=0, audience='internal', principal=owner)
                content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Read the approved plans.',
                                      'registered_tools': [{'name': query.name, 'version': 1}]})
                store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
                destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid, client=api.kernel.client)
                destination._loop = asyncio.get_running_loop()      # as the host binding makes it: the connection mark is read here
                identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                                       root_run_id=run.root_run_id, parent_run_id=None, segment_id=name, generation=run.generation,
                                       policy_revision=run.policy_revision)
                if keep is not None:
                    keep.append(destination)
                await try_draft_parts(destination)   # The query is tried before it is built
                return await prepare_write(identity, build_agent.spec, tool_call_id=name,
                    args={'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
                    context=ClientToolContext(destination))
            whole = NamedQuery('my_plan', SQL, {'user_id': int}, False, None, 5, 1000)
            bound = replace(whole, name='my_own_plan', visitor='user_id')
            tenant = NamedQuery('team_plans', 'SELECT tenant_id, plan FROM s WHERE user_id = %(user_id)s', {'user_id': int},
                                True, 'tenant_id', 5, 1000)
            # none of visitor, lookup or public: the client's own team's query, which an agent for customers may carry
            prepared = await build(whole, 'customer', 'unbound-customer')
            manifest = prepared.model_dump(mode='json')['preconditions']['build_manifest']
            assert manifest['spec'].get('audience', 'customer') == 'customer'
            assert manifest['kept_queries'][0]['declaration']['query']['tenant_scoped'] is False
            prepared = await build(bound, 'customer', 'bound-customer')
            [kept] = prepared.model_dump(mode='json')['preconditions']['build_manifest']['kept_queries']
            assert kept['declaration']['query']['tenant_scoped'] is False and kept['declaration']['query']['visitor'] == 'user_id'
            prepared = await build(whole, 'internal', 'unbound-internal')
            manifest = prepared.model_dump(mode='json')['preconditions']['build_manifest']
            assert manifest['spec']['audience'] == 'internal' and manifest['kept_queries'][0]['declaration']['query']['tenant_column'] is None
            await build(tenant, 'customer', 'tenant-customer')          # a tenant-filtered query is as before
            # the mark is read again whenever a manifest is built: a card for a query whose connection was unmarked is refused,
            # naming the query, and so is the approved card being built
            kept_destination = []
            prepared = await build(whole, 'internal', 'approved-while-marked', keep=kept_destination)
            await _set_mark(api.host, run.principal, False)
            with pytest.raises(_SpecRefused) as unmarked:
                await build(whole, 'internal', 'prepared-after-unmark')
            assert 'open-query-not-dedicated' in unmarked.value.model_reason and 'my_plan' in unmarked.value.model_reason
            for name, query in (('bound', bound), ('team', whole)):   # no query of an agent for customers is built without the mark
                with pytest.raises(_SpecRefused, match='open-query-not-dedicated'):
                    await build(query, 'customer', name + '-after-unmark')
            await build(tenant, 'customer', 'tenant-after-unmark')       # a query with a tenant filter does not need the mark
            action = AuthorizedAction(prepared=prepared, approval_id='existing-build-approval-boundary', reservation_id=None,
                                      generation=run.generation, idempotency_key='approved-while-marked')
            outcome = await kept_destination[0].execute_async(action)
            assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE and 'open-query-not-dedicated' in str(outcome.model_result)
            assert kept_destination[0].store.status(kept_destination[0].workspace_id).get('spec_ref') is None, 'nothing was built'
            await _set_mark(api.host, run.principal, True)
            await build(whole, 'internal', 'prepared-after-remark')
            # a destination made outside the event loop cannot read the mark, so it trusts nothing about it
            from brain.ext.workspace import WorkspaceError
            loose = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, kept_destination[0].workspace_id,
                                            client=api.kernel.client)
            with pytest.raises(WorkspaceError, match='mark read'):
                await asyncio.to_thread(loose.preconditions, kept_destination[0].workspace_id)
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_typed_draft_for_customers_carries_a_whole_database_query_for_the_team_only_while_the_mark_holds(brain_api_db, brain_client, tmp_path):
    """The designer's own path (the typed draft, not a BuildSpec): same rule, same words, before any build card exists."""
    import httpx
    from tests.hosts.test_brain_connection_services import on_the_host
    from agentogami.contracts import AgentSpec
    from agentogami.hosts import brain_designer_ops as engine
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.buildspec_candidate import stage_kept_query
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination, _SpecRefused
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.compose.load import spec_hash
    from agentogami.testing.census.models import CensusTransport
    from brain import designer_ops as ops
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'typed-open-workspaces')
    actor = _who(settings.client_id)
    owner = {'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id}
    (brain_client / 'src').mkdir(exist_ok=True)
    binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id, SecretRef(secret='client_db'), '0',
                         SqlDestination(**DESTINATION))   # the stored login's own (stage builds it from the row)

    def draft_with(query, audience):
        wid = products.create(actor)
        store = products.owned(actor, wid)
        store.set_build_profile(wid, expected_revision=0, profile='act', principal=owner)
        if audience == 'internal':
            store.set_build_audience(wid, expected_revision=0, audience='internal', principal=owner)
        module = stage_kept_query(products, actor, wid, brain_client, binding, query, version=1)['module']
        base = engine.new_draft(wid, model=client.spec.models['main'].model, max_output_tokens=8192, currency='USD', per_run=1.0)
        raw = {**base.spec, 'instructions': 'Read the approved plans.', 'tools': {'modules': [module]}}
        state = base.model_copy(update={'spec': raw, 'spec_hash': spec_hash(AgentSpec.model_validate(raw)),
                                        'purpose_at': 'sha256:' + '1' * 64})
        path = store._proposal_path(wid, ops.DRAFT_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ops.dumps(state), encoding='utf-8')
        return wid

    whole = NamedQuery('my_plan', SQL, {'user_id': int}, False, None, 5, 1000)
    bound = replace(whole, name='my_own_plan', visitor='user_id')

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                await _seed_login(host, actor, dedicated=True)

                def destination(wid):
                    made = _KernelBuildDestination(products, kernel._spec_routes, actor, wid, client=client)
                    made._loop = asyncio.get_running_loop()     # as the host binding makes it

                    async def prepare():
                        return (await asyncio.to_thread(made.preconditions, wid))['build_manifest']   # dispatch runs it in a thread
                    return prepare
                wid = draft_with(whole, 'customer')
                manifest = await destination(wid)()
                assert manifest['spec'].get('audience', 'customer') == 'customer' and [item['name'] for item in manifest['kept_queries']] == ['my_plan']
                for_visitors = wid
                wid = draft_with(bound, 'customer')
                [kept] = (await destination(wid)())['kept_queries']
                assert kept['declaration']['query']['visitor'] == 'user_id' and kept['declaration']['query']['tenant_scoped'] is False
                wid = draft_with(whole, 'internal')
                manifest = await destination(wid)()
                assert manifest['spec']['audience'] == 'internal' and manifest['typed'] is True
                await _set_mark(host, actor, False)             # the connection is no longer the owner's marked database
                for one in (wid, for_visitors):
                    with pytest.raises(_SpecRefused) as unmarked:
                        await destination(one)()
                    assert 'open-query-not-dedicated' in unmarked.value.model_reason and 'my_plan' in unmarked.value.model_reason
    on_the_host(brain_client, scenario())


# --- reference run 22: a query pinned to a login the owner entered again is not built -------------------------------------------

async def _enter_again(host, principal, ref='client_db'):
    """The owner stores a new value for the login (the card's Save): the revision moves on and the mark is cleared."""
    from datetime import datetime, timezone
    from agentogami.hosts import credential_rows
    from agentogami.kernel.policy import scope_of
    async with host.units(scope_of(principal)) as uow:
        row = await credential_rows.owned(uow, ref, principal, lock=True)
        await credential_rows.replace(uow, row, kind='postgresql', key_id='v1', nonce=b'm' * 12, ciphertext=b'stand-in-2',
                                      destination=DESTINATION, entered_by=principal.subject_id,
                                      entered_at=datetime(2026, 10, 23, tzinfo=timezone.utc))


@pytest.mark.postgres
def test_a_query_pinned_to_a_login_entered_again_is_refused_at_the_build_and_proposed_again_it_builds(api_db, tmp_path_factory):
    """reference run 22: the brain tested and introspected the login stored by an earlier conversation (revision 2) and staged four
    lookups pinned to it; the person then entered the login again on the card (revision 3, the mark cleared), ticked the mark
    again, and the build card listed the four lookups still pinned to revision 2. Go live refused the version ("changed after
    this version was built"), and building again changed nothing, because the stale records were still the staged ones. The
    mark alone is the owner's word and never moves the revision (`test_go_live_rereads_the_owners_mark_...`); a new value does.
    So the build reads the owner's stored login for every staged query, refuses one pinned to another revision or destination
    by name, and tells the designer to propose it again, which pins the login as it is now."""
    import hashlib
    from agentogami.contracts import RunIdentity, Scope
    from agentogami.hosts.buildspec_candidate import stage_kept_query
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination, _SpecRefused
    from agentogami.hosts.product import ProductServices
    from agentogami.kernel.dispatch.prepare import prepare_write
    from agentogami.kernel.dispatch.tool_context import ClientToolContext
    from brain.build import build_agent
    tmp_path = tmp_path_factory.mktemp('pin')
    root = api_client(tmp_path)
    (root / 'src').mkdir()

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            started = await api.client.post('/api/sessions/pinned-owner/runs', headers=ALICE,
                                            json={'input': 'design', 'request_key': 'pinned-owner'})
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                run = await uow.runs.get(started.json()['run_id'])
            products = ProductServices(root / 'workspaces')
            await _seed_login(api.host, run.principal, dedicated=True)

            def binding(revision):
                return SqlBinding(run.client_id, run.tenant_id, run.principal.subject_id, SecretRef(secret='client_db'),
                                  str(revision), SqlDestination(**DESTINATION))

            async def build(queries, revision, name):
                wid = products.create(run.principal)
                store = products.owned(run.principal, wid)
                for query in queries:
                    stage_kept_query(products, run.principal, wid, root, binding(revision), query, version=1)
                content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Read the signed-in customer\'s own plan.',
                                      'registered_tools': [{'name': query.name, 'version': 1} for query in queries]})
                store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
                destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid, client=api.kernel.client)
                destination._loop = asyncio.get_running_loop()
                identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                                       root_run_id=run.root_run_id, parent_run_id=None, segment_id=name, generation=run.generation,
                                       policy_revision=run.policy_revision)
                await try_draft_parts(destination)   # The queries are tried before they are built
                return await prepare_write(identity, build_agent.spec, tool_call_id=name,
                    args={'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
                    context=ClientToolContext(destination))
            own = NamedQuery('my_plan', SQL, {'user_id': int}, False, None, 5, 1000, visitor='user_id')
            team = NamedQuery('team_plans', 'SELECT tenant_id, plan FROM s WHERE user_id = %(user_id)s', {'user_id': int},
                              True, 'tenant_id', 5, 1000, visitor='user_id')
            await build([own, team], 0, 'pinned-to-the-stored-login')          # as staged: buildable
            await _enter_again(api.host, run.principal)                         # revision 1, the mark cleared
            await _set_mark(api.host, run.principal, True)                      # the owner ticks it again: still revision 1
            with pytest.raises(_SpecRefused) as stale:
                await build([own, team], 0, 'pinned-to-the-old-login')
            reason = stale.value.model_reason
            assert 'query-credential-changed' in reason and 'my_plan' in reason and 'team_plans' in reason, reason
            assert 'propose_named_query' in reason and 'open-query-not-dedicated' not in reason, reason
            [record] = stale.value.report['refusals']               # one refusal, so the designer's reason shows every query
            assert record['hint'].count('agentogami_kept_') == 2 and 'present false' in record['hint'], record
            prepared = await build([own, team], 1, 'proposed-again')            # proposed again: pinned to revision 1
            pins = [kept['declaration']['binding']['credential_version']
                    for kept in prepared.model_dump(mode='json')['preconditions']['build_manifest']['kept_queries']]
            assert pins == ['1', '1']
    on_the_host(root, scenario())

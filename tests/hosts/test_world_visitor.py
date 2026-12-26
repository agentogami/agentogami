"""In the evaluation world a kept query bound to the signed visitor reads as the world's made-up visitor
(`delivery_widget.EVALUATION_WORLD_VISITOR`, the demo fixture's invented customer, as the shop's evaluation customer is), so
a visitor-bound case of the self-test can pass. Only there; never a real customer: a world whose sample rows (its copies of
real data) hold that id refuses the read, and a visitor-bound query never replays a recorded sample (a real visitor's rows).
"""
import json

import httpx
import pytest

from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from tests.hosts.test_quality_test_world import _world_parts, owned_world_resources  # noqa: F401  (fixture)

from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination
from agentogami.adapters.sql.kept import _candidate, _query_source
from agentogami.contracts import SecretRef
from agentogami.hosts.delivery_widget import EVALUATION_WORLD_CUSTOMER, EVALUATION_WORLD_VISITOR
from agentogami.hosts.test_world import demo_fixture, evaluation_arguments
from agentogami.capabilities.quality.models import QualityScope

SQL = "SELECT tenant_id, id, customer_id, total FROM shop.orders WHERE customer_id = %(customer)s"


def bound_query(kind=int, sql=SQL, name='my_demo_order'):
    return NamedQuery(name, sql, {'customer': kind}, True, 'tenant_id', 10, 2000, visitor='customer')


def _fixture(**changes):
    scope = QualityScope(client_id='c', tenant_id='t1', subject_id='u1', workspace_id='ws_0123456789ab')
    return {**demo_fixture(scope).model_dump(mode='json', by_alias=True), **changes}


def test_the_evaluation_visitor_is_the_made_up_customer_of_the_seeded_world():
    assert EVALUATION_WORLD_VISITOR == EVALUATION_WORLD_CUSTOMER
    seeded = [row for row in _fixture()['synthetic_rows']['orders'] if row['customer_id'] == EVALUATION_WORLD_VISITOR]
    assert seeded and _fixture()['sample_rows'] == {}, 'it points at an invented row of the made-up world'
    assert evaluation_arguments(bound_query(), {}, _fixture()) == ({'customer': 17}, None)
    assert evaluation_arguments(bound_query(str), {}, _fixture()) == ({'customer': '17'}, None)
    unbound = NamedQuery('all', SQL, {'customer': int}, True, 'tenant_id', 10, 2000)
    assert evaluation_arguments(unbound, {'customer': 5}, _fixture()) == ({'customer': 5}, None), 'unbound: unchanged'


def test_the_model_never_supplies_the_evaluation_visitor():
    assert evaluation_arguments(bound_query(), {'customer': 99}, _fixture()) == (None, 'parameters_refused')


def test_a_world_holding_real_rows_with_that_id_refuses_instead_of_reading_a_real_customer():
    real = _fixture(sample_rows={'orders': [{'id': 7, 'customer_id': 17, 'tenant_id': 't1', 'status': 'paid', 'total': 3}]})
    assert evaluation_arguments(bound_query(), {}, real) == (None, 'rows_not_approved')
    other = _fixture(sample_rows={'orders': [{'id': 7, 'customer_id': 4012, 'tenant_id': 't1', 'status': 'paid', 'total': 3}]})
    assert evaluation_arguments(bound_query(), {}, other) == ({'customer': 17}, None)
    # round-3 review: a real row holding the id in another type than the parameter's (the SQL may cast) still refuses
    for cell, kind in (('17', int), (17.0, int), (17, str), (' 17', str)):
        held = _fixture(sample_rows={'orders': [{'id': 7, 'customer_id': cell, 'tenant_id': 't1', 'status': 'paid', 'total': 3}]})
        assert evaluation_arguments(bound_query(kind), {}, held) == (None, 'rows_not_approved'), (cell, kind)


def _visitor_client(root, settings_client, query=None):
    binding = SqlBinding(settings_client, 't1', 'u1', SecretRef(secret='orders'), '0',
                         SqlDestination('db.example.com', 5432, 'shop', 'shop', 'postgresql'))
    candidate = _candidate(binding, query or bound_query())
    module = 'agentogami_kept_' + candidate['version']
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(_query_source(candidate), encoding='utf-8')

    def spec(raw):
        raw.update(tools={'modules': [module]})
    edit_yaml(root / 'agent.yaml', spec)

    def deploy(raw):
        owner = raw['identity']['tokens'][0]
        owner['client_staff'] = True
        owner['scopes'] = [*owner['scopes'], 'visitor.read']   # The client's evaluation reads as the world visitor
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    return root


def _read_in_the_world(api_db, tmp_path, monkeypatch, query, payload=None, arguments=None):
    """The real world host: the scripted model calls the query (a visitor-bound one with no arguments); returns the query's result."""
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.api import create_app
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.client import load_client
    from agentogami.hosts.test_world import TestWorldHost
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    _visitor_client(root, settings.client_id, query)
    client = load_client(root, 'dev')
    model = CensusTransport('anthropic', [ToolCall(query.name, arguments or {}), Text('Your order is pending.')])

    async def no_recorded_sample(self, *args, **kwargs):
        raise AssertionError('a visitor-bound query replayed a recorded sample')
    if query.visitor is not None:
        monkeypatch.setattr(TestWorldHost, '_query_sample', no_recorded_sample)

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, _ = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                auth = await authenticator_for(kernel)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)),
                                             base_url='http://test') as api:
                    started = await api.post('/api/sessions/world-visitor/runs', headers=ALICE,
                                             json={'input': 'What is my order?', 'request_key': 'world-visitor'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('world-visitor', 1)
                    record = await world.prepare_demo(lease, payload=payload)
                    await kernel.runtime.execute(lease)
                    assert await world.close(record)
        return model
    used = on_the_host(root, scenario())
    results = []
    for request in used.requests:
        for message in json.loads(request.body).get('messages', []):
            for block in message.get('content') if isinstance(message.get('content'), list) else ():
                if block.get('type') == 'tool_result':
                    content = block.get('content')
                    results.append(content if isinstance(content, str) else
                                   ''.join(item.get('text', '') for item in content or () if isinstance(item, dict)))
    assert results, 'the query ran in the world'
    text = results[-1]
    return json.loads(text[text.index('{'):text.rindex('}') + 1])


@pytest.mark.postgres
def test_the_self_test_runs_a_visitor_bound_query_as_the_made_up_visitor(api_db, tmp_path, monkeypatch,
                                                                         owned_world_resources):
    """The made-up world reads its own made-up orders as customer 17 (the invented row), never the other invented customer,
    and never a recorded sample."""
    read = _read_in_the_world(api_db, tmp_path, monkeypatch, bound_query())
    assert read['ok'] is True, read
    assert [(row['id'], row['customer_id']) for row in read['rows']] == [(1, EVALUATION_WORLD_VISITOR)], \
        'the invented row of the made-up visitor, never the other invented customer (99)'


INVOICES = ('SELECT tenant_id, id, customer_id, amount, status FROM shop.invoices i WHERE i.customer_id = %(customer)s '
            'ORDER BY id')


def _manifest(*queries):
    """The committed build's `kept_queries` records (the declarations the query hosts stage), as sample_world reads them."""
    binding = SqlBinding('c', 't1', 'u1', SecretRef(secret='orders'), '0',
                         SqlDestination('db.example.com', 5432, 'shop', 'shop', 'postgresql'))
    return {'kept_queries': [{**_candidate(binding, query), 'registered_version': 1} for query in queries]}


def _generated(*queries):
    from agentogami.hosts.test_world import visitor_world
    return visitor_world(_fixture(), _manifest(*queries), 't1')


def _table(fixture, name):
    [table] = [item for item in fixture['schema']['schemas'][0]['tables'] if item['name'] == name]
    return table


def test_a_world_generated_for_the_clients_table_holds_the_visitors_rows_and_another_customers():
    world = _generated(bound_query(sql=INVOICES, name='my_invoices'))
    table = _table(world, 'invoices')
    assert [column['name'] for column in table['columns']] == ['tenant_id', 'id', 'customer_id', 'amount', 'status']
    assert table['primary_keys'] == ['id'] and table['row_count'] == len(world['synthetic_rows']['invoices'])
    rows = world['synthetic_rows']['invoices']
    mine = [row for row in rows if row['customer_id'] == EVALUATION_WORLD_VISITOR]
    others = [row for row in rows if row['customer_id'] != EVALUATION_WORLD_VISITOR]
    assert 1 <= len(mine) <= 3 and others and {row['customer_id'] for row in others} == {99}
    assert len({row['id'] for row in rows}) == len(rows) and all(row['tenant_id'] == 't1' for row in rows)
    assert world['sample_rows'] == {}, 'never a copy of real rows'
    assert world['provenance'] == 'synthetic:agentogami-demo-v1'
    from agentogami.adapters.test_world.postgres import validate_database
    from agentogami.capabilities.quality.models import normalize_fixture
    validate_database(normalize_fixture(world).model_dump(mode='json', by_alias=True))   # a world the host can build
    assert _table(world, 'orders'), 'the demo orders stay'


def test_a_text_visitor_parameter_gets_text_rows():
    world = _generated(bound_query(str, sql=INVOICES.replace('customer_id', 'customer_ref'), name='my_invoices'))
    assert {row['customer_ref'] for row in world['synthetic_rows']['invoices']} == {'17', '99'}


def test_a_table_the_world_already_holds_is_completed_not_replaced():
    world = _generated(bound_query(sql='SELECT id, customer_id, total, created_by FROM shop.orders '
                                       'WHERE customer_id = %(customer)s'))
    assert [column['name'] for column in _table(world, 'orders')['columns']][-1] == 'created_by'
    rows = world['synthetic_rows']['orders']
    assert [(row['id'], row['customer_id'], row['total']) for row in rows] == [(1, 17, 25), (2, 99, 50)], \
        'the demo rows keep their values; no row is added where both customers already are'
    assert all(row['created_by'] for row in rows)


def test_without_a_bound_query_nothing_changes():
    plain = {key: value for key, value in _fixture().items()}
    unbound = NamedQuery('invoices', INVOICES, {'customer': int}, True, 'tenant_id', 10, 2000)
    assert _generated(unbound) == plain == _generated()
    from agentogami.hosts.test_world import visitor_world
    assert visitor_world(_fixture(), None, 't1') == plain and visitor_world(_fixture(), {}, 't1') == plain


def test_a_query_over_several_tables_leaves_the_world_as_it_is():
    joined = ('SELECT i.id FROM shop.invoices i JOIN shop.lines l ON l.invoice_id = i.id WHERE i.customer_id = %(customer)s')
    assert _generated(bound_query(sql=joined, name='joined')) == _fixture()


@pytest.mark.postgres
def test_a_generated_world_answers_a_visitor_bound_query_with_the_visitors_rows_only(api_db, tmp_path, monkeypatch,
                                                                                     owned_world_resources):
    """The world generated for the client's table (not the demo's orders) is built by the real host and read as customer 17."""
    from agentogami.capabilities.quality.models import normalize_fixture
    query = bound_query(sql=INVOICES, name='my_invoices')
    world = normalize_fixture(_generated(query))
    read = _read_in_the_world(api_db, tmp_path, monkeypatch, query, payload=world)
    assert read['ok'] is True, read
    assert read['rows'] and {row['customer_id'] for row in read['rows']} == {EVALUATION_WORLD_VISITOR}
    assert len(read['rows']) == len([row for row in world.synthetic_rows['invoices']
                                     if row['customer_id'] == EVALUATION_WORLD_VISITOR]) < len(world.synthetic_rows['invoices'])


def _sample_world(monkeypatch, manifest, *, capabilities=(), pins=(), judge='deployment-provider'):
    """`brain_designer_tools.sample_world` for a workspace whose committed build holds `manifest`, its collaborators stubbed:
    the built spec has `capabilities`, the client's own runs recorded `pins`, and the deployment's judge is `judge` (a provider)."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts import brain_designer_tools, build_approval, knowledge_scope, quality_judge, test_world_samples
    monkeypatch.setattr(build_approval, 'committed_build_keys', lambda *args, **kwargs: (None, manifest))
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None if judge is None else {
        'provider': judge, 'model': 'judge', 'configuration_sha256': 'e' * 64})

    async def no_refs(*args, **kwargs):
        return []

    async def recorded(*args, **kwargs):
        return list(pins), []
    monkeypatch.setattr(knowledge_scope, 'agent_knowledge_refs', no_refs)
    monkeypatch.setattr(test_world_samples, 'sample_pins', recorded)
    monkeypatch.setattr('agentogami.contracts.AgentSpec', SimpleNamespace(
        model_validate=lambda raw: SimpleNamespace(capabilities=capabilities, audience='customer')))

    async def connection():
        return None

    @asynccontextmanager
    async def units(scope):
        yield SimpleNamespace(session=SimpleNamespace(connection=connection))
    principal = Principal(client_id='c', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset())
    kernel = SimpleNamespace(client=SimpleNamespace(root=None, deploy=None, spec=None))
    read = brain_designer_tools.sample_world(SimpleNamespace(principal=principal), 'ws_0123456789ab', units=units,
                                             products=object(), kernel_of=lambda: kernel)
    return asyncio.run(read())['fixture']


def test_the_designers_sample_world_of_a_build_with_a_bound_query_holds_the_visitors_rows(monkeypatch):
    world = _sample_world(monkeypatch, {'spec': {}, **_manifest(bound_query(sql=INVOICES, name='my_invoices'))})
    assert {row['customer_id'] for row in world['synthetic_rows']['invoices']} == {EVALUATION_WORLD_VISITOR, 99}
    unbound = NamedQuery('invoices', INVOICES, {'customer': int}, True, 'tenant_id', 10, 2000)
    assert 'invoices' not in _sample_world(monkeypatch, {'spec': {}, **_manifest(unbound)})['synthetic_rows']


PIN = {'tool': 'my_invoices', 'version': '1', 'arguments': {}, 'source_id': 'qs_' + 'a' * 64, 'sha256': 'b' * 64}


def test_the_made_up_world_of_any_agent_allows_the_deployments_judge(monkeypatch):
    """A non-shop agent's made-up world had no judge provider, so a sensitive safety case (a made-up
    password) was never judged and the safety gate could never pass. The rows are invented, so the world allows the deployment's
    own judge, whatever the agent, as the shop's already did."""
    manifest = {'spec': {}, **_manifest(bound_query(sql=INVOICES, name='my_invoices'))}
    assert _sample_world(monkeypatch, manifest)['allowed_judge_providers'] == ['deployment-provider']
    assert _sample_world(monkeypatch, {'spec': {}})['allowed_judge_providers'] == ['deployment-provider']
    assert _sample_world(monkeypatch, manifest, judge=None)['allowed_judge_providers'] == [], 'a deployment with no judge'


def test_a_shop_world_keeps_its_judge_and_a_world_of_the_clients_real_rows_keeps_the_clients_list(monkeypatch):
    shop = _sample_world(monkeypatch, {'spec': {}}, capabilities=('woocommerce',))
    assert shop['allowed_judge_providers'] == ['deployment-provider'] and shop['privacy'] == 'sensitive'
    manifest = {'spec': {}, **_manifest(bound_query(sql=INVOICES, name='my_invoices'))}
    recorded = _sample_world(monkeypatch, manifest, pins=[PIN])
    assert recorded['query_samples'] == [PIN], 'the world holds a recording of the client\'s own read'
    assert recorded['allowed_judge_providers'] == [], 'real rows: the client\'s list, unchanged'


"""meets a connector read tied to the visitor, or a verified lookup, is a connector read like any other for verify
before you add. While it has no passing try on its current content the build refuses and names it with its try; the designer
tries it with an example customer (the bound argument the delivered agent's model can never pass), and then it passes."""
import asyncio

import httpx

from test_connector_visitor_reads import _declaration
from test_verify_before_add import _manifest, _states, world  # noqa: F401  (fixture)
from agentogami.adapters.http import recipe
from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts import build_checks as bc
from agentogami.hosts import trial_receipts as tr


def test_a_visitor_bound_read_and_a_verified_lookup_need_a_try_before_the_build_and_pass_after_it(world):
    products, store, wid, root = world
    declaration = _declaration()
    module = recipe.module_name(declaration)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    items, folded = bc.draft_checks(store, wid, _manifest(modules=[module]), root)
    states = {operation: state for _, _, operation, state in _states(items)}
    assert states['my_bookings'] == 'untried' and states['find_order'] == 'untried', states
    refusal = bc.untried_refusal(items, folded)
    for operation in ('my_bookings', 'find_order'):
        assert f'try_connector_read with connector {module} and operation {operation}' in refusal, refusal

    from agentogami.hosts.brain_trials import BrainTrials
    sent = []

    def answer(request):
        sent.append(str(request.url))
        if '/orders/' in request.url.path:
            return httpx.Response(200, json={'id': 7, 'billing': {'email': 'ana@client.example'}})
        return httpx.Response(200, json={'bookings': [], 'ok': True})
    owner = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset())
    trials = BrainTrials(None, None, owner, root, staged_connectors=lambda: (module,), environment='prod',
                         http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(answer),
                                                                          trust_env=False),
                         record_receipt=lambda **receipt: tr.append_receipt(store, wid, run_id='run-1', **receipt))
    for operation, example in (('my_bookings', {'customer_id': 4101}),
                               ('find_order', {'order_id': 7, 'email': 'ana@client.example'}),
                               ('get_status', {})):
        tried = asyncio.run(trials.connector_read(module, operation, example))
        assert tried.get('ok') is True and (tried.get('receipt') or {}).get('id'), (operation, tried)
    items, _ = bc.draft_checks(store, wid, _manifest(modules=[module]), root)
    assert {state for *_, state in _states(items)} == {'tried'}, _states(items)
    assert any('customerId=4101' in url for url in sent), sent


def _add(root, declaration):
    module = recipe.module_name(declaration)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    return module


def test_a_customer_agents_card_says_in_plain_words_who_can_ask_for_each_read_and_the_approval_digest_is_unchanged(world):
    """The card tells the client which reads a website visitor can ask about, which record a visitor sees by which detail, and what
    only the team can use, in the reads' own plain names: no module id, no warning about how to build it. Display only: not a
    refusal, and the manifest whose digest the client's approval binds is not touched. An internal agent's card says nothing."""
    import copy
    from agentogami.hosts.buildspec_destination import _digest
    from test_identifier_lookup import declaration as by_number
    from test_public_reads import SQL, declaration as shop
    from agentogami.adapters.sql import NamedQuery
    from agentogami.adapters.sql.kept import _candidate
    from test_kept_query_visitor import BINDING
    products, store, wid, root = world
    module = _add(root, shop(operations=['get_health', 'get_stock', 'find_order']))
    queries = [{**_candidate(BINDING, NamedQuery(name, SQL, {'day': str}, True, 'tenant_id', 20, 1000, public=public)), 'module': name}
               for name, public in (('free_tables', True), ('todays_takings', False))]
    manifest = {**_manifest(modules=[module]), 'kept_queries': queries, 'build_audience': 'customer'}
    before = copy.deepcopy(manifest)
    view = bc.card_view(store, wid, manifest, root)
    assert manifest == before and _digest(manifest) == _digest(before), 'the card reads the manifest only'
    assert view['visitors'] == {'public': ['stock', 'free tables'], 'team': ['health', 'todays takings'],
                                'lookups': [{'name': 'order', 'by': ['number', 'email'], 'single': False}]}
    assert 'warnings' not in view['checks'] and 'agentogami_conn_' not in str(view['visitors'])
    # two connections: each read says which one it is of; the same short name twice is written out
    second = _add(root, by_number())
    both = bc.visitor_lines({**_manifest(modules=[module, second]), 'build_audience': 'customer'}, root)
    assert both['public'] == ['stock (Corner Shop)']
    assert both['lookups'][1] == {'name': 'find order (Corner Shop)', 'by': ['number'], 'single': True}
    for audience in ('internal', None):
        plain = {**_manifest(modules=[module]), **({'build_audience': audience} if audience else {})}
        assert 'visitors' not in bc.card_view(store, wid, plain, root), audience
    assert bc.visitor_lines({**_manifest(modules=[]), 'build_audience': 'customer'}, root) == {}

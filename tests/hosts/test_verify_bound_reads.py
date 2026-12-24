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


def _for(audience, modules, **more):
    record = {'audience': audience, 'revision': 0, 'actor': None}   # a real manifest holds the stored record, not a word
    return {**_manifest(modules=modules), 'build_audience': record, **more}


def test_a_customer_agents_card_says_in_plain_words_who_can_ask_for_each_read_and_the_approval_digest_is_unchanged(world):
    """The card tells the client which reads a website visitor can ask about, which record a visitor sees by which detail, and what
    only the team can use, in the reads' own plain names (what they are described as, else their name in words): no module id, no warning about how to build it. Display only: not a
    refusal, and the manifest whose digest the client's approval binds is not touched. An internal agent's card says nothing."""
    import copy
    from agentogami.hosts.buildspec_destination import _digest
    from test_identifier_lookup import declaration as by_number
    from test_public_reads import SQL, declaration as shop
    from agentogami.adapters.sql import NamedQuery
    from agentogami.adapters.sql.kept import _candidate
    from test_kept_query_visitor import BINDING
    products, store, wid, root = world
    whole = shop(operations=['get_health', 'get_stock', 'find_order'])
    next(tool for tool in whole['tools'] if tool['name'] == 'get_stock')['keep'] = ['name', 'stock.in_stock']
    module = _add(root, whole)
    queries = [{**_candidate(BINDING, NamedQuery(name, SQL, {'day': str}, True, 'tenant_id', 20, 1000, public=public)), 'module': name}
               for name, public in (('free_tables', True), ('todays_takings', False))]
    manifest = _for('customer', [module], kept_queries=queries)
    before = copy.deepcopy(manifest)
    view = bc.card_view(store, wid, manifest, root)
    assert manifest == before and _digest(manifest) == _digest(before), 'the card reads the manifest only'
    assert view['visitors'] == {'public': ['Whether an item is in stock', 'free tables'], 'team': ['health', 'todays takings'], 'signed': [],
                                'lookups': [{'name': 'order', 'by': ['number', 'email'], 'single': False, 'fields': []}],
                                'shows': [{'name': 'Whether an item is in stock', 'fields': ['name', 'in stock']},
                                          {'name': 'free tables', 'fields': ['name', 'seats']}]}
    assert 'warnings' not in view['checks'] and 'agentogami_conn_' not in str(view['visitors'])
    # two connections: each read says which one it is of; a lookup is said as the record it finds
    second = _add(root, by_number())
    both = bc.visitor_lines(_for('customer', [module, second]), root)
    assert both['public'] == ['Whether an item is in stock (Corner Shop)']
    assert both['lookups'][1] == {'name': 'order (Corner Shop)', 'by': ['number'], 'single': True, 'fields': []}
    assert 'visitors' not in bc.card_view(store, wid, _for('internal', [module]), root)
    # the audience the design holds is the one that is built (as the card's own audience line reads it), whatever the stored choice says
    def designed(chosen, built):
        manifest = _for(chosen, [module])
        return bc.visitor_lines({**manifest, 'spec': {**manifest['spec'], 'audience': built}}, root)
    assert designed('internal', 'customer') and designed('customer', 'internal') == {}
    assert bc.visitor_lines(_for('customer', []), root) == {}


def test_the_card_never_hides_a_read_a_visitor_can_call_nor_what_he_must_give(world):
    """A lookup whose second value the document calls optional, a lookup in a database and the reads tied to a signed-in visitor: each
    was missing from the card or said less than the visitor gets."""
    from agentogami.adapters.sql import NamedQuery
    from agentogami.adapters.sql.kept import _candidate
    from test_identifier_lookup import document as by_number, spec_import
    from test_kept_query_visitor import BINDING
    from test_public_reads import OWNER, declaration as shop
    import json
    products, store, wid, root = world
    optional = by_number(match=True)
    optional['paths']['/orders/{number}']['get']['parameters'][1]['required'] = False
    checked = recipe.declaration_of(spec_import.from_openapi(json.dumps(optional)), name='shop', owner=OWNER, probe='get_health')
    assert [param['required'] for param in checked['tools'][1]['params']] == [True, False], 'the case the card got wrong'
    lines = bc.visitor_lines(_for('customer', [_add(root, checked)]), root)
    assert lines['lookups'] == [{'name': 'order', 'by': ['number', 'email'], 'single': False, 'fields': []}]
    query = lambda name, sql, parameters, **more: {'name': name, **{key: value for key, value in _candidate(BINDING, NamedQuery(  # noqa: E731
        name, sql, parameters, True, 'tenant_id', 20, 1000, **more)).items() if key != 'name'}, 'module': name}
    kept = [query('find_invoice', 'SELECT tenant_id, number, status, due_on FROM invoices WHERE number = %(number)s', {'number': str},
                  lookup={'param': 'number', 'field': 'number'}),
            query('find_return', 'SELECT * FROM returns WHERE number = %(number)s AND email = %(email)s', {'email': str, 'number': str},
                  lookup={'param': 'number', 'field': 'number'}),
            query('my_plan', 'SELECT tenant_id, plan FROM plans WHERE customer = %(who)s', {'who': str}, visitor='who')]
    bound = bc.visitor_lines(_for('customer', [_add(root, shop(operations=['get_health', 'my_bookings'], public=()))], kept_queries=kept), root)
    assert bound['signed'] == ['my bookings', 'my plan'] and bound['shows'] == [{'name': 'my plan', 'fields': ['plan']}]
    assert bound['lookups'] == [{'name': 'invoice', 'by': ['number'], 'single': True, 'fields': ['number', 'status', 'due on']},
                                {'name': 'return', 'by': ['number', 'email'], 'single': False, 'fields': []}]

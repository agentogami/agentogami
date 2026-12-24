"""RF-27 / a connector read on a public door answers one person's records only for the identity the platform verified.

Two kinds of connector read are tied to the visitor, both fixed in the connector's declaration (the approved build), never by
the agent's model:

* a **visitor-bound read** (`visitor`): one argument is filled by the host from the run's signed widget identity
  (`widget-user:<id>`, the id the client's own server signed). The tool has no such argument; one that arrives anyway is
  refused by name; an anonymous visitor, staff or a service gets `sign_in_needed` before any request;
* a **verified lookup** (`lookup`, the variant the fix plan names: order number plus email): the visitor gives both factors,
  the API is asked by the first, and the answer is shown only when the second matches the record's own field. "Not yours"
  and "not found" are the same answer, and failed tries are limited per visitor and per agent before any request.

Attack-asserting: the model passes another customer's id; the visitor types another customer's email; an anonymous visitor
asks for an order; repeated guesses; a visitor holding no `tools.read` never reaches an unbound read. Each refusal is a named
outcome the model can relay, and nothing is sent to the API for a refusal before I/O. The API is an `httpx.MockTransport`."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from test_api import api_db, no_network  # noqa: F401  (fixtures)

from agentogami import connector_recipes
from agentogami.adapters.http import recipe, spec_import
from agentogami.contracts import Deny, EffectClass, PolicySpec, Principal, PrincipalKind

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}


def _document(*, visitor=True, lookup=True):
    customer = {'name': 'customerId', 'in': 'query', 'required': True, 'schema': {'type': 'integer'}}
    if visitor:
        customer['x-agentogami-visitor'] = True
    email = {'name': 'email', 'in': 'query', 'required': True, 'schema': {'type': 'string'}}
    if lookup:
        email['x-agentogami-match'] = 'billing.email'
    return {
        'openapi': '3.0.3', 'info': {'title': 'Bookings API'}, 'servers': [{'url': 'https://api.example.com/v1'}],
        'paths': {'/status': {'get': {'operationId': 'getStatus'}},
                  '/bookings': {'get': {'operationId': 'myBookings', 'parameters': [customer]}},
                  '/orders/{orderId}': {'get': {'operationId': 'findOrder', 'parameters': [
                      {'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}, email]}}}}


def _declaration(**marks):
    return recipe.declaration_of(spec_import.from_openapi(json.dumps(_document(**marks))), name='bookings', owner=OWNER,
                                 probe='get_status')


def _tool(declaration, name):
    return next(tool for tool in declaration['tools'] if tool['name'] == name)


def _specs(declaration):
    return {binding.spec.name: binding.spec for binding in connector_recipes.http_recipe(declaration)}


# ---- the declaration ---------------------------------------------------------------------------------------------------

def test_the_marks_become_part_of_the_declaration_and_an_unmarked_connector_is_unchanged():
    marked, plain = _declaration(), _declaration(visitor=False, lookup=False)
    assert _tool(marked, 'my_bookings')['visitor'] == 'customer_id'
    assert _tool(marked, 'find_order')['lookup'] == {'param': 'email', 'field': 'billing.email'}
    assert 'visitor' not in _tool(plain, 'my_bookings') and 'lookup' not in _tool(plain, 'find_order')
    assert recipe.version(marked) != recipe.version(plain), 'the binding is part of what the client approves'
    document = _document(visitor=False, lookup=False)
    del document['paths']['/orders/{orderId}']['get']['parameters'][1]   # a connector of before RF-27
    before = recipe.declaration_of(spec_import.from_openapi(json.dumps(document)), name='bookings', owner=OWNER,
                                   probe='get_status')
    assert all(set(tool) <= {'name', 'method', 'path', 'query', 'headers', 'params', 'description'} for tool in before['tools'])
    assert _tool(marked, 'find_order')['query'] == {}, 'the checked factor is never sent to the API'


def test_the_bound_argument_is_not_the_models_and_the_reads_take_the_visitor_scope():
    specs = _specs(_declaration())
    bound, lookup, plain = specs['my_bookings'], specs['find_order'], specs['get_status']
    assert set(bound.input_model.model_fields) == set(), 'the tool has no argument for the visitor\'s id'
    with pytest.raises(Exception):
        bound.input_model.model_validate({'customer_id': 4102})
    assert set(lookup.input_model.model_fields) == {'order_id', 'email'}, 'both factors are the visitor\'s to give'
    assert bound.scopes == lookup.scopes == frozenset({'visitor.read'})
    assert plain.scopes == frozenset({'tools.read'}), 'an unbound read stays staff and internal only'
    assert all(spec.effect is EffectClass.READ for spec in specs.values())
    assert 'signed-in visitor' in connector_recipes.http_recipe(_declaration())[1].fn.__doc__


@pytest.mark.parametrize('change', ['write', 'unknown', 'float', 'both', 'lookup_sent', 'lookup_number', 'lookup_field'])
def test_a_mark_the_grammar_cannot_keep_is_refused(change):
    declaration = json.loads(json.dumps(_declaration()))
    bookings, order = _tool(declaration, 'my_bookings'), _tool(declaration, 'find_order')
    if change == 'write':
        bookings['method'] = 'POST'
    elif change == 'unknown':
        bookings['visitor'] = 'someone_else'
    elif change == 'float':
        bookings['params'][0]['type'] = 'number'
    elif change == 'both':
        bookings['lookup'] = {'param': 'customer_id', 'field': 'email'}
        bookings['params'][0]['type'] = 'string'
    elif change == 'lookup_sent':
        order['query'] = {'email': '{email}'}
    elif change == 'lookup_number':
        order['lookup'] = {'param': 'order_id', 'field': 'id'}
    else:
        order['lookup'] = {'param': 'email', 'field': 'billing..email'}
    with pytest.raises(ValueError):
        connector_recipes.check(declaration)


# ---- the host --------------------------------------------------------------------------------------------------------

class _Authority:
    async def current(self, client_id, tenant_id, subject_id):
        return SimpleNamespace(principal=Principal(client_id=client_id, tenant_id=tenant_id, subject_id=subject_id,
                                                   kind=PrincipalKind.USER, scopes=frozenset()))


def _person(subject, kind=PrincipalKind.USER):
    return Principal(client_id='c1', tenant_id='t1', subject_id=subject, kind=kind, scopes=frozenset({'visitor.read'}))


ORDERS = {41001: {'id': 41001, 'status': 'shipped', 'billing': {'email': 'Cara@Example.com'}},
          41010: {'id': 41010, 'status': 'out for delivery', 'billing': {'email': 'dana@example.com'}}}


def _host(sent, **options):
    from agentogami.hosts.http_recipes import RecipeTools

    def wire(request):
        sent.append(request)
        if request.url.path == '/v1/bookings':
            return httpx.Response(200, json={'customer': request.url.params['customerId'], 'bookings': ['b1']})
        found = ORDERS.get(int(request.url.path.rsplit('/', 1)[1]))
        return httpx.Response(404, json={'error': 'no such order'}) if found is None else httpx.Response(200, json=found)

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)
    return RecipeTools(None, authority=_Authority(), env='dev', client_factory=factory, **options)


def _call(host, name, args, principal):
    found = recipe.decode(_declaration())
    return asyncio.run(host.call(found, name, args, principal=principal))


def test_the_model_passing_another_customers_id_is_refused_by_name_and_nothing_is_sent():
    sent = []
    outcome = _call(_host(sent), 'my_bookings', {'customer_id': 4102}, _person('widget-user:4101'))
    assert outcome.model_result['error'] == 'parameters_refused' and sent == []


@pytest.mark.parametrize('who', [_person('widget-visitor:9f3a'), _person('u1'), _person('widget-user:'),
                                 _person('widget-user:4101', kind=PrincipalKind.SERVICE), _person('xwidget-user:4101')])
def test_an_anonymous_visitor_staff_or_a_service_is_asked_to_sign_in_before_any_request(who):
    sent = []
    outcome = _call(_host(sent), 'my_bookings', {}, who)
    assert outcome.model_result['error'] == 'sign_in_needed' and sent == []
    message = outcome.model_result['message']
    assert 'signed in' in message and 'person' in message, 'a plain refusal the agent can relay, with the hand-off option'


def test_a_signed_visitor_reads_only_with_their_own_signed_id():
    sent = []
    outcome = _call(_host(sent), 'my_bookings', {}, _person('widget-user:4101'))
    assert outcome.model_result['body']['customer'] == '4101'
    assert [request.url.params['customerId'] for request in sent] == ['4101']
    assert _call(_host([]), 'my_bookings', {}, _person('widget-user:a@b.example')).model_result['error'] == 'sign_in_needed', \
        'an integer binding takes only a plain signed number'


def test_a_verified_lookup_shows_the_order_only_when_both_factors_match():
    sent = []
    host = _host(sent)
    shown = _call(host, 'find_order', {'order_id': 41001, 'email': ' cara@example.com '}, _person('widget-visitor:1'))
    assert shown.model_result['body']['status'] == 'shipped', 'the email matches the order\'s own, whatever its case'
    assert [str(request.url) for request in sent] == ['https://api.example.com/v1/orders/41001'], 'the email is never sent'


def test_not_yours_and_not_found_are_the_same_answer():
    host = _host([])
    visitor = _person('widget-visitor:1')
    other = _call(host, 'find_order', {'order_id': 41010, 'email': 'cara@example.com'}, visitor)   # Dana's order
    missing = _call(host, 'find_order', {'order_id': 49999, 'email': 'cara@example.com'}, visitor)   # no such order
    assert other.model_result == missing.model_result
    assert other.model_result['error'] == 'not_found' and 'dana' not in json.dumps(other.model_result)


def test_failed_lookups_are_limited_per_visitor_before_any_request():
    from agentogami.hosts.http_recipes import LOOKUP_FAILURES_PER_VISITOR
    sent = []
    host = _host(sent)
    guesser = _person('widget-visitor:guess')
    for number in range(LOOKUP_FAILURES_PER_VISITOR):
        assert _call(host, 'find_order', {'order_id': 49000 + number, 'email': 'x@example.com'}, guesser
                     ).model_result['error'] == 'not_found'
    before = len(sent)
    limited = _call(host, 'find_order', {'order_id': 41001, 'email': 'cara@example.com'}, guesser)
    assert limited.model_result['error'] == 'lookup_limited' and len(sent) == before, 'refused before any request'
    assert 'person' in limited.model_result['message']
    assert _call(host, 'find_order', {'order_id': 41001, 'email': 'cara@example.com'}, _person('widget-visitor:other')
                 ).model_result['body']['id'] == 41001, 'another visitor is not locked out by one guesser'
    assert host.lookup_refusals[-1] == ('c1', 'widget-visitor:guess', 'find_order'), 'the refusal is recorded'


def test_failed_lookups_are_limited_per_agent_across_fresh_visitors():
    """A guesser who takes a new anonymous session for every try is stopped by the agent's own limit."""
    from agentogami.hosts.http_recipes import LOOKUP_FAILURES_PER_AGENT
    sent = []
    host = _host(sent)
    for number in range(LOOKUP_FAILURES_PER_AGENT):
        _call(host, 'find_order', {'order_id': 49000 + number, 'email': 'x@example.com'}, _person(f'widget-visitor:{number}'))
    before = len(sent)
    limited = _call(host, 'find_order', {'order_id': 41001, 'email': 'cara@example.com'}, _person('widget-visitor:new'))
    assert limited.model_result['error'] == 'lookup_limited' and len(sent) == before


def test_failed_tries_age_out_of_the_window():
    from agentogami.hosts.http_recipes import LOOKUP_FAILURES_PER_VISITOR, LOOKUP_WINDOW_S
    now = [1000.0]
    host = _host([], clock=lambda: now[0])
    guesser = _person('widget-visitor:guess')
    for number in range(LOOKUP_FAILURES_PER_VISITOR):
        _call(host, 'find_order', {'order_id': 49000 + number, 'email': 'x@example.com'}, guesser)
    assert _call(host, 'find_order', {'order_id': 41001, 'email': 'cara@example.com'}, guesser).model_result['error'] == 'lookup_limited'
    now[0] += LOOKUP_WINDOW_S + 1
    assert _call(host, 'find_order', {'order_id': 41001, 'email': 'cara@example.com'}, guesser).model_result['body']['id'] == 41001


# ---- who may call them -------------------------------------------------------------------------------------------------

def test_a_visitor_reaches_the_bound_reads_and_never_an_unbound_one():
    from agentogami.hosts.client_export import visitor_scopes
    from agentogami.kernel.policy.scopes import scopes_for
    from tests.hosts.test_golive_visitor import OWNER as TOOL_OWNER, SCOPES, _call as decide, _visitor, shop_spec
    spec = shop_spec()
    granted = visitor_scopes(spec, TOOL_OWNER, SCOPES, connector_visitor_reads=True)
    assert 'visitor.read' in granted and 'tools.read' not in granted
    assert 'visitor.read' not in visitor_scopes(spec, TOOL_OWNER, SCOPES), 'no bound read, no visitor read scope'
    specs = _specs(_declaration())
    held = _visitor(scopes_for(granted, (), PolicySpec()))
    assert isinstance(decide(held, specs['get_status'], PolicySpec()), Deny), 'the unbound read is not the visitor\'s'
    assert not isinstance(decide(held, specs['my_bookings'], PolicySpec()), Deny)
    assert not isinstance(decide(held, specs['find_order'], PolicySpec()), Deny)


def test_the_export_grants_the_visitor_read_scope_for_a_bound_connector_read():
    from agentogami.hosts.client_export import connector_visitor_reads
    assert connector_visitor_reads([('m', _declaration())]) is True
    assert connector_visitor_reads([('m', _declaration(visitor=False, lookup=False))]) is False


def test_staging_tells_the_designer_which_reads_a_website_visitor_can_reach():
    from agentogami.connector_recipes import visitor_reads
    assert visitor_reads(_declaration()) == {'bound': ['my_bookings'], 'lookup': ['find_order'], 'public': [], 'staff_only': ['get_status']}


# ---- through the real dispatch ------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_through_dispatch_a_staff_run_gets_sign_in_needed_for_a_bound_read_and_a_lookup_checks_its_factor(
        api_db, tmp_path_factory, monkeypatch):
    """The host reads the principal of the run dispatch authorized (never an argument): a staff run is not a signed visitor,
    so the bound read sends nothing; the verified lookup runs for anyone and shows only a record whose email matches."""
    from test_api import ALICE, on_the_host, token_values
    from test_sealed_credentials import KEY, KEY_REF, credential_root
    from wiring_harness import edit_yaml, key_secrets, settings_for
    from agentogami.adapters.secrets import variable_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.client import load_client
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    tmp_path = tmp_path_factory.mktemp('cv')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    document = _document()
    declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(document)), name='bookings',
        owner={'client_id': settings.client_id, 'tenant_id': 't1', 'subject_id': 'u1'}, probe='get_status')
    module = recipe.module_name(declaration)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('visitor.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])
    sent = []

    def wire(request):
        sent.append(str(request.url))
        return httpx.Response(200, json=ORDERS[41001])

    from agentogami.hosts import http_recipes
    seen, read = [], http_recipes._run_principal
    monkeypatch.setattr(http_recipes, '_run_principal', lambda action: seen.append(read(action)) or seen[-1])
    monkeypatch.setattr(http_recipes, 'create_web_client',
                        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False))
    model = CensusTransport('anthropic', [ToolCall('my_bookings', {}),
                                          ToolCall('find_order', {'order_id': 41001, 'email': 'dana@example.com'}),
                                          ToolCall('find_order', {'order_id': 41001, 'email': 'cara@example.com'}),
                                          Text('Done.')])
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def scenario():
        from agentogami.hosts.api import create_app
        from agentogami.hosts.auth import authenticator_for
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    started = await client.post('/api/sessions/bk/runs', headers=ALICE,
                        json={'input': 'My bookings and order 41001', 'request_key': 'bk-1'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('bk-1', 1)
                    await kernel.runtime.execute(lease)
        request = json.loads(model.requests[-1].body)
        results = [json.loads(next(line for line in block['content'][0]['text'].splitlines() if line.startswith('{')))
                   for message in request['messages'] for block in message.get('content', [])
                   if isinstance(block, dict) and block.get('type') == 'tool_result']
        assert [result.get('error') for result in results] == ['sign_in_needed', 'not_found', None], results
        assert results[2]['body']['id'] == 41001
        assert sent == ['https://api.example.com/v1/orders/41001'] * 2, 'the bound read sent nothing; the email never left'
        assert [principal.subject_id for principal in seen] == ['u1'] * 3, 'the run\'s own principal, read from dispatch'
    on_the_host(root, scenario())


def test_a_kept_query_tied_to_the_visitor_hands_the_agent_the_same_plain_sign_in_refusal():
    """The three kinds answer an unverified visitor alike: the shop's customer reads and a visitor-bound kept query too."""
    from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination, SqlResult
    from agentogami.adapters.sql.tools import named_read
    from agentogami.contracts import SecretRef
    from agentogami.hosts.delivery_widget import SIGN_IN_NEEDED_MESSAGE
    binding = SqlBinding('c1', 'acme', 'owner', SecretRef(secret='shop_db'), '2',
                         SqlDestination('db.example-client.test', 3306, 'shop', 'shop', 'mysql'))
    query = NamedQuery('my_plan', 'SELECT tenant_id, plan FROM users WHERE id = %(user_id)s', {'user_id': int}, True,
                       'tenant_id', 5, 1000, visitor='user_id')

    async def read(action, declaration):
        return SqlResult(False, 'sign_in_needed')
    outcome = asyncio.run(named_read(binding, query, read).fn(None, None))
    assert outcome.model_result['error'] == 'sign_in_needed'
    assert outcome.model_result['message'] == SIGN_IN_NEEDED_MESSAGE


def test_the_designer_is_told_which_staged_reads_a_website_visitor_can_reach():
    """RF-27 / (the design-time check): `propose_connector`'s result names the reads tied to the visitor and the ones a
    website visitor can never call, so a customer agent is not built on a read its visitors cannot reach."""
    from brain.connector_drafts import _summary
    staged = {'module': 'agentogami_conn_x', 'refs': [], 'tools': ['get_status', 'my_bookings', 'find_order'], 'probe': 'get_status',
              'writes': [], 'visitor_reads': {'bound': ['my_bookings'], 'lookup': ['find_order'], 'public': [], 'staff_only': ['get_status']}}
    result = _summary('bookings', {'spec': {'tools': []}}, staged)
    assert result['visitor_reads'] == staged['visitor_reads']
    assert 'get_status' in result['visitor_note'] and 'visitor' in result['visitor_note']
    quiet = _summary('bookings', {'spec': {'tools': []}}, {**staged, 'visitor_reads': {'bound': [], 'lookup': [], 'staff_only': []}})
    assert 'visitor_reads' not in quiet, 'a connector with no read says nothing about visitors'


def test_staging_reports_the_connectors_visitor_reads():
    from agentogami.hosts.http_recipes import stage
    import tempfile
    from pathlib import Path
    root = Path(tempfile.mkdtemp())
    bound = SimpleNamespace(principal=SimpleNamespace(**OWNER), client=SimpleNamespace(root=root))
    staged = stage(bound, 'bookings', spec_import.from_openapi(json.dumps(_document())), probe='get_status')
    assert staged['visitor_reads'] == {'bound': ['my_bookings'], 'lookup': ['find_order'], 'public': [], 'staff_only': ['get_status']}


def test_the_designer_may_try_a_bound_read_with_an_example_customer(tmp_path):
    """A try is the designer's, at design time, with the owner's key: it names an example customer for the bound
    argument, which the delivered agent's model can never do."""
    from agentogami.hosts.brain_trials import BrainTrials
    declaration = _declaration()
    module = recipe.module_name(declaration)
    (tmp_path / 'src' / module).mkdir(parents=True)
    (tmp_path / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    sent = []

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: sent.append(str(request.url)) or httpx.Response(200, json={'bookings': []})), trust_env=False)
    owner = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset())
    trials = BrainTrials(None, None, owner, tmp_path, staged_connectors=lambda: (module,), http_client_factory=factory,
                         environment='prod')
    answer = asyncio.run(trials.connector_read('bookings', 'my_bookings', {'customer_id': 4101}))
    assert answer['ok'] is True and sent == ['https://api.example.com/v1/bookings?customerId=4101']

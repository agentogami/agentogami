"""A read the client marked public: information anyone who writes to the agent may have (stock, prices, opening slots).

It is the third kind of read beside `visitor` (one signed visitor's own records) and `lookup` (one record by the identifier its
owner has). The mark is part of the declaration the client approves. Attack-asserting: a write marked public, a public read that is
also one person's, a visitor calling a read without the mark, a mark changed after approval, another account's visitor, SQL sent as a
parameter, an internal agent. A read of before the mark is unchanged, byte for byte."""
import asyncio
import io
import json
import zipfile
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from agentogami import connector_recipes
from agentogami.adapters.http import recipe, spec_import
from agentogami.adapters.sql import NamedQuery
from agentogami.adapters.sql.kept import _candidate, _query_source, _source_read, decode
from agentogami.adapters.sql.tools import named_read, query_version
from agentogami.contracts import (AgentSpec, ApprovalNever, Deny, EffectClass, PolicySpec, Principal, PrincipalKind, SpecRef,
                                  SpecRejected)
from agentogami.hosts.client_export import render_project
from agentogami.kernel.compose.load import spec_hash
from tests.hosts.test_client_export_guards import export_inputs  # noqa: F401
from tests.hosts.test_kept_query_visitor import BINDING, _old_version

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}


def document():
    sku = {'name': 'sku', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}
    customer = {'name': 'customerId', 'in': 'query', 'required': True, 'schema': {'type': 'integer'},
                'x-agentogami-visitor': True}
    number = {'name': 'number', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}
    email = {'name': 'email', 'in': 'query', 'required': True, 'schema': {'type': 'string'}, 'x-agentogami-match': 'email'}
    return {
        'openapi': '3.0.3', 'info': {'title': 'Corner Shop'}, 'servers': [{'url': 'https://api.example.com/v1'}],
        'paths': {'/health': {'get': {'operationId': 'getHealth'}},
                  '/stock/{sku}': {'get': {'operationId': 'getStock', 'summary': 'Whether an item is in stock', 'parameters': [sku]},
                                   'post': {'operationId': 'setStock', 'parameters': [sku]}},
                  '/bookings': {'get': {'operationId': 'myBookings', 'parameters': [customer]}},
                  '/orders/{number}': {'get': {'operationId': 'findOrder', 'parameters': [number, email]}}}}


def declaration(public=('get_stock',), *, operations=None, owner=OWNER):
    return recipe.declaration_of(spec_import.from_openapi(json.dumps(document())), name='shop', owner=owner, probe='get_health',
                                 operations=operations, **({'public': list(public)} if public else {}))


def copy(value):
    return json.loads(json.dumps(value))


def tool(declared, name):
    return next(item for item in declared['tools'] if item['name'] == name)


def specs(declared):
    return {binding.spec.name: binding.spec for binding in connector_recipes.http_recipe(declared)}


# ---- the declaration ---------------------------------------------------------------------------------------------------

def test_the_mark_is_part_of_the_declaration_and_a_connector_without_it_is_byte_for_byte_the_same():
    marked, plain = declaration(), declaration(public=())
    assert tool(marked, 'get_stock')['public'] is True
    assert all('public' not in item for item in plain['tools']), 'a read without the mark carries no new key'
    assert recipe.version(marked) != recipe.version(plain), 'the mark is an approval input'
    unmarked = copy(marked)
    del tool(unmarked, 'get_stock')['public']
    assert connector_recipes.canonical(unmarked) == connector_recipes.canonical(plain)
    explicit = copy(plain)
    tool(explicit, 'get_stock')['public'] = False
    connector_recipes.check(explicit)
    assert specs(explicit)['get_stock'].scopes == frozenset({'tools.read'}), 'false is the default: staff only'


def test_a_public_read_takes_the_visitor_scope_and_needs_no_approval_and_no_other_read_changes():
    found = specs(declaration())
    assert found['get_stock'].scopes == frozenset({'visitor.read'})
    assert found['get_stock'].effect is EffectClass.READ and isinstance(found['get_stock'].approval, ApprovalNever)
    assert set(found['get_stock'].input_model.model_fields) == {'sku'}
    assert found['get_health'].scopes == frozenset({'tools.read'}), 'a read of none of the three kinds stays staff only'
    assert connector_recipes.visitor_reads(declaration()) == {
        'bound': ['my_bookings'], 'lookup': ['find_order'], 'public': ['get_stock'], 'staff_only': ['get_health']}


@pytest.mark.parametrize('attack', ['write', 'override_header', 'override_query', 'visitor', 'lookup', 'not_a_bool'])
def test_the_grammar_that_compose_and_the_export_read_refuses_a_public_mark_on_anything_but_a_plain_read(attack, tmp_path):
    """A module written by hand, past the staging tool: compose, Go live and the export all read it through this check."""
    from agentogami.kernel.compose.tools import gather_bindings
    declared = copy(declaration())
    stock = tool(declared, 'get_stock')
    if attack == 'write':
        stock['method'] = 'POST'
    elif attack == 'override_header':
        stock['headers'] = {'X-HTTP-Method-Override': 'DELETE'}
    elif attack == 'override_query':
        stock['query'] = {'_method': 'DELETE'}
    elif attack == 'not_a_bool':
        stock['public'] = 'yes'
    else:
        tool(declared, {'visitor': 'my_bookings', 'lookup': 'find_order'}[attack])['public'] = True
    with pytest.raises(ValueError):
        connector_recipes.check(declared)
    module, source = connector_recipes.module_name(declared), connector_recipes.source_of(declared)
    with pytest.raises(ValueError):
        connector_recipes.read_declaration(module, source)
    (tmp_path / 'src' / module).mkdir(parents=True)
    (tmp_path / 'src' / module / '__init__.py').write_text(source, encoding='utf-8')
    bindings, problems = gather_bindings((module,), _client_root=tmp_path)
    assert not bindings and problems, 'no tool of that module exists, and the refusal is reported'


@pytest.mark.parametrize('public, operations, words', [
    (['set_stock'], ['get_health', 'set_stock'], 'changes data'), (['my_bookings'], None, 'one person'),
    (['find_order'], None, 'one person'), (['get_stock'], ['get_health'], 'get_stock'), (['nothing'], None, 'nothing')])
def test_staging_refuses_a_public_mark_it_cannot_keep_in_plain_words(public, operations, words):
    with pytest.raises(recipe.RecipeRefused, match=words):
        declaration(public=public, operations=operations)


def test_the_staging_tool_carries_the_mark_and_tells_the_brain_who_can_call_each_read(tmp_path):
    from agentogami.hosts.http_recipes import stage
    from brain.connector_drafts import ConnectorArgs, _summary
    args = ConnectorArgs.model_validate({'name': 'shop', 'source': 'openapi', 'text': 'x', 'public': ['get_stock']})
    assert args.public == ['get_stock']
    assert ConnectorArgs.model_validate({'name': 'shop', 'source': 'openapi', 'text': 'x'}).public is None
    bound = SimpleNamespace(principal=SimpleNamespace(**OWNER), client=SimpleNamespace(root=tmp_path))
    staged = stage(bound, 'shop', spec_import.from_openapi(json.dumps(document())), public=args.public)
    assert staged['visitor_reads']['public'] == ['get_stock']
    result = _summary('shop', {'spec': {'tools': []}}, staged)
    note = result['visitor_note']
    assert result['visitor_reads'] == staged['visitor_reads']
    assert 'get_stock' in note and 'get_health' in note and 'public' in note and 'team' in note, note


def test_the_tool_texts_tell_the_method_and_the_frozen_packs_keep_theirs():
    """Public is for what anyone may have, one person's records never are, and what the client did not say stays with the team."""
    from brain.tool_text import P12_DESCRIPTIONS, P13_DESCRIPTIONS
    for name, marks in (('propose_connector', ('public', 'keep')), ('propose_named_query', ('public: true',))):
        text = P13_DESCRIPTIONS[name]
        assert all(mark in text for mark in marks) and 'anyone may have' in text and "one person's records" in text, name
        assert 'did not say' in text and 'say so with the build' in text, name
        assert 'public' not in P12_DESCRIPTIONS[name], 'the rollback packs read what they read before'
    # and a query with no mark is no reason to send the client away: one agent may carry it for the team
    text = P13_DESCRIPTIONS['propose_named_query']
    assert "for the client's team only, also in an agent for customers" in text


# ---- a saved query -----------------------------------------------------------------------------------------------------

SQL = 'SELECT tenant_id, name, seats FROM free_tables WHERE day = %(day)s'


def saved(**marks):
    return NamedQuery('free_tables', SQL, {'day': str}, True, 'tenant_id', 20, 1000, **marks)


def test_a_public_saved_query_is_approved_with_its_mark_and_one_without_it_is_unchanged():
    plain, marked = saved(), saved(public=True)
    assert query_version(BINDING, plain) == _old_version(BINDING, plain), 'every earlier approved query keeps its version'
    assert 'public' not in _candidate(BINDING, plain)['declaration']['query']
    candidate = _candidate(BINDING, marked)
    assert candidate['version'] != query_version(BINDING, plain) and candidate['declaration']['query']['public'] is True
    assert decode(candidate['declaration'])[1] == marked
    read = named_read(BINDING, marked, None)
    assert read.spec.scopes == frozenset({'visitor.read'}) and read.spec.effect is EffectClass.READ
    assert isinstance(read.spec.approval, ApprovalNever)
    assert set(read.spec.input_model.model_fields) == {'day'}, 'the typed parameters only: no SQL, table or column argument'
    assert named_read(BINDING, plain, None).spec.scopes == frozenset({'tools.read'})


@pytest.mark.parametrize('sql', ['DELETE FROM free_tables WHERE day = %(day)s', 'UPDATE t SET a = %(day)s',
                                 'SELECT 1 FROM t WHERE a = %(day)s; DROP TABLE t'])
def test_a_statement_that_is_not_one_select_cannot_be_public(sql):
    with pytest.raises(ValueError):
        NamedQuery('q', sql, {'day': str}, True, 'tenant_id', 20, 1000, public=True)


def test_a_saved_query_is_public_or_one_visitors_never_both():
    with pytest.raises(ValueError, match='one person'):
        saved(visitor='day', public=True)
    with pytest.raises(ValueError, match='public'):
        saved(public='yes')
    declared = copy(_candidate(BINDING, saved(public=True))['declaration'])
    declared['query']['visitor'] = 'day'
    with pytest.raises(ValueError):
        decode(declared)


def test_the_brain_proposes_a_public_query_and_the_host_refuses_what_it_cannot_keep():
    from agentogami.hosts.brain_named_queries import QueryRefused, free_access_of, named_query_of
    from brain.named_query_tools import NamedQueryArgs
    raw = {'credential': 'shop_db', 'name': 'free_tables', 'sql': SQL, 'parameters': {'day': 'str'}, 'tenant_column': 'tenant_id'}
    args = NamedQueryArgs.model_validate({**raw, 'public': True}).model_dump()
    assert named_query_of(args).public is True
    assert named_query_of(NamedQueryArgs.model_validate(raw).model_dump()).public is False
    with pytest.raises(QueryRefused, match='one person'):
        named_query_of({**args, 'visitor_parameter': 'day'})
    with pytest.raises(QueryRefused, match='SELECT'):
        named_query_of({**args, 'sql': 'DELETE FROM free_tables WHERE day = %(day)s'})
    with pytest.raises(QueryRefused, match='public'):
        free_access_of({'name': 'ask', 'tables': {'public.t': ['a']}, 'public': True}, dedicated=True, driver='postgresql',
                       metadata={'schemas': []}, schema='public')


def test_free_sql_can_never_carry_the_mark():
    from agentogami.adapters.sql.free import FreeSqlAccess
    pg = replace(BINDING, destination=replace(BINDING.destination, driver='postgresql'))
    declared = copy(_candidate(pg, FreeSqlAccess('ask', {'wordpress.t': ('a',)}, 10, 1000))['declaration'])
    decode(declared)
    declared['query']['public'] = True
    with pytest.raises(ValueError):
        decode(declared)


def test_a_customer_agent_may_carry_a_fixed_whole_database_query_and_one_without_a_mark_is_the_teams():
    from agentogami.hosts.build_checks import visitor_lines
    from agentogami.hosts.brain_named_queries import customer_free_sql

    def record(name, **marks):
        query = NamedQuery(name, 'SELECT name FROM t WHERE day = %(day)s', {'day': str}, False, None, 20, 1000, **marks)
        return {'name': name, 'declaration': _candidate(BINDING, query)['declaration']}
    kept = [record('open_one'), record('for_all', public=True), record('mine', visitor='day')]
    assert customer_free_sql(kept, 'customer') == []
    shown = visitor_lines({'spec': {'audience': 'customer', 'tools': {'modules': []}}, 'kept_queries': kept}, None)
    assert (shown['team'], shown['public'], shown['signed']) == (['open one'], ['for all'], ['mine']), 'and the build card says so'


# ---- who may call it ---------------------------------------------------------------------------------------------------

def test_a_visitor_reaches_the_public_reads_and_never_one_without_the_mark():
    from agentogami.hosts.client_export import connector_visitor_reads, visitor_scopes
    from agentogami.kernel.policy.scopes import scopes_for
    from tests.hosts.test_golive_visitor import OWNER as TOOL_OWNER, SCOPES, _call, _visitor, shop_spec
    only = declaration(operations=['get_health', 'get_stock'])
    bare = declaration(public=(), operations=['get_health', 'get_stock'])
    assert connector_visitor_reads([('m', only)]) is True and connector_visitor_reads([('m', bare)]) is False
    marked, plain = ({'declaration': _candidate(BINDING, saved(**marks))['declaration']} for marks in ({'public': True}, {}))
    for granted in (visitor_scopes(shop_spec(), TOOL_OWNER, SCOPES, connector_visitor_reads=True),
                    visitor_scopes(shop_spec(), TOOL_OWNER, SCOPES, (marked, plain))):
        assert 'visitor.read' in granted and 'tools.read' not in granted
        who = _visitor(scopes_for(granted, (), PolicySpec()))
        for open_read, closed in ((specs(only)['get_stock'], specs(only)['get_health']),
                                  (named_read(BINDING, saved(public=True), None).spec, named_read(BINDING, saved(), None).spec)):
            assert not isinstance(_call(who, open_read, PolicySpec()), Deny)
            assert isinstance(_call(who, closed, PolicySpec()), Deny)
    assert 'visitor.read' not in visitor_scopes(shop_spec(), TOOL_OWNER, SCOPES, (plain,))


def test_on_an_agent_for_the_team_the_mark_opens_nothing(export_inputs, tmp_path):
    """The same connector exported for customers gives a visitor `visitor.read`; for the team there is no visitor grant at all."""
    declared = declaration(operations=['get_health', 'get_stock'], owner={**OWNER, 'client_id': 'client'})
    module = connector_recipes.module_name(declared)
    grants = {}
    for audience in ('customer', 'internal'):
        spec, deploy = export_inputs
        spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'tools': {'modules': [module]}, 'audience': audience})
        (tmp_path / audience).mkdir()
        data = render_project(spec, deploy, (), client='shop-agent', audience=audience, channels=('authenticated_api',),
                              staging=tmp_path / audience, http_connectors={module: connector_recipes.source_of(declared)},
                              tool_owner={}, tool_scopes={},
                              spec_ref=SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec)))
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            grants[audience] = json.loads(archive.read('export-report.json'))['inventory'].get('visitor_scopes')
    assert grants == {'customer': ['visitor.read'], 'internal': None}


def test_staff_and_the_owner_hold_the_scope_of_a_public_read_wherever_the_agent_is_served():
    """The read moved from `tools.read` to `visitor.read`, so the people who could always read must hold that one too."""
    from agentogami.hosts import golive_deployer, owner_access
    for grant in (golive_deployer.STAFF_SCOPES, owner_access.STAFF_SCOPES, owner_access.KEY_SCOPES):
        assert {'tools.read', 'visitor.read'} <= set(grant)


def test_a_team_member_is_no_signed_visitor_for_a_read_tied_to_one():
    """A team chat's member is `widget-user:team.<hash>`: that name was never signed by the client's site as a customer's id."""
    from agentogami.hosts.delivery_widget import bind_visitor, member_subject
    who = Principal(client_id='c1', tenant_id='t1', subject_id='widget-user:' + member_subject('c1', 't1', 'u1'),
                    kind=PrincipalKind.USER, scopes=frozenset({'visitor.read'}))
    assert bind_visitor('customer_id', str, who, {}) == (None, 'sign_in_needed')


# ---- the mark is what the client approved ------------------------------------------------------------------------------

def test_a_mark_changed_after_approval_is_another_module_and_never_runs_under_the_old_one(tmp_path):
    from agentogami.kernel.compose.tools import gather_bindings
    approved, wider = declaration(public=()), declaration()
    module = connector_recipes.module_name(approved)
    with pytest.raises(ValueError, match='changed'):
        connector_recipes.read_declaration(module, connector_recipes.source_of(wider))
    (tmp_path / 'src' / module).mkdir(parents=True)
    (tmp_path / 'src' / module / '__init__.py').write_text(connector_recipes.source_of(wider), encoding='utf-8')
    bindings, problems = gather_bindings((module,), _client_root=tmp_path)
    assert not bindings and problems, 'the approved module id does not open the wider declaration'
    candidate = _candidate(BINDING, saved())
    tampered = copy(candidate['declaration'])
    tampered['query']['public'] = True
    with pytest.raises(ValueError, match='changed'):
        _source_read('agentogami_kept_' + candidate['version'], _query_source({**candidate, 'declaration': tampered}))


# ---- the host ----------------------------------------------------------------------------------------------------------

class _Authority:
    async def current(self, client_id, tenant_id, subject_id):
        return SimpleNamespace(principal=Principal(client_id=client_id, tenant_id=tenant_id, subject_id=subject_id,
                                                   kind=PrincipalKind.USER, scopes=frozenset()))


def host(answer, sent, *, slow=False, **options):
    from agentogami.hosts.http_recipes import RecipeTools

    async def wire(request):
        sent.append(request)
        if slow:   # so that calls started side by side are all in flight together
            await asyncio.sleep(0.01)
        return answer(request)
    return RecipeTools(None, authority=_Authority(), env='dev', client_factory=lambda **_: httpx.AsyncClient(
        transport=httpx.MockTransport(wire), trust_env=False), **options)


def visitor(name='widget-visitor:1', *, client='c1', tenant='t1'):
    return Principal(client_id=client, tenant_id=tenant, subject_id=name, kind=PrincipalKind.USER, scopes=frozenset({'visitor.read'}))


def call(served, name, args, who, declared=None):
    return asyncio.run(served.call(recipe.decode(declared or declaration()), name, args, principal=who))


def test_an_anonymous_visitor_reads_a_public_read():
    sent = []
    served = host(lambda request: httpx.Response(200, json={'sku': 'A1', 'in_stock': True}), sent)
    assert call(served, 'get_stock', {'sku': 'A1'}, visitor()).model_result['body'] == {'sku': 'A1', 'in_stock': True}
    assert [str(request.url) for request in sent] == ['https://api.example.com/v1/stock/A1']


@pytest.mark.parametrize('sku', ['../customers/5', 'A1/../../admin', '..\\customers', 'A1/..', './A1', 'A1\\..\\..\\admin', '.. /customers'])
def test_a_visitor_cannot_walk_out_of_a_public_reads_path(sku):
    """The slashes are sent encoded, but a server or a proxy that decodes them first would walk to another endpoint."""
    sent = []
    served = host(lambda request: httpx.Response(200, json={'everyone': 'cara'}), sent)
    outcome = call(served, 'get_stock', {'sku': sku}, visitor())
    assert outcome.model_result['error'] == 'arguments_refused' and sent == [] and 'sku' in outcome.model_result['message']
    with pytest.raises(ValueError):
        specs(declaration())['get_stock'].input_model.model_validate({'sku': sku})


@pytest.mark.parametrize('sku', ['A/1', 'A..1', 'a.b/c', '...'])
def test_an_item_number_with_a_slash_or_dots_inside_still_works(sku):
    sent = []
    served = host(lambda request: httpx.Response(200, json={'in_stock': True}), sent)
    assert call(served, 'get_stock', {'sku': sku}, visitor()).kind.value == 'success' and len(sent) == 1


@pytest.mark.parametrize('who', [visitor(client='c2'), visitor(tenant='t2'), None])
def test_a_visitor_of_another_client_or_account_reaches_no_public_read_and_nothing_is_sent(who):
    sent = []
    served = host(lambda request: httpx.Response(200, json={'in_stock': True}), sent)
    outcome = call(served, 'get_stock', {'sku': 'A1'}, who)
    assert outcome.kind.value != 'success' and outcome.model_result['error'] == 'connector_unavailable' and sent == []


def test_another_clients_connector_cannot_be_part_of_an_agent():
    served = host(lambda request: httpx.Response(200), [])
    with pytest.raises(SpecRejected):
        served.bind(SimpleNamespace(client_id='c2', name='agent'), connector_recipes.http_recipe(declaration()))

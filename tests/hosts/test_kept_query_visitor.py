"""A kept query may bind one parameter to the signed widget visitor (`NamedQuery.visitor`). The host fills it from
`widget-user:<id>` only (kept_query_reads.visitor_arguments); the model has no such argument; such a read needs
`visitor.read`, the one database scope a visitor may hold; every other kept query stays staff and internal only (`tools.read`);
the binding is part of the approved declaration, version and source ('s pinned approval covers it).

Attack-asserting: the model passes another id; an unsigned visitor; a visitor reaching a query without the binding; the
binding dropped after approval; SQL injection through the bound value (real PostgreSQL)."""
import hashlib
import json
from dataclasses import asdict

import pytest
from psycopg import sql as pgsql

from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination, SqlHelper
from agentogami.adapters.sql.kept import _candidate, _query_source, _source_read, decode
from agentogami.adapters.sql.tools import named_read, query_version
from agentogami.contracts import (ApprovalNever, Deny, EffectClass, PolicySpec, Principal, PrincipalKind, SecretRef)
from agentogami.hosts.kept_query_reads import visitor_arguments
from agentogami.testing.db import run_async
from tests.adapters.test_sql_connector import sql_database  # noqa: F401  (real PostgreSQL login fixture)

BINDING = SqlBinding('c1', 'acme', 'owner', SecretRef(secret='shop_db'), '2',
                     SqlDestination('db.example-client.test', 3306, 'wordpress', 'wordpress', 'mysql'))
SQL = "SELECT tenant_id, plan FROM users WHERE id = %(user_id)s"


def query(visitor='user_id', kind=int, name='my_plan'):
    return NamedQuery(name, SQL, {'user_id': kind}, True, 'tenant_id', 5, 1000, visitor=visitor)


def visitor(subject='widget-user:144', kind=PrincipalKind.USER):
    return Principal(client_id='c1', tenant_id='acme', subject_id=subject, kind=kind, scopes=frozenset({'visitor.read'}))


def _old_version(binding, q):
    """query_version as it was before (no `visitor` key)."""
    value = {**asdict(binding), 'credential': binding.credential.secret,
             'query': {name: getattr(q, name) for name in ('name', 'sql', 'tenant_scoped', 'tenant_column', 'row_cap',
                                                           'timeout_ms')},
             'parameters': {name: kind.__name__ for name, kind in q.parameters.items()}}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def test_the_binding_is_part_of_the_approved_declaration_and_an_unbound_query_is_unchanged():
    unbound, bound = query(visitor=None), query()
    assert query_version(BINDING, unbound) == _old_version(BINDING, unbound), 'every earlier approved query keeps its version'
    assert query_version(BINDING, bound) != query_version(BINDING, unbound), 'the binding is an approval input'
    assert 'visitor' not in _candidate(BINDING, unbound)['declaration']['query']
    candidate = _candidate(BINDING, bound)
    assert candidate['declaration']['query']['visitor'] == 'user_id'
    assert decode(candidate['declaration'])[1] == bound, 'the source reloads with its binding'
    for refused in (dict(visitor='other'), dict(visitor='user_id', kind=float)):
        with pytest.raises(ValueError, match='signed visitor'):
            query(**refused)


def test_the_model_can_never_supply_or_override_the_bound_value():
    read = named_read(BINDING, query(), None)
    assert 'user_id' not in read.spec.input_model.model_fields, 'the tool has no such argument'
    assert read.spec.scopes == frozenset({'visitor.read'})
    with pytest.raises(Exception):
        read.spec.input_model.model_validate({'user_id': 146})        # an id the model invents is refused by the schema
    assert visitor_arguments(query(), visitor(), {'user_id': 146}) == (None, 'parameters_refused'), \
        'and refused again by the host if it ever arrives'
    assert visitor_arguments(query(), visitor(), {}) == ({'user_id': 144}, None), 'filled from the signed identity only'
    assert visitor_arguments(query(kind=str), visitor('widget-user:a.b@x'), {}) == ({'user_id': 'a.b@x'}, None)


@pytest.mark.parametrize('kind', [int, str])
@pytest.mark.parametrize('who', [visitor('widget-visitor:9f3a'), visitor('owner'), visitor('widget-user:'),
                                 visitor('widget-user:144', kind=PrincipalKind.SERVICE), visitor('xwidget-user:144'),
                                 visitor('staff-widget-user:144')])
def test_an_unsigned_visitor_gets_a_named_refusal(who, kind):
    """An anonymous visitor, staff, a service, or any subject that is not exactly `widget-user:<id>` is never filled in."""
    assert visitor_arguments(query(kind=kind), who, {}) == (None, 'sign_in_needed')


@pytest.mark.parametrize('who', [visitor('widget-user:7 OR 1=1'), visitor('widget-user:0144'), visitor('widget-user:-1')])
def test_a_numeric_binding_takes_only_a_plain_signed_number(who):
    assert visitor_arguments(query(kind=int), who, {}) == (None, 'sign_in_needed')


def test_a_visitor_never_reaches_a_query_without_the_binding():
    """Only `visitor.read` is a visitor's; an unbound kept query needs `tools.read`, which no visitor holds."""
    from agentogami.kernel.policy.scopes import scopes_for
    from tests.hosts.test_golive_visitor import _call, _visitor
    from agentogami.hosts.client_export import visitor_scopes
    from tests.hosts.test_golive_visitor import OWNER, SCOPES, shop_spec
    bound, unbound = named_read(BINDING, query(), None).spec, named_read(BINDING, query(visitor=None, name='all_plans'), None).spec
    assert unbound.scopes == frozenset({'tools.read'})
    record = {'declaration': _candidate(BINDING, query())['declaration']}
    unbound_record = {'declaration': _candidate(BINDING, query(visitor=None))['declaration']}
    granted = visitor_scopes(shop_spec(), OWNER, SCOPES, (record, unbound_record))
    assert 'visitor.read' in granted and 'tools.read' not in granted
    assert 'visitor.read' not in visitor_scopes(shop_spec(), OWNER, SCOPES, (unbound_record,)), \
        'a build with no bound query gives a visitor no database scope at all'
    held = scopes_for(granted, (), PolicySpec())
    policy = PolicySpec()
    assert isinstance(_call(_visitor(held), unbound, policy), Deny), 'the unbound query is not the visitor\'s'
    assert not isinstance(_call(_visitor(held), bound, policy), Deny), 'the bound one is'


def test_the_binding_dropped_after_approval_is_refused():
    """The approved source names its version; a source whose declaration lost the binding is not that approved source."""
    bound = query()
    candidate = _candidate(BINDING, bound)
    module, source = 'agentogami_kept_' + candidate['version'], _query_source(candidate)
    assert _source_read(module, source).fn._agentogami_kept_query[1] == bound
    dropped = json.loads(json.dumps(candidate['declaration']))
    del dropped['query']['visitor']
    tampered = _query_source({**candidate, 'declaration': dropped})
    with pytest.raises(ValueError, match='changed'):
        _source_read(module, tampered)
    from agentogami.hosts.golive_credentials import CredentialRefused, needs_of
    files = {'agent.yaml': json.dumps({'tools': {'modules': [module]}, 'capabilities': {}}),
             'export-report.json': json.dumps({'inventory': {'queries': [{'module': module}], 'woocommerce': None}}),
             f'src/{module}/__init__.py': tampered}
    with pytest.raises(CredentialRefused, match='not its approved source'):
        needs_of(files.get, files)


@pytest.mark.postgres
def test_sql_injection_through_the_bound_value_stays_data(sql_database):
    """Real PostgreSQL: the signed id is a bound parameter, never SQL text. (A real session cannot even carry these
    characters: a signed user id is `A-Za-z0-9._:@+-`; this builds the principal directly.)"""
    schema = sql_database.binding.destination.schema
    by_label = NamedQuery('my_order', f'SELECT tenant_id, total, label FROM {schema}.orders WHERE label = %(who)s',
                          {'who': str}, True, 'tenant_id', 10, 2000, visitor='who')
    owner = Principal(client_id='client-a', tenant_id='tenant-a', subject_id='staff-a', kind=PrincipalKind.USER,
                      scopes=frozenset())
    from tests.adapters.test_sql_connector import FixedSecrets, allowed
    from agentogami.adapters.sql import PostgresDriver
    helper = SqlHelper(binding=sql_database.binding, secrets=FixedSecrets(sql_database.credential),
                       driver=PostgresDriver(dev=True), queries=(by_label,), authorize_metadata=allowed,
                       authorize_rows=allowed, _credential_owner=owner)

    def rows(subject):
        who = owner.model_copy(update={'subject_id': subject})
        arguments, refused = visitor_arguments(by_label, who, {})
        assert refused is None
        result = run_async(helper._read(who, 'my_order', arguments))
        assert result.ok, result.error
        return [row['label'] if isinstance(row, dict) else row for row in result.rows]

    assert len(rows('widget-user:two')) == 1, 'the visitor\'s own row'
    for injection in ("widget-user:two' OR '1'='1", "widget-user:x' UNION SELECT tenant_id,total,label FROM "
                      f"{schema}.orders --", 'widget-user:%(__tenant_id)s'):
        assert rows(injection) == [], f'{injection!r} read rows'
    sql_database.admin.execute(pgsql.SQL('SELECT 1'))


def test_the_designer_can_propose_a_query_bound_to_the_signed_customer():
    """The brain's propose_named_query takes `visitor_parameter`; the host's declaration carries it, and the tool text tells
    the brain to bind the customer for a customer-facing read of one customer's own records."""
    from brain.named_query_tools import NamedQueryArgs, propose_named_query
    from agentogami.hosts.brain_named_queries import QueryRefused, named_query_of
    args = NamedQueryArgs.model_validate({'credential': 'acme_readonly_db', 'name': 'my_plan', 'sql': SQL,
                                          'parameters': {'user_id': 'int'}, 'tenant_column': 'tenant_id',
                                          'visitor_parameter': 'user_id'}).model_dump()
    staged = named_query_of(args)
    assert staged.visitor == 'user_id' and staged.tenant_scoped
    assert named_query_of({**args, 'visitor_parameter': None}).visitor is None
    with pytest.raises(QueryRefused, match='signed visitor'):
        named_query_of({**args, 'visitor_parameter': 'other'})
    # the tool text the process sends: p11's own words, or p12's short description (TD-1), whose visitor_parameter rule is asserted
    # here too, since TOOL_MOVED tracks only the sentences p12 dropped
    text = propose_named_query.fn.__doc__ or ''
    assert 'visitor_parameter' in text
    from brain import tool_text
    if tool_text.PROMPT in tool_text.P12_SURFACE:
        # The parameter's type note "(declared in `parameters`, str or int)" moved to the named-queries playbook
        # (a TOOL_MOVED row in tests/clients/brain/test_prompt_p12.py) to pay for the optional-filter sentence
        assert ('For a customer-facing agent, a query about one customer\'s own records must bind the customer: name its id '
                'parameter in `visitor_parameter`.') in ' '.join(text.split())
    else:
        assert 'signed-in customer' in text

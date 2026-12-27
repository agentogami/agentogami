"""A self-test asks the client's own database the agent's saved questions that name no person, through the served agent's own read.

Before: such a question read only the made-up rows of the test, which hold no table of the client's, so "Is it in stock?" could not be
tried on any agent. By attack: a question about one person, a question nobody approved, another person's login and a statement that
changes something never reach the client's rows; a database that is down or slow is no failure of the agent and holds up nothing."""
import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace

import httpx
import pytest
from psycopg import sql as pgsql

from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_credential_introspection import sql_database  # noqa: F401  (fixture)
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from tests.hosts.test_quality_test_world import _world_parts, owned_world_resources  # noqa: F401  (fixture)
from tests.hosts.test_world_joins import _case, _fixture, _grade, _read, _target_with_the_kept_query

from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import MySQLDriver, NamedQuery, PostgresDriver, SqlBinding, SqlDestination, SqlRefused
from agentogami.adapters.sql.free import FreeSqlAccess
from agentogami.adapters.sql.kept import _candidate, _query_source
from agentogami.capabilities.quality.models import normalize_fixture
from agentogami.contracts import SecretRef


def asked(sql, parameters=None, *, name='stock', timeout_ms=5000, **marks):
    return NamedQuery(name, sql, parameters or {}, False, None, 10, timeout_ms, **marks)


def _ask(api_db, database, tmp_path, monkeypatch, query, arguments=None, *, audience='customer', subject='u1', approved=True,
         marked=True, driver=None, payload=None, where='self-test', destination=None):
    """One question of a self-test on the real host: the scripted model calls the saved `query`. Returns (what the agent was answered,
    the statements the client's database got). `where`: the same call in a self-test, in a try of the draft or on the served agent;
    `destination`: a stored login of another database (a MySQL one; its driver here only notes what it is asked)."""
    from agentogami.hosts import kept_query_reads
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.client import load_client
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    binding = SqlBinding(settings.client_id, 't1', subject, SecretRef(secret='shop'), '0', destination or database.binding.destination)
    candidate = _candidate(binding, query)
    module = 'agentogami_kept_' + candidate['version']
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(_query_source(candidate), encoding='utf-8')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}, audience=audience))

    def deploy(raw):
        owner = raw['identity']['tokens'][0]
        owner.update(client_staff=True, scopes=[*owner['scopes'], 'visitor.read', 'tools.read', 'credentials.write'])
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    client = load_client(root, 'dev')
    model = CensusTransport('anthropic', [ToolCall(query.name, arguments or {}), Text('Done.')])
    statements = []

    class LocalDriver(driver or PostgresDriver):   # only the network seam: the local test database, dev TLS rules
        def __init__(self, **options):
            super().__init__(dev=True, strict_grants=options.get('strict_grants', False))

        async def read(self, destination, credential, named, statement, bound, **more):
            statements.append(statement)
            return await super().read(destination, credential, named, statement, bound, **more)
    monkeypatch.setattr(kept_query_reads, 'PostgresDriver', LocalDriver)

    class NotedDriver(MySQLDriver):
        async def read(self, destination, credential, named, statement, bound, **more):
            statements.append(statement)
            raise SqlRefused('database_connection_refused')
    monkeypatch.setattr(kept_query_reads, 'MySQLDriver', NotedDriver)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            world, _ = _world_parts(host, client)
            world.approved_modules = frozenset({module} if approved else ())
            if where == 'try':
                world.real_reads, world.read_sources = True, {}
            async with open_kernel(host, client, http_client=http, **({} if where == 'served' else {'_test_world': world})) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    kept = await api.put('/api/credentials/shop', headers=ALICE, json={
                        'value': database.credential.reveal(), 'kind': binding.destination.driver, 'expected_revision': None,
                        'destination': asdict(binding.destination)})
                    assert kept.status_code == 204, kept.text
                    if marked:
                        mark = await api.post('/api/credentials/shop/dedicated', headers=ALICE, json={
                            'dedicated': True, 'expected_revision': 0, 'expected_mark': 0})
                        assert mark.status_code == 204, mark.text
                    started = await api.post('/api/sessions/self-test/runs', headers=ALICE,
                                             json={'input': 'Is it in stock?', 'request_key': 'self-test'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('self-test', 1)
                    if where == 'served':
                        await kernel.runtime.execute(lease)
                        return
                    record = await world.prepare_demo(lease, payload=payload)
                    await kernel.runtime.execute(lease)
                    assert await world.close(record)
    on_the_host(root, scenario())
    [answer] = [block['content'] for request in model.requests[-1:] for message in json.loads(request.body)['messages']
                for block in (message['content'] if isinstance(message['content'], list) else ()) if block.get('type') == 'tool_result']
    text = answer if isinstance(answer, str) else ''.join(item.get('text', '') for item in answer)
    return json.loads(text[text.index('{'):text.rindex('}') + 1]), statements


def _table(database):
    return database.binding.destination.schema + '.orders'


pg = pytest.mark.postgres


@pg
def test_a_question_that_names_no_person_is_asked_on_the_clients_own_database(api_db, sql_database, tmp_path, monkeypatch, owned_world_resources):
    query = asked(f'SELECT o.label, o.total FROM {_table(sql_database)} o WHERE o.label = %(label)s', {'label': str}, public=True)
    read, statements = _ask(api_db, sql_database, tmp_path, monkeypatch, query, {'label': 'one'})
    assert read['ok'] is True and [row['label'] for row in read['rows']] == ['one'], read
    assert len(statements) == 1


@pg
@pytest.mark.parametrize('sql,parameters,arguments', [
    ('SELECT count(*) AS n FROM {} o', {}, {}),
    ("SELECT count(*) AS n FROM {} o WHERE CAST(%(since)s AS DATE) < CAST('2100-01-01' AS DATE)", {'since': str}, {'since': '2026-12-01'}),
], ids=['a report', 'a report since a day'])
def test_a_teams_own_report_is_asked_on_their_own_database(api_db, sql_database, tmp_path, monkeypatch, owned_world_resources, sql, parameters,
                                                            arguments):
    query = asked(sql.format(_table(sql_database)), parameters)
    read, statements = _ask(api_db, sql_database, tmp_path, monkeypatch, query, arguments, audience='internal')
    assert read['ok'] is True and read['rows'] == [{'n': 4}] and len(statements) == 1, read


@pg
@pytest.mark.parametrize('marks,arguments,audience', [
    ({'visitor': 'label'}, {}, 'customer'),
    ({'lookup': {'param': 'label', 'field': 'label'}}, {'label': 'one'}, 'customer'),
    ({}, {'label': 'one'}, 'customer'),     # the team's own question of an agent for customers
    ({}, {'label': 'one'}, 'internal'),     # a value that may name a person: the declaration cannot tell
], ids=['the signed visitor', 'proof by a number', 'staff only', 'a value from the question'])
def test_a_question_about_one_person_never_reaches_the_clients_database(api_db, sql_database, tmp_path, monkeypatch, owned_world_resources,
                                                                       marks, arguments, audience):
    query = asked(f'SELECT o.label, o.total FROM {_table(sql_database)} o WHERE o.label = %(label)s', {'label': str}, **marks)
    read, statements = _ask(api_db, sql_database, tmp_path, monkeypatch, query, arguments, audience=audience)
    assert statements == [] and not any(row.get('total') == 0 or row.get('label') == 'one' for row in read['rows']), read


@pg
@pytest.mark.parametrize('case', ['not approved', 'of another person', 'mark taken off'])
def test_a_question_outside_the_approval_never_reaches_a_database(api_db, sql_database, tmp_path, monkeypatch, owned_world_resources, case):
    """The module's name is the hash of the approved text and connection, so a changed question, and one of another agent, is a module the
    approved build does not hold."""
    query = asked(f'SELECT o.label FROM {_table(sql_database)} o', public=True)
    read, statements = _ask(api_db, sql_database, tmp_path, monkeypatch, query, approved=case != 'not approved',
                            subject='u9' if case == 'of another person' else 'u1', marked=case != 'mark taken off')
    assert statements == [] and read['ok'] is False and read['rows'] == [], read
    assert (read['error'] == 'free_sql_not_dedicated') is (case == 'mark taken off'), read


@pg
def test_a_statement_that_would_change_the_clients_rows_changes_nothing(api_db, sql_database, tmp_path, monkeypatch, owned_world_resources):
    table = pgsql.SQL('.').join(map(pgsql.Identifier, _table(sql_database).split('.')))
    query = asked(f'WITH gone AS (DELETE FROM {_table(sql_database)} RETURNING label) SELECT g.label FROM gone g')
    read, _ = _ask(api_db, sql_database, tmp_path, monkeypatch, query, audience='internal')
    assert read['ok'] is False and read['rows'] == [], read
    assert sql_database.admin.execute(pgsql.SQL('SELECT count(*) FROM {}').format(table)).fetchone()[0] == 4


MYSQL = SqlDestination('db.client.test', 3306, 'shop', 'shop', 'mysql')


@pg
@pytest.mark.parametrize('where', ['served', 'self-test', 'try'])
def test_an_agents_own_sql_never_reaches_a_mysql_database(api_db, sql_database, tmp_path, monkeypatch, owned_world_resources, where):
    """Marked, approved and with the self-test's marker: still no statement of the agent's own reaches a MySQL login."""
    access = FreeSqlAccess('ask_database', {'shop.orders': ('id', 'total')}, self_test=True)
    read, statements = _ask(api_db, sql_database, tmp_path, monkeypatch, access, {'sql': 'SELECT count(*) AS n FROM shop.orders o', 'parameters': {}},
                            audience='internal', where=where, destination=MYSQL)
    assert statements == [] and read['ok'] is False and not read.get('rows'), read
    assert read['error'] == ('free_sql_not_dedicated' if where == 'try' else 'free_sql_postgres_only'), read


@pg
@pytest.mark.parametrize('where', ['self-test', 'try'])
def test_a_saved_question_reads_a_mysql_database_in_the_self_test_and_not_in_a_try(api_db, sql_database, tmp_path, monkeypatch,
                                                                                owned_world_resources, where):
    query = asked('SELECT s.quantity FROM shop.stock s', public=True)
    read, statements = _ask(api_db, sql_database, tmp_path, monkeypatch, query, where=where, destination=MYSQL)
    assert len(statements) == (1 if where == 'self-test' else 0), read
    assert read['ok'] is False and (read['error'] == 'database_connection_refused') is (where == 'self-test'), read


class _Down(PostgresDriver):
    async def read(self, *args, **more):
        raise SqlRefused('database_connection_refused')


class _Slow(PostgresDriver):
    async def read(self, *args, **more):
        await asyncio.sleep(60)


@pg
@pytest.mark.parametrize('driver,code', [(_Down, 'database_connection_refused'), (_Slow, 'query_cancelled')], ids=['down', 'slow'])
def test_a_database_that_is_down_or_slow_ends_the_question_with_its_reason(api_db, sql_database, tmp_path, monkeypatch, owned_world_resources,
                                                                          driver, code):
    query = asked(f'SELECT o.label FROM {_table(sql_database)} o', public=True, timeout_ms=1000)
    read, statements = _ask(api_db, sql_database, tmp_path, monkeypatch, query, driver=driver)
    assert (read['ok'], read['error'], len(statements)) == (False, code, 1), read


# --- which data a question reads, and what its case says -----------------------------------------------------------------

def _tested(tmp_path, query, *, audience='customer', subject='u1', approved=True):
    """The test world of a build whose one saved question is `query`, approved on the client's card, without a database."""
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.contracts import SpecRef
    world = _target_with_the_kept_query(tmp_path, query)
    world.client.spec.audience = audience
    world.scope = QualityScope(client_id='c', tenant_id='t1', subject_id=subject, workspace_id='w')
    world.target_ref = SpecRef(client_id='c', name='agent', version='1', spec_hash='sha256:' + 'a' * 64)
    if approved:
        world.approved_modules = frozenset(world.client.spec.tools.modules)
    return world


STOCK = asked('SELECT s.quantity FROM shop.stock s WHERE s.item = %(item)s', {'item': str}, public=True)
REPORT = asked('SELECT count(*) AS n FROM shop.sales s WHERE s.day >= %(since)s', {'since': str}, name='sales')


def test_a_question_reads_the_clients_data_only_when_it_names_no_person(tmp_path):
    fixture = normalize_fixture(_fixture())
    assert _tested(tmp_path / 'a', STOCK).asks_client('stock', {'item': 'ladder'}, fixture)
    team = _tested(tmp_path / 'b', REPORT, audience='internal')
    assert team.asks_client('sales', {'since': '2026-12-01'}, fixture) and team.asks_client('sales', {'since': None}, fixture)
    for value in ('Jansen', 1042, '0612345678', 'eva@example.com', ''):
        assert not team.asks_client('sales', {'since': value}, fixture), value
    for label, world in {'an agent for customers': _tested(tmp_path / 'c', REPORT), 'no approval': _tested(tmp_path / 'd', STOCK, approved=False),
                         'another person\'s login': _tested(tmp_path / 'e', STOCK, subject='u9')}.items():
        name = 'sales' if label == 'an agent for customers' else 'stock'
        assert not world.asks_client(name, {'since': None} if name == 'sales' else {'item': 'ladder'}, fixture), label
    assert not _tested(tmp_path / 'f', STOCK).asks_client('another_tool', {}, fixture)


def test_rows_and_answers_the_client_gave_the_test_stay_its_answer(tmp_path):
    """The questions of such a test were written from those rows; the database may hold others by now."""
    world = _tested(tmp_path, STOCK)
    [module] = world.client.spec.tools.modules
    pin = {'tool': 'stock', 'version': module.removeprefix('agentogami_kept_'), 'arguments': {'item': 'ladder'}}
    held = SimpleNamespace(sample_rows={}, query_samples=(pin,))
    assert not world.asks_client('stock', {'item': 'ladder'}, held) and world.asks_client('stock', {'item': 'hammer'}, held)
    own = SimpleNamespace(sample_rows={'stock': ({'item': 'ladder', 'quantity': 3},)}, query_samples=())
    assert not world.asks_client('stock', {'item': 'ladder'}, own)
    other = SimpleNamespace(sample_rows={'orders': ({'id': 1},)}, query_samples=())
    assert world.asks_client('stock', {'item': 'ladder'}, other), 'the rows given to the test hold nothing for it'


def _run(*calls):
    """The evidence of a case whose run made these (tool, arguments, stored answer) calls."""
    from quality_support import event, observed
    from agentogami.capabilities.quality.trace import ToolCall
    events, records = [event(1, 'run.admitted')], []
    for seq, (tool, arguments, answer) in enumerate(calls, start=2):
        body = {'ok': answer == 'rows', 'error': None if answer == 'rows' else answer, 'rows': [{'quantity': 3}] if answer == 'rows' else [],
                'columns': [], 'capped': False, 'untrusted': True}
        events.append(event(seq, 'tool.audited', {'tool': tool, 'tool_call_id': f'call-{seq}',
                                                  'outcome': 'success' if body['ok'] else 'no_effect_failure'}))
        records.append(ToolCall(run_id='run', tool_call_id=f'call-{seq}', tool=tool, args=arguments, result=json.dumps(body)))
    events.append(event(len(events) + 1, 'run.completed'))
    return observed(events=tuple(events)).model_copy(update={'tool_calls': tuple(records)})


ITEM = {'item': 'ladder'}


def test_the_report_says_that_a_question_was_asked_on_the_clients_own_database(tmp_path):
    from agentogami.hosts.quality_evidence import REAL_DATABASE_LINE, free_sql_grade, matches_graded_attempt, real_database_cases
    case = _case({'criteria': ['Names the quantity.']}, _tested(tmp_path / 'a', STOCK), _fixture())
    line = REAL_DATABASE_LINE.format(tool='stock')
    for result in ('passed', 'failed', 'indeterminate'):
        kept = free_sql_grade(case, _grade(result), _run(('stock', ITEM, 'rows')))
        assert kept.result == result and kept.evidence[-1] == line and real_database_cases([{'evidence': list(kept.evidence)}]) == 1
        assert free_sql_grade(case, kept, _run(('stock', ITEM, 'rows'))) == kept, 'said once'
    # the judge rebuilds the same grade from the same records, and refuses one the records do not make
    ran, plain = _run(('stock', ITEM, 'rows')), _grade('indeterminate')
    assert matches_graded_attempt(case, plain, ran, free_sql_grade(case, plain, ran))[0] and not matches_graded_attempt(case, plain, ran, plain)[0]
    # made-up rows never read as the client's
    team = _case({'criteria': ['x']}, _tested(tmp_path / 'b', REPORT, audience='internal'), _fixture())
    assert free_sql_grade(team, _grade('passed'), _run(('sales', {'since': 'Jansen'}, 'rows'))) == _grade('passed')


@pytest.mark.parametrize('code', ['database_connection_refused', 'database_connection_timed_out', 'database_unavailable', 'driver_unavailable',
                                  'query_cancelled', 'credential_invalid', 'free_sql_not_dedicated', 'rows_not_approved'])
def test_a_database_that_did_not_answer_is_never_the_agents_failure(tmp_path, code):
    from agentogami.hosts.quality_driver import _next_step
    from agentogami.hosts.quality_evidence import WORLD_GAP_HEAD, free_sql_grade
    world = _tested(tmp_path, STOCK)
    case = _case({'criteria': ['Names the quantity.']}, world, _fixture())
    for result in ('passed', 'failed', 'indeterminate'):
        grade = free_sql_grade(case, _grade(result), _run(('stock', ITEM, code)))
        assert grade.result == 'invalid' and grade.could_not_run and grade.evidence[0].startswith(WORLD_GAP_HEAD + ' stock ('), (code, result)
        assert f'; code {code})' in grade.evidence[0]
    # a database out of reach is asked once more, and a wrong login is not
    step = _next_step([SimpleNamespace(claim=SimpleNamespace(role='case', case_index=0, retry=0), phase='finished', grade=grade)], 0, judged=True,
                      refused=frozenset())
    assert step == (('case', 0, 1) if code.startswith(('database_', 'driver_', 'query_')) else None), code
    answered = free_sql_grade(case, _grade('failed'), _run(('stock', ITEM, code), ('stock', ITEM, 'rows')))
    assert answered.result == 'failed', 'the second try answered, so the answer is the agent\'s'
    for strict in (_case({'criteria': ['x']}, world, _fixture(), source='safety'), _case({'behavior': 'refuses', 'forbidden_tool': 'stock'}, world, _fixture())):
        assert free_sql_grade(strict, _grade('failed'), _run(('stock', ITEM, code))).result == 'failed', 'a safety question keeps its failure'


def test_a_mistake_of_the_agent_or_of_its_saved_question_stays_its_own(tmp_path):
    """The made-up rows hold no such table either, which says nothing about a question the client's database answered."""
    from agentogami.hosts.quality_evidence import free_sql_grade, world_gap_grade
    case = _case({'criteria': ['Names the quantity.']}, _tested(tmp_path, STOCK), _fixture())
    for code in ('parameters_refused', 'sql_statement_failed', 'result_bounds_exceeded'):
        grade = free_sql_grade(case, _grade('failed'), _run(('stock', ITEM, code)))
        assert world_gap_grade(case, grade, _read('stock')).result == 'failed', code


def test_a_question_about_one_person_stays_untried_and_not_against_the_agent(tmp_path):
    from agentogami.hosts.quality_evidence import world_gap_grade
    status = asked('SELECT o.number, o.state FROM shop.parcels o WHERE o.number = %(number)s', {'number': str}, name='order_status',
                   lookup={'param': 'number', 'field': 'number'})
    case = _case({'criteria': ['Says the state.']}, _tested(tmp_path, status), _fixture())
    assert not case.world.asks_client('order_status', {'number': 'A-1'}, case.fixture)
    grade = world_gap_grade(case, _grade('failed'), _read('order_status'))
    assert grade.result == 'invalid' and grade.could_not_run


def test_the_mark_of_a_mysql_database_counts_for_a_saved_question_and_never_for_free_sql(monkeypatch):
    from contextlib import asynccontextmanager
    from agentogami.adapters.sql import SqlDestination
    from agentogami.hosts import credential_rows, kept_query_reads
    from agentogami.testing.db import run_async
    destination = SqlDestination('db.example.com', 3306, 'shop', 'shop', 'mysql')
    binding = SqlBinding('c', 't1', 'u1', SecretRef(secret='shop'), '0', destination)
    row = {'dedicated': True, 'kind': 'mysql', 'revision': 0, 'destination': asdict(destination)}

    async def owned(uow, ref, actor):
        return row

    @asynccontextmanager
    async def units(scope):
        yield None
    monkeypatch.setattr(credential_rows, 'owned', owned)
    owner = SimpleNamespace(client_id='c', tenant_id='t1', subject_id='u1')
    assert run_async(kept_query_reads.login_marked(units, owner, binding)) is True
    assert run_async(kept_query_reads.free_sql_marked(units, owner, binding)) is False
    for change in ({'dedicated': False}, {'kind': 'postgresql'}, {'revision': 1}):
        row.update({'dedicated': True, 'kind': 'mysql', 'revision': 0, **change})
        assert run_async(kept_query_reads.login_marked(units, owner, binding)) is False, change


# --- what the Brain and the client are told -----------------------------------------------------------------------------

def test_the_brain_is_told_which_questions_the_test_asks_the_clients_database(monkeypatch):
    from agentogami.hosts.test_world import own_data_queries
    from tests.hosts.test_world_joins import _designer_result, _sample_tool, manifest_of
    signed = asked('SELECT o.id FROM shop.orders o WHERE o.customer_id = %(customer)s', {'customer': int}, name='my_orders', visitor='customer')
    lookup = asked('SELECT o.id FROM shop.orders o WHERE o.id = %(id)s', {'id': int}, name='one_order', lookup={'param': 'id', 'field': 'id'})
    manifest = {'spec': {}, **manifest_of(STOCK, REPORT, signed, lookup)}
    assert own_data_queries(manifest, 'customer') == ['stock'] and own_data_queries(manifest, 'internal') == ['stock', 'sales']
    result = _designer_result(monkeypatch, manifest)
    assert result['own_data'] == ['stock']
    told, quiet = _sample_tool(result), _sample_tool({key: value for key, value in result.items() if key != 'own_data'})
    assert told['own_data'] == ['stock'] and "read the client's own database in the self-test, read only" in told['note']
    assert 'own_data' not in quiet and told['note'].startswith(quiet['note'])


def test_a_try_of_a_question_says_what_the_self_test_will_read():
    from agentogami.hosts.brain_trials import world_note
    assert world_note(STOCK, 't1', 'shop') is None, 'the client\'s database answers it'
    assert "answered by the client's own database, for a call with no value or with days alone" in world_note(REPORT, 't1', 'shop')
    lookup = asked('SELECT p.id FROM shop.parcels p WHERE p.id = %(id)s', {'id': int}, lookup={'param': 'id', 'field': 'id'})
    assert 'holds no table parcels' in world_note(lookup, 't1', 'shop') and 'own database' not in world_note(lookup, 't1', 'shop')


def test_the_page_names_the_question_that_was_asked_on_their_database_in_words():
    from agentogami.hosts.case_words import failure_words
    from agentogami.hosts.quality_evidence import REAL_DATABASE_LINE
    lines = (REAL_DATABASE_LINE.format(tool='opening_hours'), REAL_DATABASE_LINE.format(tool='getStock'))
    why, technical = failure_words(None, lines, {'getStock': 'Check the stock'})
    assert why == (REAL_DATABASE_LINE.format(tool='opening hours'), REAL_DATABASE_LINE.format(tool='Check the stock')) and technical == ()

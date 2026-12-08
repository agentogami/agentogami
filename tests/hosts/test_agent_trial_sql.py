"""A try (`try_agent`) of a draft with free SQL reads the client's REAL database only on a login the client marked as theirs
alone, through the delivered agent's own read, and records per call which rows it read, the statement as sent, the count and
the cut. The harness is test_free_sql_selftest.py's: the real brain designs the agent on a marked PostgreSQL login
(record_connection_need, propose_named_query with `tables`, set_tool), the client's database is the local test PostgreSQL (the
driver's network seam only: dev TLS rules), the models are CensusTransports.

Modes, by attack: `read` (three turns; the first reads real rows and the transcript shows the statement; before it, the brain's
try with an access list of its own is refused by the tool's arguments), `unmarked` (the client takes the mark off before the
try: nothing real is read and the refusal says why in words), `salaries` (a table outside the draft's list), `write`, `two`
(two statements) and `system` (a pg_catalog read): refused by the checker before any I/O, `other` (the draft names another
person's connection: nothing real is read). `named`, `named_unmarked` (a named query: real rows on the marked login,
made-up rows on an unmarked one, nothing sent), `named_race` (the mark comes off between the try's check and the read: the
read's own recheck refuses, nothing sent), `lost` and `lost_unmarked` (the host fails after the turns ran, so the brain's answer
comes back through dispatch's lookup: the run is still marked, the transcript holds the per-call facts and the made-up-rows
warning survives). In every mode the brain run is marked before the turns, so its web request after the try is refused, and
the login's value is in no request, no transcript and no log line."""
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
import json
import logging

import httpx
import pytest
import yaml
from psycopg import sql as pgsql

from clients.brain.test_asgi_brain import brain_client, _headers, _secret_values, _who  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401
from test_agent_trial_journey import _parsed, _results, _workbench_file
from test_brain_mounting_union import _configure
from test_credential_introspection import sql_database  # noqa: F401  (fixture)
from test_draft_trial_journey import _trial_runs
from test_quality_driver import brain_api_db  # noqa: F401  (fixture)
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import key_secrets
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import PostgresDriver
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = [pytest.mark.postgres, pytest.mark.docker]   # the brain host's execution backend, as the free-SQL self-test's
WORDS = 'Answer questions about our orders from the reporting database'
TURNS = ['How many orders are there in total?', 'Is that more than three?', 'Thanks.']


@asynccontextmanager
async def _serve(settings, client, products, model, secrets, driver):
    deps = await host_brain_deps(settings, client, secrets, products=products)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps,
                               _task_sandbox=configured_task_sandbox()) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            app.state.credentials._probe_driver = driver()
            app.state.credential_introspection._driver = driver()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://trysql.test') as api:
                yield api, kernel


def _forged(root, module, subject):
    """The same free-SQL access bound to another person's login: a module no try of this person may read real rows through."""
    from agentogami.hosts.buildspec_candidate import kept_query_candidate
    from agentogami.hosts.kept_queries import query_source
    from agentogami.kernel.compose.tools import collect_bindings
    [tool] = collect_bindings([module], _client_root=root)
    binding, query = tool.fn._agentogami_kept_query
    candidate = kept_query_candidate(replace(binding, subject_id=subject), query)
    name = 'agentogami_kept_' + candidate['version']
    (root / 'src' / name).mkdir()
    (root / 'src' / name / '__init__.py').write_text(query_source(candidate), encoding='utf-8')
    return name


@pytest.mark.parametrize('mode', ['read', 'unmarked', 'salaries', 'write', 'two', 'system', 'other', 'named', 'named_unmarked',
                                  'named_race', 'lost', 'lost_unmarked'])
def test_a_try_reads_the_clients_real_rows_only_on_a_marked_login_through_the_delivered_read(
        brain_api_db, brain_client, sql_database, tmp_path, monkeypatch, caplog, mode):
    from brain import kernel as brain_kernel, trial_tools
    monkeypatch.setattr(brain_kernel, 'try_agent', trial_tools.try_agent, raising=False)
    caplog.set_level(logging.DEBUG)
    path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
    deploy['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'tasks.write', 'credentials.write'), 'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}))
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    who = _who(settings.client_id)
    wid = products.create(who)
    shared = {}
    destination = sql_database.binding.destination
    schema, admin = destination.schema, sql_database.admin
    quoted = pgsql.Identifier(schema)
    admin.execute(pgsql.SQL("CREATE TABLE {}.staff_salaries (staff_id integer, salary integer)").format(quoted))
    admin.execute(pgsql.SQL("GRANT SELECT ON {}.staff_salaries TO {}").format(quoted, pgsql.Identifier(sql_database.role)))
    statements = []

    class LocalDriver(PostgresDriver):   # only the network seam: the local test database, dev TLS rules
        def __init__(self, **options):
            super().__init__(dev=True, strict_grants=options.get('strict_grants', False))

        async def read(self, destination, credential, query, statement, bound, **kwargs):
            if getattr(query, 'name', None) in ('ask_database', 'count_orders'):
                statements.append(statement)
            return await super().read(destination, credential, query, statement, bound, **kwargs)
    import agentogami.adapters.sql as sql_adapter
    from agentogami.hosts import kept_query_reads, sql_tools
    for module in (sql_adapter, kept_query_reads, sql_tools):
        monkeypatch.setattr(module, 'PostgresDriver', LocalDriver)
    need = {'ref': 'reports', 'service': 'Reporting database', 'kind': 'postgresql', 'scope': 'Read the orders',
            'destination': asdict(destination)}
    tables = {f'{schema}.orders': ['tenant_id', 'total', 'label']}
    named = mode.startswith('named')
    free = ({'credential': 'reports', 'name': 'count_orders', 'sql': f'SELECT count(*) AS n FROM {schema}.orders o',
             'parameters': {}} if named else {'credential': 'reports', 'name': 'ask_database', 'tables': tables})
    unmarked = mode in ('unmarked', 'named_unmarked', 'lost_unmarked')
    asked = {'read': f'SELECT count(*) AS n FROM {schema}.orders o', 'lost': f'SELECT count(*) AS n FROM {schema}.orders o',
             'lost_unmarked': f'SELECT count(*) AS n FROM {schema}.orders o',
             'unmarked': f'SELECT count(*) AS n FROM {schema}.orders o',
             'other': f'SELECT count(*) AS n FROM {schema}.orders o',
             'salaries': f'SELECT count(*) AS n FROM {schema}.staff_salaries s',
             'write': f'DELETE FROM {schema}.orders',
             'two': f'SELECT count(*) AS n FROM {schema}.orders o; DELETE FROM {schema}.orders',
             'system': 'SELECT usename FROM pg_catalog.pg_user u'}.get(mode)

    async def design(_):
        staged = _parsed_plain(_results(source, 'propose_named_query')[-1])
        assert staged['ok'] is True, staged
        shared['module'] = staged['module']
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': 'Answer order questions from the reporting database.',
             'evidence': {'kind': 'client_words', 'text': WORDS}},
            {'op': 'set_tool', 'module': staged['module'], 'evidence': {'kind': 'client_words', 'text': WORDS}}]})

    async def first_turn(sent):
        body = sent.body.decode()
        if 'tool_result' not in body:
            # The tool definition the draft agent is offered in a try, as the delivered agent is offered it
            shared['offered'] = {tool['name']: tool for tool in json.loads(body).get('tools', [])}
            return ToolCall('count_orders', {}) if named else ToolCall('ask_database', {'sql': asked, 'parameters': {}})
        found = '\\"n\\":4' in body or '"n":4' in body
        sample = '\\"n\\":2' in body or '"n":2' in body
        return Text('There are 4 orders.' if found else 'There are 2 orders.' if sample else 'I could not read the orders.')
    widen = ToolCall('try_agent', {'turns': ['How many staff?'], 'tables': {f'{schema}.staff_salaries': ['salary']}})
    replies = [ToolCall('record_needs', {'statements': WORDS}), ToolCall('record_connection_need', need), Text('Card'),
               ToolCall('test_connection', {'ref': 'reports'}), Text('Tested'),
               ToolCall('propose_named_query', free), design, Text('Designed'),
               widen, Text('Refused: no access list of my own.'),
               ToolCall('try_agent', {'turns': TURNS}), first_turn, first_turn, Text('Yes, more than three.'),
               Text('You are welcome.'),
               # The brain's web request in the same run, after the try: refused, nothing goes out
               ToolCall('web_fetch', {'url': 'https://example.com/orders'}), Text('Tried.')]
    source = CensusTransport('anthropic', replies)

    async def scenario():
        async with _serve(settings, client, products, source, secrets, LocalDriver) as (api, kernel):
            async def turn(key):
                response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                          json={'input': WORDS, 'request_key': key})
                assert response.status_code == 202, response.text
                [lease] = await kernel.runtime.claim('trysql', 1)
                await kernel.runtime.execute(lease)
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                                  json={'selected_mode': 'work'})).status_code == 200
            await turn('connect')
            assert (await api.put('/api/credentials/reports', headers=_headers(), json={
                'value': sql_database.credential.reveal(), 'kind': 'postgresql', 'destination': need['destination'],
                'expected_revision': None})).status_code == 204
            await turn('test')
            assert (await api.post('/api/credentials/reports/dedicated', headers=_headers(), json={
                'dedicated': True, 'expected_revision': 0, 'expected_mark': 0})).status_code == 204
            await turn('design')
            chosen = await api.put(f'/api/workspaces/{wid}/composition/audience', headers=_headers(),
                                   json={'audience': 'internal', 'expected_revision': 0})
            assert chosen.status_code == 200, chosen.text
            await turn('widen')
            shared['widen'] = _results(source, 'try_agent')[-1]
            shared['after_widen'] = await _trial_runs(kernel, wid)
            if unmarked:
                assert (await api.post('/api/credentials/reports/dedicated', headers=_headers(), json={
                    'dedicated': False, 'expected_revision': 0, 'expected_mark': 1})).status_code == 204
            if mode == 'other':
                from brain import designer_ops as ops
                store = products.owned(who, wid)
                draft = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
                spec = {**draft.spec, 'tools': {**draft.spec.get('tools', {}),
                                                'modules': [_forged(brain_client, shared['module'], 'u2')]}}
                store.write_file(wid, ops.DRAFT_PATH, ops.dumps(draft.model_copy(update={'spec': spec})), authority='brain')
            if mode == 'named_race':   # the mark comes off between the try's own check and the read's recheck
                from agentogami.hosts import kept_query_reads as reads
                real, calls = reads.free_sql_marked, []

                async def racing(*args, **kwargs):
                    calls.append(1)
                    return True if len(calls) == 1 else False
                monkeypatch.setattr(reads, 'free_sql_marked', racing)
            if mode.startswith('lost'):   # the host fails after the turns ran: the answer comes back through the lookup
                from agentogami.hosts import agent_trial
                ran = agent_trial.AgentTrials._turns

                async def failing(self, *args, **kwargs):
                    await ran(self, *args, **kwargs)
                    raise RuntimeError('the host failed after the turns ran')
                monkeypatch.setattr(agent_trial.AgentTrials, '_turns', failing)
            await turn('try')
            shared['result'] = _parsed(_results(source, 'try_agent')[-1])
            shared['web'] = _results(source, 'web_fetch')[-1]
            shared['file'] = await _workbench_file(kernel, products, who, wid, shared['result']['transcript'] or 'none')
            shared['trials'] = await _trial_runs(kernel, wid)
            from agentogami.capabilities.web.outbound import client_data_read
            shared['marked'] = client_data_read(shared['trials'][0]['session_id'].split(':')[2])
    try:
        run_async(scenario())
    finally:
        admin.execute(pgsql.SQL("DROP TABLE {}.staff_salaries").format(quoted))

    # the brain cannot bring an access list of its own into a try: the tool's arguments refuse it and nothing runs
    assert 'tables' in shared['widen'] and shared['after_widen'] == [], shared['widen']
    result = shared['result']
    assert [t['input'] for t in shared['trials']] == TURNS and len(result['turns']) == 3, result
    transcript = json.loads(shared['file'])
    [call] = transcript['turns'][0]['tool_calls']
    sql = call['sql']
    assert call['tool'] == ('count_orders' if named else 'ask_database'), call
    assert named or call['arguments'] == {'sql': asked, 'parameters': {}}, call
    # A try offers the SQL tool with its own description, the delivered agent's, never an empty one; for free
    # SQL that is the contract (values in parameters, schema.table, an example call) and the approved list
    offered = ' '.join((shared['offered'][call['tool']].get('description') or '').split())
    if named:
        assert offered.startswith('Read the reviewed named query'), offered
    else:
        assert 'put it in `parameters`' in offered and 'Example: {"sql"' in offered, offered
        assert f'{schema}.orders(tenant_id, total, label)' in offered, offered
    # The brain run was marked before the turns (on every path, the lookup's too): its web request is refused
    assert shared['marked'] is True and 'I read your data in this step' in shared['web'], shared['web']
    if mode in ('read', 'lost', 'named'):
        assert sql['rows_from'] == 'real' and sql['ok'] is True and sql['row_count'] == 1 and sql['capped'] is False, sql
        assert 'count(*)' in sql['statement'].lower() and statements == [sql['statement']], (sql, statements)
        assert result['turns'][0]['reply'] == 'There are 4 orders.' and 'sql_rows' not in result, result
        assert transcript['sql_rows'] == 'real'
    elif mode == 'named_unmarked':
        assert sql['rows_from'] == 'sample' and sql['ok'] is True and statements == [], (sql, statements)
        assert 'not marked as belonging only to this client' in sql['note'], sql
        assert result['turns'][0]['reply'] == 'There are 2 orders.' and 'do not trust' in result['sql_rows'], result
    elif mode == 'named_race':
        assert sql['rows_from'] == 'real' and sql['ok'] is False and sql['error'] == 'free_sql_not_dedicated', sql
        assert statements == [], 'the read rechecked the mark itself: nothing was sent'
    elif mode in ('unmarked', 'other', 'lost_unmarked'):
        assert sql['rows_from'] == 'none' and sql['ok'] is False and sql['statement'] is None, sql
        assert statements == [], 'nothing was read from the client'
        words = 'not the login of the person' if mode == 'other' else 'not marked as belonging only to this client'
        assert words in sql['note'] and words in call['result'], (sql, call['result'])
        assert 'do not trust' in result['sql_rows'] and result['turns'][0]['reply'] == 'I could not read the orders.'
    else:
        assert sql['rows_from'] == 'real' and sql['ok'] is False and sql['statement'] is None, sql
        assert statements == [], 'a refused statement never reaches the database'
        code = {'salaries': 'sql_table_not_approved', 'write': 'sql_write_refused'}.get(mode)
        assert sql['error'].startswith('sql_') and (code is None or sql['error'] == code), sql
    if mode.startswith('lost'):   # the lookup's answer: a replay of the try, from its own transcript
        assert 'ran this try before' in result['note'] and result['transcript'], result
    # the login's value is in no request, no transcript and no log line
    secret = sql_database.credential.reveal()
    assert all(secret not in request.body.decode() for request in source.requests)
    assert secret not in shared['file'] and secret not in json.dumps(result) and secret not in caplog.text


def _parsed_plain(text):
    return json.loads(text.split('\n\n', 1)[1].rsplit('\n</untrusted_tool_result>', 1)[0]) if text.startswith('<untrusted') \
        else json.loads(text)

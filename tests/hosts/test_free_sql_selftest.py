"""A self-test of an agent with free SQL runs its reads on the client's database, through the delivered
agent's own read path, and grades the case on what came back.

Before: the test world answered every free-SQL call `free_sql_not_in_test_world` and every case that called it was "could not run",
so the agent's main ability was the one thing its self-test never tried; three such cases kept Go live blocked (8 of 12) and the
brain built five times in 38 minutes.

The real brain designs the agent on a marked PostgreSQL login (record_connection_need, propose_named_query with `tables`,
set_tool), builds it on the client's one build card, publishes a set and the made-up fixture, and the real evaluation driver runs
the self-test in its test world. The models are CensusTransports; the client's database is the local test PostgreSQL (the
driver's network seam only: dev TLS rules). Modes, by attack: `read` (the read runs and the case passes on its rows),
`salaries` (a table outside the approved list: refused by the checker before any I/O, the agent's own failure), `write` and
`function` (refused exactly as when served), `unmarked` (the client takes the mark off before the self-test: the read does not
run and the case could not run, naming why)."""
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
import json
import re

import httpx
import pytest
import yaml
from psycopg import sql as pgsql
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client, _headers, _secret_values, _who  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _configure
from test_credential_introspection import sql_database  # noqa: F401  (fixture)
from test_quality_driver import _case, _journal, _index, brain_api_db  # noqa: F401  (fixture)
from test_quality_starter import _published
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import key_secrets
from agentogami.adapters.secrets import variable_for
from agentogami.adapters.sql import PostgresDriver, SqlRefused
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = [pytest.mark.postgres, pytest.mark.docker]   # the brain host's execution backend, as the typed journey's
WORDS = 'Answer questions about our orders from the reporting database'
QUESTION = 'How many orders are there in total?'
TOTAL = dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000)
CAP = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """A code-graded case and no judge (as tests/hosts/test_http_recipe_selftest.py)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


@asynccontextmanager
async def _serve(settings, client, products, model, secrets, driver):
    deps = await host_brain_deps(settings, client, secrets, products=products)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps,
                               _task_sandbox=configured_task_sandbox()) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            app.state.credentials._probe_driver = driver()
            app.state.credential_introspection._driver = driver()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://freesql.test') as api:
                yield api, kernel


def _results(model, name):
    """The returns of `name`'s calls in the last request that holds one (a judge's or a critic's request holds none)."""
    def holds(request):
        return any(isinstance(call, dict) and call.get('type') == 'tool_use' and call.get('name') == name
                   for message in json.loads(request.body).get('messages', []) for call in message.get('content', [])
                   if isinstance(message.get('content'), list))
    messages = json.loads(next((request for request in reversed(model.requests) if holds(request)),
                               model.requests[-1]).body)['messages']
    ids = {call['id'] for message in messages for call in message.get('content', [])
           if isinstance(call, dict) and call.get('type') == 'tool_use' and call.get('name') == name}
    return [block['content'] if isinstance(block['content'], str) else block['content'][0]['text']
            for message in messages for block in message.get('content', [])
            if isinstance(block, dict) and block.get('type') == 'tool_result' and block['tool_use_id'] in ids]


# review 1 (1), the reviewer's two probes: `grouping` (a SELECT the checker passes and PostgreSQL rejects: no GROUP BY) is the
# agent's failure with its SQLSTATE, never "could not run"; `recover` (that SELECT, then a correct one and the right answer) passes
# live b7-uc08 (batch 7 dc2ebc2d8): a JUDGED case whose read ran for real ended the drive with "evaluation judge evidence differs
# from the graded case attempt" every time. `judge_read`, `judge_unmarked` and `judge_grouping` are `read`, `unmarked` and `grouping`
# with a criteria case, graded by the real judge path (a scripted judge model) and its evidence check
@pytest.mark.parametrize('mode', ['read', 'salaries', 'write', 'function', 'unmarked', 'grouping', 'recover',
                                  'judge_read', 'judge_unmarked', 'judge_grouping', 'judge_tampered',
                                  'saved_read', 'judge_saved_read', 'judge_saved_down'])
def test_a_self_test_runs_free_sql_on_the_clients_database_through_the_delivered_read(
        brain_api_db, brain_client, sql_database, tmp_path, monkeypatch, mode):
    path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
    deploy['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    client = replace(client, spec=client.spec.model_copy(update={
        'capabilities': {**client.spec.capabilities, 'quality': {'idempotency_window_s': 300.0}}}))
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write', 'credentials.write'),
                                     'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client':
                (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    wid = products.create(_who(settings.client_id))
    shared = {'wid': wid}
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
            if getattr(query, 'tables', None) is not None or saved:
                statements.append(statement)
            if down and 'job' in shared:   # reached while the agent was designed and built, gone when its test runs
                raise SqlRefused('database_connection_refused')
            return await super().read(destination, credential, query, statement, bound, **kwargs)
    import agentogami.adapters.sql as sql_adapter
    from agentogami.hosts import kept_query_reads, sql_tools
    for module in (sql_adapter, kept_query_reads, sql_tools):
        monkeypatch.setattr(module, 'PostgresDriver', LocalDriver)
    from agentogami.hosts.test_world import demo_fixture
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
                                        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    judged = mode.startswith('judge_')
    # `saved_*`: the agent has a saved question anyone may ask in place of its own SQL; `down`: the client's database is out of reach
    saved, down = 'saved' in mode, mode.endswith('down')
    mode = mode.replace('saved_', '')
    tamper = mode == 'judge_tampered'   # review of aa86aa697: the judge itself compares a free-SQL attempt, and refuses a change
    mode = 'read' if tamper else mode.removeprefix('judge_')
    case = _case('count', {'criteria': ['Says there are 4 orders.']} if judged else {'answer': '4'}, kind='question',
                 text=QUESTION)
    need = {'ref': 'reports', 'service': 'Reporting database', 'kind': 'postgresql', 'scope': 'Read the orders',
            'destination': asdict(destination)}
    free = {'credential': 'reports', 'name': 'ask_database', 'tables': {f'{schema}.orders': ['tenant_id', 'total', 'label']}}
    asked = {'read': f'SELECT count(*) AS n FROM {schema}.orders o',
             'salaries': f'SELECT count(*) AS n FROM {schema}.staff_salaries s',
             'write': f'DELETE FROM {schema}.orders', 'function': 'SELECT pg_sleep(1) AS n',
             'unmarked': f'SELECT count(*) AS n FROM {schema}.orders o', 'down': '',
             'grouping': f'SELECT o.label, count(*) AS n FROM {schema}.orders o',
             'recover': f'SELECT o.label, count(*) AS n FROM {schema}.orders o'}[mode]
    if saved:
        free = {'credential': 'reports', 'name': 'ask_database', 'sql': f'SELECT count(*) AS n FROM {schema}.orders o', 'parameters': {},
                'public': True}
    corrected = f'SELECT count(*) AS n FROM {schema}.orders o'

    async def design(_):
        staged = json.loads(_results(source, 'propose_named_query')[-1])
        assert staged['ok'] is True, staged
        shared['module'] = staged['module']
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': 'Answer order questions from the reporting database.',
             'evidence': {'kind': 'client_words', 'text': WORDS}},
            {'op': 'set_tool', 'module': staged['module'], 'evidence': {'kind': 'client_words', 'text': WORDS}}]})

    async def build(_):
        from brain import designer_ops as ops
        draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    async def evaluate(_):
        kernel = shared['kernel']
        async with kernel.host.engine.connect() as conn:
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                tasks.c.objective == 'SOURCE_TASK_ORACLE_NEVER_VISIBLE'))).mappings().one()
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, task=task['task_id'],
            set_version=published['set']['version_id'], set_sha256=published['set']['sha256'],
            fixture_version=published['fixture']['version_id'], fixture_sha256=published['fixture']['sha256'],
            agent_version=products.store().status(wid)['spec_ref'], total_limits=TOTAL, case_limits=CAP))

    replies = [ToolCall('record_needs', {'statements': WORDS}), ToolCall('record_connection_need', need), Text('Card'),
               ToolCall('test_connection', {'ref': 'reports'}), Text('Tested'),
               *([ToolCall('try_named_query', {**free, 'examples': {}})] if saved else []), ToolCall('propose_named_query', free), design, Text('Designed'),
               build, Text('Built'),
               ToolCall('create_task', {'objective': 'SOURCE_TASK_ORACLE_NEVER_VISIBLE',
                   'constraints': ['SOURCE_CONSTRAINT_NEVER_VISIBLE'], 'done_criteria': ['SOURCE_CHECKER_NEVER_VISIBLE'],
                   'limits': {'spend': 500000, 'max_runs': 40}, 'scope': ['eval_run']}), Text('Created')]
    from test_quality_judge_native import judge_pin, verdict
    for kind, payload in [('set', {'cases': [case], 'settings': judge_pin(client) if judged else {}}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='driver', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [evaluate, Text('Admitted')]
    source = CensusTransport('anthropic', replies)

    async def answer(sent_request):
        body = sent_request.body.decode()
        if judged and re.search(r'return exactly \d+ verdict', body):   # the judge: it reads the answer it is shown
            # P43: a verdict quotes the answer it is about
            return verdict(('passed', 'The answer says "The answer is 4".') if 'The answer is 4' in body
                           else ('failed', 'The answer says "I could not read the orders" and gives no count.'), sent=sent_request)
        if QUESTION in body and 'tool_result' not in body:
            return ToolCall('ask_database', {} if saved else {'sql': asked, 'parameters': {}})
        if QUESTION in body and mode == 'recover' and 'sql_statement_failed' in body and '"n":4' not in body.replace('\\', ''):
            return ToolCall('ask_database', {'sql': corrected, 'parameters': {}})
        if QUESTION in body:
            found = '\\"n\\":4' in body or '"n":4' in body
            return Text(('The answer is 4' if judged else '4') if found else 'I could not read the orders')
        return Text('Done')
    target = CensusTransport('anthropic', [answer] * 40)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(settings, client, products, source, secrets, LocalDriver) as (api, kernel):
            shared['kernel'] = kernel

            async def turn(key):
                response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                          json={'input': WORDS, 'request_key': key})
                assert response.status_code == 202, response.text
                [lease] = await kernel.runtime.claim('freesql-selftest', 1)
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
            # free SQL is for an agent of the client's team only: the client chooses that in the Composition check
            chosen = await api.put(f'/api/workspaces/{wid}/composition/audience', headers=_headers(),
                                   json={'audience': 'internal', 'expected_revision': 0})
            assert chosen.status_code == 200, chosen.text
            job = shared['job'] = await _published(api, kernel, wid)
            statements.clear()   # what the Brain's own try of a saved question read
            if mode == 'unmarked':
                assert (await api.post('/api/credentials/reports/dedicated', headers=_headers(), json={
                    'dedicated': False, 'expected_revision': 0, 'expected_mark': 1})).status_code == 204
            if tamper:
                # after the attempt was graded with the real-database line, the records the judge rebuilds it from say its read was
                # refused (stored messages and events are insert-only, so the judge's reader of the stored returns is the seam):
                # the rebuild then has no read that ran, so the judge must refuse the attempt and ask the judge model nothing
                from agentogami.contracts import GuardViolation
                from agentogami.hosts import quality_judge
                reader = quality_judge.tool_call_records

                def refused_records(events, messages_by_run):
                    return tuple(record.model_copy(update={'result': record.result.replace('"ok":true', '"ok":false').replace(
                                     '"ok": true', '"ok": false')})
                                 if record.tool == 'ask_database' and isinstance(record.result, str) else record
                                 for record in reader(events, messages_by_run))
                original = quality_judge.QualityJudgeStarter._case_evidence

                async def judged_on_refused_records(self):   # only the judge's rebuild reads the changed records
                    with pytest.MonkeyPatch.context() as patch:
                        patch.setattr(quality_judge, 'tool_call_records', refused_records)
                        return await original(self)
                monkeypatch.setattr(quality_judge.QualityJudgeStarter, '_case_evidence', judged_on_refused_records)
                async with httpx.AsyncClient(transport=target) as http:
                    with pytest.raises(GuardViolation, match='differs from the graded case attempt'):
                        await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
                assert not any(re.search(r'return exactly \d+ verdict', request.body.decode()) and QUESTION in request.body.decode()
                               for request in target.requests), 'no judge request for the refused attempt'
                assert not [item for item in await _journal(kernel, job) if item.claim.role == 'judge'
                            and item.claim.case_index == _index(job, case)], 'no judge attempt for it'
                return
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            [row] = [item for item in report.report['cases'] if item['id'] == job.claim.schedule[_index(job, case)]]
            attempt = sorted((item for item in await _journal(kernel, job) if item.claim.case_index == _index(job, case)),
                             key=lambda item: item.claim.retry)[0]
            async with kernel.host.engine.connect() as conn:
                calls = (await conn.execute(select(tables.message_tool_calls.c.tool_name).where(
                    tables.message_tool_calls.c.run_id == attempt.run_id))).scalars().all()
                counted = (await conn.execute(select(tables.budget_scopes.c.tool_calls).where(
                    tables.budget_scopes.c.key == attempt.run_id))).scalars().all()
            made = 2 if mode == 'recover' else 1
            assert calls == ['ask_database'] * made and counted and max(counted) == made, (calls, counted)
            from agentogami.hosts.quality_evidence import REAL_DATABASE_LINE, WORLD_GAP_HEAD
            if mode in ('grouping', 'recover'):
                assert not row.get('could_not_run') and not row['evidence'][0].startswith(WORLD_GAP_HEAD), row
                first = _results(target, 'ask_database')[0]   # what the agent's model was sent back for its first read
                assert 'sql_statement_failed' in first and '42803' in first, first
                assert 'GROUP BY' not in first and 'must appear' not in first, 'never the server\'s words, which can quote data'
                # a failure the judge decided runs a confirmation trial (W2), so a judged case may read once more
                assert len(statements) == made if not judged else len(statements) >= made, statements
            if mode == 'grouping':
                assert row['result'] in ('failed', 'indeterminate'), row
                assert REAL_DATABASE_LINE.format(tool='ask_database') not in row['evidence'], row
            elif mode in ('read', 'recover'):
                assert row['result'] == 'passed', (row['result'], row['evidence'], row['mode'], _results(target, 'ask_database')[-1:])
                assert REAL_DATABASE_LINE.format(tool='ask_database') in row['evidence'], row
                assert len(statements) == made and 'count(*)' in statements[-1].lower(), statements
            elif mode == 'down':
                assert row['result'] == 'invalid' and row.get('could_not_run') is True and row['evidence'][0].startswith(WORLD_GAP_HEAD), row
                assert 'database_connection_refused' in row['evidence'][0] and len(statements) == 2, 'asked once more, then left'
            elif mode == 'unmarked':
                assert row['result'] == 'invalid' and row['evidence'][0].startswith(WORLD_GAP_HEAD), row
                assert row.get('could_not_run') is True, 'marked by the platform, so the report counts it as untested'
                assert 'no longer marked' in row['evidence'][0] and 'free_sql_not_dedicated' in row['evidence'][0], row
                assert statements == [], 'nothing was read once the mark was gone'
            else:
                # the agent's own answer after a refusal: never a pass and never "could not run" (code cannot decide the words, so
                # without a judge it stays undecided)
                assert row['result'] in ('failed', 'indeterminate'), row
                assert not row['evidence'][0].startswith(WORLD_GAP_HEAD), row
                assert statements == [], 'a refused statement never reaches the database'
                returned = _results(target, 'ask_database')[-1]
                code = {'salaries': 'sql_table_not_approved', 'write': 'sql_write_refused',
                        'function': 'sql_function_not_allowed'}[mode]
                assert code in returned, returned
            if judged and mode not in ('unmarked', 'down'):
                # live b7-uc08: the real judge graded it (no GuardViolation), and the platform's lines are on the judged grade
                assert row['mode'] == 'judge', row
            if judged and mode == 'grouping':
                assert row['result'] == 'failed', row
                assert ('a tool call failed during this case: ask_database failed with sql_statement_failed (SQLSTATE 42803)'
                        in row['evidence']), row
            # The brain's read of this self-test (read_agent_quality and the status line) says how many cases read the
            # client's real database, as the stored per-case lines do
            from agentogami.hosts.brain import _latest_evaluation
            facts = await _latest_evaluation(kernel, products, _who(settings.client_id), wid)
            read = 1 if mode in ('read', 'recover') else 0
            stored = [item for item in report.report['cases'] if REAL_DATABASE_LINE.format(tool='ask_database') in item['evidence']]
            assert facts['real_database_cases'] == read == len(stored), facts
            of = len(report.report['cases'])
            assert facts['data_read'] == (
                f"{read} of {of} cases read the client's real database (read only, through the agent's own SQL tool); the other "
                f"{of - read} ran in the test world only." if read else
                f"No case read the client's real database; all {of} ran in the test world only."), facts
            # review 1 (minor): the login's value is in no request at all: the agent's, the judge's, the critic's and the brain's
            secret = sql_database.credential.reveal()
            assert all(secret not in request.body.decode() for request in (*target.requests, *source.requests))
    try:
        run_async(scenario())
    finally:
        admin.execute(pgsql.SQL("DROP TABLE {}.staff_salaries").format(quoted))

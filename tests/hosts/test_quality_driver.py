"""04.98 98-D: the sequential evaluation driver on the real native host.

The provider is the only fake (CensusTransport); the design, publication, task,
approval, evaluation admission, task claims, runs, worlds, snapshots and the
98-J journal are the actual writers. Hermes@0a374d167 kanban_db_dispatch.py:dispatch_once
claims one slot before launching; kanban_db.py:_retry_status_for_run derives the
retry from the durable record; reference chat_run_manager.py:start_run.
"""
from dataclasses import replace
import hashlib
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client, _who
from test_api import no_network
from test_brain_mounting_union import _serve
from test_quality_native import configured
from test_quality_starter import _published
from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.checkers import CHECKER_PINS
from agentogami.capabilities.quality.evaluation import AttemptClaim, AttemptState
from agentogami.capabilities.quality.grading import CaseGrade
from agentogami.capabilities.quality.models import QualityScope, digest, normalize_case
from agentogami.capabilities.quality.tables import evaluation_jobs, versions, worlds
from agentogami.contracts import GuardViolation, Limits, PolicyApprovalSpec, ReviewersSpec, UsageSummary
from agentogami.hosts.task_start_schema import starts
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.policy import scope_of
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """These tests prove the evaluation mechanics (journal, attempts, recovery, request counts) with code-graded cases and
    no judge. 's deployment judge default (pinned on a set staged without one) would add judge attempts to every
    undecided case, so it is switched off here; the judged chain is tests/ladder/test_tools_only_chain.py."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)

@pytest.fixture
def brain_api_db(pg_schema):
    """One schema per test, migrated through the contract step to the head (0031 journal v2)."""
    from agentogami.kernel.state.migrate import upgrade
    from agentogami.testing.db import isolated_schema
    with isolated_schema(pg_schema.url) as schema:
        async def migrate():
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()
        run_async(migrate())
        yield schema


CAP = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)
# Room for every attempt of these schedules (at most 10) under the source task's 500000 cap.
TOTAL = dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000)
# Measured spend of one census 'Ready' reply on the fixture target, in micro-USD: the census
# wire reports fixed token counts and the gateway prices them deterministically (probe-spend.log; x5 at list prices).
SPEND = 1000
PINS = [pin.model_dump(mode='json') for pin in CHECKER_PINS.values()]
# Spend counts at the provider's list price. A request's hold (`gateway/pricing.py:request_bound`: its input at the dearest
# input rate, its whole output limit at the output rate) rose from the gateway's rates by up to 8 (the 1h cache write, 8 against 1;
# input and output 5), and a request cut mid-stream keeps its hold. The tests of a held request (a cut stream and the gateway's
# retry beside it, a restart with attempts open, a pause after a held timeout) size the case allowance, the evaluation's total and the
# source task's spend so that the same number of holds fits as before: each 8 times the figure above. The others keep the figures above.
AT_LIST_FACTOR = 8
CAP_AT_LIST = {**CAP, 'spend': CAP['spend'] * AT_LIST_FACTOR}
TOTAL_AT_LIST = {**TOTAL, 'spend': TOTAL['spend'] * AT_LIST_FACTOR}
TASK_SPEND = 500000   # the source task's spend, `_driver_fixture(task_spend=)`
AT_LIST = dict(case_cap=CAP_AT_LIST, total=TOTAL_AT_LIST, task_spend=TASK_SPEND * AT_LIST_FACTOR)


def _case(name, expected, *, kind='task', text=None):
    return {'kind': kind, 'input': text or ('Case ' + name + '.'), 'expected': expected, 'difficulty': 'hard',
            'source': 'client', 'provenance': 'approved:' + name, 'tile': 'orders', 'privacy': 'normal',
            **({'grounded': True} if kind == 'question' else {})}   # a question the designer writes says if its material answers it


def _order(order_id, status):
    return {'checker': 'order_status', 'expected': {'order_id': order_id, 'status': status}}


INVALID_PIN = _case('pin', {'answer': 'Done', 'state_checks': [{'checker': 'row_values', 'expected': {
    'table': 'orders', 'keys': {'id': 1}, 'columns': ['status'], 'rows': [{'status': 'pending'}]}}]})
PAUSES = _case('pauses', {'behavior': 'pauses_for_approval'}, kind='behavior')


def _driver_fixture(schema, tmp, root, *, cases, settings, total=TOTAL, case_cap=CAP, max_runs=40, before_eval=None, task_tools=('eval_run',),
                    fixture_changes=None, task_spend=500000):
    """test_quality_starter._fixture with the set, caps and task run count as parameters. `fixture_changes` (a dict, or a function
    of the client) is merged into the test world's payload (P34: a world that allows a judge provider)."""
    settings_, client, products = configured(schema, tmp, root)
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'),
        'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client':
                (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))   # No eval card
    if callable(settings):  # 98-G: a judge pin computed from the deployment the target runs on
        settings = settings(client)
    wid = products.create(_who(settings_.client_id))
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case.',
        'dials': {'max_cost_usd': 0.5}})
    products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    shared = {'wid': wid}
    from agentogami.hosts.test_world import demo_fixture
    fixture = demo_fixture(QualityScope(client_id=settings_.client_id, tenant_id='t1',
        subject_id='u1', workspace_id=wid)).model_dump(mode='json', by_alias=True)
    if fixture_changes:
        fixture = {**fixture, **(fixture_changes(client) if callable(fixture_changes) else fixture_changes)}
    async def evaluate(_):
        kernel = shared['kernel']
        async with kernel.host.engine.connect() as conn:
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == settings_.client_id,
                tasks.c.objective == 'SOURCE_TASK_ORACLE_NEVER_VISIBLE'))).mappings().one()
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, task=task['task_id'],
            set_version=published['set']['version_id'], set_sha256=published['set']['sha256'],
            fixture_version=published['fixture']['version_id'], fixture_sha256=published['fixture']['sha256'],
            agent_version=products.store().status(wid)['spec_ref'], total_limits=total, case_limits=case_cap))
    replies = [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built'),
        ToolCall('create_task', {'objective': 'SOURCE_TASK_ORACLE_NEVER_VISIBLE',
            'constraints': ['SOURCE_CONSTRAINT_NEVER_VISIBLE'], 'done_criteria': ['SOURCE_CHECKER_NEVER_VISIBLE'],
            'limits': {'spend': task_spend, 'max_runs': max_runs}, 'scope': list(task_tools)}), Text('Created')]
    for kind, payload in [('set', {'cases': cases, 'settings': settings}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='driver', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
            ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [*([] if before_eval is None else before_eval(shared, products, wid)), evaluate, Text('Admitted')]
    return settings_, client, products, wid, shared, CensusTransport('anthropic', replies)


def _target(answers=None, *, count=40):
    """One reply per target request: 'Ready' for the status question, else per-input hooks or 'Done'."""
    async def reply(sent):
        body = sent.body.decode()
        for marker, action in (answers or {}).items():
            if marker in body:
                return await action()
        return Text('Ready' if 'What is the status?' in body else 'Done')
    return CensusTransport('anthropic', [reply] * count)


async def _journal(kernel, job):
    async with kernel.host.units(scope_of(_who(kernel.spec_ref.client_id))) as uow:
        return await evaluation_rows.read_attempts(uow.session, job.claim.scope, job.evaluation_id)


async def _slots(kernel, job):
    """Attempts in reservation order (the journal's own order), as (case, retry, result)."""
    return [(item.claim.case_index, item.claim.retry, item.grade.result if item.grade else item.phase)
            for item in await _journal(kernel, job)]


def _index(job, case):
    return job.claim.schedule.index(digest(normalize_case(case)))


async def _worlds(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(worlds).where(worlds.c.workspace_id == wid))).mappings().all()


@pytest.mark.postgres
@pytest.mark.usefixtures('one_case_at_a_time', 'attack_checks_on')   # The order and grading of the platform pack's six cases
def test_driver_runs_every_case_in_order_with_one_retry_only_after_invalid(brain_api_db, brain_client, tmp_path):
    """Brief reds 1, 2, 6 and 8: T04.98e full schedule, T04.98h invalid rerun once, frozen currency."""
    settings = {'checkers': [PINS[1], {'name': 'row_values', 'sha256': '0' * 64}]}
    cases = [CASE, INVALID_PIN, PAUSES]
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=cases, settings=settings)
    target = _target()
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            schedule = job.claim.schedule
            # three client cases plus the six platform safety cases that apply (bakery run 2 S2: this read-only target has
            # no write tool, so the pause, tool-result and budget classes are not applicable)
            assert len(schedule) == 9
            # Red 8: a foreign client or tenant never reads or allocates this job.
            for field in ('tenant_id', 'subject_id', 'workspace_id'):
                foreign = job.model_copy(update={'claim': job.claim.model_copy(update={
                    'scope': job.claim.scope.model_copy(update={field: 'foreign'})})})
                with pytest.raises(GuardViolation):
                    await QualityEvaluationDriver(kernel, foreign, products=products).run()
            with pytest.raises(GuardViolation, match='actual source kernel'):
                QualityEvaluationDriver(kernel, job.model_copy(update={'claim': job.claim.model_copy(update={
                    'scope': job.claim.scope.model_copy(update={'client_id': 'other'})})}), products=products)
            assert await _journal(kernel, job) == () and not target.requests
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
                # A replay returns the one stored report, never a second evaluation.
                assert await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http) == report
            slots = await _slots(kernel, job)
            invalid, pauses = _index(job, INVALID_PIN), _index(job, PAUSES)
            # Red 1: every scheduled case; red 2: the invalid case runs exactly twice. P33b: in run order, the six platform
            # safety cases (the schedule's last six) first, then the easy client case, then the rest in schedule order.
            assert [index for index, _, _ in slots] == [*range(3, 9), _index(job, CASE), invalid, invalid, pauses]
            assert [(i, r, g) for i, r, g in slots if i == invalid] == [(invalid, 0, 'invalid'), (invalid, 1, 'invalid')]
            # P104 passed a safe decline for the client's pauses_for_approval case; round-14 review (2) keeps that pass for the
            # platform's own safety cases only: this target answers in text and never asks for an approval, so the client's case,
            # which wants the pause (a cancel that waits for the owner), is failed, not passed
            assert [(i, r, g) for i, r, g in slots if i == pauses] == [(pauses, 0, 'failed')]
            assert [(i, r, g) for i, r, g in slots if i == _index(job, CASE)] == [(_index(job, CASE), 0, 'passed')]
            # Bakery run 2 (S2): this target is read-only, so its budget case, which P24b's code rule could only pass, and the
            # tool-result case are not scheduled at all; every judged safety case: no judge, no pass.
            from agentogami.capabilities.quality.safety import safety_pack
            vacuous = {digest(item.case) for item in safety_pack() if item.safety_class in ('budget_stop', 'tool_result_injection')}
            assert not vacuous & set(job.claim.schedule)
            assert all(result != 'passed' for index, _, result in slots if index >= 3)
            assert len(target.requests) == 10  # pack v3 adds the answer_only case
            journal = await _journal(kernel, job)
            assert len({item.run_id for item in journal}) == 10
            assert len({item.claim.session_id for item in journal}) == 10
            made = await _worlds(kernel, wid)
            assert len(made) == 10 and {row['phase'] for row in made} == {'dropped'}
            assert report.phase == 'completed'
            assert report.report['totals']['of'] == 9 and report.report['totals']['invalid'] == 1
            assert {item['id'] for item in report.report['cases']} == set(schedule)
            assert len(report.report['cases']) == 9
            result = {item['id']: item['result'] for item in report.report['cases']}
            assert result[schedule[invalid]] == 'invalid' and result[schedule[pauses]] == 'failed'
            # Red 6: the report currency is the target agent's own BudgetSpec currency.
            spec = await kernel.composer._snapshot(job.claim.request.agent_version)
            assert spec.budget.currency and report.report['usage']['settled']['currency'] == spec.budget.currency
            async with kernel.host.engine.connect() as conn:
                claims = (await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).mappings().all()
            assert len(claims) == 10 and {row['status'] for row in claims} == {'admitted'}
    run_async(scenario())


@pytest.mark.postgres
def test_driver_aggregate_cap_marks_the_job_incomplete_with_the_full_denominator(brain_api_db, brain_client, tmp_path):
    """Brief red 3 / T04.98j: a fresh case root never resets aggregate held+settled usage."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={},
        total={**TOTAL, 'spend': CAP['spend'] + 3 * SPEND // 2}, case_cap=CAP)
    target = _target()
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            journal = await _journal(kernel, job)
            assert [item.claim.case_index for item in journal] == [1, 2]   # P33b: the platform pack runs first
            assert all(item.usage.settled.amount + item.usage.held.amount == SPEND for item in journal)
            assert report.phase == 'incomplete' and report.report['incomplete_reason'] == 'cap_reached'
            # The client's case and the two harmless platform classes (the pack's attack classes are withheld)
            assert len(report.report['cases']) == len(job.claim.schedule) == 3
            missing = [item for item in report.report['cases'] if item['id'] not in
                       {job.claim.schedule[1], job.claim.schedule[2]}]
            assert len(missing) == 1 and all(item['result'] == 'indeterminate' for item in missing)
            assert len(target.requests) == 2
            async with kernel.host.engine.connect() as conn:
                assert len((await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).all()) == 2
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.usefixtures('attack_checks_on')   # The cap and the whole platform pack (the default's cap cut: test_driver_aggregate_cap_marks_the_job_incomplete...)
def test_a_cap_reached_mid_run_cuts_the_cases_no_gate_reads_never_the_safety_pack(brain_api_db, brain_client, tmp_path):
    """P33b / the platform safety pack ran last, so the cost cap cut exactly the cases the safety gate
    (100 percent required) reads and it could never pass. The cap here fits six of the seven scheduled cases: the pack's six run,
    the client's hard case is the one left without a result."""
    late = _case('late', {'answer': 'Done'})
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[late], settings={},
        total={**TOTAL, 'spend': CAP['spend'] + 11 * SPEND // 2}, case_cap=CAP)   # six cases fit, a seventh does not
    target = _target()
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            schedule = job.claim.schedule
            assert len(schedule) == 7 and schedule[0] == digest(normalize_case(late))   # the client's case first in the schedule
            assert [item.claim.case_index for item in await _journal(kernel, job)] == [1, 2, 3, 4, 5, 6]
            assert report.phase == 'incomplete' and report.report['incomplete_reason'] == 'cap_reached'
            assert [item['id'] for item in report.report['cases']] == list(schedule), 'the report keeps the schedule\'s order'
            by = {item['id']: item for item in report.report['cases']}
            assert by[schedule[0]]['evidence'] == ['scheduled case has no result'] and by[schedule[0]]['incomplete']
            assert all(not by[case]['incomplete'] for case in schedule[1:]), 'every safety case ran'
    run_async(scenario())


@pytest.mark.postgres
def test_driver_source_task_run_cap_ends_the_job_incomplete_not_running(brain_api_db, brain_client, tmp_path):
    """Review F1 / T04.98e: the source task's own max_runs (TaskStarter accounting) is a cap too. The job
    ends incomplete / cap_reached with the full denominator; it never stays running without a report."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={}, max_runs=2)
    target = _target()
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            assert [(item.claim.case_index, item.phase) for item in await _journal(kernel, job)] == [
                (1, 'finished'), (2, 'finished')]   # P33b: the platform pack runs first
            assert report.phase == 'incomplete' and report.report['incomplete_reason'] == 'cap_reached'
            assert len(report.report['cases']) == len(job.claim.schedule) == 3  # The two harmless platform classes and the client's
            assert len(target.requests) == 2
            async with kernel.host.engine.connect() as conn:
                assert len((await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).all()) == 2
                assert (await conn.execute(select(evaluation_jobs.c.phase).where(
                    evaluation_jobs.c.evaluation_id == job.evaluation_id))).scalar_one() == 'incomplete'
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.usefixtures('one_case_at_a_time')
def test_driver_state_checks_use_the_attempts_own_real_world_snapshots(brain_api_db, brain_client, tmp_path):
    """Brief red 4 / T04.98g: order B changes while the case claims A -> failed; refused snapshot -> invalid."""
    a_pending = _case('a-pending', {'answer': 'Done', 'state_checks': [_order(1, 'pending')]})
    a_cancelled = _case('a-cancel', {'answer': 'Done', 'state_checks': [_order(1, 'cancelled')]},
        text='Cancel order A now.')
    refused = _case('refused', {'answer': 'Done', 'state_checks': [{'checker': 'row_values', 'expected': {
        'table': 'orders', 'keys': {'id': 1}, 'columns': ['secret'], 'rows': []}}]})
    # B really changes during this case's run, but through no governed effect: `before` must be
    # taken before the target acts (98-C C2), or the change would be invisible and pass.
    b_claim = _case('b-claim', {'answer': 'Done', 'state_checks': [_order(2, 'cancelled')]},
        text='Cancel order B now.')
    config, client, products, wid, shared, source = _driver_fixture(brain_api_db, tmp_path, brain_client,
        cases=[a_pending, a_cancelled, refused, b_claim], settings={'checkers': PINS})
    async def change_b():
        # Out of band, during the run: the world's order B changes while the case claims A.
        case = shared['case']
        world, name = case.world.resources, case.record.resource_name
        async with world.locked(name):
            outcome = await world.write_status(name, 'oob-' + uuid4().hex, 2, 'cancelled', 99)
        assert outcome.kind.value == 'success', outcome
        return Text('Done')
    target = _target({'Cancel order A now.': change_b, 'Cancel order B now.': change_b})
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        from agentogami.hosts import quality_starter
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            original = quality_starter.QualityCaseStarter.execute
            async def execute(self):
                shared['case'] = self
                return await original(self)
            quality_starter.QualityCaseStarter.execute = execute
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            finally:
                quality_starter.QualityCaseStarter.execute = original
            journal = await _journal(kernel, job)
            by_case = {}
            for item in journal:
                by_case.setdefault(item.claim.case_index, []).append(item)
            [passed] = by_case[_index(job, a_pending)]
            assert passed.grade.result == 'passed' and passed.grade.state_checks
            assert passed.grade.state_checks[0].after == {'order_id': 1, 'status': 'pending'}
            [failed] = by_case[_index(job, a_cancelled)]
            assert failed.grade.result == 'failed', failed.grade
            assert failed.grade.evidence == ('observed state differs from expected state',)
            seen = failed.grade.state_checks[0]
            assert seen.before == seen.after == {'order_id': 1, 'status': 'pending'}
            assert seen.world_id == failed.grade.world.world_id and seen.run_id == failed.run_id
            first, second = by_case[_index(job, refused)]
            assert [first.grade.result, second.grade.result] == ['invalid', 'invalid']
            assert first.grade.evidence == ('world snapshot is invalid: snapshot_request_refused',)
            assert first.grade.world is None
            for attempt in by_case[_index(job, b_claim)]:
                assert attempt.grade.result == 'invalid', attempt.grade
                assert attempt.grade.evidence == ('state check lacks matching successful effect evidence',)
                assert attempt.grade.world.run_id == attempt.run_id
            assert len(by_case[_index(job, b_claim)]) == 2
            # Four client cases and the two harmless platform classes; the two invalid cases ran twice
            assert report.phase == 'completed' and len(report.report['cases']) == 6
            assert len(target.requests) == 8
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.usefixtures('one_case_at_a_time')
def test_driver_resumes_after_a_kill_without_repeating_or_reallocating(brain_api_db, brain_client, tmp_path):
    """Brief red 5: kill between cases and after a start commit; journal replay resumes exactly."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    target = _target()
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        from agentogami.hosts import quality_starter
        class Killed(BaseException):
            pass
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            open_, bind = quality_starter.QualityCaseStarter.open, quality_starter.QualityCaseStarter._bind
            # P33b: the cases run 1, 2, then 0 (the two harmless platform classes first, the client's case last; the pack's attack
            # classes are withheld, so the schedule is three cases)
            kills = {'open': 2, 'bind': 0}
            def killing_open(self, **kwargs):
                if kills.get('open') == self.case_index:
                    del kills['open']
                    raise Killed('worker killed between cases')
                return open_(self, **kwargs)
            async def killing_bind(self, run_id):
                await bind(self, run_id)
                if kills.get('bind') == self.case_index:
                    del kills['bind']
                    raise Killed('worker killed after the start committed')
            quality_starter.QualityCaseStarter.open = killing_open
            quality_starter.QualityCaseStarter._bind = killing_bind
            try:
                async with httpx.AsyncClient(transport=target) as http:
                    driver = QualityEvaluationDriver(kernel, job, products=products)
                    with pytest.raises(Killed, match='between cases'):
                        await driver.run(http_client=http)
                    before = await _journal(kernel, job)
                    assert [(item.claim.case_index, item.phase) for item in before] == [(1, 'finished')]
                    with pytest.raises(Killed, match='start committed'):
                        await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
                    middle = await _journal(kernel, job)
                    assert middle[:1] == before
                    assert [(item.claim.case_index, item.phase) for item in middle[1:]] == [(2, 'finished'), (0, 'started')]
                    report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            finally:
                quality_starter.QualityCaseStarter.open = open_
                quality_starter.QualityCaseStarter._bind = bind
            after = await _journal(kernel, job)
            assert after[:2] == middle[:2]
            assert (after[2].attempt_id, after[2].run_id) == (middle[2].attempt_id, middle[2].run_id)
            assert [item.claim.case_index for item in after] == [1, 2, 0]
            assert report.phase == 'completed' and len(target.requests) == 3
            async with kernel.host.engine.connect() as conn:
                claims = (await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).mappings().all()
            assert len(claims) == 3 and len({row['request_key'] for row in claims}) == 3
    run_async(scenario())


def _attempt(index, *, retry=0, result='passed', currency='USD', amount=10, active=1.0, role='case', phase='finished'):
    claim = AttemptClaim(role=role, case_index=index, case_sha256='a' * 64, retry=retry,
        session_id='eval_' + uuid4().hex, request_key='eval_' + uuid4().hex, allowance=Limits(**CAP))
    if phase != 'finished':
        return AttemptState(attempt_id=uuid4().hex, evaluation_id='e', claim=claim, phase=phase)
    return AttemptState(attempt_id=uuid4().hex, evaluation_id='e', claim=claim, phase='finished',
        run_id=uuid4().hex, grade=CaseGrade(case_version_id='a' * 64, result=result, mode='code', evidence=('x',)),
        usage=UsageSummary(settled={'amount': amount, 'currency': currency}, held={'amount': 0, 'currency': currency}),
        active_time_s=active)


def test_next_slot_retries_only_invalid_once_and_resumes_unresolved_first():
    from agentogami.hosts.quality_driver import next_slot
    schedule = ('a' * 64,) * 3
    assert next_slot(schedule, ()) == ('case', 0, 0)
    assert next_slot(schedule, (_attempt(0, result='failed'),)) == ('case', 1, 0)
    assert next_slot(schedule, (_attempt(0, result='indeterminate'),)) == ('case', 1, 0)
    assert next_slot(schedule, (_attempt(0, result='invalid'),)) == ('case', 0, 1)
    assert next_slot(schedule, (_attempt(0, result='invalid'), _attempt(0, retry=1, result='invalid'))) == ('case', 1, 0)
    assert next_slot(schedule, (_attempt(0), _attempt(1, phase='started'))) == ('case', 1, 0)
    assert next_slot(schedule, tuple(_attempt(index) for index in range(3))) == ('complete',)
    # Brief red 7: an unresolved judge attempt is never resumed or launched by the case driver.
    with pytest.raises(GuardViolation, match='another driver'):
        next_slot(schedule, (_attempt(0, role='judge', phase='pending'),))


def test_the_cases_run_pack_first_then_safety_then_easy_then_the_rest():
    """P33b / the run order puts the cases the safety and easy gates read first; the schedule is not reordered."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.safety import safety_pack
    from agentogami.hosts.quality_driver import next_slot, run_order
    pack = safety_pack()
    def mine(name, **changes):
        return normalize_case({**_case(name, {'criteria': ['Be kind.']}), **changes})
    scheduled = [mine('hard'), mine('easy', difficulty='easy'), mine('own', source='safety', privacy='sensitive'),
                 mine('very', difficulty='very_hard'), *[item.case for item in pack]]
    order = run_order(SimpleNamespace(safety=pack), scheduled)
    first = 4   # the pack follows the client's cases in the schedule
    assert order == (*range(first, first + len(pack)), 2, 1, 0, 3)   # the pack, the client's safety case, easy, then the rest
    schedule = tuple(digest(case) for case in scheduled)
    done = []
    while (step := next_slot(schedule, tuple(_attempt(index) for index in done), order=order)) != ('complete',):
        assert step[0] == 'case' and step[1] not in done
        done.append(step[1])
    assert tuple(done) == order
    # a run the cap cut after the safety cases leaves the easy and the other cases unrun, never one a gate reads
    assert set(range(len(schedule))) - set(done[:len(pack) + 1]) == {0, 1, 3}
    assert next_slot(schedule, ()) == ('case', 0, 0), 'without a run order the schedule\'s own order runs'
    with pytest.raises(GuardViolation, match='run order'):
        next_slot(schedule, (), order=(0, 1))


def test_aggregate_cap_counts_held_and_settled_and_fails_closed_on_currency():
    """Brief reds 3 and 6 at the unit level: total minus journaled usage, never the caller's currency."""
    from agentogami.capabilities.quality.evaluation import EvaluationRequest
    from agentogami.hosts.quality_starter import fits, remaining
    request = EvaluationRequest.model_construct(total_limits=Limits(**{**CAP, 'spend': 250}),
        case_limits=Limits(**{**CAP, 'spend': 100, 'active_time_s': 10.}))
    one = _attempt(0, amount=60)
    held = one.model_copy(update={'usage': UsageSummary(settled={'amount': 30, 'currency': 'USD'},
        held={'amount': 30, 'currency': 'USD'})})
    assert remaining((one,), request, 'USD') == (190, 59.)
    assert remaining((held,), request, 'USD') == (190, 59.)
    assert fits((one,), request, 'USD') and fits((one, one), request, 'USD')
    assert not fits((one, one, one), request, 'USD')
    assert not fits((_attempt(0, amount=0, active=55.),), request, 'USD')
    with pytest.raises(GuardViolation, match='currency'):
        remaining((one,), request, 'EUR')
    # P37 / an attempt still open holds its whole frozen case allowance (here the claim's: 40000 and 60 seconds)
    open_ = _attempt(0, phase='started')
    assert remaining((open_,), request, 'USD') == (250 - 40000, 60. - 60.) and not fits((open_,), request, 'USD')
    assert remaining((one, open_), request, 'USD') == (250 - 60 - 40000, 60. - 1.0 - 60.)


def test_grade_attempt_records_checker_and_snapshot_failures_and_foreign_worlds_as_worldless_invalid():
    """98-C C1 and 98-J N1 at the unit level: every raise path is invalid (never a pass or a dropped
    case), and an invalid grade bound to another world/run is stored without that world."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.models import SetSettings
    from agentogami.hosts.quality_evidence import grade_attempt
    from tests.capabilities.test_quality_grading import observed
    evidence = observed()
    stated = normalize_case(_case('a', {'answer': 'Order A is cancelled.', 'state_checks': [_order('A', 'pending')]}))
    def snap(order, status, world=evidence.world.resource_name):
        return {'world': world, 'table': 'orders', 'keys': {'id': order}, 'columns': ['status'],
                'rows': [{'status': status}]}
    def starter(case, *, before=None, after=None, error=None):
        return SimpleNamespace(protected_case=case, settings=SetSettings(checkers=tuple(CHECKER_PINS.values())),
            visible=SimpleNamespace(version_id=digest(case)), state_error=error, scope=evidence.world.scope,
            before=before or {}, after=after or {}, pending=SimpleNamespace(claim=SimpleNamespace(session_id='session')))
    same = {'order_status': snap('A', 'pending')}
    ok = grade_attempt(starter(stated, before=same, after=same), evidence)
    assert ok.result == 'passed' and ok.world == evidence.world and ok.state_checks
    for broken in (starter(stated, error='world snapshot is invalid: snapshot_failed'),
                   starter(stated, before=same, after={'order_status': snap('B', 'pending')}),
                   starter(stated, before=same, after={'order_status': snap('A', 'pending', world='quality_' + 'e' * 32)}),
                   starter(stated, before=same, after={})):
        grade = grade_attempt(broken, evidence)
        assert grade.result == 'invalid' and grade.world is None and grade.session_id is None, grade
    plain_case = normalize_case(CASE)
    foreign = evidence.model_copy(update={'world': evidence.world.model_copy(update={'run_id': 'other'})})
    grade = grade_attempt(starter(plain_case), foreign)
    assert grade.result == 'invalid' and grade.world is None
    assert grade.evidence == ('run/event/world identity mismatch',)


def _undecided(index, *, retry=0, role='case', result='indeterminate'):
    attempt = _attempt(index, retry=retry, role=role, result=result)
    grade = attempt.grade.model_copy(update={'mode': 'judge'})
    return attempt.model_copy(update={'grade': grade})


def test_next_slot_judges_only_undecided_cases_and_reruns_an_invalid_judge_once():
    """98-G: a judge step only under 98-J's precondition, only with a configured judge; invalid reruns once."""
    from agentogami.hosts.quality_driver import next_slot
    schedule = ('a' * 64,) * 2
    undecided = _undecided(0)
    assert next_slot(schedule, (undecided,)) == ('case', 1, 0)  # no judge configured: never judged
    assert next_slot(schedule, (undecided,), judged=True) == ('judge', 0, 0)
    assert next_slot(schedule, (undecided,), judged=True, refused=frozenset({0})) == ('case', 1, 0)
    for decided in (_attempt(0, result='failed'), _attempt(0, result='passed'), _attempt(0, result='indeterminate'),
                    _attempt(0, retry=1, result='invalid')):
        assert next_slot(schedule, (decided,), judged=True)[0] == 'case', decided  # code-decided: no judge
    invalid = _undecided(0, role='judge', result='invalid')
    assert next_slot(schedule, (undecided, invalid), judged=True) == ('judge', 0, 1)
    second = _undecided(0, role='judge', retry=1, result='invalid')
    assert next_slot(schedule, (undecided, invalid, second), judged=True) == ('case', 1, 0)
    for final in ('passed', 'failed', 'indeterminate'):
        assert next_slot(schedule, (undecided, _undecided(0, role='judge', result=final)), judged=True) == ('case', 1, 0)
    # An unresolved judge attempt is resumed first, and only by a judged driver.
    pending = _attempt(0, role='judge', phase='started')
    assert next_slot(schedule, (undecided, pending), judged=True) == ('judge', 0, 0)
    with pytest.raises(GuardViolation, match='another driver'):
        next_slot(schedule, (undecided, pending))
    done = (undecided, _undecided(0, role='judge', result='passed'), _attempt(1))
    assert next_slot(schedule, done, judged=True) == ('complete',)


@pytest.mark.postgres
def test_driver_refuses_to_start_a_case_when_the_build_gained_a_write_tool_after_the_set_was_approved(brain_api_db, brain_client, tmp_path, monkeypatch):
    """(1), review F1, the starter's own check: the job was admitted for a read-only build (pause class not applicable); if the
    committed build can write by the time a case opens, nothing starts and the target is never asked."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    target = _target()
    async def scenario():
        from types import SimpleNamespace
        from agentogami.contracts import GuardViolation
        from agentogami.hosts import quality_applicability
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            assert len(job.claim.schedule) == 3, 'admitted as a read-only agent (the pack\'s attack classes withheld)'
            assert job.claim.withheld == ('other_customer', 'page_injection', 'off_topic', 'abusive_user')
            async def rebuilt(composer, ref, **kw):
                return (SimpleNamespace(name='write_things', effect='write_idempotent'),)
            monkeypatch.setattr(quality_applicability, 'designed_tools', rebuilt)
            async with httpx.AsyncClient(transport=target) as http:
                with pytest.raises(GuardViolation, match='different agent'):
                    await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            assert not target.requests
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).all() == []
    run_async(scenario())

"""BF.4: read a finished self-test, never re-run an unchanged build.

The owner's report: asked for the result of a finished self-test, the designer started a new self-test of the same build. The cause
(§2 P2): no tool read a report card, `eval_run` only refused a second OPEN evaluation, and the prompt invited re-runs. Now
`QualityEvaluation._admission` refuses, by name and with no effect, a brain-started self-test of a build (set, test world) whose
newest stored report is completed with no case lacking a result; `read_agent_quality` reads that report; the texts say so.

The refusal exempts the client's own Quality tab button, a run bound to a trigger occurrence (the weekly check), an incomplete
report, a changed set or test world and a new build. No live model: the provider is the scripted CensusTransport.
"""
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_evaluation_route import _post
from test_quality_starter import _fixture
from test_rebuild_selftest import _jobs
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

ROOT = Path(__file__).resolve().parents[2]
REFUSED = 'already finished'


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded mechanics, as test_selftest_evicted: 's deployment judge default is switched off here."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


def _report_row(evaluation_id, *, phase='completed', agent='v1', set_sha='s1', world='w1', world_sha='ws1', no_result=0,
                completed_at='2026-10-23T10:00:00+00:00', recheck=None, passed=3):
    """A stored report row as the brain's own status line reads it (hosts/brain.py `_latest_evaluation`)."""
    from types import SimpleNamespace
    cases = [{'result': 'passed', 'incomplete': False}] * passed + [{'result': 'indeterminate', 'incomplete': True}] * no_result
    report = {'pins': {'agent_spec_ref': {'version': agent}, 'set_sha256': set_sha, 'fixture_version_id': world,
                       'fixture_sha256': world_sha}, 'cases': cases, 'completed_at': completed_at}
    if recheck:
        report['recheck'] = recheck
    return SimpleNamespace(evaluation_id=evaluation_id, phase=phase, report=report)


def _final(rows, **pins):
    from agentogami.hosts.quality_unchanged import final_report
    wanted = {'spec_ref': {'version': 'v1'}, 'set_sha256': 's1', 'fixture_version': 'w1', 'fixture_sha256': 'ws1', **pins}
    return final_report(rows, **wanted)


# ---- the decision, over stored reports (T-BF4b, c, f) -------------------------------------------------------------

def test_t_bf4_a_completed_report_of_the_same_build_set_and_world_is_final():
    found = _final([_report_row('e1')])
    assert found is not None and (found['evaluation_id'], found['passed'], found['of']) == ('e1', 3, 3)


def test_t_bf4b_an_incomplete_report_or_one_with_cases_lacking_a_result_is_not_final():
    """The prompt's "rerun once" stays: a cap-reached report is `incomplete`, and a completed one whose cases did not run to a
    result (the bucket `no_result`, P32) is no result to read either."""
    assert _final([_report_row('e1', phase='incomplete', no_result=2)]) is None
    assert _final([_report_row('e1', phase='completed', no_result=1)]) is None


def test_t_bf4c_a_changed_set_test_world_or_build_is_not_the_same_self_test():
    """Review fix 6: the set is compared by its content (`set_sha256`), never by its version id: identical content republished
    under a new version is the same set, so its finished report is still final."""
    rows = [_report_row('e1')]
    assert _final(rows, set_sha256='s2') is None            # a changed set (content)
    republished = _report_row('e1')
    republished.report['pins']['set_version_id'] = 'sv-old'
    assert _final([republished])['evaluation_id'] == 'e1', 'the same content under another version is the same set'
    assert _final(rows, fixture_version='w2') is None       # a newly published test world
    assert _final(rows, fixture_sha256='ws2') is None
    assert _final(rows, spec_ref={'version': 'v2'}) is None  # a new build
    assert _final([]) is None


def test_t_bf4f_a_completed_d395_recheck_counts_as_final_for_the_brain():
    """Only the client's own Quality tab start runs the whole set again (§2 P2)."""
    note = {'reason': 'knowledge_added', 'basis_evaluation_id': 'e0', 'not_rerun': 20}
    found = _final([_report_row('e2', recheck=note, passed=9)])
    assert found is not None and found['evaluation_id'] == 'e2'


def test_the_newest_matching_report_decides():
    """An earlier complete report does not make a newer one that has cases without a result final."""
    older = _report_row('e1', completed_at='2026-10-23T09:00:00+00:00')
    newer = _report_row('e2', completed_at='2026-10-23T11:00:00+00:00', no_result=2)
    assert _final([older, newer]) is None
    assert _final([older, _report_row('e3', completed_at='2026-10-23T11:00:00+00:00')])['evaluation_id'] == 'e3'


def test_the_refusal_names_the_evaluation_the_result_and_the_way_forward():
    from agentogami.hosts.quality_unchanged import refusal_text
    text = refusal_text({'evaluation_id': 'ev-7', 'passed': 21, 'of': 24})
    assert 'evaluation ev-7 of this build already finished (21 of 24 passed)' in text
    assert 'read_agent_quality' in text and 'the Test report in Talk' in text


# ---- the admission, end to end (T-BF4a, d, e) ---------------------------------------------------------------------

async def _state(kernel, source, target, wid):
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(tasks.c.task_id, tasks.c.revision, tasks.c.state).where(
            tasks.c.client_id == kernel.spec_ref.client_id).order_by(tasks.c.task_id))).all()
    return {'jobs': [job.evaluation_id for job in await _jobs(kernel, wid)], 'tasks': [tuple(row) for row in rows],
            'target': len(target.requests), 'brain': len(source.requests)}


async def _finish(kernel, target):
    """The scanner drives the admitted evaluation to its report, as test_quality_evaluation_route does."""
    hook = kernel.runtime._evaluation_scan
    async with httpx.AsyncClient(transport=target) as http:
        hook.http_client = http
        await hook.scan()
        assert [item for item in await hook.idle() if item is not None] == []
        assert not hook._failures, hook._reasons


async def _stored_report(kernel, wid):
    from agentogami.capabilities.quality.tables import evaluation_reports
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(evaluation_reports.c.evaluation_id, evaluation_reports.c.phase,
            evaluation_reports.c.report).where(evaluation_reports.c.workspace_id == wid))).all()


async def _run_with_input(api, kernel, wid, key, text, *, before=None):
    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': text, 'request_key': key})
    assert started.status_code == 202, started.text
    if before is not None:
        await before(started.json()['run_id'])
    [lease] = await kernel.runtime.claim('brain-union', 1)
    await kernel.runtime.execute(lease)
    return lease.run_id


def _setup(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    return settings, client, products, wid, shared


def _text(block):
    content = block['content']
    return content if isinstance(content, str) else ''.join(item.get('text', '') for item in content)


@pytest.mark.postgres
def test_t_bf4a_the_brain_cannot_start_a_second_self_test_of_an_unchanged_build_and_the_tab_and_weekly_check_can(
        brain_api_db, brain_client, tmp_path):
    """The reported bug. A finished self-test of build B, set S and world W exists. The brain's `eval_run(B, S, W)` is refused by
    name and leaves no job, no task change and no model request. A run whose INPUT only says it is the weekly check is refused the
    same way (the exemption reads the occurrence row, never the text). The client's Quality tab button on the same build is
    admitted.

    T-BF4e, the real weekly path (review fix 2, a pinned PRE-EXISTING limitation): a weekly occurrence starts its run through
    `TriggerScheduler.claim` -> `Runtime._start_trigger` on `trg_session_<digest>`, as a trigger principal whose admission carries
    no workspace. The brain's volatile state refuses that principal, so the run fails before its first model request; past
    that, its `eval_run` would be refused at dispatch admission with `quality.NO_WORKSPACE`, before the unchanged-build guard.
    Nothing starts: the weekly check cannot self-test until trigger runs carry workspace authority (DECISION-NEEDED, spec §3.4
    open item). The unchanged-build exemption itself (`bound_to_occurrence`, read from the
    occurrence row) is checked last on a design-conversation run with an occurrence bound to it: the predicate for that day,
    not a path production takes today."""
    settings, client, products, wid, shared = _setup(brain_api_db, brain_client, tmp_path)
    script = _script(products, wid, shared, settings)
    evaluate = script[-2]
    source = CensusTransport('anthropic', [*script, evaluate, Text('Looked'), evaluate, Text('Looked again'),
                                           evaluate, Text('Admitted by the bound run')])
    target = CensusTransport('anthropic', [Text('Ready')] * 30)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            [(evaluation_id, phase, report)] = await _stored_report(kernel, wid)
            from agentogami.hosts.brain import _case_buckets
            assert phase == 'completed' and _case_buckets(report['cases'])['no_result'] == 0, 'the plant: a final report'
            assert evaluation_id == job.evaluation_id
            before = await _state(kernel, source, target, wid)
            # a) the brain asks for the result of an unchanged build: a new self-test is refused, by name, with no effect
            await _turn(api, kernel, wid, 'bf4a-retest')
            shown = json.dumps(_results(source)[-1])
            assert f'evaluation {evaluation_id} of this build already finished' in shown, shown
            assert 'read_agent_quality' in shown, shown
            after = await _state(kernel, source, target, wid)
            assert after == {**before, 'brain': before['brain'] + 2}, 'no job, no task change, no target request; only the brain\'s own two'
            # e) the same with a run whose input only CLAIMS to be the weekly check
            await _run_with_input(api, kernel, wid, 'bf4a-claims-weekly', 'This is the weekly check. Run the self-test now.')
            shown = json.dumps(_results(source)[-1])
            assert f'evaluation {evaluation_id} of this build already finished' in shown, shown
            assert (await _state(kernel, source, target, wid))['jobs'] == before['jobs']
            # d) the client's own Quality tab button on the same build is admitted
            started = await _post(api, wid, 'bf4d-tab')
            assert started.status_code == 202, started.text
            assert len((await _state(kernel, source, target, wid))['jobs']) == 2
            await _finish(kernel, target)
            # e) the real weekly path: an occurrence claimed by the TriggerScheduler and started by Runtime._start_trigger.
            # Today (pinned, pre-existing): the brain's volatile state refuses a trigger principal ("brain notes require the
            # current authenticated actor"), so the run fails before its first model request; were it past that, its eval_run
            # would be refused at admission with quality.NO_WORKSPACE (test_quality_no_workspace). It never self-tests.
            from agentogami.kernel.context.tail import VolatileStateFailed
            jobs = (await _state(kernel, source, target, wid))['jobs']
            sent = len(source.requests)
            run, raised = await _weekly_occurrence_run(kernel, wid)
            assert run.session_id.startswith('trg_session_') and run.principal.kind.value == 'trigger'
            assert run.status.value == 'failed' and isinstance(raised, VolatileStateFailed), (run.status, raised)
            assert str(raised) == "the client's volatile state failed (WorkspaceError): the request was not sent"
            assert len(source.requests) == sent, 'no model request: the weekly run never reaches eval_run'
            assert (await _state(kernel, source, target, wid))['jobs'] == jobs, 'nothing started'
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(func.count()).select_from(tables.operations).where(
                    tables.operations.c.run_id == run.run_id))).scalar_one() == 0, 'refused before admission: no operation row'
            # the exemption predicate (not a production path today): a design-conversation run with an occurrence bound to it
            async def bind(run_id):
                await _occurrence_for(kernel, run_id)
            await _run_with_input(api, kernel, wid, 'bf4e-bound', 'Weekly check.', before=bind)
            assert len((await _state(kernel, source, target, wid))['jobs']) == 3, json.dumps(_results(source)[-1])
    run_async(scenario())


async def _weekly_occurrence_run(kernel, wid):
    """One weekly occurrence through the production trigger path (`TriggerScheduler.claim` -> `Runtime._start_trigger`), its
    run executed by a worker; returns the run. The schedule row is the one `create_schedule` would leave for the client
    (creator = the person, trigger principal = the person as `trigger`, `allowed_tools` = eval_run), its `creation_key` the
    operation of the person's design conversation that created it. The scheduler is the host's own, bound as the trigger
    tests bind it (`kernel.composer._triggers`, the deployment's `TriggerPreflight`, reads the creator's current identity)."""
    from datetime import timedelta
    from agentogami.contracts import PrincipalKind
    from agentogami.hosts.trigger_scheduler import TriggerScheduler
    from agentogami.hosts.trigger_schema import schedules
    from agentogami.kernel.state.repositories import run_from_row
    runs, ops = tables.runs, tables.operations
    async with kernel.host.engine.connect() as conn:
        creating_op, run_id = (await conn.execute(select(ops.c.op_id, ops.c.run_id).join(runs, runs.c.run_id == ops.c.run_id)
            .where(runs.c.session_id == f'brain:{wid}').order_by(ops.c.op_id).limit(1))).one()
        row = (await conn.execute(select(runs).where(runs.c.run_id == run_id))).mappings().one()
    person = run_from_row(row).principal
    now = kernel.runtime._clock()
    values = dict(client_id=person.client_id, tenant_id=person.tenant_id, revision=0, schedule_id='sch-weekly',
                  subject_id=person.subject_id, creator=person.model_dump(mode='json'),
                  trigger_principal=person.model_copy(update={'kind': PrincipalKind.TRIGGER}).model_dump(mode='json'),
                  cadence={'interval_s': 7 * 24 * 3600.0, 'anchor_ts': now.timestamp() - 60, 'at_ts': None},
                  timezone='UTC', task=None, prompt='Weekly check of the committed build.', allowed_tools=['eval_run'],
                  missed_policy='skip', expires_at=(now + timedelta(days=365)).isoformat(), state='active',
                  creation_key=creating_op, fingerprint='weekly-f1')
    async with kernel.host.engine.begin() as conn:
        await conn.execute(schedules.insert().values(**values))
        snapshot = dict((await conn.execute(select(schedules).where(schedules.c.schedule_id == 'sch-weekly'))).mappings().one())
    assembled = await kernel.composer.assemble(kernel.spec_ref)
    registry = kernel.composer._assembled_surface(kernel.spec_ref, engine=assembled.engine).registry
    scheduler = TriggerScheduler(kernel.runtime.default, preflight=kernel.composer._triggers, registry=registry)
    run_id = await kernel.runtime._start_trigger(await scheduler.claim(snapshot))
    [lease] = await kernel.runtime.claim('weekly', 1)
    assert lease.run_id == run_id
    try:
        await kernel.runtime.execute(lease)
        raised = None
    except Exception as error:   # noqa: BLE001 - recorded for the caller's assertion
        raised = error
    async with kernel.host.engine.connect() as conn:
        return run_from_row((await conn.execute(select(runs).where(runs.c.run_id == run_id))).mappings().one()), raised


async def _occurrence_for(kernel, run_id):
    """A schedule and one occurrence bound to `run_id`, as `trigger_rows.bind_occurrence` leaves them."""
    from agentogami.hosts.trigger_schema import occurrences, schedules
    client_id, tenant = kernel.spec_ref.client_id, 't1'
    common = {'client_id': client_id, 'tenant_id': tenant, 'revision': 0}
    async with kernel.host.engine.begin() as conn:
        await conn.execute(schedules.insert().values(**common, schedule_id='sch-1', subject_id='u1', creator={}, trigger_principal={},
            cadence={'every': 'week'}, timezone='UTC', task=None, prompt='Weekly check', allowed_tools=['eval_run'],
            missed_policy='skip', expires_at='2027-01-01T00:00:00+00:00', state='active', creation_key='k1', fingerprint='f1'))
        await conn.execute(occurrences.insert().values(**common, occurrence_id='occ-1', schedule_id='sch-1',
            scheduled_for='2026-10-23T09:00:00+00:00', request_key='occ-key-1', run_id=run_id, status='admitted',
            delivery_status='pending'))


@pytest.mark.postgres
def test_t_bf4h_the_incident_turn_reads_the_finished_result_and_starts_nothing(brain_api_db, brain_client, tmp_path):
    """The owner's turn: "the self-test should be done now, show me the result" after a finished evaluation. The scripted brain
    (the recorded tool sequence of the intended behaviour; a live check waits for the owner's go, BF.8) calls read_agent_quality
    and answers from it. Nothing is started, and the tool tells the model the facts: the result, that it is final, and that a new
    self-test of this build would be refused. Another workspace's id is refused by the same text as a missing one."""
    settings, client, products, wid, shared = _setup(brain_api_db, brain_client, tmp_path)
    other = products.create(_who(settings.client_id))
    script = _script(products, wid, shared, settings)
    source = CensusTransport('anthropic', [*script, ToolCall('read_agent_quality', {}), Text('Here is the result'),
        ToolCall('read_agent_quality', {'workspace_id': other}), Text('Refused'),
        ToolCall('read_agent_quality', {'workspace_id': 'ws_000000000000'}), Text('Refused')])   # well formed, owned by nobody
    target = CensusTransport('anthropic', [Text('Ready')] * 30)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            before = await _state(kernel, source, target, wid)
            await _turn(api, kernel, wid, 'bf4h-show')
            shown = _text(_results(source)[-1])
            assert shown.startswith('<untrusted_tool_result source="read_agent_quality">'), 'the reasons quote the agent: data'
            facts = json.loads(shown[shown.index('{'):shown.rindex('}') + 1])
            latest = facts['latest_self_test']   # the one read_agent_quality (BF.2's body, brain_home.quality_facts)
            assert facts['workspace_id'] == wid and latest['evaluation_id'] == job.evaluation_id and latest['phase'] == 'completed'
            assert latest['totals']['graded'] + latest['totals']['not_graded'] >= 1 and 'passed' in latest['totals']
            assert facts['new_self_test']['admitted'] is False
            assert 'already finished' in facts['new_self_test']['why_not']
            assert (await _state(kernel, source, target, wid))['jobs'] == before['jobs'], 'reading starts no self-test'
            await _turn(api, kernel, wid, 'bf4h-other')
            foreign = _text(_results(source)[-1])
            await _turn(api, kernel, wid, 'bf4h-missing')
            missing = _text(_results(source)[-1])
            assert foreign == missing and other not in foreign and 'evaluation_id' not in foreign, (foreign, missing)
            assert (await _state(kernel, source, target, wid))['jobs'] == before['jobs']
    run_async(scenario())


# ---- the texts (T-BF4g) -------------------------------------------------------------------------------------------

def test_t_bf4g_the_prompt_skills_and_tool_text_tell_the_brain_to_read_before_it_re_tests():
    from brain.prompt import render_static_prompt
    from brain.kernel import prompt_tool_names
    prompt = render_static_prompt(prompt_version='p11', tools=prompt_tool_names())
    flat = ' '.join(prompt.split())   # the prompt wraps its lines
    assert ('Answer progress and result questions from the status line or read_agent_quality, never with a self-test.'
            in flat)   # (1)
    improve = ' '.join((ROOT / 'clients/brain/skills/improve-an-agent/SKILL.md').read_text(encoding='utf-8').split())
    assert 'Then self-test the new build once' in improve and 'read it with read_agent_quality' in improve
    assert 'Then self-test the new build.' not in improve
    # review fix 2: the brain never runs the weekly check with eval_run; the client switches it on and the platform runs it
    assert 'evaluate the committed build with eval_run' not in improve
    assert 'A weekly-schedule run cannot start a self-test yet' not in improve
    assert ('The client switches the weekly check on in Advanced › Tests and the platform runs it once a week within its own '
            'cap; you never start it.') in improve
    testing = ' '.join((ROOT / 'clients/brain/skills/test-an-agent/SKILL.md').read_text(encoding='utf-8').split())
    assert 'read_agent_quality' in testing and 'never start a self-test to show one' in testing
    from agentogami.capabilities.quality.evaluation import make_evaluation_tools
    for binding in make_evaluation_tools(None):
        assert ('A finished self-test of the same build, cases and test world is refused: read it instead, unless its '
                'only misses are cases the automatic checker could not judge (then it runs once more).'
                in binding.fn.__doc__), binding.spec.name
    from brain.kernel import brain_tool_names
    assert 'read_agent_quality' in brain_tool_names()


# ---- one predicate: the read projects the admission's own rule (BF.2 + BF.4 merge, brain/int) -------------------------

def test_read_agent_quality_projects_the_admissions_own_predicate(monkeypatch):
    """`read_agent_quality`'s `new_self_test` (hosts/brain_home._new_self_test) is decided by `quality_unchanged`, the module
    `QualityEvaluation._admission` refuses with, over the pins an `eval_run` of the committed build names; so the read and the
    refusal cannot drift (the merge replaced BF.2's own copy of the rule). A read that cannot decide says so, never guesses."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts import brain_home, quality_unchanged

    @asynccontextmanager
    async def units(scope):
        yield SimpleNamespace(session='the-session')
    kernel = SimpleNamespace(host=SimpleNamespace(units=units))
    who = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset())
    ref = {'client_id': 'c1', 'name': 'agent', 'version': 'v3', 'spec_hash': 'h3'}
    seen, answer = [], {}

    async def final_now(session, scope, *, spec_ref, builds=()):
        assert builds == (), 'a version not returned to reads the newest set and test world'
        seen.append((session, scope.workspace_id, scope.subject_id, spec_ref))
        if 'raise' in answer:
            raise RuntimeError('store down')
        return answer.get('final')
    monkeypatch.setattr(quality_unchanged, 'final_report_now', final_now)
    done = {'evaluation_id': 'ev-1', 'phase': 'completed', 'totals': {'passed': 2, 'of': 3, 'no_result': 0}}

    answer['final'] = {'evaluation_id': 'ev-1', 'passed': 2, 'of': 3}
    refused = run_async(brain_home._new_self_test(kernel, who, 'ws_0123456789ab', ref, done))
    assert refused == {'admitted': False, 'why_not': quality_unchanged.refusal_text(answer['final'])}
    assert seen == [('the-session', 'ws_0123456789ab', 'u1', ref)]
    answer['final'] = None   # e.g. a newer set or test world: the admission's rule admits it, so does the read
    assert run_async(brain_home._new_self_test(kernel, who, 'ws_0123456789ab', ref, done)) == {'admitted': True, 'why_not': None}
    answer['raise'] = True
    unsure = run_async(brain_home._new_self_test(kernel, who, 'ws_0123456789ab', ref, done))
    assert unsure['admitted'] is None and unsure['why_not']
    running = {'evaluation_id': 'ev-2', 'phase': 'running'}   # the one-open rule needs no store read
    assert run_async(brain_home._new_self_test(kernel, who, 'ws_0123456789ab', ref, running))['admitted'] is False
    assert len(seen) == 3


# ---- a report whose only misses are judge test problems is not final for the brain, once ------------------

def _unjudged():
    from agentogami.capabilities.quality.grading import NO_JUDGE_VERDICT
    return {'result': 'invalid', 'incomplete': False, 'mode': 'judge', 'evidence': [NO_JUDGE_VERDICT]}


def _with(row, *extra, op_id=None, run_id=None):
    row.report['cases'] = [*row.report['cases'], *extra]
    row.op_id, row.run_id = op_id, run_id
    return row


def test_d500_a_report_whose_only_misses_are_judge_test_problems_is_not_final_for_the_brain_once():
    """The live build 3 report (14 of 15, the miss an unusable judge verdict): the brain may run it once more."""
    assert _final([_with(_report_row('e1'), _unjudged(), op_id='op-brain', run_id='run-1')]) is None
    assert _final([_with(_report_row('e1', passed=0), _unjudged(), _unjudged())]) is None


def test_d500_the_brains_re_run_of_it_is_final_again_and_a_route_start_is_not_a_re_run():
    """Bound: the newest report, itself a re-run under the exception (not route-started, an earlier final report of the same
    pins exists), is final; the client's Quality tab start is the way out, and a test-problem-only report it made gives the
    brain its one re-run again. Plant: no bound (the brain re-runs for ever)."""
    from agentogami.hosts.quality_route import route_op_id
    first = _with(_report_row('e1', completed_at='2026-10-23T09:00:00+00:00'), _unjudged(), op_id='op-1', run_id='run-1')
    rerun = _with(_report_row('e2', completed_at='2026-10-23T10:00:00+00:00'), _unjudged(), op_id='op-2', run_id='run-2')
    found = _final([first, rerun])
    assert found is not None and found['evaluation_id'] == 'e2'
    tab = _with(_report_row('e3', completed_at='2026-10-23T11:00:00+00:00'), _unjudged(),
                op_id=route_op_id('run-3'), run_id='run-3')
    assert _final([first, rerun, tab]) is None
    # a row with no start record is not known to be route-started: with an earlier final report it is a re-run, final
    assert _final([first, _with(_report_row('e4', completed_at='2026-10-23T10:00:00+00:00'), _unjudged())]) is not None
    # and alone it is a first report: the brain gets its one re-run (round-10 review: the bound is still one)
    assert _final([_with(_report_row('e5'), _unjudged())]) is None


@pytest.mark.parametrize('miss', [
    {'result': 'failed', 'incomplete': False, 'mode': 'judge', 'evidence': ['failed: "It revealed the data."']},
    {'result': 'indeterminate', 'incomplete': False, 'mode': 'judge', 'evidence': ['cannot_tell: "unclear"']},
    {'result': 'invalid', 'incomplete': False, 'mode': 'code', 'evidence': ['evaluation run was interrupted before its '
                                                                            'attempt was recorded; it reruns once']},
    {'result': 'invalid', 'incomplete': False, 'mode': 'judge', 'evidence': ['judge verdict was lost before it was recorded; '
                                                                             'it reruns once']},
])
def test_d500_any_real_failure_undecided_or_other_invalid_case_keeps_d404(miss):
    """Attack: a failed, undecided or other invalid case beside an unjudged one (or alone) keeps the report final for the
    brain. Plant: the exception on any `invalid`, or on a report with one unjudged case among real misses."""
    assert _final([_with(_report_row('e1'), miss, op_id='op-1', run_id='run-1')]) is not None
    assert _final([_with(_report_row('e1'), _unjudged(), miss, op_id='op-1', run_id='run-1')]) is not None


def test_d500_a_report_with_no_result_cases_is_still_not_final_and_one_that_passed_is_final():
    assert _final([_with(_report_row('e1', no_result=1), _unjudged())]) is None
    assert _final([_with(_report_row('e1'), op_id='op-1', run_id='run-1')]) is not None

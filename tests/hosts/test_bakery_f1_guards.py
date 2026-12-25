"""Bakery run 1, brain-behaviour fixes (D4a, D4e, I1): a second eval_run of a build that already has one open is refused by
name; a running evaluation's report is "still running", not "unavailable"; the status line carries how long the self-test
has run and how many cases are done. No live model.
"""
import hashlib
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_starter import _fixture
from test_rebuild_selftest import CASE_LIMITS, TOTAL, _jobs, _versions
from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.models import QualityScope
from agentogami.contracts import GuardViolation
from agentogami.capabilities.quality.evaluation import REPEATS
from agentogami.hosts.quality_progress import _done, minutes_ago, progress_text
from agentogami.kernel.policy import scope_of
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


class _Row:
    def __init__(self, case_index, role, retry, phase, outcome=None):
        self.case_index, self.role, self.retry, self.phase, self.outcome = case_index, role, retry, phase, outcome


def test_cases_done_counts_final_answers_only():
    """I1: a case that still waits for its judge, or has not finished, is not done; a finished judge makes it done; the
    latest attempt of a case (a rerun) counts once."""
    rows = [_Row(0, 'case', 0, 'finished', {'result': 'passed', 'mode': 'code'}),
            _Row(1, 'case', 0, 'finished', {'result': 'indeterminate', 'mode': 'judge'}),
            _Row(2, 'case', 0, 'finished', {'result': 'indeterminate', 'mode': 'judge'}),
            _Row(2, 'judge', 0, 'finished', {'result': 'passed', 'mode': 'judge'}),
            _Row(3, 'case', 0, 'started'),
            _Row(4, 'case', 0, 'finished', {'result': 'invalid', 'mode': 'code'}),
            _Row(4, 'case', 1, 'finished', {'result': 'passed', 'mode': 'code'})]
    assert _done(rows) == 3
    assert _done([]) == 0


@pytest.mark.parametrize('rule', [False, True], ids=['a question', 'a rule asked several times'])
def test_the_count_of_a_running_self_test_never_goes_down(rule):
    """The pages said "8", then "7", then "8 of 14 questions", and "every question was asked" and then "9 of 11": a question that
    had its answer stopped counting while a second try or a confirming try of it waited for the judge. Each step below adds or
    ends one attempt, as the driver does."""
    judge_waits, passed = {'result': 'indeterminate', 'mode': 'judge'}, {'result': 'passed', 'mode': 'judge'}
    failed, lost = {'result': 'failed', 'mode': 'judge'}, {'result': 'invalid', 'mode': 'code'}
    first = [('case', 0, judge_waits), ('judge', 0, lost), ('judge', 1, passed if rule else failed)]
    lost_first = [('case', 0, lost), ('case', 1, judge_waits), ('judge', 1, passed if rule else failed)]
    confirming = [('case', 2, judge_waits), ('judge', 2, passed), ('case', 4, lost), ('case', 5, judge_waits), ('judge', 5, passed)]
    for story in (first + confirming, lost_first + confirming):
        rows, counts = [], []
        for role, retry, outcome in story:
            for row in (_Row(0, role, retry, 'started'), _Row(0, role, retry, 'finished', outcome)):
                shown = [*rows, row]
                counts.append(tuple(_done(shown, frozenset({0} if rule else ()), runs=runs) for runs in (True, False)))
            rows = shown
        for kind in (0, 1):
            series = [count[kind] for count in counts]
            assert series == sorted(series), (story[0], series)
            assert series[0] == 0 and series[-1] == (REPEATS if rule and kind == 0 else 1), series


def test_progress_is_stated_in_plain_words_without_false_precision():
    assert progress_text({'started_s': 190, 'done': 12, 'total': 23}) == 'started about 3 minutes ago, 12 of 23 cases done'
    assert minutes_ago(30) == 'started under a minute ago' and minutes_ago(None) == ''
    assert progress_text({'started_s': None, 'done': 0, 'total': 23}) == '0 of 23 cases done'


@pytest.mark.postgres
@pytest.mark.parametrize('given_up', [False, True], ids=['open', 'given-up'])
def test_a_second_eval_run_of_a_build_with_an_open_self_test_is_refused_by_name_and_the_report_says_running(
        brain_api_db, brain_client, tmp_path, given_up):
    from agentogami.hosts.test_world import demo_fixture
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    first = products.store().read_file(wid, 'design/proposed-spec.json')
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    payloads = {'set': {'cases': [CASE], 'settings': {}}, 'fixture': fixture}

    async def evaluate(_):
        published = await _versions(shared['kernel'], wid)
        return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref'],
            total_limits=TOTAL, case_limits=CASE_LIMITS))

    replies = [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(first.encode()).hexdigest()}), Text('Built')]
    for kind in ('set', 'fixture'):
        args = dict(workspace_id=wid, draft_id='self-test', payload=payloads[kind])
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    source = CensusTransport('anthropic', [*replies, evaluate, Text('Admitted'), evaluate, Text('Refused'), Text('Looked')])

    async def card(api, kernel, run, name):
        [pending] = (await api.get('/api/approvals', headers=_headers())).json()
        decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
            json={'decision': 'approve', 'revision': pending['revision']})
        assert decided.status_code == 200, decided.text
        [lease] = await kernel.runtime.claim(name, 1)
        await kernel.runtime.execute(lease)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            await card(api, kernel, await _turn(api, kernel, wid, 'f1-build'), 'f1-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish', 'eval-1'):
                await _turn(api, kernel, wid, 'f1-' + name)
            [open_job] = await _jobs(kernel, wid)
            if given_up:
                # bakery review (D4a deadlock): the scanner stopped retrying this job (P13 given_up). It stays 'admitted'
                # in the table, but it never runs on this process again, so it must not block a new self-test of the build.
                hook = kernel.runtime._evaluation_scan
                hook._reasons[open_job.evaluation_id] = ('evaluation source changed', True)
                assert hook.given_up() == {open_job.evaluation_id}
                await _turn(api, kernel, wid, 'f1-eval-2')
                assert len(await _jobs(kernel, wid)) == 2, json.dumps(_results(source)[-1])
                return
            # D4a: the second call of the same build is refused by name, with no effect (no second job)
            await _turn(api, kernel, wid, 'f1-eval-2')
            shown = json.dumps(_results(source)[-1])
            assert f'evaluation {open_job.evaluation_id} of this build is already running' in shown, shown
            assert 'its result will appear on the status line when it finishes' in shown, shown
            assert len(await _jobs(kernel, wid)) == 1
            # I1: the next turn's status line says how long it has run and how many cases are done
            await _turn(api, kernel, wid, 'f1-look')
            body = source.requests[-1].body.decode('utf-8')
            # At p13 the status line says the phase and a small section after it the progress, so a tick restates
            # only that section; at p12 both are on the status line as before
            from brain import tool_text
            if tool_text.PROMPT in tool_text.P12_SURFACE:   # The facts block names the phase, the section the progress
                from stated_view import newest
                current = newest(source.requests[-1].body)
                assert f'Self-test: evaluation {open_job.evaluation_id} is admitted.' in current['design-phases'], current
                assert (f'Self-test evaluation {open_job.evaluation_id}: started under a minute ago, 0 of '
                        in current['self-test-progress']), current
            else:
                assert f'Self-test evaluation {open_job.evaluation_id}: admitted (started under a minute ago, 0 of ' in body, body
            # D4e: its report is "still running", not "unavailable"
            async with kernel.host.units(scope_of(_who(kernel.spec_ref.client_id))) as uow:
                with pytest.raises(GuardViolation, match='still running and has no report yet'):
                    await evaluation_rows.read_report(uow.session, open_job.claim.scope, open_job.evaluation_id)
    run_async(scenario())

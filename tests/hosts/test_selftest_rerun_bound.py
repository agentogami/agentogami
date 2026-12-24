"""The brain's re-runs of a self-test that finished with cases that have no result are bounded by the host, from records.

Owner, production 2026-11-05: a self-test finished 13 passed and 1 case with no result; the owner asked "any update?" and the
designer called `eval_run` and started a whole new paid self-test. refuses the brain a FINAL report only; an incomplete
report (a case with no result) was never final, so nothing bounded how often the brain ran it again. Now, mirroring 's
`_brain_rerun`: when the newest report of the same build, set content and test world is incomplete and was itself a brain re-run
(not started by the Quality tab's route, and an earlier incomplete report of the same pins exists), the brain's `eval_run` is a
named refusal with no effect. The client's own "Run the self-test again" is never blocked by it.

Unit cases over stored rows, then the real kernel, app, admission and scanner with the scripted designer and target agent (no live
model); one case's grade is made a no-result grade, so every evaluation of the build ends with that one gap, as live.
"""
import json
from types import SimpleNamespace

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_evaluation_route import _post
from test_quality_starter import _fixture
from test_quality_unchanged_retest import _finish, _no_deployment_judge, _report_row, _stored_report  # noqa: F401
from test_rebuild_selftest import _jobs
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

PINS = {'spec_ref': {'version': 'v1'}, 'set_sha256': 's1', 'fixture_version': 'w1', 'fixture_sha256': 'ws1'}
SPENT = 'already ran it again once'


def _row(evaluation_id, at, *, route=False, **shape):
    row = _report_row(evaluation_id, completed_at=f'2026-11-05T{at}:00+00:00', **shape)
    row.run_id = 'run-' + evaluation_id
    row.op_id = ('route:' if route else 'op:') + row.run_id
    return row


def _final(rows):
    from agentogami.hosts.quality_unchanged import final_report
    return final_report(rows, **PINS)


def test_a_first_incomplete_report_leaves_the_brain_one_rerun():
    assert _final([_row('e1', '10:00', no_result=1)]) is None
    assert _final([_row('e1', '10:00', phase='incomplete', no_result=2)]) is None


def test_an_incomplete_report_that_was_itself_a_brain_rerun_refuses_the_next_one_by_name():
    first, again = _row('e1', '10:00', no_result=1), _row('e2', '11:00', no_result=1, passed=13)
    found = _final([first, again])
    assert found is not None and found['evaluation_id'] == 'e2', found
    from agentogami.hosts.quality_unchanged import refusal_text
    text = refusal_text(found)
    assert 'evaluation e2 of this build' in text and SPENT in text, text
    assert '1 case had no result' in text and '13 of 13 graded tests passed, 1 not graded' in text, text
    assert 'Run the self-test again' in text and 'the Test report in Talk' in text and 'read_agent_quality' in text, text
    # a cap-reached (phase incomplete) re-run counts the same
    assert _final([first, _row('e3', '12:00', phase='incomplete', no_result=3)])['evaluation_id'] == 'e3'


def test_the_clients_own_start_is_not_a_brain_rerun():
    """After the client's Quality tab start ended with a gap, the brain is not refused by this bound (the prompt keeps it from
    re-running on its own; the bound counts the brain's own re-runs, as 's)."""
    assert _final([_row('e1', '10:00', no_result=1), _row('e2', '11:00', no_result=1, route=True)]) is None


def test_an_earlier_finished_report_does_not_make_a_gap_a_brain_rerun_and_other_pins_do_not_count():
    finished = _row('e1', '10:00')
    assert _final([finished, _row('e2', '11:00', no_result=2)]) is None
    other = _row('e1', '10:00', no_result=1, set_sha='s2')
    assert _final([other, _row('e2', '11:00', no_result=1)]) is None


# ---- the admission, end to end ---------------------------------------------------------------------------------------

def _gap_case(monkeypatch):
    """The first case graded, and every later attempt of it, ends with no result (an agent-side run failure, already rerun);
    the platform pack's judge questions, undecided by code here, stand in as passed, so that one case is the only gap."""
    from agentogami.hosts import quality_evidence
    real, chosen = quality_evidence.grade_attempt, {}

    def grade(case, evidence):
        graded = real(case, evidence)
        if case.ROLE == 'case' and chosen.setdefault('index', case.case_index) == case.case_index:
            return graded.model_copy(update={'result': 'indeterminate', 'mode': 'code', 'incomplete': True,
                'evidence': (quality_evidence.RUN_AGENT.format('UnexpectedModelBehavior'),)})
        if graded.result == 'indeterminate' and graded.mode == 'judge' and not graded.incomplete:
            return graded.model_copy(update={'result': 'passed', 'evidence': ('passed: stands in for the judge here',)})
        return graded
    monkeypatch.setattr(quality_evidence, 'grade_attempt', grade)


@pytest.mark.postgres
def test_d507_a_status_turn_after_a_brain_rerun_of_an_incomplete_self_test_starts_nothing_and_the_client_still_can(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """(1) the build's self-test ends with one case with no result; (2) the brain's first re-run of it is admitted (the bound
    counts re-runs, it does not forbid the first); (3) after that re-run's own gap, the brain's next eval_run is the named
    refusal and no job is made; (4) the client's Quality tab start still runs. Plant: no bound (3 is admitted)."""
    _gap_case(monkeypatch)
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    script = _script(products, wid, shared, settings)
    evaluate = script[-2]
    source = CensusTransport('anthropic', [*script, evaluate, Text('Re-run'), evaluate, Text('Refused')])
    target = CensusTransport('anthropic', [Text('Ready')] * 60)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            first = await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            [(_, _, report)] = await _stored_report(kernel, wid)
            gaps = [case for case in report['cases'] if case.get('incomplete')]
            assert len(gaps) == 1, report['cases']
            await _turn(api, kernel, wid, 'd507-rerun')
            jobs = await _jobs(kernel, wid)
            assert len(jobs) == 2, json.dumps(_results(source)[-1])
            [rerun] = [job for job in jobs if job.evaluation_id != first.evaluation_id]
            await _finish(kernel, target)
            await _turn(api, kernel, wid, 'd507-any-update')
            shown = json.dumps(_results(source)[-1])
            assert f'evaluation {rerun.evaluation_id} of this build' in shown and SPENT in shown, shown
            assert len(await _jobs(kernel, wid)) == 2, 'the refusal made no job'
            # the status line the brain read on that turn: the gap, the client's way to run it again (never a new eval_run), and
            # (7)'s host fact (this server has no AGENTOGAMI_GOLIVE_DIR, as production)
            status = json.dumps(json.loads(source.requests[-1].body))
            # The facts block states the result and whose the next run is, with no move
            assert f'Last self-test: evaluation {rerun.evaluation_id} of build v1, incomplete;' in status and 'not graded (no result 1); ' in status, status[-3000:]
            assert 'The client can run the self-test again from the Test report in Talk.' in status and 'a new eval_run' not in status
            assert 'Go live on this server: not available yet (agents are not served here).' in status, status[-3000:]
            started = await _post(api, wid, 'd507-tab')
            assert started.status_code == 202, started.text
            assert len(await _jobs(kernel, wid)) == 3
    run_async(scenario())


def test_rows_without_a_start_record_are_read_as_d500_reads_them():
    """A row with no start record (`op_id`) is not known to be route-started: a re-run exactly when an earlier gap exists."""
    plain = [SimpleNamespace(**vars(_report_row('e1', no_result=1, completed_at='2026-11-05T10:00:00+00:00'))),
             SimpleNamespace(**vars(_report_row('e2', no_result=1, completed_at='2026-11-05T11:00:00+00:00')))]
    assert _final(plain)['evaluation_id'] == 'e2'
    assert _final(plain[:1]) is None

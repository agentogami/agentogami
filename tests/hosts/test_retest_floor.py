"""A window's candidate retest is sized from what the committed build's own
self-test on the same set really cost, not from the fixed floor alone.

The card's cap was USD 8.00; the first self-test of 16 cases settled about USD 2.25 (0.14 a case, every run and the judge's
included) and the critic 0.20, so USD 5.55 was left. The admission demanded the fixed floor `CASE_RUN_COST_LIGHT` (USD 0.1778 a
case run, two runs of each case: USD 0.356 a case, 2.5 times the measured cost): 2 x 16 x 0.1778 = 5.69 > 5.55, refused, and the
brain had to build a new version instead of retesting its fix. Now the retest's floor is the measured cost a case of that
self-test (`self_test_estimate.retest_floor`) with a margin, never below a small minimum, the fixed floor when nothing was measured
(no finished self-test of the committed build on this set, the set changed, or nothing settled), and the window's closure uses the
same floor, so it closes exactly when a retest would be refused. The cap itself still bounds every run."""
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)
from agentogami.hosts import autopilot
from agentogami.hosts.self_test_estimate import (CASE_RUN_COST_LIGHT, RETEST_FLOOR_MIN, RETEST_MARGIN_PERCENT, case_share,
                                               retest_floor, shortfall)

USD = 1_000_000
REF = {'client_id': 'c', 'name': 'ws_000000000000', 'version': 'v1', 'spec_hash': 'h0'}
CAND = {**REF, 'version': 'cand1', 'spec_hash': 'h1'}
SET = 'a' * 64
CAP = 8 * USD
CRITIC = 200_000


def _report(settled, cases=16, set_sha256=SET, n=1, incomplete=False):
    return {'completed_at': f'2026-11-20T10:0{n}:00+00:00', 'incomplete': incomplete, 'gates': {'eligible': False},
            'pins': {'set_sha256': set_sha256, 'agent_spec_ref': REF},
            'usage': {'settled': {'amount': settled, 'currency': 'USD'}, 'held': {'amount': 0, 'currency': 'USD'}},
            'cases': [{'id': f'{index:064x}', 'result': 'failed' if index == 0 else 'passed'} for index in range(cases)]}


def _admitted(left, cases, floor):
    return shortfall(left, cases, 'USD', {'amount': CAP, 'currency': 'USD'}, floor=floor) is None


def test_the_live_runs_retest_is_admitted_and_a_second_round_still_fits():
    first = 2_250_000
    floor = retest_floor([(REF, _report(first))], REF, SET)
    assert floor == max(first // 16 * RETEST_MARGIN_PERCENT // 100 // 2, RETEST_FLOOR_MIN) < CASE_RUN_COST_LIGHT
    left = CAP - first - CRITIC                                   # USD 5.55
    assert not _admitted(left, 16, CASE_RUN_COST_LIGHT), 'the fixed floor refused it (2 x 16 x 0.1778 = 5.69)'
    assert _admitted(left, 16, floor), 'the measured cost admits the retest'
    left -= first + CRITIC                                        # the retest and a second critic call cost as much again
    assert _admitted(left, 16, floor), 'and a second round still fits'


def test_a_self_test_that_really_cost_thirty_cents_a_case_is_refused_as_today():
    first = 16 * 300_000
    floor = retest_floor([(REF, _report(first))], REF, SET)
    assert not _admitted(CAP - first - CRITIC, 16, floor)
    assert not _admitted(CAP - first - CRITIC, 16, CASE_RUN_COST_LIGHT)


def test_nothing_measured_falls_back_to_the_fixed_floor():
    # the set changed: the report is of another set
    assert retest_floor([(REF, _report(2_250_000, set_sha256='b' * 64))], REF, SET) == CASE_RUN_COST_LIGHT
    # no finished self-test of the committed build (a candidate's retest is not the build's measure)
    assert retest_floor([(CAND, _report(2_250_000))], REF, SET) == CASE_RUN_COST_LIGHT
    assert retest_floor([], REF, SET) == CASE_RUN_COST_LIGHT
    # a self-test that ended early measured part of its cost only
    assert retest_floor([(REF, _report(2_250_000, incomplete=True))], REF, SET) == CASE_RUN_COST_LIGHT
    # scripted fakes settle nothing: no division by zero, and no floor of zero that admits any retest
    assert retest_floor([(REF, _report(0))], REF, SET) == CASE_RUN_COST_LIGHT
    assert retest_floor([(REF, _report(2_250_000, cases=0))], REF, SET) == CASE_RUN_COST_LIGHT
    assert retest_floor([(REF, {'pins': {'set_sha256': SET, 'agent_spec_ref': REF}})], REF, SET) == CASE_RUN_COST_LIGHT
    # a measured cost far below any real one is held to the minimum
    assert retest_floor([(REF, _report(16))], REF, SET) == RETEST_FLOOR_MIN


def test_the_newest_finished_self_test_of_the_set_is_the_measure():
    older, newer = _report(16 * 400_000, n=1), _report(2_250_000, n=2)
    assert retest_floor([(REF, newer), (REF, older)], REF, SET) == retest_floor([(REF, newer)], REF, SET)


def test_many_retests_in_a_row_stop_before_the_cap():
    """The attack: retest after retest under the one cap. Each admitted run may spend at most what is left (the admission's budget),
    so the cap is never passed, and they stop once what is left cannot give each case its floor."""
    first = 2_250_000
    floor = retest_floor([(REF, _report(first))], REF, SET)
    spent, admitted = first + CRITIC, 0
    while _admitted(CAP - spent, 16, floor):
        admitted += 1
        spent += min(first, CAP - spent)                         # a run never spends more than its budget, what is left
        assert spent <= CAP
        spent += min(CRITIC, CAP - spent)
        assert admitted < 10, 'the cap bounds the retests'
    assert admitted >= 2 and spent <= CAP


def test_the_window_closes_exactly_when_a_retest_would_be_refused():
    """autopilot.closure reads the same floor (the committed build's newest finished self-test on its set, its cases): open while
    the admission would still admit a retest of those cases, closed ('spend') once it would not."""
    first = 2_250_000
    evaluations = (autopilot.Evaluation('e1', REF, _report(first)),)
    facts = lambda spent: autopilot.Facts(rounds=3, evaluations=evaluations, candidates=(), woken={}, cap=CAP, spent=spent)  # noqa: E731
    floor = retest_floor([(REF, _report(first))], REF, SET)
    need = 2 * 16 * floor                                        # the least `case_share` admits for 16 cases
    assert case_share(need, 16) >= floor > case_share(need - 32, 16)
    assert autopilot.closure(facts(CAP - need), {'name': 'x'}, REF)[0] is None, 'a retest would be admitted: open'
    assert autopilot.closure(facts(CAP - need + 32), {'name': 'x'}, REF)[0] == 'spend', 'it would be refused: closed'
    assert _admitted(need, 16, floor) and not _admitted(need - 32, 16, floor)


# ---- the real admission -----------------------------------------------------------------------------------------------------

def _host_retest(brain_api_db, brain_client, tmp_path, monkeypatch, *, per_case, leave):
    """The window rig (tests/hosts/test_autopilot_window.py): the build's first self-test runs, its stored report is given the
    settled spend `per_case` x its cases (what a live run measures; the scripted fakes settle almost nothing), what is left of the
    card's one cap is set to `leave(cases)` and the woken designer retests an instructions-only candidate with NO limits of its
    own (as the live brain did). Returns (the refusal or receipt the designer read, whether a retest job exists)."""
    import json
    from sqlalchemy import select, update
    from test_autopilot_window import _drive_baseline_and_wake, _fixture, _round, _serve, _tool_results, autopilot_principal
    from test_rebuild_selftest import _jobs
    from test_selftest_evicted import _script
    from agentogami.capabilities.quality.models import digest
    from agentogami.capabilities.quality.tables import evaluation_reports
    from agentogami.kernel.policy import scope_of
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    from agentogami.testing.db import run_async
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    edit, evaluate, _ = _round(shared, products, wid, 'Answer briefly.')

    async def unlimited(sent):   # the candidate's retest as the live brain sent it: no limits of its own
        call = await evaluate(sent)
        return ToolCall('eval_run', {key: value for key, value in call.args.items() if key not in ('total_limits', 'case_limits')})
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), edit, unlimited, Text('Done.')])
    found = {}

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            # The platform's safety cases are rule cases, so what counts is case runs: the measure is `per_case` a run the
            # report had (`report_runs`), and what is left is sized for the runs the retest plans (`case_runs`)
            from agentogami.hosts.self_test_estimate import case_runs, report_runs
            cases = case_runs(len(job.claim.schedule), len(job.claim.repeated))
            async with kernel.host.engine.begin() as conn:
                row = (await conn.execute(select(evaluation_reports).where(
                    evaluation_reports.c.op_id == job.claim.op_id))).mappings().one()
                had = report_runs(row['report']['cases'])
                body = {**row['report'], 'usage': {**row['report']['usage'], 'settled': {'amount': per_case * had,
                                                                                           'currency': 'USD'}}}
                await conn.execute(update(evaluation_reports).where(evaluation_reports.c.op_id == job.claim.op_id).values(
                    report=body, report_sha256=digest(body)))
            async with kernel.host.units(scope_of(autopilot_principal(settings))) as uow:
                manifest = await autopilot.bound_manifest(uow.session, settings.client_id, 't1', job.claim.approval_id)
            cap = autopilot.cap_of(manifest)
            left = leave(cases)
            assert left <= cap, (left, cap)

            async def spent(*args, **kwargs):
                return cap - left
            monkeypatch.setattr(autopilot, 'window_spent', spent)
            window, *_ = await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid)
            found['open'] = window.open
            [run_id] = await autopilot.wake_due(kernel, products)
            [lease] = await kernel.runtime.claim('retest-floor', 1)
            await kernel.runtime.execute(lease)
            found['result'] = json.dumps(_tool_results(source)[-1])
            found['retested'] = len(await _jobs(kernel, wid)) == 2
    run_async(scenario())
    return found


@pytest.mark.postgres
def test_the_live_retest_is_admitted_on_the_measured_cost_where_the_fixed_floor_refused_it(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """0.14 a case measured; left: one micro-unit less than the fixed floor needs for these cases (it refused there)."""
    found = _host_retest(brain_api_db, brain_client, tmp_path, monkeypatch, per_case=140_625,
                         leave=lambda cases: 2 * cases * CASE_RUN_COST_LIGHT - 1)
    assert found['retested'], found['result']
    assert found['open'] is True, 'the window reads open while a retest is admitted'


@pytest.mark.postgres
def test_a_retest_the_measured_cost_cannot_hold_is_refused_with_its_code_and_the_window_closes(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """0.30 a case measured; left: what the fixed floor would need, which the measured cost does not fit. The window reads closed
    (budget used up) by the same rule, so the retest is refused there, with the same code."""
    found = _host_retest(brain_api_db, brain_client, tmp_path, monkeypatch, per_case=300_000,
                         leave=lambda cases: 2 * cases * CASE_RUN_COST_LIGHT)
    assert not found['retested']
    assert 'fixing_budget_used' in found['result'] and 'used up' in found['result'], found['result']
    assert found['open'] is False, 'closed exactly when the retest is refused'

"""What counts cost or time from the number of cases counts runs, a rule case as REPEATS runs.

A rule case runs REPEATS times (`trials.repeated_case`), so a self-test of 10 cases with 4 rule cases is 18 case runs: the share of
a case run, the card's sized cap, the refusal, the measured retest floor, the window's closure, its refusal text and the
progress line all read the runs. Pure, no database."""
from agentogami.capabilities.quality.evaluation import REPEATS
from agentogami.hosts import autopilot
from agentogami.hosts.quality_progress import progress_text
from agentogami.hosts.self_test_estimate import (CASE_RUN_COST_LIGHT, RERUNS, RETEST_MARGIN_PERCENT, cap_for_cases, case_runs,
                                               case_share, expected_runs, report_runs, retest_floor, shortfall)

DEFAULT = {'amount': 8_000_000, 'currency': 'USD'}


def test_a_rule_case_counts_as_its_runs_in_the_share_the_sized_cap_and_the_refusal():
    assert REPEATS == 3 and case_runs(10, 4) == 18 and case_runs(10) == 10
    assert case_share(3_600_000, 10, repeated=4) == 3_600_000 // (RERUNS * 18)
    assert case_share(3_600_000, 10) == 180_000, 'no rule case: the share is as before'
    # the card's cap is sized for every planned run: 2.6 runs a plain case, REPEATS x 2 a rule case (no majority to confirm)
    assert expected_runs(10, 4) == -(-(6 * 260 + 4 * REPEATS * RERUNS * 100) // 100) == 40
    assert cap_for_cases(DEFAULT, 30, repeated=10)['amount'] > cap_for_cases(DEFAULT, 30)['amount']
    assert case_share(cap_for_cases(DEFAULT, 30, repeated=10)['amount'], 30, repeated=10) >= CASE_RUN_COST_LIGHT
    # 20 cases fit USD 8.00 (share 0.20); with 8 rule cases they are 36 runs (share 0.111) and are refused, naming the runs
    assert shortfall(8_000_000, 20, 'USD', DEFAULT) is None
    text = shortfall(8_000_000, 20, 'USD', DEFAULT, repeated=8)
    assert text and text.startswith('evaluation: this self-test of 20 cases (36 case runs: each of its 8 rule cases runs 3 '
                                    'times) could only end with cases that have no result')
    assert f"shows a cap of USD {cap_for_cases(DEFAULT, 20, repeated=8)['amount'] / 1_000_000:.2f} for these 20 cases" in text


def _report(amount, rows, sha='s' * 64, done='2026-11-21T00:00:00+00:00'):
    return {'incomplete': False, 'pins': {'set_sha256': sha}, 'usage': {'settled': {'amount': amount, 'currency': 'USD'}},
            'cases': rows, 'completed_at': done}


RULE_ROW = {'result': 'passed', 'confirmation': {'trials': 3, 'passed': 3, 'failed': 0, 'repeats': 3}}


def test_the_measured_retest_floor_and_the_windows_closure_count_a_rule_cases_runs():
    """'s measure is the cost of one case run over the runs a case share is sized for: a report whose 4 rule cases ran 3
    times each cost 18 case runs, not 10 cases; a rule case that missed its first run ran once. The window's closure counts the
    claim's rule cases. Plant: divide by the rows (a rule case looks 3 times dearer)."""
    ref = {'version': 'v1'}
    rows = [RULE_ROW] * 4 + [{'result': 'passed'}] * 6
    assert report_runs(rows) == 18 and report_runs(rows + [{'result': 'failed'}]) == 19
    floor = retest_floor([(ref, _report(18 * 400_000, rows))], ref, 's' * 64)
    assert floor == 400_000 * RETEST_MARGIN_PERCENT // 100 // RERUNS
    def facts(spent):
        return autopilot.Facts(rounds=0, evaluations=(), candidates=(), woken={}, cap=8_000_000, spent=spent)
    finished = [autopilot.Evaluation('e1', ref, _report(18 * 400_000, rows), repeated=4)]
    assert autopilot._retest_short(facts(8_000_000 - RERUNS * 18 * floor + 1), finished, ref), 'short of 18 runs: closed'
    assert not autopilot._retest_short(facts(8_000_000 - RERUNS * 18 * floor), finished, ref)


def test_the_windows_refusal_and_the_progress_line_say_runs():
    text = autopilot.short_window_text({'amount': 8_000_000, 'currency': 'USD'}, 1_000_000, 10, floor=100_000, repeated=4)
    assert 'a self-test of these 10 cases (18 case runs: each of its 4 rule cases runs 3 times) needs USD 3.60' in text
    assert progress_text({'done': 5, 'total': 18, 'runs': True}) == '5 of 18 case runs done'
    assert progress_text({'done': 5, 'total': 10}) == '5 of 10 cases done'

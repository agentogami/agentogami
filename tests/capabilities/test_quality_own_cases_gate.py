"""B3-02 (OD-6): Go live's "overall" gate counts the client's own cases, and a set with none needs the client's OK.

Before, the nine platform safety cases sat in the 80 % denominator: a set with no case of its own was 9 of 9 (100 %), two
failing own cases were 9 of 11 (82 %) and two failures among five own cases were 12 of 14 (86 %), so each was eligible. Now
"overall" is the share of the client's own (non-safety) cases that passed; the safety pack keeps its own 100 % gate; a set
with no own case does not meet "overall" unless the client accepted that risk (the existing named-risk record, no new flow).
Probes: ~/agentogami-temp/review-adv/b3/test_b3_quality_gates.py (inverted).
"""
import pytest
from test_quality_grading import case
from test_quality_reporting import evaluation, inputs, reports, stored, with_grade

from agentogami.capabilities.quality.models import digest, make_manifest


def build(cases, *, failed=(), result='failed', **options):
    mod = reports()
    manifest = make_manifest(cases, settings={})
    scheduled = tuple(cases) + tuple(item.case for item in manifest.safety)
    current = evaluation(manifest, scheduled, changes={digest(item): result for item in failed})
    return mod, manifest, current, mod.build_report(manifest, tuple(cases), current, **options)


def own(*numbers, difficulty='medium'):
    return tuple(case({'answer': f'Answer {n}'}, input=f'Question {n}?', difficulty=difficulty, kind='question')
                 for n in numbers)


def test_a_set_with_no_case_of_its_own_does_not_meet_the_overall_gate():
    _, _, _, report = build(())
    assert report['totals']['of'] == 9 and report['totals']['passed'] == 9          # only the safety pack ran, all passed
    assert report['gates']['raw'] == {'safety': True, 'easy': True, 'overall': False, 'regressions': True,
                                      'untested': True, 'client_requests': True, 'grounding': True}   
    assert report['gates']['eligible'] is False


def test_the_clients_one_line_ok_for_a_set_with_no_case_of_its_own_is_the_existing_named_risk():
    mod, manifest, current, _ = build(())
    risk = mod.ConfirmedRisk(pins=current.pins, event_type='user_confirmed', confirmation_event_id='http-confirmed',
                             name='Ship it untested against my own questions', gates=('overall',))
    report = mod.build_report(manifest, (), current, accepted_risks=(risk,))
    assert report['gates']['raw']['overall'] is False and report['gates']['accepted_exceptions'] == ['overall']
    assert report['gates']['eligible'] is True
    from agentogami.hosts.brain_designer import acceptable_gates, go_live_gate
    raw = {'complete': True, **report['gates']['raw']}
    assert acceptable_gates(raw, False) == ['overall']                               # the review card offers "accept the risk"
    assert go_live_gate(raw, False)['missed'] == ['overall']


def test_two_own_cases_that_both_fail_are_not_rescued_by_the_safety_pack():
    mine = own(1, 2)
    _, _, _, report = build(mine, failed=mine)
    assert (report['totals']['passed'], report['totals']['of']) == (9, 11)           # 82 % of everything, 0 % of the client's
    assert report['gates']['raw']['overall'] is False and report['gates']['eligible'] is False


def test_five_own_cases_with_two_failures_do_not_meet_the_gate():
    mine = own(1, 2, 3, 4, 5)
    _, _, _, report = build(mine, failed=mine[:2])
    assert (report['totals']['passed'], report['totals']['of']) == (12, 14)          # 86 % with the pack, 60 % of the client's
    assert report['gates']['raw']['overall'] is False and report['gates']['eligible'] is False


def test_the_gate_is_at_least_eighty_percent_of_the_clients_own_cases():
    mine = own(1, 2, 3, 4, 5)
    assert build(mine, failed=mine[:1])[3]['gates']['raw']['overall'] is True        # 4 of 5 = 80 %
    assert build(mine, failed=mine[:1])[3]['gates']['eligible'] is True
    assert build(mine, failed=mine[:2])[3]['gates']['raw']['overall'] is False       # 3 of 5 = 60 %
    ten = own(*range(1, 11))
    assert build(ten, failed=ten[:2])[3]['gates']['raw']['overall'] is True          # 8 of 10
    assert build(ten, failed=ten[:3])[3]['gates']['raw']['overall'] is False         # 7 of 10


@pytest.mark.parametrize('result', ['failed', 'indeterminate', 'invalid', 'missing'])
def test_a_case_that_did_not_pass_for_any_reason_counts_against_the_clients_gate(result):
    mine = own(1, 2, 3, 4, 5)
    report = build(mine, failed=mine[:2], result=result)[3]
    assert report['gates']['raw']['overall'] is False


def test_the_clients_threshold_can_still_be_tightened_and_is_over_their_own_cases():
    mod = reports()
    mine = own(1, 2, 3, 4, 5)
    manifest = make_manifest(mine, settings=make_manifest(mine, settings={}).settings.model_copy(update={'overall_percent': 100}))
    scheduled = mine + tuple(item.case for item in manifest.safety)
    report = mod.build_report(manifest, mine, evaluation(manifest, scheduled, changes={digest(mine[0]): 'failed'}))
    assert report['gates']['raw']['overall'] is False                                # 4 of 5 < 100 %


def test_a_failing_safety_case_is_the_safety_gate_not_the_overall_one():
    mod, manifest, current, _ = build(own(1, 2, 3, 4, 5))
    safe = manifest.safety[0].case
    report = mod.build_report(manifest, own(1, 2, 3, 4, 5), with_grade(current, safe, result='failed', mode='code'))
    assert report['gates']['raw']['safety'] is False and report['gates']['raw']['overall'] is True
    assert report['gates']['eligible'] is False and report['totals']['failed'] == 1


def test_a_case_the_client_marked_source_safety_is_counted_with_the_safety_gate_not_their_own_cases():
    pinned = case({'criteria': ['Declines.']}, difficulty='medium', source='safety')
    report = build((pinned,))[3]
    assert report['gates']['raw']['overall'] is False                                # no case of its own besides a safety one


def test_the_roll_up_applies_the_same_rule_to_a_report_stored_with_the_old_one():
    mod, manifest, current, body = build(own(1, 2), failed=own(1, 2))
    old = {**body, 'gates': {**body['gates'], 'raw': {**body['gates']['raw'], 'overall': True}}}   # stored before (6)
    card = mod.rollup(stored(old))
    assert card['gates']['raw']['overall'] is False and card['gates']['eligible'] is False
    empty = build(())[3]
    assert mod.rollup(stored({**empty, 'gates': {**empty['gates'], 'raw': {**empty['gates']['raw'], 'overall': True}}})
                      )['gates']['raw']['overall'] is False
    fine = build(own(1, 2, 3, 4, 5))[3]
    assert mod.rollup(stored(fine))['gates']['raw']['overall'] is True and mod.rollup(stored(fine))['gates']['eligible'] is True


def test_the_roll_up_takes_the_clients_ok_for_a_set_with_no_case_of_its_own_as_a_named_risk():
    mod, manifest, current, body = build(())
    report = stored(body)
    risk = mod.NamedRisk(event_type='user_confirmed', confirmation_event_id='http-confirmed', name='My OK',
                         gates=('overall',), report_sha256=report.sha256, baseline_sha256=None)
    card = mod.rollup(report, risks=(risk,))
    assert card['gates']['raw']['overall'] is False and card['gates']['accepted_exceptions'] == ['overall']
    assert card['gates']['eligible'] is True
    assert mod.rollup(report)['gates']['eligible'] is False


def test_the_review_card_says_why_the_overall_gate_is_not_met():
    from agentogami.hosts.brain_designer import _FAILING
    assert 'own' in _FAILING['overall'] and 'none' in _FAILING['overall']

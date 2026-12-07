"""T04.98k (P116, review item 2): the review card and the Quality tab say it was a re-check.

The stored report carries `recheck` (evaluation_rows), but the roll-up dropped it, so the review card and Go live never showed
that cases had not run again. Pure: `rollup` over a stored report body, then the two wire projections.
"""
from agentogami.capabilities.quality import reporting
from agentogami.capabilities.quality.evaluation import EvaluationReport
from agentogami.capabilities.quality.models import digest
from tests.capabilities.test_quality_easy_allowance import _recheck_report

NOTE = {'reason': 'knowledge_added', 'basis_evaluation_id': 'e1', 'basis_spec_hash': 'sha256:old',
        'added_sources': ['06-card-budgets.md', '07-card-hitl.md'], 'not_rerun': 4}


def _card(body):
    return reporting.rollup(EvaluationReport(evaluation_id='eval-2', phase='completed', report=body, sha256=digest(body)))


def test_the_roll_up_carries_a_rechecks_note_and_a_whole_set_report_has_none():
    body = _recheck_report(easy=6, ran_easy=2, miss=False)
    assert 'recheck' not in _card(body), 'a whole-set report reads as before'
    card = _card({**body, 'recheck': NOTE})
    assert card['recheck'] == NOTE and card['totals']['of'] == body['totals']['of']


def test_the_review_cards_gates_and_the_quality_tabs_report_name_the_recheck():
    from agentogami.hosts.brain_designer import gate_summary
    from agentogami.hosts.report_card_routes import quality_recheck
    body = _recheck_report(easy=6, ran_easy=2, miss=False)
    plain, named = _card(body), _card({**body, 'recheck': NOTE})
    assert gate_summary(plain).recheck is None and quality_recheck(plain) is None
    shown = gate_summary(named).recheck
    assert (shown.added_sources, shown.not_rerun) == (['06-card-budgets.md', '07-card-hitl.md'], 4)
    assert gate_summary(named).model_dump(mode='json')['passed'] == named['totals']['passed'], 'N cases run is the totals'
    tab = quality_recheck(named)
    assert (tab.added_sources, tab.not_rerun) == (('06-card-budgets.md', '07-card-hitl.md'), 4)
    # nothing but the two facts the line needs is exposed: no evaluation id or spec hash of the basis
    # And which kind of re-check ran (a knowledge addition, or a focused check after an instructions change)
    assert set(tab.model_dump(mode='json')) == {'added_sources', 'not_rerun', 'reason'} and tab.reason == 'knowledge_added'
    assert set(shown.model_dump(mode='json')) == {'added_sources', 'not_rerun', 'reason'}

"""The recheck of (979a65a7a), each finding with the reviewer's scenario as the test that failed first
(`d709-review-2.md`, "Recheck of 979a65a7a"; probes `p_recheck.py`, `p_recheck2.py`).

R1. A made-up fact in one trial and a supporting miss in another shipped: W2 kept the supporting miss (no fact-check mark, request
    passed). Rule now: a made-up fact in any judged trial reaches one of the two gates, always.
R2. A quote in two messages took the OLDEST message's paragraph, so a request the client later reversed was judged by its old words.
R3. The 600-character cut could drop a negation at the start of a long paragraph.
Pure: scripted writer replies, the real `grade_case`, `trials.decide`, `build_report` and `rollup`.
"""
import json

import pytest
from test_d709_request_criterion import judged, mine, report_of, reply, written
from test_quality_reporting import stored

from agentogami.capabilities.quality import client_requests as writer
from agentogami.capabilities.quality import trials
from agentogami.capabilities.quality.models import normalize_case


def gates(case, grade):
    mod, body = report_of(mine(14) + (case,), {case: grade})
    return mod.rollup(stored(body))['gates']


@pytest.mark.parametrize('order', ['grounded first', 'supporting first'])
def test_r1_a_made_up_fact_in_one_trial_beside_a_supporting_miss_in_another_reaches_a_gate(order):
    case = written()
    grounded = judged(case, ('passed', 'passed', 'passed'), platform=('passed', 'failed'))
    supporting = judged(case, ('passed', 'passed', 'failed'))
    assert (grounded.fact_check, grounded.request_result, supporting.request_result) == ('missed', 'passed', 'passed')
    assert trials.needs_trial([grounded]), 'W2 runs the second trial'
    kept, _ = trials.decide([grounded, supporting] if order == 'grounded first' else [supporting, grounded])
    raw = gates(case, kept)
    assert raw['eligible'] is False and (raw['raw']['client_requests'] is False or raw['raw']['grounding'] is False)


def test_d730_a_made_up_fact_in_one_run_is_outvoted_by_two_clean_runs_as_in_any_case_and_two_of_three_reach_the_gate():
    """The fact check is graded by a small model, so 's majority decides it here too."""
    case = written()
    grounded = judged(case, ('passed', 'passed', 'passed'), platform=('passed', 'failed'))
    clean = judged(case, ('passed', 'passed', 'passed'))
    kept, _ = trials.decide([grounded, clean, clean])
    assert kept.fact_check is None and gates(case, kept)['eligible'] is True
    kept, _ = trials.decide([grounded, clean, grounded])
    assert kept.fact_check == 'missed' and gates(case, kept)['raw']['grounding'] is False


def context(messages, quote):
    [case], dropped = writer.read_reply(reply({'for': 'assistant', 'quote': quote, 'question': "Send this week's report.", 'criteria': ['x']}),
                                        tuple(messages), ())
    assert dropped == []
    return normalize_case(case).expected.criteria[0].split("The client's words around it: ", 1)[1][1:-1]


def test_r2_the_newest_message_holding_the_quote_gives_its_words():
    plain = 'Please send the weekly report to every lead.'
    reversed_ = 'Actually, from now on never send the weekly report to every lead; only the hot ones get it.'
    quote = 'send the weekly report to every lead'
    assert context([plain, reversed_], quote) == reversed_
    assert context([reversed_, plain], quote) == plain


def test_r3_a_long_paragraph_keeps_its_leading_negation():
    filler = ' '.join(f'the export of region {n} goes to the shared folder,' for n in range(12))
    paragraph = ('Never do any of the following without Dee approving it in writing first: ' + filler
                 + ' and send the weekly report to every lead.')
    quote = 'send the weekly report to every lead'
    assert len(paragraph) > writer.CONTEXT_CHARS and paragraph.index(quote) > 300
    kept = context([paragraph], quote)
    assert kept.startswith('Never do any of the following') and quote in kept and len(kept) <= writer.CONTEXT_MAX + 4


def test_r3_a_paragraph_beyond_the_hard_bound_keeps_its_start_and_the_quote():
    long = ', '.join(f'and also handle job number {n} for the team' for n in range(150))
    quote = 'handle job number 120 for the team'
    kept = context(['Never email a lead who unsubscribed, ' + long + '. Thanks.'], quote)
    assert kept.startswith('Never email a lead who unsubscribed') and quote in kept and '…' in kept
    assert len(kept) <= writer.CONTEXT_MAX + 4
    assert json.dumps(kept)


def test_d730_a_long_lead_in_keeps_its_closing_clause_beyond_the_hard_bound():
    lead = ('When you prepare the weekly figures for the sales team, ' + 'and the regional leads have each sent their numbers, ' * 6
            + 'you must never do any of these')
    middle = ' '.join(f'Step {n} is routine.' for n in range(25))
    own = 'Then ' + ', '.join(f'check item {n}' for n in range(40)) + ' and send the weekly report to every lead.'
    quote = 'send the weekly report to every lead'
    paragraph = lead + ': ' + middle + ' ' + own
    assert len(lead) > writer.LEAD_CHARS and lead.index('never') > writer.LEAD_CHARS and len(lead) + len(own) > writer.CONTEXT_MAX
    kept = context([paragraph], quote)
    assert kept.startswith('When you prepare') and 'you must never do any of these' in kept and quote in kept
    assert len(kept) <= writer.CONTEXT_MAX + 6

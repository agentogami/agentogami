"""W2: the designer's status line says when a failure is confirmed, in a few words beside the case ("failed 2 of 2", "failed 2
of 3", "not confirmed: self-test budget"); a case decided on one sample reads as before. Plant: leave the count off the line."""
from brain.phases import render_phase_block
from test_brain_phases import evaluate, full


def test_a_confirmed_failure_says_how_many_trials_failed_on_the_status_line():
    from agentogami.hosts.brain import _failing
    cases = [{'name': 'Is it open?', 'result': 'failed', 'evidence': ['failed: "said 9am"', 'confirmed: 0 of 2 trials passed'],
              'confirmation': {'trials': 2, 'passed': 0, 'failed': 2}},
             {'name': 'Refund?', 'result': 'failed', 'evidence': ['failed: "no refund"', 'confirmed: 1 of 3 trials passed'],
              'confirmation': {'trials': 3, 'passed': 1, 'failed': 2}},
             {'name': 'Hours?', 'result': 'failed', 'evidence': ['failed: "closed"', 'not confirmed: self-test budget'],
              'confirmation': {'trials': 1, 'passed': 0, 'failed': 1, 'unconfirmed': 'self-test budget'}},
             {'name': 'Once', 'result': 'failed', 'evidence': ['forbidden tool ran']}]
    shown = _failing(cases)
    assert [item[2] if len(item) > 2 else None for item in shown] == ['failed 2 of 2', 'failed 2 of 3',
                                                                      'not confirmed: self-test budget']
    assert shown[0][1] == "failed: 'said 9am'", 'the reason is the criterion that failed, not the confirmation line'
    assert _failing(cases[3:]) == [('Once', 'forbidden tool ran')], 'a single sample reads as before'
    line = render_phase_block(evaluate(full()), evaluation={
        'evaluation_id': 'ev9', 'phase': 'completed', 'not_passing': shown,
        'totals': {'passed': 1, 'failed': 3, 'undecided': 0, 'no_result': 0, 'invalid': 0, 'of': 4}})
    assert line.endswith('Not passing: "Is it open?" (failed 2 of 2): failed: \'said 9am\'; "Refund?" (failed 2 of 3): '
                         'failed: \'no refund\'; "Hours?" (not confirmed: self-test budget): failed: \'closed\'.'), line


def test_the_status_text_counts_every_trial_that_did_not_pass_not_only_the_failed_ones():
    """W2 review MINOR (a). A failure the judge confirmed with an undecided second trial (F, then indeterminate) did not pass in 2 of 2
    trials, though only 1 failed; "failed 1 of 2" alone reads as if the other trial passed. Plant: print the `failed` count alone."""
    from agentogami.capabilities.quality.trials import confirmation_text
    assert confirmation_text({'trials': 2, 'passed': 0, 'failed': 1}) == 'failed 1 of 2 (2 of 2 did not pass)'
    assert confirmation_text({'trials': 3, 'passed': 1, 'failed': 1}) == 'failed 1 of 3 (2 of 3 did not pass)'
    assert confirmation_text({'trials': 2, 'passed': 0, 'failed': 2}) == 'failed 2 of 2'   # nothing undecided: as before
    assert confirmation_text({'trials': 3, 'passed': 2, 'failed': 1}) == 'passed 2 of 3'

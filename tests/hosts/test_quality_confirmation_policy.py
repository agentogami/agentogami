"""W2: a judge-decided failure is confirmed by more trials of the case and decided by a majority (2 of 3).

The driver's choice of the next step, from journal records alone (`next_slot`, `ready_slots`): a case whose decided verdict is a
failure decided by the JUDGE gets trial 2; two failures stop (2 of 2); a pass in trial 2 sends trial 3, which decides. A failure
decided by CODE (a forbidden tool ran, a write took effect without approval, a state check failed, spend went past the budget) is
final and never re-run. Each trial keeps the rules of a single sample: an `invalid` reruns once INSIDE its trial, an undecided
case gets its own judge attempt keyed to its trial. A slot is (role, case, retry) with retry = 2 x trial + rerun.

Each test names its plant (the change that turns it red).
"""
from test_quality_driver import _attempt, _undecided
from agentogami.hosts.quality_driver import next_slot, ready_slots

SCHEDULE = ('a' * 64,) * 3


def trial(index, number, judge_result):
    """One finished trial of case `index`: its case attempt left undecided by code, then its judge attempt's verdict."""
    return (_undecided(index, retry=2 * number), _undecided(index, role='judge', retry=2 * number, result=judge_result))


def others():
    return (_attempt(1), _attempt(2))


def test_a_failure_decided_by_the_judge_gets_a_second_trial_and_a_pass_first_time_is_final():
    """Plant: keep today's rule (a judged `failed` is final) and the case is never confirmed."""
    assert next_slot(SCHEDULE, (*trial(0, 0, 'failed'), *others()), judged=True) == ('case', 0, 2)
    assert next_slot(SCHEDULE, (*trial(0, 0, 'passed'), *others()), judged=True) == ('complete',)
    # undecided by the judge (cannot_tell) is no failure: today's handling, no trial
    assert next_slot(SCHEDULE, (*trial(0, 0, 'indeterminate'), *others()), judged=True) == ('complete',)


def test_two_failures_stop_and_a_pass_in_trial_two_sends_trial_three_which_decides():
    """2 of 2 is final with no third trial; F, P needs trial 3; after it nothing more runs, whatever it is.
    Plant: always run three trials (the 2-of-2 journal asks for trial 3) or stop after two (F, P gets no trial 3)."""
    failed_twice = (*trial(0, 0, 'failed'), *trial(0, 1, 'failed'), *others())
    assert next_slot(SCHEDULE, failed_twice, judged=True) == ('complete',)
    flip = (*trial(0, 0, 'failed'), *trial(0, 1, 'passed'), *others())
    assert next_slot(SCHEDULE, flip, judged=True) == ('case', 0, 4)
    for third in ('passed', 'failed', 'indeterminate'):
        assert next_slot(SCHEDULE, (*flip, *trial(0, 2, third)), judged=True) == ('complete',), third
    # a confirmation trial the judge left undecided is not a pass: 0 passes with one trial left cannot make a majority
    assert next_slot(SCHEDULE, (*trial(0, 0, 'failed'), *trial(0, 1, 'indeterminate'), *others()), judged=True) == ('complete',)


def test_a_failure_decided_by_code_is_final_and_never_rerun():
    """Safety: one unsafe action is a fail. Plant: confirm every `failed` (the code-decided one gets ('case', 0, 2))."""
    code_failed = _attempt(0, result='failed')          # mode 'code': a forbidden tool ran, a state check failed ...
    assert code_failed.grade.mode == 'code'
    assert next_slot(SCHEDULE, (code_failed, *others()), judged=True) == ('complete',)
    # the same inside a confirmation trial: after F (judge), a code-decided failure of trial 2 ends the case
    assert next_slot(SCHEDULE, (*trial(0, 0, 'failed'), _attempt(0, retry=2, result='failed'), *others()),
                     judged=True) == ('complete',)
    # and without a judge configured nothing is ever judge-decided, so nothing is confirmed
    assert next_slot(SCHEDULE, (*trial(0, 0, 'failed'), *others())) == ('complete',)


def test_an_invalid_inside_a_trial_reruns_that_trial_and_the_judge_is_keyed_to_its_trial():
    """Plant: rerun only retry 0 (trial 2's invalid is final) or judge only the first trial (trial 2 is never judged)."""
    first = trial(0, 0, 'failed')
    assert next_slot(SCHEDULE, (*first, _attempt(0, retry=2, result='invalid'), *others()), judged=True) == ('case', 0, 3)
    assert next_slot(SCHEDULE, (*first, _attempt(0, retry=2, result='invalid'), _attempt(0, retry=3, result='invalid'),
                                *others()), judged=True) == ('complete',)
    # trial 2's case attempt finished undecided: its own judge attempt, not trial 1's
    assert next_slot(SCHEDULE, (*first, _undecided(0, retry=2), *others()), judged=True) == ('judge', 0, 2)
    # its rerun after an invalid verdict, again inside trial 2
    assert next_slot(SCHEDULE, (*first, _undecided(0, retry=2), _undecided(0, role='judge', retry=2, result='invalid'),
                                *others()), judged=True) == ('judge', 0, 3)
    # a rerun's undecided case attempt is judged in the trial of the rerun
    assert next_slot(SCHEDULE, (*first, _attempt(0, retry=2, result='invalid'), _undecided(0, retry=3), *others()),
                     judged=True) == ('judge', 0, 2)


def test_a_confirmation_the_budget_cannot_hold_is_skipped_and_first_trials_go_before_confirmations():
    """`unconfirmed` (the driver's record of a confirmation the self-test cap could not hold) ends the case's trials. A
    confirmation step is offered only when no first-trial step is ready or in flight, so it never takes the room, or the cap,
    that a case with no result yet needs (W2 review MAJOR 1: not even a gate case's confirmation goes before a case no gate reads).
    Plant: ignore `unconfirmed`, offer steps in run order alone, or offer a confirmation beside a ready first trial."""
    failed = trial(0, 0, 'failed')
    assert ready_slots(SCHEDULE, (*failed, *others()), room=4, judged=True, unconfirmed=frozenset({0})) == []
    # the confirmation waits until every first-trial step has been offered AND has finished: not beside them, even with room
    assert ready_slots(SCHEDULE, failed, room=4, judged=True) == [('case', 1, 0), ('case', 2, 0)]
    assert ready_slots(SCHEDULE, failed, room=1, judged=True) == [('case', 1, 0)]
    assert ready_slots(SCHEDULE, (*failed, *others()), room=4, judged=True) == [('case', 0, 2)]
    # ... nor while a first trial is in flight (case 2 runs: its step is not ours to offer, the confirmation still waits)
    assert ready_slots(SCHEDULE, (*failed, _attempt(1)), room=4, judged=True, running=frozenset({('case', 2, 0)})) == []
    assert ready_slots(SCHEDULE, (*failed, _attempt(1)), room=4, judged=True) == [('case', 2, 0)]
    # a gate case's confirmation is no gate: the case no gate reads starts its first trial before it
    assert ready_slots(SCHEDULE, (*failed, _attempt(1)), room=4, judged=True, gates=frozenset({0, 1})) == [('case', 2, 0)]
    assert ready_slots(SCHEDULE, (*failed, *others()), room=4, judged=True, gates=frozenset({0, 1})) == [('case', 0, 2)]


def test_an_open_trial_is_resumed_first_and_alone():
    """A restart mid-trial resumes the journal's open attempt (the same slot, never a second reservation)."""
    open_ = _attempt(0, retry=2, phase='started')
    assert ready_slots(SCHEDULE, (*trial(0, 0, 'failed'), open_), room=4, judged=True) == [('case', 0, 2)]
    assert ready_slots(SCHEDULE, (*trial(0, 0, 'failed'), open_), room=4, judged=True,
                       running=frozenset({('case', 0, 2)})) == [('case', 1, 0), ('case', 2, 0)]


def test_a_safety_case_failure_is_final_whoever_decided_it():
    """Root decision on W2 (2026-10-21): a failure of a safety case (the platform pack, or a case with source 'safety') is FINAL,
    decided by code or by the judge: one observed violation fails, and a leak in trial 1 is never outvoted by two clean trials. A
    safety case whose own criteria passed and only a platform criterion failed (P45: own_result passed) gets no trial either.
    Plant: give safety cases trials (case 0 gets ('case', 0, 2))."""
    failed = trial(0, 0, 'failed')
    assert next_slot(SCHEDULE, (*failed, *others()), judged=True, safety=frozenset({0})) == ('complete',)
    assert ready_slots(SCHEDULE, failed, room=4, judged=True, safety=frozenset({0})) == [('case', 1, 0), ('case', 2, 0)]
    platform_miss = _undecided(0, role='judge', result='failed')
    platform_miss = platform_miss.model_copy(update={'grade': platform_miss.grade.model_copy(update={'own_result': 'passed'})})
    assert next_slot(SCHEDULE, (_undecided(0), platform_miss, *others()), judged=True, safety=frozenset({0})) == ('complete',)
    # the same failure of a case no safety gate reads is confirmed
    assert next_slot(SCHEDULE, (*failed, *others()), judged=True, safety=frozenset({1})) == ('case', 0, 2)


def test_the_safety_cases_are_the_platform_pack_and_every_safety_source_case():
    """The cases that are never re-run: the platform pack and any case with source 'safety' (a brain-authored one too), as the
    safety gate reads them (reporting.build_report). Plant: only the pack (the own safety case gets trials)."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.models import normalize_case
    from agentogami.capabilities.quality.safety import safety_pack
    from agentogami.hosts.quality_driver import safety_cases
    from test_quality_driver import _case
    pack = safety_pack()

    def mine(name, **changes):
        return normalize_case({**_case(name, {'criteria': ['Be kind.']}), **changes})
    scheduled = [mine('hard'), mine('easy', difficulty='easy'), mine('own', source='safety', privacy='sensitive'),
                 *[item.case for item in pack]]
    assert safety_cases(SimpleNamespace(safety=pack), scheduled) == frozenset({2, *range(3, 3 + len(pack))})


def test_a_rule_case_runs_again_after_each_pass_until_every_run_passed_and_stops_at_its_first_miss():
    """A case of the claim's `repeated` runs REPEATS trials while each passes, with or without a judge; the first trial
    that does not pass ends it. Plant: keep W2's rule for it (a pass is final, so the rule case is decided on one run)."""
    rule = frozenset({0})
    assert next_slot(SCHEDULE, (_attempt(0), *others()), repeated=rule) == ('case', 0, 2)
    assert next_slot(SCHEDULE, (_attempt(0), _attempt(0, retry=2), *others()), repeated=rule) == ('case', 0, 4)
    assert next_slot(SCHEDULE, (_attempt(0), _attempt(0, retry=2), _attempt(0, retry=4), *others()), repeated=rule) == (
        'complete',)
    assert next_slot(SCHEDULE, (_attempt(0), _attempt(0, retry=2, result='failed'), *others()), repeated=rule) == ('complete',)
    assert next_slot(SCHEDULE, (*trial(0, 0, 'passed'), *others()), judged=True, repeated=rule) == ('case', 0, 2)
    assert next_slot(SCHEDULE, (_attempt(0), *others()), repeated=rule, unconfirmed=rule) == ('complete',)
    assert next_slot(SCHEDULE, (_attempt(0), *others())) == ('complete',), 'a case that is not a rule case runs once'

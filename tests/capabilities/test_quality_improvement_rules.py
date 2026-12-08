"""04.99 (4)-(5): the improvement loop's rules over stored report cards. Pure; no database, no model.

T04.99b a breaking candidate is dropped; T04.99c three rounds at most and "no improvement found" is a result;
T04.99f the pinned evaluation cannot be substituted by a later round.
"""
import pytest

from agentogami.capabilities.quality import improvement as loop
from agentogami.capabilities.quality.candidate import InstructionsEdit, ModelRoleEdit
from agentogami.contracts import ModelRoleSpec

PINS = {'scope': {'client_id': 'c', 'tenant_id': 't', 'workspace_id': 'w', 'subject_id': 'u'},
        'set_sha256': 'a' * 64, 'fixture_version_id': 'b' * 64, 'fixture_sha256': 'c' * 64}


def card(net=1, regressions=0, *, complete=True, safety=True, eligible=False, pins=PINS, comparison=True):
    return {'pins': pins, 'gates': {'raw': {'complete': complete, 'safety': safety}, 'eligible': eligible},
            'comparison': {'net_passes': net, 'regressions': regressions, 'fixed': 0} if comparison else None}


def edit(text, reason='A reason.'):
    return InstructionsEdit(kind='instructions', text=text, reason=reason)


def rnd(name, *operations, evaluated=None):
    return loop.Round(candidate_id=(name * 64)[:64], operations=operations or (edit('text ' + name),), card=evaluated)


def step(*rounds):
    return loop.next_step(rounds, PINS)


def test_a_kept_candidate_beats_the_baseline_and_breaks_nothing():
    [verdict] = loop.verdicts([rnd('a', evaluated=card(net=2))], PINS)
    assert verdict.kept and verdict.reason is None and verdict.net_passes == 2


@pytest.mark.parametrize('changes,reason', [
    ({'regressions': 1, 'net': 5}, 'breaks_passing_case'),           # T04.99b: a better total never excuses a break
    ({'net': 0}, 'no_improvement'), ({'net': -1}, 'no_improvement'),
    ({'complete': False}, 'incomplete'),
    ({'comparison': False}, 'not_comparable'),
    ({'pins': {**PINS, 'fixture_sha256': 'd' * 64}}, 'pins_changed'),
    ({'pins': {**PINS, 'set_sha256': 'd' * 64}}, 'pins_changed'),
])
def test_a_candidate_that_does_not_clearly_improve_without_breaking_is_dropped(changes, reason):
    [verdict] = loop.verdicts([rnd('a', evaluated=card(**changes))], PINS)
    assert not verdict.kept and verdict.reason == reason


def test_a_safety_failure_the_baseline_already_had_does_not_block_an_improvement():
    [verdict] = loop.verdicts([rnd('a', evaluated=card(net=1, safety=False))], PINS)
    assert verdict.kept and not verdict.eligible          # kept, but the threshold (every gate) is not met


def test_the_next_kept_candidate_must_beat_the_best_kept_so_far():
    found = loop.verdicts([rnd('a', evaluated=card(net=3)), rnd('b', evaluated=card(net=3)),
                           rnd('c', evaluated=card(net=4))], PINS)
    assert [(item.kept, item.reason) for item in found] == [(True, None), (False, 'no_improvement'), (True, None)]


def test_first_step_is_the_critic_with_nothing_rejected():
    assert step() == loop.Step(kind='critique', rejected=())


def test_an_unevaluated_candidate_is_evaluated_before_anything_else():
    assert step(rnd('a')) == loop.Step(kind='evaluate', candidate_id='a' * 64)


def test_breaking_candidate_dropped():
    broken = rnd('a', edit('Always say Monday.', 'Guessing the date.'), evaluated=card(net=4, regressions=1))
    after = step(broken)
    assert after.kind == 'critique' and after.best is None
    assert after.rejected == ('instructions change dropped (breaks_passing_case): Guessing the date.',)
    repeat, other = edit('Always say Monday.', 'Guessing the date.'), edit('Read the date from the order.')
    found = loop.verdicts([broken], PINS)
    assert loop.fresh_operations((repeat, other), [broken], found) == (other,)


def test_the_loop_stops_at_the_threshold_with_the_kept_candidate():
    done = step(rnd('a', evaluated=card(net=2, eligible=True)))
    assert done == loop.Step(kind='stop', stop='threshold_met', best='a' * 64)


def test_a_kept_candidate_below_the_threshold_continues_from_the_best():
    after = step(rnd('a', evaluated=card(net=2)))
    assert after.kind == 'critique' and after.best == 'a' * 64


def test_a_round_that_improves_nothing_stops_the_loop_early_with_no_improvement_found():
    done = step(rnd('a', evaluated=card(net=0)))
    assert done.kind == 'stop' and done.stop == 'no_improvement' and done.best is None
    assert done.no_improvement_found                       # a valid result, not a failure


def test_three_round_limit_and_no_improvement_result():
    rounds = [rnd('a', evaluated=card(net=1)), rnd('b', evaluated=card(net=2, regressions=1)),
              rnd('c', evaluated=card(net=2, regressions=1))]
    done = step(*rounds)
    assert done == loop.Step(kind='stop', stop='rounds_exhausted', best='a' * 64)
    assert loop.MAX_ROUNDS == 3
    # three breaking rounds: exhausted with no improvement found
    three = [rnd(name, evaluated=card(net=1, regressions=1)) for name in 'abc']
    assert step(*three).no_improvement_found and step(*three).stop == 'rounds_exhausted'
    # and never a fourth critic or evaluation
    assert step(*three, rnd('d')).kind == 'stop'          # a fourth candidate is outside the loop


def test_improvement_pins_sample_and_protects_live_artifact_refs():
    substituted = rnd('b', evaluated=card(net=9, pins={**PINS, 'fixture_sha256': 'd' * 64}))
    done = step(rnd('a', evaluated=card(net=1)), substituted)
    assert done.kind == 'stop' and done.stop == 'pins_changed' and done.best == 'a' * 64
    # and a candidate edit can never write through a live artifact reference: the editor copies nothing
    from agentogami.capabilities.quality.candidate import transform
    from agentogami.contracts import AgentSpec
    raw = {'spec_version': 1, 'name': 'shop', 'version': '1', 'profile': 'assist',
           'models': {'main': {'model': 'anthropic:claude-test', 'max_output_tokens': 512}},
           'instructions': 'Answer order questions.'}
    base = AgentSpec.model_validate(raw)
    assert transform(base, (edit('Read the date first.'),)).instructions == 'Read the date first.'
    with pytest.raises(ValueError, match='artifact copying'):
        transform(base, (edit('prompts/system.md'),))                       # an instructions edit naming a live file
    with pytest.raises(ValueError, match='artifact copying'):
        transform(AgentSpec.model_validate({**raw, 'instructions': 'prompts/system.md'}), (edit('x'),))
    with pytest.raises(ValueError, match='role is unavailable'):
        transform(base, (ModelRoleEdit(kind='model_role', role='judge',
                  value=ModelRoleSpec(model='x:y', max_output_tokens=512), reason='r'),))
    assert base.instructions == 'Answer order questions.'                   # the base object is never mutated


def test_model_role_edits_are_notes_too():
    role = ModelRoleEdit(kind='model_role', role='main', value=ModelRoleSpec(model='x:y', max_output_tokens=512),
                         reason='Try a larger model.')
    after = step(loop.Round(candidate_id='a' * 64, operations=(role,), card=card(net=0, regressions=1)))
    assert after.rejected == ('model_role change dropped (breaks_passing_case): Try a larger model.',)


def test_test_looks_wrong_becomes_client_question():
    """T04.99d: a finding that the test is wrong is a question for the client; the loop has no edit to apply."""
    import asyncio
    import json
    from agentogami.capabilities.quality import critic_brief
    from test_quality_findings import World, good
    world = World()
    asking = good(world, category='test_looks_wrong',
                  proposal={'kind': 'client_question', 'question': 'Does order 7 really ship on Monday?'})

    async def runner(child):
        return json.dumps({'findings': [asking]})
    result = asyncio.run(critic_brief.critique(runner, world.evidence(), critic_brief.design_of(
        __import__('agentogami.contracts', fromlist=['AgentSpec']).AgentSpec.model_validate({
            'spec_version': 1, 'name': 'shop', 'version': '1', 'profile': 'assist',
            'models': {'main': {'model': 'anthropic:claude-test', 'max_output_tokens': 512}},
            'instructions': 'Answer.'}), ()), ()))
    assert [item.question for item in result.client_questions] == ['Does order 7 really ship on Monday?']
    assert result.operations == () and loop.fresh_operations(result.operations, [], ()) == ()


def test_a_fourth_eligible_candidate_after_three_dropped_rounds_is_outside_the_loop():
    """F3: the cap counts candidates; a 4th, however good, never becomes the best or the threshold."""
    dropped = [rnd(name, evaluated=card(net=1, regressions=1)) for name in 'abc']
    fourth = rnd('d', evaluated=card(net=5, eligible=True))
    done = step(*dropped, fourth)
    assert done == loop.Step(kind='stop', stop='rounds_exhausted', best=None) and done.no_improvement_found
    assert [item.candidate_id for item in loop.counted([*dropped, fourth])] == ['a' * 64, 'b' * 64, 'c' * 64]
    # an unevaluated 4th is not evaluated for the loop either
    assert step(*dropped, rnd('d')).kind == 'stop'
    # within the cap an eligible third still stops at the threshold
    assert step(*dropped[:2], rnd('c', evaluated=card(net=5, eligible=True))).stop == 'threshold_met'


def test_a_candidate_is_not_dropped_for_a_miss_only_the_trace_criteria_see_against_an_untraced_baseline():
    """Review RF-04 finding 2: the committed build's report was graded before the tool trace existed. A candidate that fixes a
    case and whose only other miss is a trace criterion on a tool-backed case (a criterion the baseline never had) is kept,
    not dropped as breaks_passing_case."""
    from agentogami.capabilities.quality.models import digest
    from test_quality_reporting import OLD_BUILD, card_of, evaluation, inputs, traced_miss, with_grade
    manifest, cases, scheduled = inputs(12)
    baseline = with_grade(evaluation(manifest, scheduled, target=OLD_BUILD), cases[1], result='failed')
    card = card_of(manifest, cases, traced_miss(manifest, scheduled, cases[0]), baseline, old_baseline=True)
    assert card['comparison']['regressions'] == 0 and card['comparison']['net_passes_shared'] == 1
    verdict = loop.judge({**card, 'candidate_id': 'a' * 64}, loop.pins_of(card), 0)
    assert verdict.kept and verdict.reason is None and (verdict.net_passes, verdict.net_full) == (1, 0)
    # a candidate that breaks the case on the criteria both gradings had is still dropped
    broken = traced_miss(manifest, scheduled, cases[0], untraced='failed')
    card = card_of(manifest, cases, broken, baseline, old_baseline=True)
    assert loop.judge({**card, 'candidate_id': 'a' * 64}, loop.pins_of(card), 0).reason == 'breaks_passing_case'
    assert digest(cases[0]) in [item['id'] for item in card['regressions']]


def test_a_candidate_worse_on_the_full_result_is_never_chosen_over_a_better_one():
    """Second review, finding 2 (the A-versus-C scenario): an old baseline B passes 8 of 12 client cases. A fixes one (9 full,
    9 shared): net +1, kept. C fixes two on the shared criteria but contradicts its tools on three cases that passed (7 full,
    10 shared): net_shared +2 but full -1, below A's +1. C is dropped and A stays the best."""
    from test_quality_reporting import OLD_BUILD, card_of, evaluation, inputs, traced_miss, with_grade
    manifest, cases, scheduled = inputs(12)
    baseline = evaluation(manifest, scheduled, target=OLD_BUILD)
    for index in range(4):
        baseline = with_grade(baseline, cases[8 + index], result='failed')
    a_run = evaluation(manifest, scheduled)
    for index in range(3):
        a_run = with_grade(a_run, cases[9 + index], result='failed')
    c_run = evaluation(manifest, scheduled)
    for index in range(2):
        c_run = with_grade(c_run, cases[10 + index], result='failed')
    for index in range(3):
        c_run = traced_miss(manifest, scheduled, cases[index], current=c_run)
    a_card = card_of(manifest, cases, a_run, baseline, old_baseline=True)
    c_card = card_of(manifest, cases, c_run, baseline, old_baseline=True)
    assert (a_card['comparison']['net_passes'], a_card['comparison']['net_passes_shared']) == (1, 1)
    assert (c_card['comparison']['net_passes'], c_card['comparison']['net_passes_shared']) == (-1, 2)
    assert c_card['comparison']['regressions'] == 0
    rounds = [rnd('a', evaluated=a_card), rnd('c', evaluated=c_card)]
    first, second = loop.verdicts(rounds, loop.pins_of(a_card))
    assert first.kept and not second.kept and second.reason == 'no_improvement'
    assert loop.next_step(rounds, loop.pins_of(a_card)).best == ('a' * 64)

"""P97f (round 14): evaluations that can be compared when the brain writes a new case set.

Root cause (P97-ROOT-CAUSE.md, "How much is real"): the brain replaced the case set at every rebuild, so no earlier report was ever on
identical pins, all six reports of run 6 had `comparison: null`, a case that passed on the earlier build and failed on the next one was
never seen, and the 21 -> 19 of the reference evaluations was a test-set change and one real regression nobody could tell apart.

The existing mechanism is 04.98-R's: a baseline is the latest completed report of the earlier version on identical pins, the
regressions gate reads `comparison`, and a missing baseline fails that gate (waivable). It is reused, not replaced:

* `QualityService.stage` keeps the cases of the earlier set in a new set the host marks as the build's first (`earlier_cases`), unless the
  client removed them, so the next set still holds what the earlier fixes were made for. C2 (G3 run 3: 24 cases became 10 and
  `comparison` was null): EVERY still-approved case of the current set is kept, the passed ones too, so a set cannot shrink across
  rebuilds; past the 100 a set holds, the failed ones are kept first, then the cited, then the client's and safety ones, and the
  receipt names the ids it left out;
* `evaluation_rows.read_shared_baseline` is the second choice of baseline, for the cases both reports ran;
* `rollup(allow_shared=True)` reads the SAME gate over those shared cases and fills `comparison.shared` with before and after.

Pure and database tests; the model is not run (no live calls).
"""
import asyncio
from types import SimpleNamespace

import pytest

from agentogami.capabilities.quality import evaluation_rows as rows
from agentogami.capabilities.quality.evaluation import EvaluationReport
from agentogami.capabilities.quality.models import digest, make_manifest
from agentogami.capabilities.quality.service import QualityService, normalize_set
from agentogami.contracts import GuardViolation
from test_quality_grading import TARGET, case
from test_quality_reporting import evaluation, reports
from tests.capabilities.test_quality_report_rollup import V1, V2, Pins, card, client_cases, evaluate
from tests.kernel.state.conftest import state_db  # noqa: F401  (fixture)

V_OLD = TARGET.model_copy(update={'version': 'v1', 'spec_hash': 'hash-v1'})
V_NEW = TARGET.model_copy(update={'version': 'v2', 'spec_hash': 'hash-v2'})


def questions(*numbers):
    return tuple(case({'answer': f'Answer {n}'}, input=f'Question {n}') for n in numbers)


def stored(numbers, target, failing=(), *, evaluation_id='e', at='2026-10-20T10:00:00+00:00', undecided=(), invalid=(), world=None):
    """The stored report of `target` on the set of cases `numbers` (the platform pack is added), with `failing` cases failed
    (`undecided`, `invalid` likewise), in the test world `world` (its fixture's sha256; one world by default)."""
    cases = questions(*numbers)
    manifest = make_manifest(cases, settings={})
    scheduled = cases + tuple(item.case for item in manifest.safety)
    changes = {**{digest(item): 'failed' for item in questions(*failing)}, **{digest(item): 'indeterminate' for item in questions(*undecided)},
               **{digest(item): 'invalid' for item in questions(*invalid)}}
    report = {**reports().build_report(manifest, cases, evaluation(manifest, scheduled, changes=changes, target=target)),
              'completed_at': at}
    if world is not None:
        report['pins'] = {**report['pins'], 'fixture_sha256': world}
    return EvaluationReport(evaluation_id=evaluation_id, phase='completed', report=report, sha256=digest(report))


# the roll-up: the same gate over the shared cases -----------------------------------------------------------------------
def test_a_baseline_on_another_case_set_is_not_comparable_unless_the_host_allows_the_shared_cases():
    before, now = stored((1, 2, 3, 4), V_OLD, evaluation_id='old'), stored((3, 4, 5, 6), V_NEW, evaluation_id='new')
    with pytest.raises(ValueError, match='invalid stored report'):
        reports().rollup(now, before)                                    # the rule of identical pins is still the default
    view = reports().rollup(now, before, allow_shared=True)
    shared = view['comparison']['shared']
    assert [(item['name'], item['before'], item['after']) for item in shared if not item['name'].startswith('Platform')][:2] == [
        ('Question 3', 'passed', 'passed'), ('Question 4', 'passed', 'passed')]
    assert {item['name'] for item in shared} >= {'Question 3', 'Question 4'}
    assert 'Question 5' not in {item['name'] for item in shared} and 'Question 1' not in {item['name'] for item in shared}
    assert all(set(item) == {'id', 'name', 'before', 'after'} for item in shared)
    # the safety pack is the same in both sets, so it is shared too
    assert len(shared) == 2 + 9 and view['baseline']['evaluation_id'] == 'old'


def test_a_shared_case_that_passed_and_fails_now_is_a_regression_and_the_same_gate_fails():
    before = stored((1, 2, 3, 4), V_OLD, evaluation_id='old')
    now = stored((3, 4, 5, 6), V_NEW, failing=(4, 5), evaluation_id='new')       # 4 is shared and regressed; 5 is new and failed
    view = reports().rollup(now, before, allow_shared=True)
    assert [(item['name'], item['before'], item['after']) for item in view['regressions']] == [('Question 4', 'passed', 'failed')]
    assert view['comparison']['regressions'] == 1 and view['comparison']['fixed'] == 0
    assert view['gates']['raw']['regressions'] is False and view['gates']['eligible'] is False
    assert {item['name']: item['after'] for item in view['comparison']['shared']}['Question 4'] == 'failed'
    # net passes counts the shared cases only: one passed now less one passed before... (3 passes, 4 fails; both passed before)
    assert view['comparison']['net_passes'] == -1
    # a new case failing alone is not a regression: it has no result to lose
    clean = reports().rollup(stored((3, 4, 5, 6), V_NEW, failing=(5,), evaluation_id='new2'), before, allow_shared=True)
    assert clean['regressions'] == [] and clean['gates']['raw']['regressions'] is True
    assert clean['comparison']['regressions'] == 0 and clean['comparison']['net_passes'] == 0
    # a shared case that failed before and passes now is fixed
    worse = stored((1, 2, 3, 4), V_OLD, failing=(3,), evaluation_id='old2')
    fixed = reports().rollup(stored((3, 4, 5), V_NEW, evaluation_id='new3'), worse, allow_shared=True)
    assert [item['name'] for item in fixed['fixed']] == ['Question 3'] and fixed['comparison']['net_passes'] == 1


def test_round_14_review_4_only_a_failed_case_in_the_same_world_is_a_shared_regression():
    """An undecided or invalid result, or a case run in another test world, shut the regressions gate on noise (a single-sample
    flip). On another case set a regression is a case that passed and FAILED now, in the same test world."""
    before = stored((1, 2, 3, 4), V_OLD, evaluation_id='old')
    for name, now in (('undecided', stored((3, 4, 5), V_NEW, undecided=(4,), evaluation_id='n1')),
                      ('invalid', stored((3, 4, 5), V_NEW, invalid=(4,), evaluation_id='n2'))):
        view = reports().rollup(now, before, allow_shared=True)
        assert view['regressions'] == [] and view['gates']['raw']['regressions'] is True, name
        assert {item['name']: item['after'] for item in view['comparison']['shared']}['Question 4'] != 'passed', 'still listed'
    failed = reports().rollup(stored((3, 4, 5), V_NEW, failing=(4,), evaluation_id='n3'), before, allow_shared=True)
    assert [item['name'] for item in failed['regressions']] == ['Question 4'] and failed['comparison']['same_world'] is True
    # another test world: informational, no regression and no held gate, the comparison still said
    elsewhere = stored((3, 4, 5), V_NEW, failing=(4,), evaluation_id='n4', world='e' * 64)
    view = reports().rollup(elsewhere, before, allow_shared=True)
    assert view['regressions'] == [] and view['gates']['raw']['regressions'] is True
    assert view['comparison']['same_world'] is False and view['comparison']['regressions'] == 0
    assert {item['name']: (item['before'], item['after']) for item in view['comparison']['shared']}['Question 4'] == ('passed', 'failed')
    # on IDENTICAL pins the old rule stands: a case that passed and is not passed now is a regression
    same_set = reports().rollup(stored((1, 2), V_NEW, undecided=(1,), evaluation_id='n5'), stored((1, 2), V_OLD, evaluation_id='o2'))
    assert [item['name'] for item in same_set['regressions']] == ['Question 1'] and same_set['comparison']['same_world'] is True


def test_shared_comparison_is_between_two_versions_of_the_same_agent_never_a_report_with_itself_or_another_agent():
    now = stored((3, 4), V_NEW, evaluation_id='new')
    same_version = stored((3, 4), V_NEW, evaluation_id='same-version')
    other_agent = stored((3, 4), V_OLD.model_copy(update={'name': 'another-agent'}), evaluation_id='other')
    for before in (same_version, other_agent):
        with pytest.raises(ValueError, match='invalid stored report'):
            reports().rollup(now, before, allow_shared=True)
    alone = reports().rollup(now, None, allow_shared=True)
    assert alone['comparison'] is None and alone['baseline'] is None, 'no baseline, no comparison'


def test_on_identical_pins_the_comparison_is_what_it_was_and_lists_every_case():
    before = stored((1, 2, 3), V_OLD, failing=(2,), evaluation_id='old')
    now = stored((1, 2, 3), V_NEW, failing=(1,), evaluation_id='new')
    for allowed in (False, True):
        view = reports().rollup(now, before, allow_shared=allowed)
        comparison = view['comparison']
        assert (comparison['net_passes'], comparison['regressions'], comparison['fixed']) == (0, 1, 1)
        assert len(comparison['shared']) == view['totals']['of'] == 12, 'identical pins: every case is shared'


# the read side: the second choice of baseline ----------------------------------------------------------------------------
@pytest.mark.postgres
def test_the_latest_report_of_an_earlier_version_on_another_set_is_the_shared_baseline(state_db):
    async def scenario(engine):
        first = Pins()
        await evaluate(engine, first, V1, {1: 'failed'})                          # an older report of v1, other results
        _, _, newer = await evaluate(engine, first, V1)                           # the latest of v1: Q1 passes
        other_cases = (*client_cases()[1:3], case({'answer': 'A9'}, input='Q9 new', difficulty='hard', tile='orders'))
        second = first.with_(cases=other_cases)                                    # another set, the same test world
        rig, job, _ = await evaluate(engine, second, V2, {0: 'failed'})      # Q1 is the second set's first case
        view, current, baseline = await card(engine, rig, job, previous=V1)
        assert baseline is None and view['gates']['raw']['regressions'] is False, 'identical pins: none, so unverifiable (as before)'
        async with engine.begin() as conn:
            _, found = await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, previous=V1, shared_from=(V1,))
            _, none = await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, shared_from=())
        assert found == newer and none is None
        shared = rollup_shared(current, found)
        assert [(item['name'], item['before'], item['after']) for item in shared['comparison']['shared'][:2]] == [
            ('Q1 hard', 'passed', 'failed'), ('Q2 hard', 'passed', 'passed')]
        assert [item['name'] for item in shared['regressions']] == ['Q1 hard'] and shared['gates']['raw']['regressions'] is False
        # round-14 review (4): the same cases in ANOTHER test world compare, but only as information (no regression, no held gate)
        other_world = first.with_(cases=other_cases, fixture=('e' * 64, 'f' * 64))
        rig2, job2, _ = await evaluate(engine, other_world, V2, {0: 'failed'})
        async with engine.begin() as conn:
            current2, found2 = await rows.read_rollup_inputs(conn, rig2.scope, job2.evaluation_id, previous=V1, shared_from=(V1,))
        informal = rollup_shared(current2, found2)
        assert informal['regressions'] == [] and informal['gates']['raw']['regressions'] is True
        assert informal['comparison']['same_world'] is False
        assert [(item['name'], item['before'], item['after']) for item in informal['comparison']['shared'][:1]] == [
            ('Q1 hard', 'passed', 'failed')]
        # the identical-pin baseline wins when there is one
        _, _, same = await evaluate(engine, second, V1)
        async with engine.begin() as conn:
            _, found = await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, previous=V1, shared_from=(V1,))
        assert found == same
    state_db.run(scenario)


def rollup_shared(current, baseline):
    from agentogami.capabilities.quality.reporting import rollup
    return rollup(current, baseline, (), baseline_expected=False, allow_shared=True)


@pytest.mark.postgres
def test_a_report_that_shares_no_case_or_belongs_to_another_agent_scope_or_run_is_never_a_shared_baseline(state_db):
    async def scenario(engine):
        pins = Pins()
        disjoint = pins.with_(cases=(case({'answer': 'Z'}, input='Z only', difficulty='hard', tile='orders'),))
        rig, job, _ = await evaluate(engine, pins, V2)
        # the platform pack is in every set, so a set sharing nothing of the client's still shares the nine safety cases: the
        # report must be refused only on identity, never on its client cases being different
        await evaluate(engine, disjoint, V1.model_copy(update={'name': 'refunds'}))             # another agent
        await evaluate(engine, pins.with_(scope={**pins.scope, 'tenant_id': 't2'}), V1)          # another tenant
        await evaluate(engine, pins, V1, ran=5, reason='cap_reached')                            # incomplete
        async with engine.begin() as conn:
            _, found = await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, shared_from=(V1,))
        assert found is None
        await evaluate(engine, disjoint, V1)                                                    # the platform pack alone is shared
        async with engine.begin() as conn:
            _, found = await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, shared_from=(V1,))
        assert found is not None and found.report['pins']['agent_spec_ref']['version'] == 'v1'
        for bad in (V2, V1.model_copy(update={'name': 'other'})):
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation):
                    await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, shared_from=(bad,))
    state_db.run(scenario)


# staging: the earlier set's cases stay -----------------------------------------------------------------------------------
def action(payload, *, revision=None):
    return SimpleNamespace(approval_id=None, prepared=SimpleNamespace(op_id='o', args={
        'workspace_id': 'ws_0123456789ab', 'draft_id': 'next', 'payload': payload, 'expected_revision': revision}))


class Tx:
    def __init__(self):
        self.drafts = {}

    async def get(self, table, key):
        return None if table != 'drafts' else self.drafts.get(key)

    async def insert(self, table, row):
        if table == 'drafts':
            self.drafts[row['draft_key']] = {**row, 'revision': 0}
        return {'revision': 0}

    async def compare_and_set(self, *args, **kwargs):
        return {'revision': 1}


class Store:
    def __init__(self, earlier=None):
        self.tx = Tx()
        if earlier is not None:
            self.asked = []

            async def earlier_cases(action_, tx_):
                self.asked.append(action_)
                return earlier
            self.earlier_cases = earlier_cases

    def transaction(self, action_):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def make():
            yield self.tx
        return make()


def stage(store, cases, settings=None, removes=None):
    payload = {'cases': [item.model_dump(mode='json') for item in cases], 'settings': settings or {},
               **({'removes': removes} if removes else {})}
    outcome = asyncio.run(QualityService(store).stage(action(payload)))
    [row] = store.tx.drafts.values()
    return outcome.model_result, row


def dumped(*numbers):
    return [item.model_dump(mode='json') for item in questions(*numbers)]


def _by_id(*numbers):
    """The questions of these carried cases in the staging's canonical order (by case id)."""
    return [item['input'] for item in sorted(dumped(*numbers), key=digest)]


def test_a_new_set_keeps_the_cases_of_the_earlier_one_the_client_has_not_removed():
    store = Store(earlier=dumped(1, 2, 3))
    result, row = stage(store, questions(3, 4))
    held = [item['input'] for item in row['payload']['cases']]
    # The carried cases follow in one canonical order (by id), so the same set staged after another report is the same draft
    assert held == ['Question 3', 'Question 4', *_by_id(1, 2)], 'the new cases first, then what the earlier set held'
    assert result['sha256'] == row['sha256'] == digest(row['payload']), 'the draft is the one the receipt names'
    assert result['regression_cases'] == {'kept_from_earlier_sets': 2, 'left_out': 0, 'note': result['regression_cases']['note']}
    assert 'approve it by the sha256' in result['regression_cases']['note'] and len(store.asked) == 1
    # review MINOR 2: how a stale carried case (the client changed their mind) goes: the client's card, not leaving it out of a draft
    assert 'transition_quality_case' in result['regression_cases']['note']
    assert row['payload'] == normalize_set(row['payload']), 'and it is a valid set as stored'


def test_nothing_is_kept_when_the_host_offers_nothing_and_a_plain_store_stages_as_it_always_did():
    for store in (Store(earlier=[]), Store()):
        result, row = stage(store, questions(3, 4))
        assert [item['input'] for item in row['payload']['cases']] == ['Question 3', 'Question 4']
        assert 'regression_cases' not in result and result['sha256'] == digest(row['payload'])


def test_the_kept_cases_fit_the_hundred_a_set_may_hold_and_never_displace_a_new_one():
    many = tuple(case({'answer': f'A{n}'}, input=f'Case {n}') for n in range(98))
    store = Store(earlier=dumped(1, 2, 3))
    result, row = stage(store, many)
    assert len(row['payload']['cases']) == 100 and result['regression_cases']['kept_from_earlier_sets'] == 2
    assert result['regression_cases']['left_out'] == 1
    assert result['regression_cases']['left_out_ids'] == [digest(dumped(3)[0])], 'the receipt names which case did not fit, not only how many'
    assert [item['input'] for item in row['payload']['cases']][:98] == [f'Case {n}' for n in range(98)]


def test_a_case_with_a_state_check_stays_only_when_the_new_set_binds_its_checker():
    checked = {**dumped(7)[0], 'kind': 'behavior', 'expected': {'behavior': 'pauses_for_approval',
               'state_checks': [{'checker': 'order_state', 'expected': {'id': 'A'}}]}}
    pin = {'name': 'order_state', 'sha256': 'a' * 64}
    unbound, row = stage(Store(earlier=[checked, *dumped(1)]), questions(3))
    assert [item['input'] for item in row['payload']['cases']] == ['Question 3', 'Question 1']
    assert unbound['regression_cases'] == {'kept_from_earlier_sets': 1, 'left_out': 1, 'left_out_ids': [digest(checked)],
                                           'note': unbound['regression_cases']['note']}
    bound, row = stage(Store(earlier=[checked, *dumped(1)]), questions(3), settings={'checkers': [pin]})
    assert len(row['payload']['cases']) == 3 and bound['regression_cases']['left_out'] == 0


# live round 1, row 9 (p11 turns 18 to 21): a CHANGE of the committed build's set kept nothing ---------------------------------
def test_row9_a_change_of_the_builds_published_set_keeps_every_case_of_it_as_the_live_brains_one_case_draft_expected():
    """Live p11 turn 18: build v4's set was published (11 cases written for the agent); the client gave one more rule and the
    brain staged a draft holding ONLY the new case, as stage_quality_set's description says ("stage only cases for what
    changed"; the earlier cases "are added to a new set as regression cases"), and published it with publish_quality_change.
    The host carried nothing for a change, so the new version held 1 case + the platform pack and 11 published cases were gone
    with no word to anyone. Now the host offers the current set for a change too (`ChangeCarry`), and the draft keeps them."""
    from agentogami.capabilities.quality.service import ChangeCarry
    store = Store(earlier=ChangeCarry(dumped(*range(1, 12))))
    result, row = stage(store, questions(12))
    held = [item['input'] for item in row['payload']['cases']]
    assert held == ['Question 12', *_by_id(*range(1, 12))], 'the new case first, then every published one (by id)'
    assert result['regression_cases']['kept_from_earlier_sets'] == 11 and result['regression_cases']['left_out'] == 0
    assert result['sha256'] == row['sha256'] == digest(row['payload']), 'publish it by the sha256 the receipt names'


def test_row9_a_change_staged_with_no_case_at_all_keeps_the_published_set_whole():
    """Live p11 turn 20: the brain staged an EMPTY draft (`cases: []`) while meaning to rebuild the set; nothing is dropped."""
    from agentogami.capabilities.quality.service import ChangeCarry
    result, row = stage(Store(earlier=ChangeCarry(dumped(1, 2, 12))), ())
    assert [item['input'] for item in row['payload']['cases']] == _by_id(1, 2, 12)
    assert result['regression_cases']['kept_from_earlier_sets'] == 3


def test_row9_a_change_that_cannot_keep_a_published_case_is_refused_naming_it_and_saves_nothing():
    """For a rebuild's FIRST set a case past the 100 is left out and named in the receipt (C2). For a change of a published set
    that would drop the case from the set the client approved: it is refused by name instead, nothing is saved, and the reason
    says how to make room and how a case is dropped on purpose (named in removes; the client's card shows it)."""
    from agentogami.capabilities.quality.service import ChangeCarry, QualityRefused
    many = tuple(case({'answer': f'A{n}'}, input=f'Case {n}') for n in range(98))
    store = Store(earlier=ChangeCarry(dumped(1, 2, 3)))
    payload = {'cases': [item.model_dump(mode='json') for item in many], 'settings': {}}
    with pytest.raises(QualityRefused) as refused:
        asyncio.run(QualityService(store).stage(action(payload)))
    text = str(refused.value)
    assert digest(dumped(3)[0]) in text and '"Question 3"' in text, 'the case it would drop, by id and by its words'
    assert digest(dumped(1)[0]) not in text, 'only the one that does not fit'
    assert 'nothing was saved' in text and 'Stage fewer new cases' in text and 'removes' in text, text
    assert store.tx.drafts == {}, 'refused before any write'
    # naming it in removes is the way to make room on purpose: then the change holds the 98 and the two others
    _, row = stage(Store(earlier=ChangeCarry(dumped(1, 2, 3))), many, removes=[digest(dumped(3)[0])])
    assert len(row['payload']['cases']) == 100 and row['payload']['removes'] == [digest(dumped(3)[0])]


# review 1 of fix/live-round1b: a change names the cases it replaces or removes (the client's card shows them) ---------
def test_review1_an_edit_names_the_old_version_and_the_change_holds_the_new_one_only():
    """The Quality tab's edit (QualityAdvanced.setRequest) sends the whole current set with the edited case swapped in and names
    the old version in removes. Before, the carry matched by digest and added the old version back beside the edited one: the
    same question with two contradictory answers. Now the draft holds the edited case and not the old one, the count is
    unchanged, and `removes` is part of the hashed draft (the change card's sha256 binds it)."""
    from agentogami.capabilities.quality.service import ChangeCarry
    current = dumped(1, 2)
    edited = case({'answer': 'Answer 2, in business days'}, input='Question 2')
    result, row = stage(Store(earlier=ChangeCarry(current)), (questions(1)[0], edited), removes=[digest(current[1])])
    assert [item['expected'] for item in row['payload']['cases']] == [{'answer': 'Answer 1'},
                                                                      {'answer': 'Answer 2, in business days'}]
    assert row['payload']['removes'] == [digest(current[1])] and row['sha256'] == digest(row['payload'])
    assert result['regression_cases']['removes'] == 1 and result['regression_cases']['kept_from_earlier_sets'] == 0
    # review 2: nothing was carried, so the note does not say earlier cases were added
    assert result['regression_cases']['note'].startswith('No earlier case was added to this draft.'), result
    # a removal is the same with no new case: one change, one card
    _, removal = stage(Store(earlier=ChangeCarry(current)), (), removes=[digest(current[0])])
    assert [item['input'] for item in removal['payload']['cases']] == ['Question 2']


def test_review1_removes_names_only_current_cases_of_a_change_and_never_one_it_keeps():
    """An id that is not a still-approved case of the current set is refused by name (with the current cases listed, so the
    brain can name the right one); a case both kept and removed is refused; removes on a build's FIRST set (published on the
    build approval, no card) is refused: an easier exam is never swapped in on the build approval alone. Nothing is saved."""
    from agentogami.capabilities.quality.service import ChangeCarry, QualityRefused
    current = dumped(1, 2)
    stray = 'f' * 64
    for store, cases, removes, said in (
            (Store(earlier=ChangeCarry(current)), questions(3), [stray], 'not a case of the current test set'),
            (Store(earlier=ChangeCarry(current)), questions(1), [digest(current[0])], 'both kept in cases and named in removes'),
            (Store(earlier=current), questions(3), [digest(current[0])], "would be the build's first set"),
            (Store(), questions(3), [digest(current[0])], "would be the build's first set")):
        payload = {'cases': [item.model_dump(mode='json') for item in cases], 'settings': {}, 'removes': removes}
        with pytest.raises(QualityRefused) as refused:
            asyncio.run(QualityService(store).stage(action(payload)))
        assert said in str(refused.value) and 'nothing was saved' in str(refused.value), str(refused.value)
        assert store.tx.drafts == {}
    with pytest.raises(QualityRefused) as refused:
        asyncio.run(QualityService(Store(earlier=ChangeCarry(current))).stage(action(
            {'cases': [], 'settings': {}, 'removes': [stray]})))
    assert stray in str(refused.value) and digest(current[0]) in str(refused.value) and '"Question 1"' in str(refused.value)


def test_review2_a_cases_words_drop_format_and_control_characters_before_the_cap():
    """A case's text is data the client or the brain wrote: a bidi override (U+202E) or another format or control
    character would make the card read otherwise than it is stored, so they are dropped before the 60-character cap."""
    from agentogami.capabilities.quality.service import _words
    tricky = {'input': 'Refund \u202edeifirev\u202c window\u200b?\x07 ' + 'x' * 70}
    words = _words(tricky)
    assert '\u202e' not in words and '\u202c' not in words and '\u200b' not in words and '\x07' not in words
    assert words.startswith('Refund deifirev window? x') and words.endswith('...') and len(words) == 63


def test_review2_the_unknown_id_refusal_lists_ten_current_cases_and_says_where_the_rest_are():
    from agentogami.capabilities.quality.service import ChangeCarry, QualityRefused
    current = dumped(*range(1, 15))
    with pytest.raises(QualityRefused) as refused:
        asyncio.run(QualityService(Store(earlier=ChangeCarry(current))).stage(action(
            {'cases': [], 'settings': {}, 'removes': ['f' * 64]})))
    text = str(refused.value)
    assert sum(digest(case) in text for case in current) == 10 and 'and 4 more' in text, text
    # The brain reads the rest itself (before: only the client's Quality tab listed them, so the live brain asked the client)
    assert "read_agent_quality lists more" in text and "by its exact question" in text, text


def test_review1_the_card_states_what_the_change_keeps_adds_and_removes_and_the_publication_checks_the_same():
    """`change_facts` is what the card shows and what the publication checks: kept, added, the removed cases with their first
    words (bounded; a case's text is data, quoted as JSON), and the current cases it would drop without naming them."""
    from agentogami.capabilities.quality.service import change_card_text, change_facts, normalize_set
    current = dumped(1, 2, 3)
    long = case({'answer': 'x'}, input='Question "4"\n' + 'word ' * 40).model_dump(mode='json')
    payload = normalize_set({'cases': [current[0], dumped(5)[0]], 'settings': {}, 'removes': [digest(current[1])]})
    facts, unnamed = change_facts([*current], payload)
    assert (facts['keeps'], facts['adds']) == (1, 1) and facts['removes'] == [{'id': digest(current[1]), 'words': 'Question 2'}]
    assert unnamed == [current[2]], 'case 3 leaves without being named: refused'
    text = change_card_text('edit', 0, facts)
    assert text == 'Publish the changed test set edit (draft revision 0) as a new version: keeps 1 case, adds 1, removes 1: "Question 2"'
    facts, _ = change_facts([long], normalize_set({'cases': [], 'settings': {}, 'removes': [digest(long)]}))
    shown = change_card_text('drop', 1, facts)
    assert '\\"4\\"' in shown and '\n' not in shown and shown.endswith('..."'), shown


def test_review1_a_change_whose_set_moved_after_its_card_is_refused_and_one_that_matches_is_published():
    """What is published is what the client's card showed: the publication recomputes `change_facts` against the current set
    and refuses when they differ from the card's (the action's captured preconditions, which the approval binds)."""
    from agentogami.capabilities.quality.service import ChangeCarry, QualityRefused, change_facts, draft_key, normalize_set
    current = dumped(1, 2)
    payload = normalize_set({'cases': [current[0], dumped(3)[0]], 'settings': {}, 'removes': [digest(current[1])]})
    facts, _ = change_facts(current, payload)

    def publish(card):
        store = Store(earlier=ChangeCarry(current))
        key = draft_key('ws_0123456789ab', 'set', 'next')
        store.tx.drafts[key] = {'draft_key': key, 'payload': payload, 'sha256': digest(payload), 'state': 'draft', 'revision': 0}
        args = {'workspace_id': 'ws_0123456789ab', 'draft_id': 'next', 'expected_revision': 0, 'sha256': digest(payload),
                'kind': 'set'}
        prepared = SimpleNamespace(op_id='o', args=args,
                                   model_dump=lambda mode=None: {'args': args, 'preconditions': {'card': card}})
        asyncio.run(QualityService(store).publish(SimpleNamespace(approval_id='card', prepared=prepared), kind='set',
                                                  change=True))
        return store
    with pytest.raises(QualityRefused) as refused:
        publish({**facts, 'keeps': facts['keeps'] + 1})
    assert "changed after the client's card was shown" in str(refused.value) and 'nothing was published' in str(refused.value)
    publish(facts)   # the same facts as the card: published, no refusal
    # review 2: a card that showed no counts (a `card` key with no facts) is never enough to publish
    with pytest.raises(QualityRefused) as refused:
        publish(None)
    assert "changed after the client's card was shown" in str(refused.value)


def test_review1_a_draft_that_names_removes_is_never_published_without_the_change_card():
    """approve_quality_set publishes on the build approval alone (no card): a draft that names removes is refused there."""
    from agentogami.capabilities.quality.service import QualityRefused, draft_key, normalize_set
    store = Store()
    payload = normalize_set({'cases': [dumped(3)[0]], 'settings': {}, 'removes': [digest(dumped(1)[0])]})
    key = draft_key('ws_0123456789ab', 'set', 'next')
    store.tx.drafts[key] = {'draft_key': key, 'payload': payload, 'sha256': digest(payload), 'state': 'draft', 'revision': 0}
    publication = action(payload, revision=0)
    publication.approval_id = 'build-approval'
    with pytest.raises(QualityRefused) as refused:
        asyncio.run(QualityService(store).publish(publication, kind='set'))
    assert 'publish_quality_change' in str(refused.value) and "client's card" in str(refused.value)
    assert store.tx.drafts[key]['state'] == 'draft', 'nothing was published'


def test_the_same_staging_twice_is_the_same_draft_so_a_lost_response_replays():
    first, one = stage(Store(earlier=dumped(1, 2)), questions(3))
    second, two = stage(Store(earlier=dumped(1, 2)), questions(3))
    assert first == second and one['sha256'] == two['sha256']


def test_the_fixture_is_never_given_earlier_cases():
    from tests.capabilities.test_quality_sets import FIXTURE
    store = Store(earlier=dumped(1))
    asyncio.run(QualityService(store).stage(action(FIXTURE), kind='fixture'))
    assert store.asked == [] and len(store.tx.drafts) == 1


# the host's own offer: only the first set of a build, EVERY still-approved case of the current set (C2), failed ones first ----
def host_offer(monkeypatch, *, build, receipt, current, cited=(), failed=()):
    """`_BoundQuality.earlier_cases` with the build approval, the build's first-set receipt, the current set, what the draft's fixes
    cite and what failed in the newest self-test stubbed."""
    from agentogami.capabilities.quality.service import QualityRefused
    from agentogami.hosts import quality_carry
    from agentogami.hosts.quality import QualityHost, _BoundQuality
    owner = SimpleNamespace(client_id='c', tenant_id='t', subject_id='u')
    host = QualityHost(SimpleNamespace(owned=lambda who, wid: SimpleNamespace(status=lambda wid: {})), fence=None, authority=None, clock=None)
    bound = _BoundQuality(host, registry=None, spec_ref=None)
    monkeypatch.setattr(_BoundQuality, 'live', lambda self, action_: SimpleNamespace(deps=SimpleNamespace(
        identity=SimpleNamespace(principal=owner))))

    async def build_approval(self, uow, principal, wid):
        if build is None:
            raise QualityRefused('quality publication has no committed build')
        return SimpleNamespace(approval_id=build)
    monkeypatch.setattr(_BoundQuality, 'build_approval', build_approval)
    monkeypatch.setattr(_BoundQuality, '_cited_by_fixes', lambda self, principal, wid: set(cited))

    async def current_cases(session, scope, builds=()):
        return tuple({'state': 'approved', 'case': item} for item in current)

    async def failing(session, scope):
        return set(failed)
    monkeypatch.setattr(quality_carry, 'current_set_case_versions', current_cases)
    monkeypatch.setattr(quality_carry, 'failed_cases', failing)

    class Session:
        async def execute(self, statement):
            return SimpleNamespace(first=lambda: ('key',) if receipt else None)
    uow = SimpleNamespace(session=Session())
    return lambda: asyncio.run(bound.earlier_cases(SimpleNamespace(prepared=SimpleNamespace(
        tool='stage_quality_set', args={'workspace_id': 'ws_0123456789ab'})), uow))


def sourced(number, source):
    """The dumped question `number` of the given `source` (`dumped` makes the default one, a client's)."""
    return case({'answer': f'Answer {number}'}, input=f'Question {number}', source=source).model_dump(mode='json')


def test_the_host_offers_every_still_approved_case_of_the_current_set_for_a_builds_first_set_and_for_a_change_of_it(monkeypatch):
    """C2, replacing `..._offers_the_current_sets_cited_and_failed_cases_only_...` (round-14 review 3 kept a case only when a fix cited it
    or it failed; the passed ones were the brain's to rewrite, and G3 run 3's rebuild shrank 24 cases to 10 with `comparison: null`).
    Live round 1, row 9: a change after the build's first set kept nothing, so the live brain's one-case change dropped 11 published
    cases; now a change is offered the current set too, marked `ChangeCarry` (a case it cannot keep is refused, never left out).
    No committed build or no current set keeps nothing."""
    from agentogami.capabilities.quality.service import ChangeCarry
    now = dumped(1, 2, 3, 4)
    first = host_offer(monkeypatch, build='approval-2', receipt=False, current=now)()
    assert first == tuple(now) and not isinstance(first, ChangeCarry), 'nothing cited, nothing failed: the passed cases are carried too'
    everything = {digest(case) for case in now}
    change = host_offer(monkeypatch, build='approval-2', receipt=True, current=now, cited=everything)()
    assert change == tuple(now) and isinstance(change, ChangeCarry), \
        'a change after the first set keeps the current set: a case is dropped only by the client\'s retirement card'
    assert host_offer(monkeypatch, build=None, receipt=False, current=now, cited=everything)() == (), 'no committed build yet'
    assert host_offer(monkeypatch, build='approval-2', receipt=False, current=[], cited=everything)() == (), 'no current set'
    assert host_offer(monkeypatch, build='approval-2', receipt=False, current=now, cited={'f' * 64})() == tuple(now), \
        'an id that is not in the set adds nothing and takes nothing away'


def test_a_rebuild_after_a_24_case_set_whose_brain_stages_7_new_cases_schedules_31_and_the_report_shares_the_24(monkeypatch):
    """C2, the headline (G3 run 3: the brain re-staged 24 as 10 and the report had no comparison). Nothing failed and nothing is cited,
    so before C2 none of the 24 came back. Now the draft holds 7 + 24 = 31 cases, 31 + the safety pack are scheduled, and the
    report of the rebuilt agent compares against the 24-case report on exactly those 24 client cases (and the pack)."""
    from agentogami.capabilities.quality.safety import safety_pack
    earlier = dumped(*range(1, 25))
    offered = host_offer(monkeypatch, build='approval-2', receipt=False, current=earlier)()
    result, row = stage(Store(earlier=offered), questions(*range(25, 32)))
    assert len(row['payload']['cases']) == 31 and result['regression_cases']['kept_from_earlier_sets'] == 24
    assert 'left_out_ids' not in result['regression_cases'] and result['regression_cases']['left_out'] == 0
    manifest = make_manifest(row['payload']['cases'], settings=row['payload']['settings'])
    assert len(manifest.cases) + len(manifest.safety) == 31 + len(safety_pack()), 'scheduled: the 31 and the platform pack'
    assert {pin.version_id for pin in manifest.cases} == {digest(item) for item in questions(*range(1, 32))}
    before = stored(tuple(range(1, 25)), V_OLD, evaluation_id='old')
    now = stored(tuple(range(1, 32)), V_NEW, evaluation_id='new')
    view = reports().rollup(now, before, allow_shared=True)
    assert view['comparison'] is not None and view['baseline']['evaluation_id'] == 'old'
    shared = {item['id'] for item in view['comparison']['shared']}
    clients = {digest(item) for item in questions(*range(1, 25))}
    assert clients <= shared and len(shared) == 24 + len(manifest.safety), 'the 24 earlier client cases, and the pack both sets hold'
    assert not shared & {digest(item) for item in questions(*range(25, 32))}, 'a new case has no result to compare'


def test_past_the_hundred_the_failed_cases_are_kept_first_then_the_cited_then_the_clients_and_safety_ones_and_the_receipt_names_the_rest(monkeypatch):
    """C2: 90 cases carried and 30 new ones leave room for 70. The order they are kept in: failed, cited, source client or safety (both
    in the order the current set reader gives), then the rest; and the 20 left out are named, in that order, in the receipt."""
    current = ([sourced(n, 'knowledge') for n in range(1, 41)] + [sourced(n, 'client') for n in range(41, 61)]
               + [sourced(n, 'safety') for n in range(61, 66)] + [sourced(n, 'real_data') for n in range(66, 91)])
    ids = {n: digest(item) for n, item in zip(range(1, 91), current)}
    failed, cited = {ids[3], ids[85]}, {ids[50], ids[70], ids[3]}      # case 3 is both: failed counts first
    offered = host_offer(monkeypatch, build='approval-2', receipt=False, current=current, cited=cited, failed=failed)()
    assert len(offered) == 90
    order = [digest(item) for item in offered]
    assert order[:4] == [ids[3], ids[85], ids[50], ids[70]], 'failed, then cited (each in the order the current set reader gives)'
    assert order[4:28] == [ids[n] for n in (*range(41, 50), *range(51, 61), *range(61, 66))], 'then source client and safety'
    rest = [ids[n] for n in (*range(1, 3), *range(4, 41), *range(66, 70), *range(71, 85), *range(86, 91))]
    assert order[28:] == rest, 'then the rest, in the order the current set reader gives'
    result, row = stage(Store(earlier=offered), questions(*range(101, 131)))
    receipt = result['regression_cases']
    held = {digest(item) for item in row['payload']['cases']}
    assert len(row['payload']['cases']) == 100 and receipt['kept_from_earlier_sets'] == 70 and receipt['left_out'] == 20
    assert receipt['left_out_ids'] == rest[-20:], 'which ids were left out, last kept-priority last'
    assert held >= failed | cited and not held & set(receipt['left_out_ids'])
    assert 'left_out_ids' in receipt['note'], 'and the note says what to do with them'
    assert 'transition_quality_case' in receipt['note'] and "client's card" in receipt['note'], 'and which tool retires a stale one'
    assert [item['input'] for item in row['payload']['cases']][:30] == [f'Question {n}' for n in range(101, 131)], 'the new cases first'


@pytest.mark.postgres
def test_the_failed_cases_are_those_of_the_newest_completed_report_only(state_db):
    from agentogami.hosts.quality_carry import failed_cases

    async def scenario(engine):
        pins = Pins()
        _, _, _ = await evaluate(engine, pins, V1, {1: 'failed'})                    # an older report: Q1 failed
        rig, job, newest = await evaluate(engine, pins, V2, {2: 'failed', 3: 'indeterminate'})
        async with engine.begin() as conn:
            found = await failed_cases(conn, rig.scope)
            nobody = await failed_cases(conn, rig.scope.model_copy(update={'workspace_id': 'ws_other'}))
        ids = {case['name']: case['id'] for case in newest.report['cases']}
        assert found == {ids['Q2 hard']}, 'the newest report, failed only (an undecided case is not a failure)'
        assert nobody == set()
    state_db.run(scenario)


@pytest.mark.postgres
def test_round_17_an_incomplete_newest_report_still_gives_its_failed_cases(state_db):
    """G3 run 3: the newest self-test stopped with one case unrun (phase `incomplete`) and 10 of its 24 cases failed; `failed_cases`
    read `completed` reports only, so the rebuild carried the failures of the report before it (3 cases) and dropped the rest."""
    from agentogami.hosts.quality_carry import failed_cases

    async def scenario(engine):
        pins = Pins()
        _, _, _ = await evaluate(engine, pins, V1, {1: 'failed'})                    # an older, completed report: Q1 failed
        rig, job, newest = await evaluate(engine, pins, V2, {2: 'failed'}, ran=len(pins.scheduled) - 1, reason='cap_reached')
        assert newest.phase == 'incomplete'
        async with engine.begin() as conn:
            found = await failed_cases(conn, rig.scope)
        ids = {case['name']: case['id'] for case in newest.report['cases']}
        assert found == {ids['Q2 hard']}, 'the newest report decides, complete or not: its failure, not the older report\'s'
    state_db.run(scenario)


@pytest.mark.postgres
def test_round_17_a_case_the_newest_incomplete_report_never_ran_keeps_the_result_of_the_report_before(state_db):
    """Review of round 17: eval 1 completed with Q1 and the safety case S failed; eval 2 was capped after 2 cases, so Q1 and S were never run
    in it. Reading only the newest report dropped both from the carry; each now keeps its result from eval 1, while a case eval 2 ran
    (and passed) is no longer a failure."""
    from agentogami.hosts.quality_carry import failed_cases

    async def scenario(engine):
        pins = Pins()
        rig1, _, first = await evaluate(engine, pins, V1, {1: 'failed', 3: 'failed'})
        ids1 = {case['name']: case['id'] for case in first.report['cases']}
        failing = {case_id for case_id, case in zip(ids1.values(), first.report['cases']) if case['result'] == 'failed'}
        assert len(failing) == 2
        rig, job, newest = await evaluate(engine, pins, V2, {0: 'failed'}, ran=2, reason='cap_reached')
        assert newest.phase == 'incomplete'
        ran = {case['id'] for case in newest.report['cases'] if not case['incomplete']}
        unrun_failures = {case_id for case_id in failing if case_id not in ran}
        assert unrun_failures, 'the scenario must leave a failed case of eval 1 unrun in eval 2'
        async with engine.begin() as conn:
            found = await failed_cases(conn, rig.scope)
        newest_failed = {case['id'] for case in newest.report['cases'] if case['result'] == 'failed' and not case['incomplete']}
        assert found == newest_failed | unrun_failures
        assert not any(case_id in found for case_id in ran if case_id not in newest_failed), 'a case the newest ran and passed is not a failure'
    state_db.run(scenario)


def test_the_card_cap_counts_the_set_after_the_whole_carry():
    """The card's self-test cap is sized for the first self-test of the rebuild: the brain's cases (taken to be as many as the last set's),
    every case carried from it (C2: not only the failed and cited), the pack, and never more than the 100 own cases a set holds. A cap
    sized for fewer cases refuses the rebuild's first self-test for a shortfall and costs an extra card."""
    from agentogami.hosts.buildspec_destination import SELF_TEST_CAP_DEFAULT
    from agentogami.hosts.self_test_estimate import CASE_RUN_COST_HEAVY, cap_for_cases, first_self_test_cases
    assert first_self_test_cases(own=24, safety=9, carried=24) == 24 + 24 + 9
    assert first_self_test_cases(own=80, safety=9, carried=80) == 100 + 9, 'a set holds at most 100 own cases'
    assert first_self_test_cases(own=24, safety=9, carried=0) == 24 + 9, 'nothing carried: the last set\'s size, as before'
    cap = cap_for_cases(SELF_TEST_CAP_DEFAULT, first_self_test_cases(own=24, safety=9, carried=24))['amount']
    assert cap >= 2 * (24 + 7 + 9) * CASE_RUN_COST_HEAVY, 'it covers the 24 carried and 7 new cases (and the pack) the headline rebuild schedules'
    assert cap > cap_for_cases(SELF_TEST_CAP_DEFAULT, 24 + 9)['amount'], 'and is bigger than the cap for the last set alone'

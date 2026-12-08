"""P86 (golden G3 run 1: 26 cases over a 250 KB library, three self-tests ended with 7 cases that have no result).

The evaluator gives every case run an even share of the self-test cap for two runs of each case (`cap // (2 x cases)`). At the
default USD 8.00 and 26 cases that is USD 0.0192; sixteen case runs stopped there with `LimitReached: budget` though the whole
cap was not spent. `hosts/self_test_estimate.py` sizes the card's default cap for the test set and refuses, by name and with the
numbers, a self-test the cap can only leave incomplete. The cap stays the build card's: a cap that rose is a new card.
"""
import json
import os
import re
from pathlib import Path

import pytest

from agentogami.hosts import self_test_estimate as estimate
from agentogami.hosts.self_test_estimate import (CASE_RUN_COST_HEAVY, CASE_RUN_COST_LIGHT, cap_for_cases, case_share,
                                               latest_set_cases, shortfall)
from tests.kernel.state.conftest import state_db  # noqa: F401

DEFAULT = {'amount': 8_000_000, 'currency': 'USD'}   # USD 1 x 8, spend counting at list


def test_the_evaluators_share_is_the_cap_over_two_runs_of_each_case():
    assert case_share(1_000_000, 26) == 19_230 and case_share(1_000_000, 17) == 29_411
    assert case_share(1_000_000, 0) == 500_000, 'no cases: one is assumed, as the evaluator did'
    assert case_share(1, 100) == 1


def test_the_default_cap_grows_with_the_test_set_and_never_below_the_default():
    assert cap_for_cases(DEFAULT, None) == DEFAULT and cap_for_cases(DEFAULT, 0) == DEFAULT, 'no set yet: the default'
    # W2: 2.6 runs a case (two of each, and two confirmation trials for 30% of the cases), each at the heavy figure plus the judge's
    assert cap_for_cases(DEFAULT, 17)['amount'] == 18_210_000      # 8 x 2.6 x 17 x (30,371 + 21,120), up to the next cent
    assert cap_for_cases(DEFAULT, 26)['amount'] == 27_850_000      # G3: 3,480,791 up to the next cent
    assert cap_for_cases(DEFAULT, 5)['amount'] == 8_000_000       # a small set keeps USD 8.00
    assert cap_for_cases(DEFAULT, 26) == {'amount': 27_850_000, 'currency': 'USD'}
    assert cap_for_cases({'amount': 1_000_000, 'currency': 'EUR'}, 26) == {'amount': 1_000_000, 'currency': 'EUR'}, (
        'the figures are USD: another currency keeps its default')
    # every case run of the sized cap gets at least the heavy figure
    for cases in (17, 26, 50, 107):
        assert case_share(cap_for_cases(DEFAULT, cases)['amount'], cases) >= CASE_RUN_COST_HEAVY


def test_only_a_cap_below_the_cheapest_measured_case_run_is_refused_and_the_text_gives_the_numbers_and_the_way():
    # the typical 17-case set (11 written + 6 safety) at USD 8.00 starts: both recorded runs finished it
    assert shortfall(8_000_000, 17, 'USD', DEFAULT) is None and shortfall(8_000_000, 22, 'USD', DEFAULT) is None
    text = shortfall(8_000_000, 26, 'USD', DEFAULT)      # the G3 self-test
    assert text and text.startswith('evaluation: this self-test of 26 cases could only end with cases that have no result')
    for part in ('cap is USD 8.00', 'each case run USD 0.1538', 'cheapest case run measured cost USD 0.1778',
                 'the dearest USD 0.2430', 'call brain.build_agent again', 'shows a cap of USD 27.85 for these 26 cases',
                 'the client approves', 'eval_run again', 'offer a test set of at most 22 cases'):
        assert part in text, part
    assert 'deployment' not in text, 'a deployment that names no cap is not blamed (round-13 review, 7)'
    assert shortfall(27_850_000, 26, 'USD', DEFAULT) is None, 'the sized cap is not refused'
    assert shortfall(8_000_000, 26, 'EUR', DEFAULT) is None and shortfall(8_000_000, 0, 'USD', DEFAULT) is None
    # the share only shrinks as the cap is spent, so what is left decides a rerun: USD 0.08 of 1.00 for 26 cases
    assert shortfall(80_000, 17, 'USD', DEFAULT) is not None


def test_the_refusal_blames_the_deployment_only_when_the_deployment_names_a_cap():
    """Round-13 review (7): the text read the card's own cap as the deployment's whenever the new card still showed it. The caller
    passes the cap the deployment file names (`deploy.budget.self_test_cap`); with one, no new card raises it and the text says so,
    with how many cases fit; without one, the card's cap is the card's and the way forward is the new card."""
    named = {'amount': 8_000_000, 'currency': 'USD'}
    text = shortfall(8_000_000, 26, 'USD', DEFAULT, named=named)
    assert text and text.startswith('evaluation: this self-test of 26 cases could only end with cases that have no result')
    assert 'The deployment names this cap itself (budget.self_test_cap), so no new build card raises it' in text
    assert 'at most 22 cases' in text and 'call brain.build_agent again' not in text and 'shows a cap of' not in text
    assert shortfall(8_000_000, 26, 'USD', DEFAULT, named=None) != text
    assert shortfall(8_000_000, 17, 'USD', DEFAULT, named=named) is None, 'a set that fits is not refused whoever names the cap'
    assert shortfall(2_400_000, 17, 'USD', DEFAULT, named=named).endswith('a test set of at most 6 cases.')


def test_the_evaluation_host_carries_the_cap_the_deployment_names_and_wiring_reads_it_from_the_deploy_file():
    """The host's `named_self_test_cap` is what `eval_run`'s refusal passes to `shortfall`; `wiring` sets it from
    `deploy.budget.self_test_cap` (None when the deployment names none)."""
    import inspect
    from agentogami.hosts import wiring
    from agentogami.hosts.quality_evaluation import QualityEvaluation
    host = QualityEvaluation(units=None, fence=None, recovered_fence=None, authority=None, products=None, clock=None, snapshot=None)
    assert host.named_self_test_cap is None
    named = QualityEvaluation(units=None, fence=None, recovered_fence=None, authority=None, products=None, clock=None,
                              snapshot=None, named_self_test_cap={'amount': 5, 'currency': 'USD'})
    assert named.named_self_test_cap == {'amount': 5, 'currency': 'USD'}
    source = inspect.getsource(wiring)
    assert "getattr(getattr(deploy, 'budget', None), 'self_test_cap', None)" in source and "named_self_test_cap=" in source


def test_a_case_with_a_share_between_the_two_figures_is_not_refused():
    """Between the cheapest and the dearest measured case run nothing is refused: a light agent finishes there."""
    for cases in range(1, 107):
        share = case_share(8_000_000, cases)
        assert (shortfall(8_000_000, cases, 'USD', DEFAULT) is None) == (share >= CASE_RUN_COST_LIGHT), cases


def _recorded_case_run_costs(log):
    """The built agent's own case runs of a recorded app log ('main' role runs of `eval_*` sessions), settled micro-USD each:
    {run: sum of its attempts}, the completed ones."""
    spent, role, ended = {}, {}, {}
    for line in Path(log).read_text(errors='replace').splitlines():
        found = re.search(r'model call settled: run=(\S+) attempt=\S+ role=(\S+)', line)
        if found:
            role.setdefault(found.group(1), set()).add(found.group(2))
        if 'agentogami.events: {' not in line:
            continue
        try:
            event = json.loads(line.split('agentogami.events: ', 1)[1])
        except ValueError:
            continue
        if not str(event.get('session_id', '')).startswith('eval_'):
            continue
        if event['type'] == 'attempt.settled':
            spent[event['run_id']] = spent.get(event['run_id'], 0) + (event['payload'].get('actual') or 0)
        if event['type'] == 'run.completed':
            ended[event['run_id']] = True
    return [cost for run, cost in spent.items() if ended.get(run) and role.get(run) == {'main'}]


GOLDEN = Path(os.environ.get('E2E_GOLDEN_ROOT', Path.home() / 'agentogami-temp' / 'e2e-golden'))


@pytest.mark.skipif(not (GOLDEN / '05-harness/run-1/app-log.txt').is_file() or not (GOLDEN / '03-shop/run-2/app-log.txt').is_file(),
                    reason='the golden e2e logs are not on this machine')
def test_the_two_measured_figures_are_what_the_recorded_runs_show():
    """OBSERVED (REFERENCE-PARAMETERS): the dearest case run of golden G3 run 1 that finished (30,371 micro-USD) and of golden
    shop G6 run 2 (22,224). The figures are the evidence's, not a choice."""
    heavy = max(_recorded_case_run_costs(GOLDEN / '05-harness/run-1/app-log.txt'))
    light = max(_recorded_case_run_costs(GOLDEN / '03-shop/run-2/app-log.txt'))
    assert (heavy * 8, light * 8) == (CASE_RUN_COST_HEAVY, CASE_RUN_COST_LIGHT), 'measured at gateway rates, x8 at list'


def test_a_planted_smaller_heavy_figure_does_not_size_the_g3_cap(monkeypatch):
    """Plant: the figure is what sizes the cap; a smaller one would leave the G3 case runs the same starved share."""
    monkeypatch.setattr(estimate, 'CASE_RUN_COST_HEAVY', 10_000)
    monkeypatch.setattr(estimate, 'JUDGE_RUN_COST', 0)    # the judge's part is its own test; this one is about the heavy case run
    assert case_share(estimate.cap_for_cases(DEFAULT, 26)['amount'], 26) < CASE_RUN_COST_LIGHT


@pytest.mark.postgres
def test_the_latest_approved_set_is_counted_with_its_applicable_safety_cases(state_db):
    from sqlalchemy import insert
    from agentogami.capabilities.quality.safety import safety_pack
    from agentogami.capabilities.quality.tables import workspaces
    from tests.hosts.current_set_fixture import add_current_set
    from tests.hosts.test_quality_coverage import case

    async def scenario(engine):
        wid = 'ws_count'
        async with engine.begin() as conn:
            await conn.execute(insert(workspaces).values(client_id='c1', tenant_id='t1', workspace_id=wid,
                owner_subject_id='u1', revision=0, state='active'))
            assert await latest_set_cases(conn, 'c1', 't1', wid) is None, 'no set yet: the default cap'
            await add_current_set(conn, wid, [case('a'), case('b')], minutes=1, tag='1')
            # At the deployment default only the pack's harmless classes are sent, so the cap is sized for them
            from agentogami.capabilities.quality.safety import SENT
            assert await latest_set_cases(conn, 'c1', 't1', wid) == 2 + len(SENT)
            await add_current_set(conn, wid, [case(name) for name in 'abcde'], minutes=2, tag='2')   # approved later
            assert await latest_set_cases(conn, 'c1', 't1', wid) == 5 + len(SENT), 'the latest set counts'
            import os
            os.environ['AGENTOGAMI_PLATFORM_ATTACK_CHECKS'] = 'on'   # a deployment that sends the whole pack sizes for it
            try:
                assert await latest_set_cases(conn, 'c1', 't1', wid) == 5 + len(safety_pack())
            finally:
                del os.environ['AGENTOGAMI_PLATFORM_ATTACK_CHECKS']
            assert await latest_set_cases(conn, 'c1', 't1', 'ws_other') is None
            assert await latest_set_cases(conn, 'c1', 'other-tenant', wid) is None
    state_db.run(scenario)


def test_w2_the_card_cap_is_sized_for_the_confirmation_trials_of_a_share_of_the_cases():
    """W2: a case the judge failed is run up to twice more (2 of 3), so the card's default cap counts, besides the two runs of
    every case, two confirmation trials for the share of the cases expected to need them (`CONFIRMATION_SHARE_PERCENT`, NET-NEW:
    30, golden reference run 8's worst evaluation had 8 of 29 cases failed by the judge). A case run's share stays the cap over two runs
    of each case, so a cap a deployment names is refused exactly as before; what the card adds is room, and what the room cannot
    hold is skipped (`not confirmed: self-test budget`). Plant: leave the confirmations out of the sizing (17 cases: USD 1.04)."""
    assert estimate.CONFIRMATION_SHARE_PERCENT == 30
    assert estimate.expected_runs(17) == 45 and estimate.expected_runs(26) == 68 and estimate.expected_runs(0) == 3
    assert cap_for_cases(DEFAULT, 17)['amount'] == 18_210_000      # 8 x 17 x 2.6 x (30,371 + 21,120), up to the next cent
    assert cap_for_cases(DEFAULT, 26)['amount'] == 27_850_000      # 26 x 2.6 x (30,371 + 21,120)
    assert case_share(8_000_000, 17) == 235_294, 'the share of a case run is unchanged: a named cap is refused as before'
    assert shortfall(8_000_000, 22, 'USD', DEFAULT) is None


def test_w2_the_card_cap_counts_the_judge_run_of_every_case_run_it_is_sized_for():
    """W2 review MINOR (d). Every trial is judged, so the card's cap is sized for a case run and a judge run, 2.6 times a case. The
    judge's figure is DERIVED from two OBSERVED rows of REFERENCE-PARAMETERS "Self-test cap", never chosen: G3 run 1 cost USD 0.033
    a scheduled case and the judge was 64% of it, so 0.64 x 33,000 = 21,120 micro-USD. Plant: size the cap for the case run alone
    (17 cases: USD 1.35, 26: USD 2.06), or take the judge's figure from anywhere else."""
    assert estimate.JUDGE_RUN_COST == 168_960 == 33_000 * 64 // 100 * estimate.LIST_FACTOR
    assert cap_for_cases(DEFAULT, 17)['amount'] > 1_350_000 and cap_for_cases(DEFAULT, 26)['amount'] > 2_060_000
    for cases in (17, 26, 50):    # 2.6 runs a case, each a heavy case run and a judge run
        assert cap_for_cases(DEFAULT, cases)['amount'] >= cases * 2.6 * 8 * (30_371 + 21_120)


def test_g3_run_5_the_card_for_the_same_agent_shows_the_cap_the_refusal_named_and_c2_sizes_only_a_changed_agent():
    """Golden G3 run 5: 21 written cases and 6 safety cases (27 scheduled) under USD 8.00. The refusal named USD 3.62 for these 27
    cases; the card for the same design (only the cap changed) showed USD 6.43, sized by C2 for 21 new + 21 carried + 6 safety = 48.
    A card for the same agent keeps the published set, so it is sized for those 27; C2's estimate stays for a card that changes it."""
    from agentogami.hosts.self_test_estimate import rebuild_cases
    assert rebuild_cases(own=21, safety=6, carried=21, same_agent=True) == 27
    assert rebuild_cases(own=21, safety=6, carried=21, same_agent=False) == 48
    assert cap_for_cases(DEFAULT, 27)['amount'] == 28_920_000 and 'a cap of USD 28.92 for these 27 cases' in shortfall(8_000_000, 27, 'USD', DEFAULT)
    assert cap_for_cases(DEFAULT, 48)['amount'] == 51_410_000


def test_d651_the_weekly_cap_offered_is_one_evaluation_of_the_approved_set_never_more_than_the_card():
    """(live ra1-uc22: the button offered the card's USD 37.74, raised for fixing, to a client who asked for "a few cents a
    batch"): the weekly cap is the sizing of ONE self-test of the approved set (`cap_for_cases` without the card's USD 8.00 floor),
    at most the card's cap; no approved set is nothing to size; another currency keeps the card's cap (the figures are USD)."""
    card = {'amount': 37_740_000, 'currency': 'USD'}
    # 8 own cases and 2 safety cases, 2 rule cases (the safety ones): 8 x 2.6 + 2 x 6 runs = 32.8 x 8 x (30,371 + 21,120)
    assert estimate.weekly_cap(card, (8, 2, 2)) == {'amount': 13_520_000, 'currency': 'USD'}
    assert estimate.weekly_cap({'amount': 8_000_000, 'currency': 'USD'}, (8, 2, 2)) == {'amount': 8_000_000, 'currency': 'USD'}
    assert estimate.weekly_cap(card, None) is None, 'no approved set: nothing to size, nothing offered'
    assert estimate.weekly_cap({'amount': 5_000_000, 'currency': 'EUR'}, (8, 2, 2)) == {'amount': 5_000_000, 'currency': 'EUR'}


def test_d653_the_default_cap_runs_the_first_set_the_platform_stages_and_still_refuses_a_set_beyond_it():
    """The first build card is made before any set exists, so it carried the USD 8.00 default, and the
    brain's own first set (19 cases, 5 of them rule cases: 29 case runs) needed USD 10.31 at the refusal's floor: the client was
    asked mid-flow to raise the cap. The default now covers the first set the platform itself produces (the brain's usual own
    cases, 's up to 4 client-request cases and the safety cases, with 's rule cases)."""
    from agentogami.hosts.buildspec_destination import SELF_TEST_CAP_DEFAULT
    cap = SELF_TEST_CAP_DEFAULT['amount']
    assert SELF_TEST_CAP_DEFAULT['currency'] == 'USD'
    assert shortfall(cap, 19, 'USD', SELF_TEST_CAP_DEFAULT, repeated=5) is None, 'the live first set starts'
    assert shortfall(cap, 20, 'USD', SELF_TEST_CAP_DEFAULT, repeated=6) is None
    # the card's own sizing of that ordinary first set fits the default; the first set may hold 8 client-request cases (the
    # writer's first request may fill the workspace's room), 24 cases with 6 rule cases (USD 29.83 with 4 of them before)
    assert cap == 34_110_000
    assert case_share(cap, 20, 6) >= CASE_RUN_COST_HEAVY, 'every case run of it gets at least the heavy figure'
    # still a cap, never unbounded: a set well beyond it is refused by name, with the way forward
    assert shortfall(cap, 60, 'USD', SELF_TEST_CAP_DEFAULT, repeated=30) is not None


def test_d654_the_usual_cost_is_the_observed_case_run_figure_for_the_observed_models_only():
    """Beside the cap, what such a self-test usually costs: case runs x USD 0.045 (observed), up to two significant digits,
    never below a cent; only for the agent and judge models it was observed on, by exact name; never at or above the cap."""
    cap = {'amount': 29_830_000, 'currency': 'USD'}
    sonnet, haiku = 'anthropic:claude-sonnet-4-6', {'provider': 'anthropic', 'model': 'claude-haiku-5-5'}
    # 20 cases, 6 rule cases: 32 case runs x 45,000 = 1,440,000, read as USD 1.5
    assert estimate.usual_cost(20, 6, agent_model=sonnet, judge_model=haiku, cap=cap) == {'amount': 1_500_000, 'currency': 'USD'}
    assert estimate.usual_cost(1, 0, agent_model=sonnet, judge_model=haiku, cap=cap) == {'amount': 50_000, 'currency': 'USD'}
    assert estimate.usual_cost(20, 6, agent_model='anthropic:claude-opus-4-6', judge_model=haiku, cap=cap) is None
    assert estimate.usual_cost(20, 6, agent_model=sonnet, judge_model={'model': 'gpt-5.4'}, cap=cap) is None
    assert estimate.usual_cost(20, 6, agent_model=sonnet, judge_model=haiku, cap={'amount': 1_000_000, 'currency': 'USD'}) is None
    assert estimate.usual_cost(20, 6, agent_model=sonnet, judge_model=haiku, cap={'amount': 9_000_000, 'currency': 'EUR'}) is None


def test_d654_the_build_card_shows_the_usual_cost_beside_its_cap_only_when_the_host_knows_it():
    """The card's testing line (`build_card`) carries `self_test_usual` from the manifest the approval binds, in the cap's own form;
    a manifest without it reads as before. `_self_test_usual` sizes it for the set the cap is sized for (no set: the first set the
    platform stages) and says nothing for a model the figure was not observed on."""
    from types import SimpleNamespace
    from agentogami.hosts import quality_judge
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination, build_card
    cap = {'amount': 29_830_000, 'currency': 'USD'}
    manifest = {'self_test_cap': cap, 'spec': {'models': {'main': {'model': 'anthropic:claude-sonnet-4-6'}}}}
    stub = SimpleNamespace(_published_cases=lambda ref: None, client=SimpleNamespace(deploy=None, spec=None))
    real = quality_judge.deployment_judge
    quality_judge.deployment_judge = lambda deploy, spec: {'provider': 'anthropic', 'model': 'claude-haiku-5-5'}
    try:
        usual = _KernelBuildDestination._self_test_usual(stub, None, manifest)
        other = _KernelBuildDestination._self_test_usual(stub, None, {**manifest, 'spec': {'models': {'main': {'model': 'p:m'}}}})
    finally:
        quality_judge.deployment_judge = real
    # The first set is 24 cases (8 from the client's words), 6 rule cases: 36 runs (USD 1.50 with 20 cases before)
    assert usual == {'self_test_usual': {'amount': 1_700_000, 'currency': 'USD'}}, usual
    assert other == {}
    card = build_card({**manifest, **usual})
    assert card['self_test_usual'] == {'amount': 1_700_000, 'currency': 'USD', 'display': 'USD 1.70'}
    assert 'self_test_usual' not in build_card(manifest)

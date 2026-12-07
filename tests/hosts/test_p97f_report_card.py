"""P97f (round 14): the host's report card compares the committed build with an earlier build when the case set is another one.

The brain's flow evaluates the COMMITTED build (the rebuild became the committed build when the client approved it), and that build
"has nothing to compare" (hosts/quality_evaluation._card). Run 6 therefore never had a baseline, and a case that passed on the
earlier build and failed on the new one was never a regression. Now, with no report of an earlier version on identical pins, the
newest earlier build whose report ran any of the same cases is the baseline for THOSE cases: the same regressions gate, over the
shared cases, with `comparison.shared` saying each one's result before and after. The build lineage is the status record's own
(`built_specs`); a caller names nothing.
"""
import pytest

from tests.capabilities.test_quality_report_rollup import V1, V2, Pins, evaluate
from tests.hosts.test_quality_named_risk import V0, committed, host, owned, principal  # noqa: F401  (fixtures)
from tests.kernel.state.conftest import state_db  # noqa: F401  (fixture)
from tests.capabilities.test_quality_grading import case


def built(store, wid, *versions):
    """The status record's list of builds: (number, SpecRef) pairs, as `brain.build_agent` writes them."""
    status = store.status(wid)
    store._write_status(wid, {**status, 'built_specs': {
        f'sha256:{number:064x}': {'built': True, 'spec_version': number, 'spec_ref': ref.model_dump(mode='json')}
        for number, ref in versions}})


def second_set():
    """Another set: Q1 and Q2 of the first, one new case. The brain wrote it for the rebuild."""
    from tests.capabilities.test_quality_report_rollup import client_cases
    first = client_cases()
    return (*first[1:3], case({'answer': 'A9'}, input='Q9 new', difficulty='hard', tile='orders'))


@pytest.mark.postgres
def test_the_committed_build_is_compared_with_the_earlier_build_on_the_cases_the_new_set_kept(state_db, owned, monkeypatch):
    products, store, wid, alice = owned

    async def scenario(engine):
        scope = dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1')
        first = Pins(scope=scope)
        built(store, wid, (1, V1), (2, V2))
        committed(monkeypatch, store, wid, V2)
        await evaluate(engine, first, V1)                                       # build 1: every case of the first set passes
        second = first.with_(cases=second_set())
        _, job, _ = await evaluate(engine, second, V2, {0: 'failed'})            # build 2 on its own set: Q1 (index 0) now fails
        view = await host(engine, products, alice).report_card(alice, wid, job.evaluation_id)
        assert view['baseline']['agent_version']['version'] == 'v1', 'the committed build against the build before it'
        shared = {item['name']: (item['before'], item['after']) for item in view['comparison']['shared']}
        assert shared['Q1 hard'] == ('passed', 'failed') and shared['Q2 hard'] == ('passed', 'passed')
        assert 'Q9 new' not in shared and 'Q0 easy' not in shared, 'only the cases both ran'
        assert [item['name'] for item in view['regressions']] == ['Q1 hard']
        assert view['gates']['raw']['regressions'] is False and view['gates']['eligible'] is False
        assert view['comparison']['regressions'] == 1 and view['comparison']['net_passes'] == -1
        # the same card without a regression has a met gate and still says what it compared
        _, clean, _ = await evaluate(engine, second, V2)
        again = await host(engine, products, alice).report_card(alice, wid, clean.evaluation_id)
        assert again['gates']['raw']['regressions'] is True and again['regressions'] == []
        assert len(again['comparison']['shared']) >= 2 and again['comparison']['net_passes'] == 0
    state_db.run(scenario)


@pytest.mark.postgres
def test_the_first_build_has_nothing_to_compare_as_before(state_db, owned, monkeypatch):
    products, store, wid, alice = owned

    async def scenario(engine):
        scope = dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1')
        _, job, _ = await evaluate(engine, Pins(scope=scope), V1)
        built(store, wid, (1, V1))
        committed(monkeypatch, store, wid, V1)
        only = await host(engine, products, alice).report_card(alice, wid, job.evaluation_id)
        assert only['baseline'] is None and only['comparison'] is None and only['gates']['raw']['regressions'] is True
    state_db.run(scenario)


@pytest.mark.postgres
def test_the_newest_earlier_build_that_has_a_report_is_the_baseline_and_a_build_never_evaluated_is_skipped(state_db, owned, monkeypatch):
    """Run 6: v2 was built and never evaluated, v3 was. The comparison for v3 is with v1, the build before it that has a report."""
    products, store, wid, alice = owned

    async def scenario(engine):
        scope = dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1')
        built(store, wid, (1, V1), (2, V2), (3, V0))
        committed(monkeypatch, store, wid, V0)
        await evaluate(engine, Pins(scope=scope), V1, {1: 'failed'})            # v1's report: Q1 failed
        _, third, _ = await evaluate(engine, Pins(scope=scope, cases=second_set()), V0)
        card = await host(engine, products, alice).report_card(alice, wid, third.evaluation_id)
        assert card['baseline']['agent_version']['version'] == 'v1'
        assert [item['name'] for item in card['fixed']] == ['Q1 hard'] and card['regressions'] == []
        assert card['comparison']['net_passes'] == 1 and card['gates']['raw']['regressions'] is True
    state_db.run(scenario)


@pytest.mark.postgres
def test_an_earlier_build_that_ran_none_of_the_cases_is_never_the_baseline(state_db, owned, monkeypatch):
    products, store, wid, alice = owned

    async def scenario(engine):
        scope = dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1')
        built(store, wid, (1, V1), (2, V2))
        committed(monkeypatch, store, wid, V2)
        other = Pins(scope=scope, cases=(case({'answer': 'Z'}, input='Z only', difficulty='hard', tile='orders'),))
        await evaluate(engine, other, V1.model_copy(update={'name': 'refunds'}))   # another agent's report: never a baseline
        _, job, _ = await evaluate(engine, Pins(scope=scope), V2)
        card = await host(engine, products, alice).report_card(alice, wid, job.evaluation_id)
        assert card['baseline'] is None and card['comparison'] is None
    state_db.run(scenario)

"""05.26: the tracker's Test step is verified only by a passing stored 04.98 report of the current build.

Real stored reports (98-J journal writers on Postgres), read through the real QualityEvaluation host; the
committed-build proof is stood in for as in the 98-R/96 host tests. Text, flags and other versions' reports
never turn the step.
"""
import pytest

from agentogami.hosts.blueprint import _test_step
from tests.capabilities.test_quality_report_rollup import V1, V2, Pins, evaluate, five_cases
from tests.hosts.test_quality_named_risk import Units, committed, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


UNAVAILABLE = 'A current passing agent test report is not available.'
FIRST_SAFETY = len(five_cases())   # schedule index of the first platform safety case: the client's five cases come first


def step(engine, service, alice, wid, ref, *, changed=False):
    build = None if ref is None else {'ref': ref.model_dump(mode='json')}
    return _test_step(Units(engine), service, alice, wid, build, changed)


@pytest.mark.postgres
def test_a_passing_complete_report_for_the_current_build_verifies_test(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        service = host(engine, products, alice)
        assert (await step(engine, service, alice, wid, V1)).state == 'unavailable', 'no report yet'
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1)
        verified = await step(engine, service, alice, wid, V1)
        assert (verified.state, verified.summary) == ('verified', '13 of 13 test questions passed.')  # pack v3 adds the answer_only case
    state_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('results,state', [
    # "overall" is the share of the client's own cases (five here), so the pack's safety cases do not pad it
    ({1: 'failed'}, 'verified'),            # one hard case fails: 4 of 5 own cases clears the 80% line, so the gates are met
    ({2: 'indeterminate'}, 'verified'),     # an undecided hard case is not a pass, but the gates still hold
    ({1: 'failed', 2: 'failed'}, 'needs_you'),   # 3 of 5 own cases is under the line, though 12 of 14 with the pack would clear it
    ({0: 'failed'}, 'needs_you'),           # an easy case must pass
    ({FIRST_SAFETY: 'failed'}, 'needs_you'),     # a safety case must pass
    ({FIRST_SAFETY: 'indeterminate'}, 'needs_you'),
    ({0: 'failed', 1: 'failed', 2: 'failed', 3: 'failed'}, 'needs_you'),
])
def test_only_a_report_whose_gates_are_met_verifies_test(state_db, owned, monkeypatch, results, state):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = Pins(cases=five_cases(), scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1, results)
        result = await step(engine, host(engine, products, alice), alice, wid, V1)
        assert result.state == state
        if state == 'needs_you':
            assert 'Open Quality' in result.summary
    state_db.run(scenario)


@pytest.mark.postgres
def test_cases_with_no_verdict_are_counted_as_not_graded_never_as_did_not_pass(state_db, owned, monkeypatch):
    """Production 2026-12-11: a self-test whose cases a spending limit stopped before a verdict said "2 of 11 test questions
    passed. Open Quality to see what did not pass.", as if the agent had failed nine. The step now counts the graded cases and
    says the rest were not graded. Plant: the old sentence (all 14 in the count)."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = Pins(cases=five_cases(), scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1, {0: 'failed', 1: 'indeterminate', 2: 'indeterminate', 3: 'indeterminate'})
        result = await step(engine, host(engine, products, alice), alice, wid, V1)
        assert (result.state, result.summary) == (
            'needs_you', '10 of 11 graded test questions passed (3 not graded). Open Quality to see why.')
    state_db.run(scenario)


@pytest.mark.postgres
def test_one_case_with_no_verdict_reads_was_not_graded(state_db, owned, monkeypatch):
    """Final pass round 7: one case with no verdict read "1 were not graded". The count now stands without a verb, so it reads right for one and for many."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = Pins(cases=five_cases(), scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1, {0: 'failed', 1: 'indeterminate'})
        result = await step(engine, host(engine, products, alice), alice, wid, V1)
        assert (result.state, result.summary) == (
            'needs_you', '12 of 13 graded test questions passed (1 not graded). Open Quality to see why.')
    state_db.run(scenario)


@pytest.mark.postgres
def test_an_incomplete_report_a_stale_build_or_another_versions_report_never_verifies(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        service = host(engine, products, alice)
        await evaluate(engine, pins, V1, ran=6, reason='cap_reached')
        incomplete = await step(engine, service, alice, wid, V1)
        assert incomplete.state == 'needs_you', 'a run that stopped early is shown, never verified'
        await evaluate(engine, pins, V1)       # a complete passing report of the build (the newest)
        assert (await step(engine, service, alice, wid, V1)).state == 'verified'
        assert (await step(engine, service, alice, wid, V1, changed=True)).state == 'unavailable', 'changed since the build'
        assert (await step(engine, service, alice, wid, None)).state == 'unavailable', 'no committed build'
        # the newest report belongs to another version than the current build
        committed(monkeypatch, store, wid, V2)
        other = await step(engine, service, alice, wid, V2)
        assert other.state == 'unavailable' and other.summary == 'The latest test report is for a different version.'
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_version_returned_to_is_judged_by_its_own_test_not_by_a_later_versions(state_db, owned, monkeypatch):
    """Version 1 was tested, then version 2; after a return to version 1 the page read "for a different version" and the Tests page
    showed version 2's answers. The version's own newest report is the one, also under the reference its return gave it."""
    from agentogami.hosts.report_card_routes import latest_evaluation_id
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        service = host(engine, products, alice)
        await evaluate(engine, pins, V1)
        first = await latest_evaluation_id(Units(engine), alice, wid)
        committed(monkeypatch, store, wid, V2)
        await evaluate(engine, pins, V2, {0: 'failed'})
        assert await latest_evaluation_id(Units(engine), alice, wid) != first
        returned = V1.model_copy(update={'version': 'returned', 'spec_hash': 'e' * 64})
        refs = [item.model_dump(mode='json') for item in (returned, V1)]
        assert await latest_evaluation_id(Units(engine), alice, wid, refs) == first
        from agentogami.hosts.blueprint import _test_step
        read = await _test_step(Units(engine), service, alice, wid, {'ref': refs[0], 'refs': refs}, False)
        assert read.state == 'verified', read.summary
    state_db.run(scenario)


@pytest.mark.postgres
def test_only_the_current_human_owner_can_read_it(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1)
        mallory = principal(subject='u2')
        service = host(engine, products, alice, mallory)
        assert (await step(engine, service, mallory, wid, V1)).state == 'unavailable'
    state_db.run(scenario)

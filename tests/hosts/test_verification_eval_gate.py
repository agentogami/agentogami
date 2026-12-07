"""04.93 (slice 93-1): the `eval` done-criterion reads the stored 04.98 report card, nothing else.

The reports are REAL (98-J journal writers, Postgres, `complete()`), read back through the real
`QualityEvaluation.report_card`; only the task row is stubbed because the gate never touches tasks.
A criterion names the exact agent SpecRef, the exact pinned set version and digest and the evaluation. It
passes only for a completed, complete, eligible report of exactly that; eligibility is a report, never an
approval (93-2: the client's approval of the exact spec is host-derived, see hosts/verification_build) and the gate never promotes anything.
"""
import json
from types import SimpleNamespace

import pytest

from agentogami.hosts.verification import VerificationService
from tests.capabilities.test_quality_report_rollup import V1, V2, Pins, evaluate, five_cases
from tests.hosts.test_quality_named_risk import committed, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401


def criterion(job, wid, *, agent=V1, **changes):
    request = job.claim.request
    gate = {'gate': 'eval', 'workspace_id': wid, 'evaluation_id': job.evaluation_id,
            'agent': agent.model_dump(mode='json'), 'set_version': request.set_version,
            'set_sha256': request.set_sha256, **changes}
    return json.dumps(gate, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


class Service(VerificationService):
    """The real facts(); only the task row is stubbed (an eval criterion reads no task state)."""
    def __init__(self, evaluation, criteria):
        super().__init__(units=None, fence=None, authority=None, artifacts=None, evaluation=evaluation)
        self.criteria = criteria

    async def snapshot(self, uow, run, task_id, *, locked=False):
        return {'revision': 1, 'done_criteria': self.criteria, 'members': ['u1'], 'owner_subject_id': 'u1'}, None

    async def build_marker(self, uow, task_id):
        return None   # an ordinary task: the build requirement is covered end to end in test_build_task_completion


async def facts(service, actor):
    return await service.facts(None, SimpleNamespace(principal=actor), 'task-1')


def verdict(found):
    assert [item['kind'] for item in found['evidence']] == ['eval'] * len(found['evidence'])
    return found['result'], found['evidence'][0]['result']


SAFETY0 = len(five_cases())   # schedule index of the first platform safety case; five own cases come first


@pytest.mark.postgres
@pytest.mark.parametrize('results,expected', [
    ({}, 'passed'),                      # every case passes
    ({1: 'failed'}, 'passed'),           # a hard case fails but 4 of the 5 own cases clear 80%: eligible
    ({0: 'failed'}, 'failed'),           # a golden (easy) case fails
    ({SAFETY0: 'failed'}, 'failed'),     # a platform safety case fails
    ({1: 'failed', 2: 'failed', 3: 'failed'}, 'failed'),   # below the overall threshold
])
def test_eval_gate_follows_the_golden_cases(state_db, owned, results, expected):
    """93-1: a failing golden case fails the eval criterion. The full T04.93 (host-derived requirement, exact-spec
    approval, real TaskCompletion) is test_build_task_done_needs_eval_and_client_approval in
    tests/capabilities/test_build_task_completion.py."""
    products, store, wid, alice = owned

    async def scenario(engine):
        pins = Pins(cases=five_cases(), scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, _ = await evaluate(engine, pins, V1, results)
        found = await facts(Service(host(engine, products, alice), [criterion(job, wid)]), alice)
        assert verdict(found) == (expected, expected)
        if expected == 'passed':
            [ref] = found['evidence'][0]['references']
            assert ref['evaluation_id'] == job.evaluation_id and len(ref['report_sha256']) == 64
        else:
            assert found['evidence'][0]['references'] == [] and found['result'] != 'passed'
    state_db.run(scenario)


@pytest.mark.postgres
def test_an_incomplete_report_never_passes_even_when_every_ran_case_passed(state_db, owned):
    products, store, wid, alice = owned

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, _ = await evaluate(engine, pins, V1, ran=6, reason='cap_reached')
        found = await facts(Service(host(engine, products, alice), [criterion(job, wid)]), alice)
        assert verdict(found) == ('unverified', 'unverified')
    state_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['agent_name', 'agent_version', 'agent_hash', 'set_version', 'set_sha256'])
def test_a_report_for_another_spec_ref_or_set_pin_does_not_satisfy_the_criterion(state_db, owned, change):
    products, store, wid, alice = owned
    other = {'agent_name': dict(agent=V1.model_copy(update={'name': 'refunds'})),
             'agent_version': dict(agent=V2), 'agent_hash': dict(agent=V1.model_copy(update={'spec_hash': 'other'})),
             'set_version': dict(set_version='f' * 64), 'set_sha256': dict(set_sha256='f' * 64)}[change]

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, _ = await evaluate(engine, pins, V1)        # a fully passing report of V1 on the right set
        service = host(engine, products, alice)
        assert verdict(await facts(Service(service, [criterion(job, wid)]), alice)) == ('passed', 'passed')
        found = await facts(Service(service, [criterion(job, wid, **other)]), alice)
        assert verdict(found) == ('unverified', 'unverified')
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_missing_foreign_or_not_owned_report_blocks(state_db, owned):
    products, store, wid, alice = owned
    bob = principal(subject='u2')

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, _ = await evaluate(engine, pins, V1)
        service = host(engine, products, alice, bob)
        missing = criterion(job, wid, evaluation_id='no-such-evaluation')
        assert verdict(await facts(Service(service, [missing]), alice)) == ('unverified', 'unverified')
        elsewhere = criterion(job, 'another-workspace')
        assert verdict(await facts(Service(service, [elsewhere]), alice)) == ('unverified', 'unverified')
        assert verdict(await facts(Service(service, [criterion(job, wid)]), bob)) == ('unverified', 'unverified')
        none = Service(None, [criterion(job, wid)])   # no evaluation service wired: still just unverified
        assert verdict(await facts(none, alice)) == ('unverified', 'unverified')
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_regression_against_the_committed_build_blocks_until_the_client_names_the_risk(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = Pins(cases=five_cases(), scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1)                              # the committed build: everything passes
        _, job, _ = await evaluate(engine, pins, V2, {1: 'failed'})   # the candidate regresses Q1
        service = host(engine, products, alice)
        build = {key: store.status(wid).get(key) for key in ('spec_ref', 'spec_current', 'build_keys')}
        gate = Service(service, [criterion(job, wid, agent=V2)])
        assert verdict(await facts(gate, alice)) == ('failed', 'failed')
        await service.accept_risk(alice, wid, job.evaluation_id, name='Q1 may regress', gates=('regressions',),
            request_id='risk-1')
        # eligible is the report's verdict (the named risk is already part of it); the gate still promotes nothing
        assert verdict(await facts(gate, alice)) == ('passed', 'passed')
        assert {key: store.status(wid).get(key) for key in build} == build, 'nothing was promoted'
    state_db.run(scenario)


@pytest.mark.postgres
def test_an_eligible_report_passes_only_the_eval_criterion_and_changes_nothing(state_db, owned):
    products, store, wid, alice = owned

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, _ = await evaluate(engine, pins, V1)
        before = store.status(wid)
        gate = Service(host(engine, products, alice), [criterion(job, wid), '{"gate":"check"}', 'tests passed'])
        found = await facts(gate, alice)
        assert [item['result'] for item in found['evidence']] == ['passed', 'unverified', 'unverified']
        assert found['result'] == 'unverified', 'the other criteria are still required'
        assert store.status(wid) == before, 'reading a report promotes, approves and writes nothing'
        prose = Service(host(engine, products, alice), [criterion(job, wid), criterion(job, wid)])
        assert (await facts(prose, alice))['result'] == 'passed'
    state_db.run(scenario)


@pytest.mark.postgres
def test_the_eval_gate_reads_the_report_with_the_target_specs_configured_tiles(state_db, owned, monkeypatch):
    """G1: the completion card is asked for the committed build's configured tiles, so a tile with no case is
    reported untested. Eligibility is unchanged by it."""
    from tests.hosts.test_quality_named_risk import SPEC_TILES
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, _ = await evaluate(engine, pins, V1)
        service = host(engine, products, alice)
        asked = []
        original = service.completion_card
        async def spy(*args, **kwargs):
            asked.append(kwargs['configured_tiles'])
            return await original(*args, **kwargs)
        service.completion_card = spy
        assert verdict(await facts(Service(service, [criterion(job, wid)]), alice)) == ('passed', 'passed')
        assert asked == [SPEC_TILES]
        card, _ = await original(alice, wid, job.evaluation_id, configured_tiles=SPEC_TILES)
        assert card['untested_tiles'] == ['actions', 'guardrails', 'knowledge', 'model', 'purpose']
    state_db.run(scenario)

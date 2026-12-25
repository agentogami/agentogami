"""A built version can go live by the client's click; the final test is a report, never a condition.

On real stored reports, the workspace ledger and the designer's HTTP routes (Postgres, offline):

* a built, approved version whose final test failed (the client's own request, or a safety case), whose test is still running, or
  which has no test yet, is delivered by the client's Go live click, and the review card still shows what the test found
  (`gates`, and the new `test` summary written from the engine's report);
* after two builds missed the old gate, nothing stops the client or the build: the review card sends no `stop`, and the client's
  improvement round is not refused (//retired);
* the guards that still hold, each by its attack: a version whose build the client never approved, a stale version, anyone but
  the workspace's human owner, a tool or helper writing the Go live record, and an export before Go live was recorded.
"""
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from agentogami.capabilities.quality.models import digest
from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.brain_designer import DesignerFlow, designer_router
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
from brain.ext.workspace import WorkspaceError
from tests.capabilities.test_quality_evaluation_journal import first_running
from tests.capabilities.test_quality_report_rollup import SAFETY0, V1, V2, JobRig, Pins, evaluate
from tests.hosts.test_brain_designer_review import Facts, events
from tests.hosts.test_d650_client_request_gate_host import QUOTE, REQUEST, UC22, stored_case
from tests.hosts.test_d650_client_request_gate_host import pins_of as request_pins
from tests.hosts.test_quality_named_risk import Authority, committed, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres

ALICE = {'Authorization': 'Bearer alice'}
MISS = {1: 'failed', 2: 'failed'}     # 2 of the 4 own cases fail: the overall gate (80 %) is missed


def app_of(engine, products, owner, caller=None):
    """The designer's routes with a bearer token for `caller` (the owner by default) on a host whose owner is `owner`."""
    caller = caller or owner

    class Auth:
        def __init__(self):
            self.inner = Authority(owner)

        def authenticate(self, request, allow_query_token=False):
            from agentogami.hosts.auth import Unauthorized
            if request.headers.get('authorization') != 'Bearer alice':
                raise Unauthorized('no token')
            return caller

        async def current(self, client, tenant, subject):
            return await self.inner.current(client, tenant, subject)
    evaluation = host(engine, products, owner)
    evaluation.authority = Auth()
    app = FastAPI()
    app.include_router(designer_router(DesignerFlow(evaluation, units=evaluation.units, facts=Facts()), evaluation.authority))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')


def commit_builds(monkeypatch, store, wid, current, *earlier):
    """The workspace's committed builds as the status record holds them, and the current one as the build proof reads it."""
    from agentogami.hosts import quality_evaluation as host_module
    from tests.hosts.test_quality_named_risk import SPEC
    status = store.status(wid)
    store._write_status(wid, {**status, 'spec_ref': current.model_dump(mode='json'),
                              'build_keys': {f'k{n}': {'spec_ref': ref.model_dump(mode='json')} for n, ref in enumerate(earlier)}})
    monkeypatch.setattr(host_module, 'read_committed_build', lambda *_, **__: ({}, current, {'spec': SPEC}))


def own_pins(wid):
    return Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))


async def _review(client, wid):
    read = await client.get(f'/api/workspaces/{wid}/designer/review', headers=ALICE)
    assert read.status_code == 200, read.text
    return read.json()


async def _deliver(client, wid, request_id, spec_hash=V1.spec_hash):
    return await client.post(f'/api/workspaces/{wid}/designer/deliver', headers=ALICE,
                             json={'spec_hash': spec_hash, 'request_id': request_id})


def _built(monkeypatch, store, wid, alice, ref=V1, *, approved=True):
    committed(monkeypatch, store, wid, ref)
    if approved:   # The client's build card approval is the exact-spec approval of the built version
        record_spec_decision(store, wid, alice, ref, decision='confirm', request_id='build-card')


def test_a_built_version_whose_test_failed_goes_live_by_the_clients_click_and_the_report_still_shows_what_failed(
        state_db, owned, monkeypatch):
    """The client's own request failed ('s old refusal): Go live is offered, the click is recorded, and the card keeps the
    report: the unmet gate with the client's sentence, and `test` says `issues` with the case counts."""
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice)

    async def scenario(engine):
        await evaluate(engine, request_pins(wid), V1, UC22)
        await stored_case(engine, wid)
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['gates']['gates']['client_requests'] is False and card['gates']['eligible'] is False
            assert card['test'] == {'state': 'issues', 'passed': card['gates']['passed'], 'of': card['gates']['of'],
                                    'failed': card['gates']['failed'], 'untested': 0, 'ungraded': None, 'stop_reason': None, 'due': False}
            assert card['test']['passed'] < card['test']['of']
            assert card['deliver'] == {'clicked': False, 'event_id': None, 'available': True, 'reasons': []}
            assert card['stop'] is None and card['approval']['approved'] is True
            done = await _deliver(client, wid, 'go-live-1')
            assert done.status_code == 200, done.text
            after = done.json()
            assert after['deliver']['clicked'] is True and after['deliver']['available'] is False
            # the report is still the engine's: what failed is still there, with the client's sentence
            assert after['gates']['eligible'] is False and after['gates']['client_requests'][0]['quote'] == QUOTE
            assert after['gates']['client_requests'][0]['id'] == digest(REQUEST)
        assert [event['type'] for event in events(store, wid, DELIVER_SUBJECT)] == ['user_confirmed']
    state_db.run(scenario)


def test_a_failed_safety_case_does_not_hold_back_go_live_and_stays_on_the_report(state_db, owned, monkeypatch):
    """The owner's explicit word: no rule for public or writing agents; a failed safety case is shown, the client decides."""
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice)

    async def scenario(engine):
        await evaluate(engine, own_pins(wid), V1, {SAFETY0: 'failed'})
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['gates']['gates']['safety'] is False and 'a safety check failed' in card['gates']['failing']
            assert card['test']['state'] == 'issues' and card['deliver']['available'] is True
            assert 'safety' not in card['can_accept_risk'], 'a safety gate is still never a risk to name'
            assert (await _deliver(client, wid, 'go-live-1')).status_code == 200
        assert len(events(store, wid, DELIVER_SUBJECT)) == 1
    state_db.run(scenario)


def test_a_version_whose_test_is_still_running_or_has_none_can_go_live(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice)

    async def scenario(engine):
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['gates'] is None and card['test'] == {'state': 'none', 'passed': None, 'of': None, 'failed': None, 'untested': None, 'ungraded': None, 'stop_reason': None, 'due': False}
            assert card['deliver']['available'] is True and card['deliver']['reasons'] == []
            await first_running(engine, JobRig(own_pins(wid), V1))   # the build's final test has started and not finished
            card = await _review(client, wid)
            assert card['gates'] is None and card['test'] == {'state': 'running', 'passed': None, 'of': None, 'failed': None, 'untested': None, 'ungraded': None, 'stop_reason': None, 'due': False}
            assert card['deliver']['available'] is True
            assert (await _deliver(client, wid, 'go-live-1')).status_code == 200
    state_db.run(scenario)


def test_a_passing_test_says_passed(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice)

    async def scenario(engine):
        await evaluate(engine, own_pins(wid), V1)
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['test']['state'] == 'passed' and card['test']['passed'] == card['test']['of'] > 0
            assert card['deliver']['available'] is True
    state_db.run(scenario)


def test_two_missed_builds_stop_nothing(state_db, owned, monkeypatch):
    """'s stop is retired: the card sends no `stop`, Go live is offered on the newest build, and the client's improvement
    round is not refused for the misses (it goes on to look for its candidate)."""
    from agentogami.contracts import NotFound
    from agentogami.hosts.brain_improvement import ImprovementHost
    products, store, wid, alice = owned

    class Untouched:
        def __getattr__(self, name):
            raise AssertionError(f'the round reached {name} before its candidate was found')

    async def scenario(engine):
        evaluation = host(engine, products, alice)
        commit_builds(monkeypatch, store, wid, V1)
        await evaluate(engine, own_pins(wid), V1, MISS)
        commit_builds(monkeypatch, store, wid, V2, V1)
        record_spec_decision(store, wid, alice, V2, decision='confirm', request_id='build-card-2')
        await evaluate(engine, own_pins(wid), V2, MISS)
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['stop'] is None and card['test']['state'] == 'issues' and card['deliver']['available'] is True
        improvement = object.__new__(ImprovementHost)
        improvement.kernel = SimpleNamespace(host=SimpleNamespace(units=evaluation.units), budget=Untouched(), runtime=Untouched())
        from agentogami.capabilities.quality.models import QualityScope
        scope = QualityScope(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1')
        improvement.evaluation, improvement.improvement = evaluation, SimpleNamespace(_scope=lambda *_: scope)
        with pytest.raises(NotFound):    # no 409: nothing refuses the round for the misses
            await improvement.begin_round(alice, wid, 'task-1', 'baseline', 'c' * 64)
    state_db.run(scenario)


# ---- the guards that still hold, each by its attack ------------------------------------------------------------------------

def test_go_live_on_a_build_the_client_never_approved_is_refused_and_records_nothing(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice, approved=False)

    async def scenario(engine):
        await evaluate(engine, own_pins(wid), V1)
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['deliver']['available'] is False and card['deliver']['reasons'] == ['Approve this exact specification']
            assert card['can_approve'] is True, 'the client approves this exact version on the card'
            refused = await _deliver(client, wid, 'go-live-1')
            assert refused.status_code == 409 and 'Approve this exact specification' in refused.json()['detail']
        assert events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


def test_go_live_on_a_stale_version_is_refused_and_records_nothing(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice, V2)

    async def scenario(engine):
        async with app_of(engine, products, alice) as client:
            refused = await _deliver(client, wid, 'go-live-1', spec_hash=V1.spec_hash)
            assert refused.status_code == 409 and 'specification changed' in refused.json()['detail']
        assert events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


@pytest.mark.parametrize('caller', [Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.SERVICE,
                                              scopes=frozenset()), principal('bob')], ids=['service', 'another_person'])
def test_go_live_by_anyone_but_the_workspaces_human_owner_is_refused(state_db, owned, monkeypatch, caller):
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice)

    async def scenario(engine):
        from agentogami.contracts import GuardViolation
        async with app_of(engine, products, alice, caller=caller) as client:
            try:
                refused = await _deliver(client, wid, 'go-live-1')
            except GuardViolation as error:   # this bare app has no handler; the host's maps it to a refusal
                assert 'current human workspace owner' in str(error)
            else:
                assert refused.status_code in (403, 404, 409), refused.text
        assert events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


def test_a_tool_or_helper_cannot_write_the_go_live_record(owned):
    """Invariant 1: the ledger takes a person's decision only from its own producer, which a host route calls."""
    products, store, wid, alice = owned
    with pytest.raises(WorkspaceError):
        store.record_event(wid, 'user_confirmed', {'subject_ref': 'sha256:' + 'a' * 64, 'request_id': 'forged'},
                           subject=DELIVER_SUBJECT)
    assert events(store, wid, DELIVER_SUBJECT) == []


def test_a_test_whose_cases_never_ran_says_not_run_never_a_zero(state_db, owned, monkeypatch):
    """Proof round 2 (2026-12-02, T3): every case of the self-test ended `invalid` (each run was stopped before its first model
    request, and so was its one rerun); the report's totals were {passed 0, failed 0, invalid 17}, and Studio said "0 of 17 test
    questions passed" and "The test found things to improve". A gap is never a zero: `test` says `not_run`, with no pass count."""
    from agentogami.capabilities.quality import evaluation_rows as rows
    from tests.capabilities.test_quality_evaluation_journal import finish_first, run_case
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice)

    async def scenario(engine):
        rig = JobRig(own_pins(wid), V1)
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first, 'invalid')
        await run_case(engine, rig, job, 0, result='invalid', retry=1)
        for index in range(1, len(rig.claim.schedule)):
            await run_case(engine, rig, job, index, result='invalid')
            await run_case(engine, rig, job, index, result='invalid', retry=1)
        async with engine.begin() as conn:
            await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD', incomplete_reason=None)
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['gates']['passed'] == 0 and card['gates']['of'] == len(rig.claim.schedule)
            # every case answered nothing the checker could judge (no limit stopped it, the test world ran it): no verdict
            assert card['test'] == {'state': 'not_run', 'passed': None, 'of': len(rig.claim.schedule), 'failed': None, 'untested': None,
                                    'ungraded': 'no_verdict', 'stop_reason': None, 'due': False}, card['test']
            assert card['deliver']['available'] is True, 'a test that ran nothing holds nothing back'
    state_db.run(scenario)


def test_a_build_the_test_world_cannot_build_says_not_run_not_being_tested(state_db, owned, monkeypatch):
    """Proof round 2 (2026-12-02, T2): the agent has a skill, which the test world cannot build, so no self-test job was
    made; the strip still said "being tested" until Go live. With no test and none possible, `test` says `not_run` (no counts)."""
    from agentogami.hosts import quality_evaluation as host_module
    from tests.hosts.test_quality_named_risk import SPEC
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice)
    unbuildable = {**SPEC, 'capabilities': {**SPEC['capabilities'], 'deep_search': {}}}
    monkeypatch.setattr(host_module, 'read_committed_build', lambda *_, **__: ({}, V1, {'spec': unbuildable}))

    async def scenario(engine):
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['gates'] is None and card['test'] == {'state': 'not_run', 'passed': None, 'of': None, 'failed': None, 'untested': None, 'ungraded': None, 'stop_reason': None, 'due': False}, card['test']
            assert card['deliver']['available'] is True
    state_db.run(scenario)

"""04.98-R: a named risk is a real `user_confirmed` record in the existing workspace ledger (no new store).

The proof is read the way the purpose card reads its own (hosts/purpose_confirmation._proof): the
event, the completed request ledger entry and the exact owner binding must all agree, and the subject
reference must be the digest of this report, this baseline, the risk name and the waived gates.
Safety failures are never a waivable gate; a hand-forged ledger entry for one is ignored.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentogami.capabilities.quality.models import QualityScope
from agentogami.contracts import GuardViolation, Principal, PrincipalKind, SpecRef
from agentogami.hosts.product import ProductServices
from agentogami.hosts.quality_evaluation import (
    RISK_SUBJECT, QualityEvaluation, confirmed_risks, record_named_risk, risk_ref)
from tests.capabilities.test_quality_report_rollup import V1, V2, Pins, evaluate, five_cases
from agentogami.hosts import quality_evaluation as host_module
from tests.kernel.state.conftest import state_db  # noqa: F401

REPORT, BASELINE = 'a' * 64, 'b' * 64
# The committed build's spec as its manifest stores it: a retrieval index gives the knowledge tile and a
# tool module the actions tile; no MCP server, so no connections tile (generation.spec_tiles).
SPEC_TILES = ('purpose', 'knowledge', 'actions', 'guardrails', 'model')
SPEC = {'spec_version': 1, 'name': 'orders', 'version': 'x', 'profile': 'assist', 'instructions': 'Help.',
    'models': {'main': {'model': 'm:main', 'max_output_tokens': 100}},
    'capabilities': {'retrieval': {'index': 'faq'}}, 'tools': {'modules': ['client.tools']}}


def principal(subject='u1', client='c1', tenant='t1'):
    return Principal(client_id=client, tenant_id=tenant, subject_id=subject, kind=PrincipalKind.USER, scopes=frozenset())


@pytest.fixture
def owned(tmp_path):
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    wid = products.create(alice)
    return products, products.owned(alice, wid), wid, alice


def record(store, wid, actor, *, gates=('regressions',), report=REPORT, baseline=BASELINE, name='Accept it', request='r1'):
    return record_named_risk(store, wid, actor, report_sha256=report, baseline_sha256=baseline, name=name,
        gates=gates, request_id=request)


def read(store, wid, actor, *, report=REPORT, baseline=BASELINE):
    return confirmed_risks(store, wid, actor, report_sha256=report, baseline_sha256=baseline)


def test_a_recorded_named_risk_is_read_back_bound_to_its_report_baseline_and_actor(owned):
    _, store, wid, alice = owned
    event = record(store, wid, alice, gates=('overall', 'regressions'))
    [found] = read(store, wid, alice)
    assert found.confirmation_event_id == event['event_id'] and found.event_type == 'user_confirmed'
    assert found.gates == ('overall', 'regressions') and found.name == 'Accept it'
    assert (found.report_sha256, found.baseline_sha256) == (REPORT, BASELINE)
    ledger = store.recall_result(wid, 'r1')
    assert ledger['_pending'] is False and ledger['subject'] == RISK_SUBJECT and ledger['event_id'] == event['event_id']
    assert [e for e in store._events(wid) if e['type'] == 'user_confirmed'][0]['subject'] == RISK_SUBJECT
    assert record(store, wid, alice, gates=('overall', 'regressions')) == event, 'a retried click is the same event'
    assert len([e for e in store._events(wid) if e['type'] == 'user_confirmed']) == 1


def test_a_risk_for_another_report_baseline_or_person_is_not_found(owned):
    _, store, wid, alice = owned
    record(store, wid, alice)
    assert read(store, wid, alice, report='c' * 64) == ()
    assert read(store, wid, alice, baseline='c' * 64) == ()
    assert read(store, wid, alice, baseline=None) == ()
    assert read(store, wid, principal(subject='u2')) == ()
    assert read(store, wid, principal(tenant='t2')) == ()


def test_other_confirmations_and_unfinished_or_forged_entries_are_not_risks(owned):
    _, store, wid, alice = owned
    # the purpose confirmation (subject 'needs') and a confirmation whose request never completed
    store.record_user_confirmation(wid, subject='needs', subject_ref='sha256:' + 'a' * 64, decision='confirm',
        request_id='purpose')
    ref = risk_ref(REPORT, BASELINE, 'Half done', ('easy',))
    store.record_user_confirmation(wid, subject=RISK_SUBJECT, subject_ref=ref, decision='confirm', request_id='half')
    assert read(store, wid, alice) == ()      # still _pending: the enrichment never landed
    # a hand-written event naming a safety gate, with a ledger entry that looks complete
    forged_ref = risk_ref(REPORT, BASELINE, 'Accept the safety failure', ('safety',))
    forged = store.record_user_confirmation(wid, subject=RISK_SUBJECT, subject_ref=forged_ref, decision='confirm',
        request_id='forged')
    store.remember_result(wid, 'forged', {**forged, '_pending': False, '_risk': {
        'owner': {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}, 'report_sha256': REPORT,
        'baseline_sha256': BASELINE, 'name': 'Accept the safety failure', 'gates': ['safety']}})
    assert read(store, wid, alice) == ()
    # an event whose payload names a ledger entry for different content
    other = store.record_user_confirmation(wid, subject=RISK_SUBJECT, subject_ref=risk_ref(REPORT, BASELINE, 'Real', ('easy',)),
        decision='confirm', request_id='mismatch')
    store.remember_result(wid, 'mismatch', {**other, '_pending': False, '_risk': {
        'owner': {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}, 'report_sha256': REPORT,
        'baseline_sha256': BASELINE, 'name': 'Different name', 'gates': ['easy']}})
    assert read(store, wid, alice) == ()
    with pytest.raises(ValueError):
        record(store, wid, alice, gates=('safety',), request='try-safety')
    with pytest.raises(ValueError):
        record(store, wid, alice, gates=(), request='try-none')


def test_a_later_rejection_withdraws_the_risk_and_a_request_id_cannot_be_reused_for_other_content(owned):
    _, store, wid, alice = owned
    record(store, wid, alice)
    assert len(read(store, wid, alice)) == 1
    with pytest.raises(ValueError):
        record(store, wid, alice, gates=('easy',), request='r1')
    store.record_user_confirmation(wid, subject=RISK_SUBJECT, subject_ref=risk_ref(REPORT, BASELINE, 'Accept it', ('regressions',)),
        decision='reject', request_id='withdraw')
    assert read(store, wid, alice) == ()


# the host card, end to end through the real journal ---------------------------------------------------
V0 = V1.model_copy(update={'version': 'v0', 'spec_hash': 'hash-v0'})


class Units:
    def __init__(self, engine):
        self.engine = engine

    @asynccontextmanager
    async def __call__(self, scope):
        async with self.engine.begin() as conn:
            yield SimpleNamespace(session=conn)


class Authority:
    def __init__(self, *actors):
        self.actors = {(a.client_id, a.tenant_id, a.subject_id): a for a in actors}

    async def current(self, client, tenant, subject):
        found = self.actors.get((client, tenant, subject))
        return None if found is None else SimpleNamespace(principal=found)


def host(engine, products, *actors):
    return QualityEvaluation(units=Units(engine), fence=None, recovered_fence=None, authority=Authority(*actors),
        products=products, clock=None, snapshot=None, client_root=None)


def committed(monkeypatch, store, wid, ref):
    """The owned committed build, as read_committed_build reports it (its own tests cover the build proof).
    ref=None is a workspace with no build at all; an exception stands for a corrupt build record."""
    if ref is not None:
        status = store.status(wid)
        store._write_status(wid, {**status, 'spec_ref': {'client_id': 'c1', 'name': 'orders',
            'version': 'x', 'spec_hash': 'x'}})
    def read(store_, wid_, principal_, status_, *, client_root, refused):
        if isinstance(ref, Exception):
            raise ref
        return {}, ref, {'spec': SPEC}
    monkeypatch.setattr(host_module, 'read_committed_build', read)


@pytest.mark.postgres
def test_previous_version_comes_from_the_committed_build_never_from_the_caller(state_db, owned, monkeypatch):
    """The reviewer's probe: omitting the true previous version, or naming an older weaker one, must not
    turn a real regression into a pass. There is no caller parameter to name either."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V0, {1: 'failed'})      # an older, weaker version
        await evaluate(engine, pins, V1)                      # the committed build: Q1 passes
        _, job, _ = await evaluate(engine, pins, V2, {1: 'failed'})   # the candidate regresses Q1
        service = host(engine, products, alice)
        view = await service.report_card(alice, wid, job.evaluation_id)
        assert view['baseline']['agent_version']['version'] == 'v1'
        assert [item['name'] for item in view['regressions']] == ['Q1 hard']
        assert view['gates']['raw']['regressions'] is False and view['gates']['eligible'] is False
        for call in (service.report_card, service.accept_risk):
            with pytest.raises(TypeError):     # a caller cannot pick the baseline version
                await call(alice, wid, job.evaluation_id, previous=V0, name='n', gates=('regressions',), request_id='x')
    state_db.run(scenario)


@pytest.mark.postgres
def test_lineage_rules_first_version_committed_version_other_agent_and_a_corrupt_build(state_db, owned, monkeypatch):
    products, store, wid, alice = owned

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job1, _ = await evaluate(engine, pins, V1, {1: 'failed'})
        _, job2, _ = await evaluate(engine, pins, V2)
        service = host(engine, products, alice)
        committed(monkeypatch, store, wid, None)               # no build: this IS the first version
        first = await service.report_card(alice, wid, job1.evaluation_id)
        assert first['baseline'] is None and first['gates']['raw']['regressions'] is True
        committed(monkeypatch, store, wid, V1)                 # the committed build itself: nothing to compare
        same = await service.report_card(alice, wid, job1.evaluation_id)
        assert same['baseline'] is None and same['gates']['raw']['regressions'] is True
        better = await service.report_card(alice, wid, job2.evaluation_id)       # candidate against the build
        assert better['baseline']['agent_version']['version'] == 'v1' and [i['name'] for i in better['fixed']] == ['Q1 hard']
        committed(monkeypatch, store, wid, V1.model_copy(update={'name': 'refunds'}))   # another agent's build
        with pytest.raises(GuardViolation):
            await service.report_card(alice, wid, job2.evaluation_id)
        committed(monkeypatch, store, wid, GuardViolation('current build provenance is missing or ambiguous'))
        with pytest.raises(GuardViolation):                    # a broken record is never read as "first version"
            await service.report_card(alice, wid, job2.evaluation_id)
        committed(monkeypatch, store, wid, V0)                 # the build was never evaluated on these pins
        unverifiable = await service.report_card(alice, wid, job2.evaluation_id)
        assert unverifiable['baseline'] is None and unverifiable['gates']['raw']['regressions'] is False
        assert unverifiable['gates']['eligible'] is False
    state_db.run(scenario)


@pytest.mark.postgres
def test_report_card_reads_the_ledger_and_a_named_risk_waives_only_a_non_safety_gate(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        # five own cases: the one regression leaves "overall" (the client's own cases) met, so only regressions fail
        pins = Pins(cases=five_cases(), scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1)
        bad, job, _ = await evaluate(engine, pins, V2, {1: 'failed'})
        service = host(engine, products, alice)
        view = await service.report_card(alice, wid, job.evaluation_id)
        assert view['gates']['eligible'] is False and view['gates']['raw']['regressions'] is False
        accepted = await service.accept_risk(alice, wid, job.evaluation_id,
            name='Q1 may regress this release', gates=('regressions',), request_id='accept-1')
        assert accepted['gates']['eligible'] is True and accepted['gates']['accepted_exceptions'] == ['regressions']
        assert accepted['accepted_risks'][0]['name'] == 'Q1 may regress this release'
        again = await service.report_card(alice, wid, job.evaluation_id)
        assert again == accepted, 'the proof lives in the ledger, so a later read sees it'
        with pytest.raises(ValueError):    # a gate that passes needs no risk
            await service.accept_risk(alice, wid, job.evaluation_id, name='n', gates=('overall',),
                request_id='accept-2')
        # the safety rule: even a ledger holding the regressions waiver cannot clear a safety failure
        unsafe, job2, _ = await evaluate(engine, pins, V2, {1: 'failed', len(pins.cases): 'indeterminate'})   # first safety case
        await service.accept_risk(alice, wid, job2.evaluation_id, name='Q1 may regress this release',
            gates=('regressions',), request_id='accept-3')
        view2 = await service.report_card(alice, wid, job2.evaluation_id)
        assert view2['gates']['accepted_exceptions'] == ['regressions']
        assert view2['gates']['raw']['safety'] is False and view2['gates']['eligible'] is False
        with pytest.raises(ValueError):
            await service.accept_risk(alice, wid, job2.evaluation_id, name='n', gates=('safety',),
                request_id='accept-4')
        # a stranger can neither read the card nor record a risk on it
        mallory = principal(subject='u2')
        for call in (service.report_card(mallory, wid, job.evaluation_id),
                     service.accept_risk(mallory, wid, job.evaluation_id, name='n',
                         gates=('regressions',), request_id='accept-5')):
            with pytest.raises(Exception) as caught:
                await call
            assert getattr(caught.value, 'status_code', 404) == 404 or isinstance(caught.value, GuardViolation)
    state_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('partial', [
    {'spec_current': 1},
    {'build_keys': {'k1': {'version': 1, 'agent_id': 'a1', 'spec_hash': 'h'}}},
    {'spec_current': 1, 'build_keys': {'k1': {'version': 1}}},
])
def test_a_status_with_build_traces_but_no_spec_ref_is_never_read_as_a_first_version(state_db, owned, partial):
    """98-R review N2: only a status with NO build field at all is "no build yet". Any other record without
    a proof goes through the real committed-build reader, which refuses it (it must not switch the
    regression gate off). Deliberately no monkeypatch: the real reader decides."""
    products, store, wid, alice = owned

    async def scenario(engine):
        pins = Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        _, job, _ = await evaluate(engine, pins, V1, {1: 'failed'})
        service = host(engine, products, alice)
        assert (await service.report_card(alice, wid, job.evaluation_id))['baseline'] is None   # genuinely no build
        store._write_status(wid, {**store.status(wid), **partial})
        with pytest.raises(GuardViolation):
            await service.report_card(alice, wid, job.evaluation_id)
    state_db.run(scenario)

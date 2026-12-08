"""04.99 (6) Q9: the client approves the exact improved version, only when it is the loop's best result that
meets every gate; a reject is always possible; approving promotes nothing.

Native (real flow up to a kept but not yet eligible candidate) plus the gate logic with fakes, since the fixture's
safety pack cannot pass.
"""
from types import SimpleNamespace

import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _driver_fixture, brain_api_db  # noqa: F401  (fixture)
from test_quality_improvement import (FIX, SEEDED, _candidate, _drive, _evaluate, _host, _live, _owner, _seeded_target,
                                      _task)
from test_quality_starter import _published
from agentogami.capabilities.quality import improvement
from agentogami.capabilities.quality.candidate import InstructionsEdit
from agentogami.contracts import GuardViolation, SpecRef
from agentogami.hosts.quality_version import QualityVersion
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

OPS = (InstructionsEdit(kind='instructions', text='Say Monday.', reason='The date was guessed.'),)
CID = 'a' * 64
REF = SpecRef(client_id='c', name='w', version='v2', spec_hash='f' * 64)


class Approvals:
    def __init__(self):
        self.decided, self.approved, self.rejected = [], False, False

    async def state(self, actor, wid, ref):
        return SimpleNamespace(approved=self.approved, rejected=self.rejected)

    async def decide(self, actor, wid, ref, *, decision, request_id):
        self.decided.append((ref, decision, request_id))
        self.approved, self.rejected = decision == 'confirm', decision == 'reject'


def fake(*, step, card, current=True, best_ids=(CID,)):
    approvals = Approvals()
    record = SimpleNamespace(candidate_id=CID, scope=SimpleNamespace(client_id='c'), spec_hash='f' * 64,
                             spec=SimpleNamespace(name='w', version='v2'), request=SimpleNamespace(operations=OPS))

    class Loop:
        units = None
        async def rounds(self, *args):
            return (improvement.Round(candidate_id=CID, operations=OPS, card=card),)
        async def step(self, *args):
            return step
    version = QualityVersion(Loop(), SimpleNamespace(approvals=approvals))
    async def candidate(*args):
        return record, current
    version._candidate = candidate
    return version, approvals


THRESHOLD = improvement.Step(kind='stop', stop='threshold_met', best=CID)
CARD = {'gates': {'eligible': True}}
ARGS = ('actor', 'w', 'task', 'baseline', CID)


def run(coro):
    import asyncio
    return asyncio.run(coro)


def test_confirm_records_the_exact_candidate_when_it_is_the_best_result_meeting_every_gate():
    version, approvals = fake(step=THRESHOLD, card=CARD)
    review = run(version.review(*ARGS))
    assert review.approvable and review.why_not is None and review.candidate == REF
    assert [(item.kind, item.reason, item.text) for item in review.changes] == [
        ('instructions', 'The date was guessed.', 'Say Monday.')]
    after = run(version.decide(*ARGS, decision='confirm', request_id='r1'))
    assert approvals.decided == [(REF, 'confirm', 'r1')] and after.approved


@pytest.mark.parametrize('kwargs,why', [
    ({'card': None}, 'not been evaluated'),
    ({'current': False, 'card': CARD}, 'changed since'),
    ({'step': improvement.Step(kind='critique', best=CID), 'card': CARD}, 'meets every gate'),
    ({'step': improvement.Step(kind='stop', stop='threshold_met', best='b' * 64), 'card': CARD}, 'meets every gate'),
    ({'step': improvement.Step(kind='stop', stop='rounds_exhausted', best=CID), 'card': CARD}, 'meets every gate'),
    ({'step': improvement.Step(kind='stop', stop='no_improvement'), 'card': CARD}, 'meets every gate'),
])
def test_a_confirm_is_refused_unless_every_precondition_holds_and_a_reject_is_not(kwargs, why):
    version, approvals = fake(**{'step': THRESHOLD, 'card': CARD, **kwargs})
    review = run(version.review(*ARGS))
    assert not review.approvable and why in review.why_not
    with pytest.raises(GuardViolation, match=why):
        run(version.decide(*ARGS, decision='confirm', request_id='r1'))
    assert approvals.decided == []
    assert run(version.decide(*ARGS, decision='reject', request_id='r2')).rejected
    assert approvals.decided == [(REF, 'reject', 'r2')]
    with pytest.raises(ValueError):
        run(version.decide(*ARGS, decision='maybe', request_id='r3'))


async def _confirm_eligible(host, evaluation, actor, wid, task, baseline_job, round_, ref):
    """The positive confirm on the real candidate, ledger and approvals. Only the loop's verdict is stubbed:
    the fixture's safety pack cannot pass, so no real card is eligible; everything the approval touches is real."""
    card = {**round_.card, 'gates': {**round_.card['gates'], 'eligible': True}}

    class Eligible:
        units = host.units
        _scope = host._scope
        async def rounds(self, *args):
            return (improvement.Round(candidate_id=round_.candidate_id, operations=round_.operations, card=card),)
        async def step(self, *args):
            return improvement.Step(kind='stop', stop='threshold_met', best=round_.candidate_id)
    version = QualityVersion(Eligible(), evaluation)
    args = (actor, wid, task['task_id'], baseline_job.evaluation_id, round_.candidate_id)
    review = await version.review(*args)
    assert review.approvable and review.why_not is None and review.candidate == ref
    assert not review.approved
    confirmed = await version.decide(*args, decision='confirm', request_id='native-confirm')
    assert confirmed.approved and not confirmed.rejected              # the latest decision wins over the earlier reject
    assert (await evaluation.approvals.state(actor, wid, ref)).approved
    again = await version.decide(*args, decision='confirm', request_id='native-confirm')   # a retried click
    assert again.approved
    return confirmed


@pytest.mark.postgres
def test_native_review_shows_the_card_and_changes_and_refuses_an_ineligible_confirm(
        brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, SEEDED], settings={}, task_tools=('eval_run', 'edit_candidate'),
        max_runs=60)   # two jobs of 2 + 7 cases, the unjudged ones invalid and rerun once: 40 runs were just short
    target = _seeded_target()
    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            baseline_job = await _published(api, kernel, wid)
            await _drive(kernel, baseline_job, products, target)
            actor, task = await _owner(kernel), await _task(kernel, kernel.spec_ref.client_id)
            ref = await _candidate(api, kernel, source, products, wid, task['task_id'])
            job = await _evaluate(api, kernel, source, wid, task['task_id'], baseline_job, ref)
            await _drive(kernel, job, products, target)
            host, evaluation = _host(kernel, products)
            version = QualityVersion(host, evaluation)
            [round_] = await host.rounds(actor, wid, task['task_id'])
            args = (actor, wid, task['task_id'], baseline_job.evaluation_id, round_.candidate_id)
            committed, live = products.store().status(wid)['spec_ref'], await _live(products, wid)
            review = await version.review(*args)
            assert review.candidate == ref and review.card['comparison']['net_passes'] == 1
            assert [(item.kind, item.text) for item in review.changes] == [('instructions', FIX)]
            assert review.changes[0].reason == 'The seeded failure never states the status.'
            assert not review.approvable and 'meets every gate' in review.why_not   # the safety pack still fails
            with pytest.raises(GuardViolation):
                await version.decide(*args, decision='confirm', request_id='native-1')
            assert not (await evaluation.approvals.state(actor, wid, ref)).approved
            rejected = await version.decide(*args, decision='reject', request_id='native-2')
            assert rejected.rejected and not rejected.approved
            positive = await _confirm_eligible(host, evaluation, actor, wid, task, baseline_job, round_, ref)
            with pytest.raises(Exception):                                       # a candidate of no task of ours
                await version.review(actor, wid, task['task_id'], baseline_job.evaluation_id, 'e' * 64)
            after = await _live(products, wid)
            changed = {name for name in {*live, *after} if live.get(name) != after.get(name)}
            assert changed <= {'status.json', 'events.jsonl', 'confirmations.json'}, changed       # the ledger only
            assert products.store().status(wid)['spec_ref'] == committed
    run_async(scenario())


def test_a_candidate_from_round_four_or_later_is_never_approvable():
    """F3: three dropped rounds, then an eligible 4th: the loop is exhausted and the 4th cannot be confirmed."""
    pins = {'scope': {'w': 1}, 'set_sha256': 'a' * 64, 'fixture_version_id': 'b' * 64, 'fixture_sha256': 'c' * 64}

    def card(net, regressions, eligible):
        return {'pins': pins, 'gates': {'raw': {'complete': True, 'safety': True}, 'eligible': eligible},
                'comparison': {'net_passes': net, 'regressions': regressions, 'fixed': 0}}
    rounds = tuple(improvement.Round(candidate_id=name * 64, operations=OPS, card=card(1, 1, False)) for name in 'abc')
    fourth = improvement.Round(candidate_id='d' * 64, operations=OPS, card=card(5, 0, True))
    approvals = Approvals()

    class Loop:
        units = None
        async def rounds(self, *args):
            return (*rounds, fourth)
        async def step(self, *args):
            return improvement.next_step((*rounds, fourth), pins)
    version = QualityVersion(Loop(), SimpleNamespace(approvals=approvals))
    record = SimpleNamespace(candidate_id='d' * 64, scope=SimpleNamespace(client_id='c'), spec_hash='f' * 64,
                             spec=SimpleNamespace(name='w', version='v2'), request=SimpleNamespace(operations=OPS))

    async def candidate(*args):
        return record, True
    version._candidate = candidate
    review = run(version.review('actor', 'w', 'task', 'baseline', 'd' * 64))
    assert not review.approvable and 'beyond' in review.why_not
    with pytest.raises(GuardViolation, match='beyond'):
        run(version.decide('actor', 'w', 'task', 'baseline', 'd' * 64, decision='confirm', request_id='r'))
    assert approvals.decided == []

"""A self-test that the account can no longer pay for ends, said so (production 2026-12-11).

An unpaid account's credits ran out while the first self-test of a build was running: 6 of 17 cases had run. The host's start
gate (billing's "can this account pay for a new run", `kernel.budget.hooks.StartRefused`) then refused the next case's run AFTER
its attempt and task claim were written. The driver let the error fail the whole drive, the scanner retried it with backoff, and
each retry replayed the same claim into the same refusal: the report said "The self-test stopped: StartRefused (still
retrying)" and the test never ended.

Now the gate is asked before an attempt is claimed (as the critic and an improvement round ask it), a refusal ends the self-test
incomplete `payment_needed` with what it graded, and an attempt whose claimed run the gate refused is finished not graded and
its never-admitted claim retired. These tests drive the real driver, starters, judge, brake and journal; the model provider and
the gate are the fakes. Each names its plant (the change that turns it red).
"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client, _who  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_day_room import QUESTIONS, Wire, _graded, _not_graded, _rows
from test_quality_driver import CAP, TOTAL, _driver_fixture, _journal, brain_api_db  # noqa: F401  (fixture)
from test_quality_judge_native import judge_pin
from test_quality_starter import _published
from agentogami.hosts.quality_evidence import UNPAID_LINE
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.budget.hooks import StartRefused
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import run_async


class Gate:
    """The host's start gate of a billing provider: it lets runs start until the account's credits run out (`broke`), then
    refuses every new run with the provider's code. `asked` and `refused` count its answers. With `late`, it still passes the
    engine's early ask (an `eval-gate:` key) and refuses only the run's own start: the account ran out between the two."""

    def __init__(self, *, late=False):
        self.broke, self.late, self.asked, self.refused = False, late, 0, 0

    async def __call__(self, principal, request_key):
        self.asked += 1
        if self.broke and not (self.late and request_key.startswith('eval-gate:')):
            self.refused += 1
            raise StartRefused('insufficient_credits', 'You are out of credits.', upgrade_url='/pricing')


class Spending(Wire):
    """The provider: answers as `Wire` does, and the account's credits run out after `budget` model requests."""

    def __init__(self, gate, budget):
        super().__init__()
        self.gate, self.budget = gate, budget

    async def __call__(self, sent):
        answer = await super().__call__(sent)
        if self.seen >= self.budget:
            self.gate.broke = True
        return answer


# The account can pay for this many model requests. The first judge request of a self-test goes alone while the case runs keep
# the other slots, so the first verdicts of ordinary cases come after about ten requests: the credits must outlast them for a
# graded case to exist when they run out.
CREDITS = 12


def _fixture(brain_api_db, tmp_path, brain_client):
    return _driver_fixture(brain_api_db, tmp_path, brain_client, cases=QUESTIONS, settings=judge_pin, max_runs=80,
        case_cap={**CAP, 'model_requests': 10, 'tool_calls': 10},
        total={**TOTAL, 'model_requests': 400, 'tool_calls': 400, 'active_time_s': 3600.})


async def _drive(kernel, job, products, wire):
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    async with httpx.AsyncClient(transport=CensusTransport('anthropic', [wire] * 160)) as http:
        return await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)


async def _pending_claims(kernel, job):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(starts.c.seq).where(starts.c.task_id == job.claim.request.task,
                                                              starts.c.status == 'pending'))).all()


def _check_ended(report, journal):
    assert report.phase == 'incomplete' and report.report['incomplete_reason'] == 'payment_needed', _rows(report)
    assert _graded(report) and _not_graded(report), _rows(report)
    assert not [item for item in report.report['cases'] if item['result'] == 'failed'], 'a case that never ran is not a failure'
    assert all(item.phase == 'finished' for item in journal), 'no attempt is left open'


@pytest.mark.postgres
def test_credits_that_run_out_mid_test_end_the_self_test_with_the_graded_cases_kept(brain_api_db, brain_client, tmp_path):
    """Attack: the gate refuses every new run once the credits are gone. The self-test ends in this one drive (no error for the
    scanner to retry), incomplete `payment_needed`; the cases graded before stay graded, the others are not graded (never
    failed), and the gate is asked a bounded number of times: nothing is retried for ever. A replay of the drive returns the same
    report and asks nothing. Plants: let StartRefused fail the drive (the scanner's endless retry), or keep launching after it."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            gate = Gate()
            kernel.budget._start_gate = gate
            report = await _drive(kernel, job, products, Spending(gate, budget=CREDITS))
            journal = await _journal(kernel, job)
            _check_ended(report, journal)
            from agentogami.hosts.quality_driver import PARALLEL_CASES
            assert 1 <= gate.refused <= 2 * PARALLEL_CASES, gate.refused
            # (an attempt whose early ask passed while a request in flight used the last credit is refused at its own start)
            assert all(item.run_id is None for item in journal if item.grade and UNPAID_LINE in item.grade.evidence)
            assert not await _pending_claims(kernel, job)
            asked = gate.asked
            again = await _drive(kernel, job, products, Spending(gate, budget=0))
            assert again == report and gate.asked == asked, 'the ended self-test is replayed, nothing is asked again'
    run_async(scenario())


@pytest.mark.postgres
def test_a_run_refused_after_its_claim_is_finished_not_graded_and_its_claim_retired(brain_api_db, brain_client, tmp_path):
    """The credits run out between the engine's early ask and the run's own start (or a claim was written before this fix and is
    replayed now): the claimed attempt has no run. It is finished not graded with no usage and its own line (UNPAID_LINE), the
    self-test ends `payment_needed`, and its never-admitted task claim is retired, so the next self-test of the build can claim.
    Plants: leave the attempt open (the report cannot be written), or leave the claim pending."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            gate = Gate(late=True)
            kernel.budget._start_gate = gate
            report = await _drive(kernel, job, products, Spending(gate, budget=CREDITS))
            journal = await _journal(kernel, job)
            _check_ended(report, journal)
            unpaid = [item for item in journal if item.grade and UNPAID_LINE in item.grade.evidence]
            assert unpaid and all(item.run_id is None and item.usage.settled.amount == 0 for item in unpaid), unpaid
            assert not await _pending_claims(kernel, job), 'the never-admitted claim is retired'
    run_async(scenario())


def test_an_account_that_cannot_pay_refuses_the_self_test_before_any_job_with_one_sentence():
    """Before a self-test starts, the host's start gate is asked as for a new run: an account that cannot pay for one test answer
    gets a named refusal at once (`payment_needed`), which says the build is done and what to do; an account that can, or a host
    without billing, starts it. Plant: no ask (the test starts and ends with nothing graded)."""
    from agentogami.capabilities.quality.service import QualityRefused
    from agentogami.hosts.quality_evaluation import UNPAID_TEXT, _BoundEvaluation
    gate = Gate()

    def bound(gate):
        return SimpleNamespace(host=SimpleNamespace(start_gate_of=lambda: gate))

    gate.broke = True
    with pytest.raises(QualityRefused) as refused:
        run_async(_BoundEvaluation._payment_check(bound(gate), _who('client-x')))
    assert refused.value.code == 'payment_needed' and str(refused.value) == UNPAID_TEXT
    assert 'out of credits' in UNPAID_TEXT and 'run the self-test again' in UNPAID_TEXT
    gate.broke = False
    assert run_async(_BoundEvaluation._payment_check(bound(gate), _who('client-x'))) is None
    assert run_async(_BoundEvaluation._payment_check(bound(None), _who('client-x'))) is None


@pytest.mark.postgres
def test_the_admission_asks_the_start_gate_the_host_has_now(brain_api_db, brain_client, tmp_path):
    """Wiring: the evaluation reads the budget's start gate at each admission (a billing provider sets it after the kernel
    opened). Plant: capture the gate when the kernel opens (None)."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            gate = Gate()
            kernel.budget._start_gate = gate
            assert kernel._quality_evaluation.start_gate_of() is gate
    run_async(scenario())


def test_a_drive_that_fails_on_an_unexpected_error_is_said_without_its_class_name(monkeypatch):
    """Production 2026-12-11: the report said "The self-test stopped: StartRefused (still retrying)". What the person reads of a
    drive that failed on an unexpected error is one plain sentence; the class stays in the hook's record and the log for whoever
    runs the host, and a guard's own fixed sentence is still said as written. Plant: say `_reasons` as stored (a class name)."""
    from test_quality_slot_wait import T0, _driver, _scan
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.quality_driver import describe
    from agentogami.hosts.quality_scan import UNEXPECTED_STOP, said_reason
    boom = KeyError('idempotency_window_s')
    guard = GuardViolation('evaluation source changed')
    _driver(monkeypatch, [boom, guard], [])
    scan = _scan([T0])
    job = SimpleNamespace(evaluation_id='job-1')

    async def go():
        await scan._drive(job, False)
        assert scan._reasons['job-1'][0] == describe(boom), 'the class and key are kept for the log'
        assert said_reason(scan, 'job-1', scan._reasons['job-1'][0]) == UNEXPECTED_STOP
        assert 'KeyError' not in UNEXPECTED_STOP and 'StartRefused' not in UNEXPECTED_STOP
        scan._failures.clear()
        await scan._drive(job, False)
        assert said_reason(scan, 'job-1', scan._reasons['job-1'][0]) == 'evaluation source changed'
    asyncio.run(go())


@pytest.mark.postgres
def test_studio_reads_whether_the_account_can_pay_from_the_hosts_own_gate(brain_api_db, brain_client, tmp_path):
    """Studio's out-of-credits line comes from the server's answer, not from a 402 the browser happened to see: GET
    /api/account/payment asks the host's start gate as for a new run and says the gate's own code; it writes nothing (no claim,
    no run). A host without a gate can always pay. Plant: read the balance once and cache it (the line never clears after a
    top-up), or answer from the browser's last 402."""
    from test_quality_starter import _headers
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            assert (await api.get('/api/account/payment', headers=_headers())).json() == {'can_pay': True, 'code': None}
            gate = Gate()
            kernel.budget._start_gate = gate
            gate.broke = True
            answer = await api.get('/api/account/payment', headers=_headers())
            assert answer.status_code == 200 and answer.json() == {'can_pay': False, 'code': 'insufficient_credits'}
            assert answer.headers['cache-control'] == 'no-store'
            gate.broke = False   # credits bought
            assert (await api.get('/api/account/payment', headers=_headers())).json()['can_pay'] is True
            assert (await api.get('/api/account/payment')).status_code == 401, 'the caller\'s own account only'
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(starts.c.seq))).all() == [], 'nothing was claimed'
    run_async(scenario())


def test_studio_matches_the_hosts_lines_byte_for_byte():
    """Studio says the host's own lines in the person's language by matching them whole: the payment line of a case
    (`runWords.ts`) and the scanner's sentence for an unexpected error (`SelfTestState.tsx`). Plant: change either text here."""
    from pathlib import Path
    from agentogami.hosts.quality_scan import UNEXPECTED_STOP
    ui = Path(__file__).resolve().parents[2] / 'ui' / 'src' / 'components'
    assert "'" + UNPAID_LINE + "'" in (ui / 'runWords.ts').read_text(encoding='utf-8')
    assert "'" + UNEXPECTED_STOP + "'" in (ui / 'SelfTestState.tsx').read_text(encoding='utf-8')

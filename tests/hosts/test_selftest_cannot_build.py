"""A self-test whose test world cannot build the agent says so, ends, and is never retried.

Live: every case's target host raised `SpecRejected` (the world did not admit the web capability) before its attempt was
claimed. The driver logged "failed: SpecRejected" (P94's `describe` named a class and nothing else), the scanner "drive failed
(SpecRejected: )", and the drive was retried with backoff eight times over twenty minutes; the evaluation stayed `not_started`
for good, the client's Quality tab said "The self-test has not started: SpecRejected", and the review kept it open.

Now (1) a refused spec is said with its stable code and its own first sentence wherever a drive failure is said; (2) a case whose
build the world refused before its claim is settled `invalid`, once and final, with a line that says what to do, so one scanner
pass reaches the report and makes no model request; (3) a refusal the driver cannot settle (after a claim) gives the drive up at
once, never retried, with the same code and sentence for the client and the brain; (4) the brain's Next move for a report whose
every case without a result is such a refusal is the existing `self_test_stopped` (tell the client why), never a rerun.

Style of tests/hosts/test_selftest_shop_connector.py (P94): the real driver, starters, journal and scanner hook; the target model
the only fake; `QualityCaseStarter.open` wrapped to raise the world's refusal. Zero live model calls.
"""
import logging

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client, _who  # noqa: F401  (fixture)
from test_quality_driver import _case, _index, _journal, brain_api_db  # noqa: F401  (fixture)
from test_quality_parallel import Probe, _transport
from test_quality_recovery import _hook, _pass, _report
from test_selftest_shop_connector import _scenario
from agentogami.contracts import SpecRejected
from agentogami.hosts.quality_driver import describe, error_facts
from agentogami.hosts.quality_evidence import CANNOT_BUILD_LINE, CANNOT_BUILD_REASON, NO_REASON, cannot_build_cases

REFUSAL = 'unsupported test world target or adapter: capability deep_search'
REFUSED = SpecRejected({'refusals': [REFUSAL]})


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


# --- 1. a refused spec is never said empty ---------------------------------------------------------------------------------

@pytest.mark.parametrize('report,why', [
    ({'refusals': [REFUSAL]}, REFUSAL),
    ({'refusals': [{'rule': 'r', 'where': 'capabilities.web', 'message': 'is not installed', 'hint': None}]},
     'capabilities.web: is not installed'),
    ({'refusals': []}, NO_REASON),
    ({}, NO_REASON),
    ('not a report', NO_REASON),
    ({'refusals': ['key sk-ant-api03-' + 'C' * 40 + ' refused']}, NO_REASON),
], ids=['sentence', 'validate-record', 'no-refusal', 'empty-report', 'not-a-dict', 'secret-shaped'])
def test_a_refused_spec_is_said_with_its_code_and_first_sentence_never_empty(report, why):
    """Plant: drop the SpecRejected branch of `error_facts` (the live "SpecRejected: " with nothing after it)."""
    error = SpecRejected(report)
    assert error_facts(error) == 'world_cannot_build: ' + why
    assert describe(error) == f'SpecRejected (world_cannot_build: {why})'
    assert 'sk-ant' not in describe(error)


def test_the_count_of_unbuildable_cases_reads_their_first_line():
    line = CANNOT_BUILD_LINE.format(why=REFUSAL)
    assert cannot_build_cases([{'evidence': [line]}, {'evidence': ['its run failed twice (X); the case is incomplete']},
                               {'evidence': []}]) == 1


# --- 2. a build the world refuses ends the self-test at once -------------------------------------------------------------

@pytest.mark.postgres
def test_a_build_the_test_world_refuses_ends_the_self_test_in_one_pass_with_every_case_said_and_no_model_request(
        brain_api_db, brain_client, tmp_path, monkeypatch, caplog):
    """Every case's target host raises the world's refusal (as uc11's did). One scanner pass completes the job: each case has ONE
    attempt, `invalid`, world-less, with no usage, whose line names the refusal and the fix; no drive failure is recorded, nothing is
    left open, the model was never asked, and the brain's facts count every case as unbuildable. Plants: drop SpecRejected from
    `SETTLED_BEFORE_CLAIM` (the pass records a failure and no report exists); drop `cannot_build_final` from `_next_step` (each
    case is reserved twice)."""
    def failing(starter, target):
        raise REFUSED
    async def check(kernel, job, products, seen):
        caplog.set_level('WARNING', logger='agentogami.hosts.quality_driver')
        probe = Probe()
        async with httpx.AsyncClient(transport=_transport(probe)) as http:
            hook = _hook(kernel, http)
            assert await _pass(hook) == []
            assert not hook._failures and not hook._reasons, (hook._failures, hook._reasons)
        report = await _report(kernel, job)
        assert report is not None and report.phase == 'completed', report
        total = len(job.claim.schedule)
        line = CANNOT_BUILD_LINE.format(why=REFUSAL)
        assert [case['evidence'][0] for case in report.report['cases']] == [line] * total
        assert report.report['totals']['invalid'] == total and report.report['gates']['eligible'] is False
        journal = await _journal(kernel, job)
        assert len(journal) == total, 'one attempt per case: a build the world refused is refused at every try'
        assert all(item.phase == 'finished' and item.run_id is None and item.usage.settled.amount == 0 for item in journal)
        assert probe.log == [], 'no model request was made'
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert any('SpecRejected (world_cannot_build: ' + REFUSAL + ')' in text for text in warnings), warnings
        from agentogami.hosts.brain import _latest_evaluation
        facts = await _latest_evaluation(kernel, products, _who(kernel.spec_ref.client_id), job.claim.scope.workspace_id)
        assert facts['world_cannot_build'] == total == facts['totals']['invalid'], facts
        assert facts['untested'] == total, facts     # The brain's facts count them as cases that could not run
        # The facts the brain reads (and read_agent_quality returns) lead with the fixed sentence, never "0 of N passed"
        assert list(facts)[0] == 'nothing_ran', list(facts)
        assert facts['nothing_ran'].startswith(f'None of the {total} cases could run in the test world, so none passed'), facts
        from agentogami.hosts.project_record import project_record
        record, _, _ = await project_record(kernel, products, _who(kernel.spec_ref.client_id), job.claim.scope.workspace_id)
        assert record.self_test is not None and record.self_test.startswith(f'none of the {total} cases could run'), record
        assert facts['not_passing'] and all(reason == line for _, reason, *_ in facts['not_passing']), facts['not_passing']
    _scenario(brain_api_db, brain_client, tmp_path, monkeypatch, failing, check)


# --- 3. a refusal after the claim gives the drive up at once ---------------------------------------------------------------

@pytest.mark.postgres
def test_a_refused_spec_after_the_claim_is_given_up_at_once_with_its_code_and_sentence(
        brain_api_db, brain_client, tmp_path, monkeypatch, caplog):
    """The same refusal after an attempt holds its claim is not the driver's to settle, so the drive fails; the scanner gives it up
    at once (no backoff retry), and the reason the Quality tab and the status line show is the plain sentence with the code. A
    second pass launches nothing. Plant: count it as one failure of eight (it is retried with backoff, `retrying` true)."""
    from agentogami.hosts.quality_starter import QualityCaseStarter
    original = QualityCaseStarter.start
    async def after_claim(self):
        await original(self)
        raise REFUSED
    monkeypatch.setattr(QualityCaseStarter, 'start', after_claim)
    def failing(starter, target):
        return None
    async def check(kernel, job, products, seen):
        caplog.set_level('WARNING', logger='agentogami.hosts.quality_scan')
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            hook = _hook(kernel, http)
            assert await _pass(hook) == []
            reason = CANNOT_BUILD_REASON.format(why=REFUSAL)
            assert hook._reasons[job.evaluation_id] == (reason, True), hook._reasons
            assert job.evaluation_id in hook.given_up()
            launched = len(seen['started'])
            assert await _pass(hook) == [] and len(seen['started']) == launched, 'a given-up drive is not launched again'
        from agentogami.hosts.quality_scan import stalled_self_tests
        [(evaluation_id, phase, said, given_up)] = await stalled_self_tests(kernel, _who(kernel.spec_ref.client_id),
                                                                           job.claim.scope.workspace_id)
        assert (evaluation_id, said, given_up) == (job.evaluation_id, reason, True)
        scanner = [record for record in caplog.records if 'drive' in record.getMessage()]
        assert len(scanner) == 1 and scanner[0].levelno == logging.ERROR, [record.getMessage() for record in scanner]
        assert 'SpecRejected: world_cannot_build: ' + REFUSAL in scanner[0].getMessage()
    _scenario(brain_api_db, brain_client, tmp_path, monkeypatch, failing, check)

"""P94 (golden S3 run 2, image 3fed84fa): a self-test of an agent that selects the shop connector never ran.

The brain adds the connector bare (`capabilities: {woocommerce: {}}`, P84: the write window takes its default), and the test
world's own shop binding (`hosts/test_world._WorldWoo`) read `options['idempotency_window_s']` from the RAW spec dict, so
every case attempt ended `KeyError` before it opened. The driver then stopped launching, the scanner retried the whole drive
with a longer wait, and the log said only "KeyError", with no key and no case. Three fixes, three groups of tests:

1. the test world takes the window the way the descriptor does (the validated config, default included);
2. the driver names the key of a KeyError and the case in its WARNING (never a secret, never a message) and keeps the traceback
   at DEBUG, and the scanner's reason carries the key;
3. an unexpected code defect (KeyError, TypeError, ...) of ONE case, before its attempt is claimed, settles that case `invalid`
   with a named reason and lets the others run, so the self-test reaches its report instead of staying admitted for ever.
   An error after the attempt is claimed stays a failure of the drive (its own starter settles it), and an environment error or
   a refusal is still the scanner's retry.

Style of tests/hosts/test_quality_parallel.py (P48): the real driver, starters, journal and scanner hook; the target model the
only fake; `QualityCaseStarter.open` wrapped to raise the error. Zero live model calls.
"""
import logging
from types import MappingProxyType, SimpleNamespace

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client, _who  # noqa: F401  (fixture)
from test_quality_driver import _case, _index, _journal, brain_api_db  # noqa: F401  (fixture)
from test_quality_parallel import Probe, _p48_scenario, _transport, _wrapped_open
from test_quality_recovery import _hook, _pass, _report
from agentogami.capabilities.quality.evaluation import EvaluationReport
from agentogami.hosts.test_world import _WorldWoo
from agentogami.hosts.quality_driver import QualityEvaluationDriver, describe, error_facts


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded cases and no judge ('s deployment default would add judge attempts to every undecided case)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


# --- 1. the test world's shop binding takes a bare config ------------------------------------------------------------------

def _source(options):
    """The one thing `_WorldWoo.__init__` reads from the test world host: the target client's spec, whose capability configs
    are frozen mappings (a `MappingProxyType`, as AgentSpec holds them): the first fix read them as a dict and the chain test
    caught the ValidationError."""
    spec = SimpleNamespace(audience='customer', capabilities={'woocommerce': MappingProxyType(options)})
    return SimpleNamespace(client=SimpleNamespace(spec=spec), host=None, clock=None, _specs={})


@pytest.mark.parametrize('options,window', [({}, 600.0), ({'idempotency_window_s': 60.0}, 60.0)],
                         ids=['bare', 'explicit'])
def test_the_test_world_binds_the_shop_connector_on_a_bare_config(options, window):
    """Plant: read `options['idempotency_window_s']` again (the live KeyError, on the bare config only)."""
    source = _source(options)
    world = _WorldWoo(source, None)
    assert set(world.specs) == {'search_products', 'my_orders', 'get_order', 'get_customer', 'update_order_status'}
    assert world.specs['update_order_status'].idempotency_window_s == window
    assert set(source._specs) == set(world.specs)


def test_the_test_world_still_refuses_a_bad_window():
    """The default is for a missing window only: a window that is not above 0 is still refused, as the descriptor refuses it."""
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        _WorldWoo(_source({'idempotency_window_s': 0}), None)


# --- 2. what the log and the status reason say ---------------------------------------------------------------------------

def test_the_facts_of_an_error_name_a_plain_key_and_never_a_secret_or_a_message():
    """Plant: return `repr(error.args[0])` unfiltered (a secret-shaped key reaches the log) or `str(error)` (the message does)."""
    assert error_facts(KeyError('idempotency_window_s')) == "key 'idempotency_window_s'"
    assert describe(KeyError('idempotency_window_s')) == "KeyError (key 'idempotency_window_s')"
    assert error_facts(KeyError('')) == 'empty key' and error_facts(KeyError(7)) == 'key of type int'
    secret = 'sk-ant-api03-' + 'A' * 40
    assert error_facts(KeyError(secret)) == 'key withheld' and secret not in describe(KeyError(secret))
    assert error_facts(KeyError('has a space')) == 'key withheld'
    assert describe(ValueError('postgresql://user:hunter2@db/x')) == 'ValueError'
    assert error_facts(KeyError('a', 'b')) == ''


# --- 3. a defect of one case settles that case ---------------------------------------------------------------------------

DEFECT = KeyError('idempotency_window_s')
C0 = _case('c0', {'answer': 'Done'})


def _scenario(brain_api_db, brain_client, tmp_path, monkeypatch, failing, check, **options):
    """`failing(starter, target)` is awaited before every case attempt opens (it may raise); `check(kernel, job, products)`
    runs after the evaluation is published. `target['index']` is the schedule index of the client case `c0`."""
    target = {}
    async def behave(starter):
        failing(starter, target)
    seen = _wrapped_open(monkeypatch, behave)
    async def run(kernel, job, products):
        target['index'] = _index(job, C0)
        await check(kernel, job, products, seen)
    _p48_scenario(brain_api_db, brain_client, tmp_path, run, **options)


@pytest.mark.postgres
def test_a_code_defect_in_one_case_settles_that_case_named_and_the_evaluation_reaches_its_report(
        brain_api_db, brain_client, tmp_path, monkeypatch, caplog):
    """P94: case c0's target host cannot open (a KeyError, as the live shop connector's did). Its first attempt and its one
    rerun are journaled `invalid`, world-less, with no usage and the reason naming the class and the key; every other case
    runs; the driver returns the terminal report (completed) with ONE invalid case, never raises, and the log names the key and
    the case at WARNING, with the traceback at DEBUG. Plants: drop the `_settle_defect` branch from run() (the driver raises
    the KeyError), reserve the rerun as retry 0 again (the journal refuses it), log only the class."""
    def failing(starter, target):
        if starter.case_index == target['index']:
            raise DEFECT
    async def check(kernel, job, products, seen):
        caplog.set_level('DEBUG', logger='agentogami.hosts.quality_driver')
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
        assert type(report) is EvaluationReport and report.phase == 'completed', report
        journal = await _journal(kernel, job)
        mine = [item for item in journal if item.claim.case_index == _index(job, C0)]
        assert [(item.claim.retry, item.phase, item.grade.result) for item in mine] == [(0, 'finished', 'invalid'),
                                                                                         (1, 'finished', 'invalid')]
        for item in mine:
            assert item.grade.world is None and item.run_id is None and item.usage.settled.amount == 0
            assert item.usage.held.amount == 0 and item.active_time_s == 0.0
            assert item.grade.evidence == ("the platform could not run this case (KeyError (key 'idempotency_window_s')); "
                                           "this says nothing about your agent",)
        assert {item.claim.case_index for item in journal} == set(range(len(job.claim.schedule))), 'every case has an attempt'
        others = [item for item in journal if item.claim.case_index != _index(job, C0)]
        assert others and all(item.run_id is not None and item.grade.result != 'invalid' for item in others), 'the others ran'
        row = next(item for item in report.report['cases'] if item['name'] == C0['input'])
        assert row['result'] == 'invalid' and 'idempotency_window_s' in row['evidence'][0]
        assert report.report['totals']['invalid'] == 1
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        named = [text for text in warnings if "KeyError (key 'idempotency_window_s')" in text and f"case {_index(job, C0)} (" in text]
        assert len(named) == 2 and all(job.claim.schedule[_index(job, C0)][:12] in text for text in named), warnings
        traces = [record for record in caplog.records if record.levelno == logging.DEBUG and record.exc_info]
        assert len(traces) >= 2 and all(record.exc_info[0] is KeyError for record in traces)
    _scenario(brain_api_db, brain_client, tmp_path, monkeypatch, failing, check)


@pytest.mark.postgres
def test_a_defect_in_every_case_ends_the_self_test_with_a_report_instead_of_looping_the_drive(
        brain_api_db, brain_client, tmp_path, monkeypatch, caplog):
    """P94 (the live S3 run): every case's target host fails to open. Before, the scanner's drive failed and was retried with a
    longer wait 7 times and the job stayed admitted. Now one scanner pass completes the job: every case invalid with the named
    reason, no drive failure, no backoff, nothing left open. Plant: drop the `_settle_defect` branch (the pass records a
    failure and no report exists)."""
    def failing(starter, target):
        raise DEFECT
    async def check(kernel, job, products, seen):
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            hook = _hook(kernel, http)
            assert await _pass(hook) == []
            assert not hook._failures and not hook._reasons, (hook._failures, hook._reasons)
        report = await _report(kernel, job)
        assert report is not None and report.phase == 'completed', report
        total = len(job.claim.schedule)
        assert report.report['totals']['invalid'] == total == report.report['totals']['of']
        assert all('idempotency_window_s' in case['evidence'][0] for case in report.report['cases'])
        journal = await _journal(kernel, job)
        assert len(journal) == 2 * total and all(item.phase == 'finished' for item in journal)
        assert report.report['gates']['eligible'] is False, 'an evaluation that ran nothing is never eligible'
    _scenario(brain_api_db, brain_client, tmp_path, monkeypatch, failing, check)


@pytest.mark.postgres
def test_a_secret_shaped_key_reaches_neither_the_log_nor_the_report(brain_api_db, brain_client, tmp_path, monkeypatch, caplog):
    """P94: a KeyError whose key looks like a credential is named `key withheld` in the log, the case evidence and the report.
    Plant: name every key (the `_PLAIN_KEY` / `_text_leak` filter removed)."""
    secret = 'sk-ant-api03-' + 'B' * 40
    def failing(starter, target):
        if starter.case_index == target['index']:
            raise KeyError(secret)
    async def check(kernel, job, products, seen):
        caplog.set_level('DEBUG', logger='agentogami.hosts.quality_driver')
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
        everything = '\n'.join(record.getMessage() for record in caplog.records) + str(report.report)
        assert secret not in everything and 'key withheld' in everything
    _scenario(brain_api_db, brain_client, tmp_path, monkeypatch, failing, check)


@pytest.mark.postgres
def test_an_error_after_the_attempt_is_claimed_still_fails_the_drive_and_the_scanner_names_its_key(
        brain_api_db, brain_client, tmp_path, monkeypatch, caplog):
    """P94: the same KeyError AFTER the attempt holds its claim (and a run) is not settled by the driver: only its own starter can
    settle the run and its world, so the drive fails as before (the scanner retries it), no attempt is written invalid, and the
    scanner's reason and log now carry the key. Plant: treat every defect as settled (swallow it), which drops the failure. The
    journal's own refusal of a second claim for the slot backs the driver's check of it."""
    from agentogami.hosts.quality_starter import QualityCaseStarter
    original = QualityCaseStarter.start
    async def after_claim(self):
        await original(self)
        raise DEFECT
    monkeypatch.setattr(QualityCaseStarter, 'start', after_claim)
    def failing(starter, target):
        return None
    async def check(kernel, job, products, seen):
        caplog.set_level('WARNING', logger='agentogami.hosts.quality_scan')
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            hook = _hook(kernel, http)
            assert await _pass(hook) == []
            assert hook._reasons[job.evaluation_id] == ("KeyError (key 'idempotency_window_s')", False), hook._reasons
        assert await _report(kernel, job) is None
        journal = await _journal(kernel, job)
        assert journal and not [item for item in journal if item.phase == 'finished'], 'nothing was settled under a claim'
        scanner = [record.getMessage() for record in caplog.records if 'drive failed' in record.getMessage()]
        assert len(scanner) == 1 and "(KeyError: key 'idempotency_window_s')" in scanner[0], scanner
    _scenario(brain_api_db, brain_client, tmp_path, monkeypatch, failing, check)


@pytest.mark.postgres
def test_an_environment_error_is_not_a_defect_and_still_fails_the_drive(brain_api_db, brain_client, tmp_path, monkeypatch):
    """P94: a runtime or connection error is the environment's (it can pass at the next try): no case is settled, the drive
    raises it for the scanner's backoff. Plant: settle every Exception, not only `CASE_DEFECTS`."""
    def failing(starter, target):
        if starter.case_index == target['index']:
            raise ConnectionResetError('the database went away')
    async def check(kernel, job, products, seen):
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            with pytest.raises(ConnectionResetError):
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
        assert not [item for item in await _journal(kernel, job) if item.grade is not None and item.grade.result == 'invalid']
    _scenario(brain_api_db, brain_client, tmp_path, monkeypatch, failing, check)

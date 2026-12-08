"""Combined-run triage (2026-11-03): a case attempt's start step refused busy failed the whole drive.

Under the 4.5-hour combined run, `test_http_recipe_selftest[write]` and `test_quality_unjudgeable` failed with `LockBusy` at the
attempt's claim step (`QualityCaseStarter._start`: the reservation and the task claim, one unit holding task-controls) and at its
bind (`_bind`: pending -> started, one unit). Each refused unit wrote nothing, so both now run again when refused busy
(`busy_retried`: 's bounded retry, BUSY_RETRIES with backoff), and past the retries the drive defers exactly as before.
No double start: a refused try left no reservation, claim or started row, and the next pass replays what one committed.

The lock is really held by another connection; the provider is the only fake. No live model call.
"""
import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _case, _driver_fixture, _journal, _target, brain_api_db  # noqa: F401  (fixture)
from test_quality_judge_busy import _contended, _fast_retries
from test_quality_parallel import _no_deployment_judge  # noqa: F401
from test_quality_starter import _published
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.state.advisory import BUSY_RETRIES, LockBusy, busy
from agentogami.testing.db import run_async

CASES = [_case('c0', {'answer': 'Done'}), _case('c1', {'answer': 'Done'})]


def _hold(monkeypatch, shared, seen, step, times):
    """The attempt's first `step` unit (`claim`: `_start`'s claim unit; `bind`: `_bind_unit`) meets the client's task-controls
    lock held by another connection on its first `times` tries."""
    from agentogami.hosts import quality_starter
    from agentogami.hosts.quality_starter import QualityCaseStarter
    left = [times]
    if step == 'bind':
        monkeypatch.setattr(QualityCaseStarter, '_bind_unit', _contended(shared, seen, QualityCaseStarter._bind_unit, left))
        return
    real = quality_starter.busy_retried

    async def retried(unit, **kwargs):
        if getattr(unit, '__name__', '') == 'claim_unit':
            unit = _contended(shared, seen, unit, left)
        return await real(unit, **kwargs)
    monkeypatch.setattr(quality_starter, 'busy_retried', retried)


async def _claims(kernel):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(starts).where(starts.c.reason == 'evaluation',
            starts.c.client_id == kernel.spec_ref.client_id))).mappings().all()


def _once_each(journal, claims):
    """Every attempt once, one claim and one run each: nothing was started twice."""
    slots = [(item.claim.role, item.claim.case_index, item.claim.retry) for item in journal]
    assert len(slots) == len(set(slots)), slots
    assert len({item.run_id for item in journal}) == len(journal)
    assert len(claims) == len(journal) and len({row['request_key'] for row in claims}) == len(claims)
    assert len({row['run_id'] for row in claims}) == len(claims)


@pytest.mark.postgres
@pytest.mark.parametrize('step', ['claim', 'bind'])
@pytest.mark.parametrize('times', [1, 2])
def test_an_attempts_start_step_refused_busy_once_or_twice_still_starts_and_nothing_starts_twice(
        brain_api_db, brain_client, tmp_path, monkeypatch, step, times):
    """The lock held through one try, then two: the step runs again and the attempt starts; the evaluation completes with every
    case once. Plant: no `busy_retried` around the step (the drive raises LockBusy)."""
    _fast_retries(monkeypatch)
    config, client, products, wid, shared, source = _driver_fixture(brain_api_db, tmp_path, brain_client, cases=CASES,
                                                                   settings={})
    seen = []
    _hold(monkeypatch, shared, seen, step, times)
    target = _target(count=60)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products, parallel=1).run(http_client=http)
            assert [busy(item) for item in seen[:times]] == [True] * times and seen[times] is None, seen
            assert report.phase == 'completed' and report.report['totals']['incomplete'] == 0, report.report['totals']
            journal = await _journal(kernel, job)
            assert all(item.phase == 'finished' for item in journal)
            _once_each(journal, await _claims(kernel))
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('step', ['claim', 'bind'])
def test_past_every_retry_the_drive_defers_as_before_and_the_next_pass_starts_it_once(
        brain_api_db, brain_client, tmp_path, monkeypatch, step):
    """The lock held through the first try and all BUSY_RETRIES retries: the drive raises LockBusy (the scanner's wait, never a
    drive failure), nothing of the refused tries exists, and the next pass starts the attempt once and completes."""
    _fast_retries(monkeypatch)
    config, client, products, wid, shared, source = _driver_fixture(brain_api_db, tmp_path, brain_client, cases=CASES,
                                                                   settings={})
    seen = []
    _hold(monkeypatch, shared, seen, step, 1 + BUSY_RETRIES)
    target = _target(count=60)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                with pytest.raises(LockBusy):
                    await QualityEvaluationDriver(kernel, job, products=products, parallel=1).run(http_client=http)
                assert len(seen) == 1 + BUSY_RETRIES and all(busy(item) for item in seen), seen
                journal = await _journal(kernel, job)
                if step == 'claim':
                    assert journal == () and await _claims(kernel) == [], 'a refused claim unit wrote nothing'
                else:
                    [item] = journal
                    assert item.phase == 'pending', 'the bind was refused: reserved, never started'
                report = await QualityEvaluationDriver(kernel, job, products=products, parallel=1).run(http_client=http)
            assert report.phase == 'completed' and report.report['totals']['incomplete'] == 0, report.report['totals']
            journal = await _journal(kernel, job)
            assert all(item.phase == 'finished' for item in journal)
            _once_each(journal, await _claims(kernel))
    run_async(scenario())

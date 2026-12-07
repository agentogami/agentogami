"""A self-test that meets a full task-run capacity waits for a slot; it never fails.

All conversations of the designer share its deployment's task-run capacity (`max_task_runs_per_deployment`). A self-test whose
next attempt found the capacity held by other work, with none of its own attempts open, raised `TaskCapacityFull`; the scanner
counted that as a failed drive (10, 20, ... 320 s backoff) and gave the job up after `MAX_DRIVE_FAILURES`, so a self-test stood
still for minutes while slots were free again, and some stayed `running` for hours. The status said "stopped (task deployment
capacity is full)".

Now a full capacity is a wait: the job is tried again at the next scan (`scan_every_s`), the wait is never counted, never grows
the delay and never makes a reason final, and the status says "waiting for a free test slot". What ends a self-test that never
gets a slot is what already ends every evaluation: its source task's deadline (the scanner then closes it `cancelled`), or a
rebuild (`superseded`). Real failures keep their backoff and their limit. The capacity rule itself is unchanged and is attacked
here: with one slot free, a driver four wide never runs two attempts at once, and a refused drive writes no claim.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, func, insert, select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_starter import _fixture
from test_rebuild_selftest import _report
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.hosts.quality_driver import describe
from agentogami.hosts.quality_scan import MAX_DRIVE_FAILURES, SLOT_WAIT, QualityEvaluationScan, stalled_self_tests
from agentogami.hosts.task_controls import TaskCapacityFull
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

T0 = datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded cases and no judge ('s deployment default would add judge attempts to every undecided case)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


# --- the scanner's bookkeeping (no database) ---------------------------------------------------------------------------

def _scan(now):
    scan = QualityEvaluationScan.__new__(QualityEvaluationScan)
    scan.kernel = SimpleNamespace(clock=lambda: now[0])
    scan.products, scan.http_client, scan._every_s = None, None, 5.0
    scan._tasks, scan._failures, scan._reasons = {}, {}, {}
    return scan


def _driver(monkeypatch, errors, seen):
    """The driver class the scan launches: each drive records its `closing` and raises the next error (None: it completes)."""
    import agentogami.hosts.quality_driver as quality_driver
    raised = iter(errors)

    class Driver:
        def __init__(self, kernel, job, *, products, closing):
            seen.append(closing)
            self.error, self.progressed = next(raised), 0

        async def run(self, **kwargs):
            if self.error is not None:
                raise self.error

    monkeypatch.setattr(quality_driver, 'QualityEvaluationDriver', Driver)


def test_a_full_capacity_is_a_wait_at_every_scan_never_counted_and_never_given_up(monkeypatch):
    """(b) Thrice MAX_DRIVE_FAILURES scans, one scan interval apart, each meeting a full capacity: a drive is launched at every
    scan (no backoff), nothing is counted, no reason is final, the job is never given up, and once the source can never run
    again (its task deadline passed: `closing`) the next scan launches the closing drive that ends it. Plant: TaskCapacityFull
    counted as a failure (the code before ): the second scan is already skipped (backoff 10 s) and the eighth gives up."""
    scans = 3 * MAX_DRIVE_FAILURES
    seen = []
    _driver(monkeypatch, [TaskCapacityFull('task deployment capacity is full')] * scans + [None], seen)
    now = [T0]
    scan = _scan(now)
    job = SimpleNamespace(evaluation_id='job-1')
    closing = [False]

    async def candidates():
        return [(job, closing[0])]
    scan.candidates = candidates

    async def go():
        for _ in range(scans):
            await scan.scan()
            await scan.idle()
            assert scan._failures.get('job-1', (0, None))[0] == 0, scan._failures
            assert 'job-1' not in scan._reasons and scan.given_up() == frozenset()
            now[0] += timedelta(seconds=scan._every_s)   # the scanner's ordinary pace
        closing[0] = True   # the task's deadline passed: the scanner closes the job
        await scan.scan()
        await scan.idle()
    asyncio.run(go())
    assert seen == [False] * scans + [True], 'a drive at every scan, then the closing drive'
    assert 'job-1' not in scan._failures and 'job-1' not in scan._reasons


def test_a_real_failure_still_backs_off_and_is_given_up_and_a_wait_between_changes_neither(monkeypatch):
    """(c) A real failure keeps the exponential backoff and the limit; a slot wait between two failures neither resets nor
    raises the count, sets no new delay and keeps no stale reason. Plant: a wait that resets or counts (the count after the
    second failure is 1 or 3), or the limit dropped (a ninth drive is launched)."""
    boom = RuntimeError('boom')
    full = TaskCapacityFull('task deployment capacity is full')
    seen = []
    _driver(monkeypatch, [boom, full, boom] + [boom] * (MAX_DRIVE_FAILURES - 2) + [boom], seen)
    now = [T0]
    scan = _scan(now)
    job = SimpleNamespace(evaluation_id='job-1')

    async def go():
        await scan._drive(job, False)
        assert scan._failures['job-1'] == (1, T0 + timedelta(seconds=10))   # scan interval x 2^1
        assert scan._reasons['job-1'] == (describe(boom), False)
        now[0] = T0 + timedelta(seconds=10)
        await scan._drive(job, False)
        assert scan._failures['job-1'] == (1, T0 + timedelta(seconds=10)), 'a wait counts nothing and sets no delay'
        assert 'job-1' not in scan._reasons, 'the status says the newest fact: waiting for a slot'
        await scan._drive(job, False)
        assert scan._failures['job-1'] == (2, now[0] + timedelta(seconds=20)), 'the backoff goes on from the real count'
        for _ in range(MAX_DRIVE_FAILURES - 2):
            await scan._drive(job, False)
        assert scan._failures['job-1'][0] == MAX_DRIVE_FAILURES
        assert scan._reasons['job-1'] == (describe(boom), True) and scan.given_up() == frozenset({'job-1'})

        async def candidates():
            return [(job, False)]
        scan.candidates = candidates
        now[0] += timedelta(days=1)
        await scan.scan()
        await scan.idle()
    asyncio.run(go())
    assert len(seen) == MAX_DRIVE_FAILURES + 1, 'given up: no drive after the last allowed failure'


def test_the_designers_status_says_a_running_self_test_waits_for_a_slot_never_that_it_stopped():
    """(3) The status line and the facts block say "waiting for a free test slot" for a running self-test that waits; the
    other states keep their words. Plant: the old rendering ("stopped (...)")."""
    from brain.phases import render_facts_block, render_phase_block
    from clients.brain.test_platform_facts import STATES
    waiting = STATES['a self-test waiting for a free test slot']
    assert waiting['self_test'] == (('ev9', 'waiting', SLOT_WAIT, False),)
    lines = render_facts_block(**{**waiting, 'noun': 'self-test'}).splitlines()
    assert 'Self-test waiting for a free test slot.' in lines, lines
    assert not [line for line in lines if 'stopped' in line or 'not started' in line], lines
    report = waiting['report']
    line = render_phase_block(report, self_test=waiting['self_test'])
    assert 'Self-test: waiting for a free test slot.' in line and 'stopped' not in line, line
    assert 'Self-test: stopped (boom).' in render_phase_block(report, self_test=(('ev9', 'running', 'boom', False),))


# --- the real scanner, driver, starters and capacity (Postgres) ----------------------------------------------------------

class _Slow(httpx.AsyncBaseTransport):
    """The target agent's model: each request takes a moment, so attempts that run at once overlap; `peak` is the most in
    flight at once. `on_first` runs before the first request is answered."""

    def __init__(self, inner, on_first=None):
        self.inner, self.on_first, self.now, self.peak, self.requests = inner, on_first, 0, 0, 0

    async def handle_async_request(self, request):
        self.now += 1
        self.peak, self.requests = max(self.peak, self.now), self.requests + 1
        try:
            if self.on_first is not None:
                first, self.on_first = self.on_first, None
                await first()
            await asyncio.sleep(0.2)
            return await self.inner.handle_async_request(request)
        finally:
            self.now -= 1


async def _hold(kernel, client_id, count):
    """Hold `count` task-run places with other work: a pending claim of another person's task each (what `_occupied` counts,
    as the attempts of another self-test do). Returns the held task ids."""
    held = []
    async with kernel.host.engine.begin() as conn:
        for _ in range(count):
            task_id = 'task-held-' + uuid4().hex[:12]
            who = {'client_id': client_id, 'tenant_id': 't1', 'subject_id': 'u-held', 'kind': 'user', 'scopes': []}
            await conn.execute(insert(tasks).values(
                client_id=client_id, tenant_id='t1', revision=0, task_id=task_id, owner_subject_id='u-held', principal=who,
                members=[], objective='Other work.', source_message={}, constraints=[], done_criteria=[], state='active',
                scope_snapshot={}, spend_limit=1, max_runs=1, auto_resume=False, resume_cap=0,
                task_session_id='s-' + uuid4().hex, creation_key='k-' + uuid4().hex, fingerprint='f'))
            await conn.execute(insert(starts).values(
                client_id=client_id, tenant_id='t1', task_id=task_id, seq=1, wake_key='w-' + uuid4().hex,
                request_key='r-' + uuid4().hex, session_id='s-' + uuid4().hex, input='Other work.', principal=who,
                fingerprint='f', task_revision=0, reason='evaluation', status='pending', run_id=None))
            held.append(task_id)
    return held


async def _evaluation_claims(kernel, job):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(func.count()).select_from(starts).where(
            starts.c.reason == 'evaluation', starts.c.task_id == job.claim.request.task))).scalar_one()


@pytest.mark.postgres
def test_a_running_self_test_waits_for_a_held_slot_and_starts_at_the_next_scan_once_one_frees(brain_api_db, brain_client,
                                                                                              tmp_path):
    """(a) and (d), the live case: a running self-test's next attempt finds every slot held by other work (as by another
    self-test's attempts) with none of its own open. Every scan while the capacity stays full is a wait (never counted, never
    given up, MAX_DRIVE_FAILURES + 1 scans), writes no claim, and the status says "waiting for a free test slot" (the
    designer's facts; Studio shows the running self-test, never "stopped"). The first scan after one slot frees runs the rest
    and the self-test completes. Throughout, at most one slot is free, so a driver four wide never runs two attempts at once
    (the capacity rule, attacked). Plant: TaskCapacityFull counted as a drive failure (before ): the next scans are
    skipped by the backoff, the job never completes, and the status said "stopped (task deployment capacity is full)"."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            client_id = kernel.spec_ref.client_id
            limit = kernel.runtime.default._task_starts.controls.config.max_task_runs_per_deployment
            held = await _hold(kernel, client_id, limit - 1)   # one place free: the self-test's first attempt takes it

            async def fill():   # while the first attempt runs, other work takes the last place
                held.extend(await _hold(kernel, client_id, 1))
            target = _Slow(CensusTransport('anthropic', [Text('Ready')] * 40), on_first=fill)
            hook = kernel.runtime._evaluation_scan
            key = job.evaluation_id
            async with httpx.AsyncClient(transport=target) as http:
                hook.http_client = http
                await hook.scan()
                assert [item for item in await hook.idle() if item is not None] == []
                assert target.requests >= 1 and await _report(kernel, job) is None, 'it ran some cases, then met the full capacity'
                claims = await _evaluation_claims(kernel, job)
                drives = []
                for _ in range(MAX_DRIVE_FAILURES + 1):
                    await hook.scan()
                    drives.append(hook._tasks[key])   # kept, so no two can share an identity
                    assert [item for item in await hook.idle() if item is not None] == []
                    assert hook._failures.get(key, (0, None))[0] == 0, hook._failures
                    assert key not in hook.given_up() and key not in hook._reasons
                assert len(set(drives)) == MAX_DRIVE_FAILURES + 1, 'a drive at every scan: no backoff'
                assert await _evaluation_claims(kernel, job) == claims, 'a refused drive writes no claim'
                assert await stalled_self_tests(kernel, _who(client_id), wid) == [(key, 'waiting', SLOT_WAIT, False)]
                view = await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())
                assert view.status_code == 200 and view.json()['self_test'] is None, view.json()
                async with kernel.host.engine.begin() as conn:   # one place frees
                    await conn.execute(delete(starts).where(starts.c.task_id == held[0]))
                await hook.scan()   # the next scan
                assert [item for item in await hook.idle() if item is not None] == []
            report = await _report(kernel, job)
            assert report is not None and report.phase == 'completed', report
            assert target.peak == 1, f'{target.peak} attempts ran at once with one place free'
            assert await stalled_self_tests(kernel, _who(client_id), wid) == []
    run_async(scenario())


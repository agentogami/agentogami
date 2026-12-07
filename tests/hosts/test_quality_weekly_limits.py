"""The two limits accepted, fixed (round A).

(a) A week whose start was lost to a lock (a bounded lock wait ran out inside the admission, or another self-test of the build held
it) was recorded and never tried again until the next week. Now such a week is tried again at the next tick of the weekly step while
it is still that week, at most once per tick, and never once a weekly check of that week has run (the ledger says so, and the
admission refuses a second weekly self-test of the same week from another run).

(b) Switching the weekly check off did not stop a weekly self-test already admitted or running. Now the switch stops it through the
existing stop of an evaluation (its task is stopped, and the scanner closes the job), its report says it stopped because the
weekly check was switched off, nothing records it as a pass or a fail, and it never becomes the report the Go live gate reads.

The real brain deployment and the test database, with the scripted model (the rig of test_quality_weekly_reachable). Offline.
"""
from datetime import timedelta

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_unchanged_retest import _finish, _no_deployment_judge, _setup  # noqa: F401  (autouse)
from test_quality_weekly_reachable import PATH, _switch, _weekly_jobs
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.capabilities.quality.tables import evaluation_jobs, evaluation_reports
from agentogami.contracts import SpecRef
from agentogami.hosts import quality_weekly, quality_weekly_start as weekly
from agentogami.hosts.task_schema import tasks
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_a_week_lost_to_a_lock_is_tried_again_at_the_next_tick_of_that_week_and_never_twice_once_it_ran(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    from agentogami.hosts.quality_evaluation import _BoundEvaluation as QualityEvaluation
    from agentogami.kernel.state.advisory import LockBusy
    settings, client, products, wid, shared = _setup(brain_api_db, brain_client, tmp_path)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), *[Text('Weekly')] * 4])
    target = CensusTransport('anthropic', [Text('Ready')] * 60)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            store = products.store()
            card = (await api.get(PATH.format(wid), headers=_headers())).json()['card_cap']
            assert (await _switch(api, wid, 'w-on', cap=card['amount'], currency=card['currency'])).status_code == 200
            week = kernel.clock() + timedelta(days=7, hours=1)
            week -= timedelta(seconds=week.timestamp() % weekly.CHECK_EVERY_S)    # the start of a tick of the weekly step
            tick = timedelta(seconds=weekly.CHECK_EVERY_S)

            # the admission meets a lock held by another change (a bounded wait ran out): the week is recorded as busy
            real = QualityEvaluation.admit_weekly
            lost = []

            async def held(self, *args, **kwargs):
                if not lost:
                    lost.append(1)
                    raise LockBusy()
                return await real(self, *args, **kwargs)
            monkeypatch.setattr(QualityEvaluation, 'admit_weekly', held)
            first = await weekly.start_due(kernel, products, now=week)
            assert first[wid]['code'] == 'busy', first
            assert await _weekly_jobs(kernel, wid) == []
            # at most once per tick: the same tick tries nothing more
            assert await weekly.start_due(kernel, products, now=week + timedelta(seconds=30)) == {}
            # the next tick, still that week: tried again, and it runs
            again = await weekly.start_due(kernel, products, now=week + tick)
            [job] = await _weekly_jobs(kernel, wid)
            assert again[wid]['evaluation_id'] == job.evaluation_id and again[wid]['slot'] == first[wid]['slot'], again
            # once a weekly check of the week has run, no later tick of the week starts another
            assert await weekly.start_due(kernel, products, now=week + 3 * tick) == {}
            assert await weekly.start_due(kernel, products, now=week + timedelta(days=6)) == {}
            await _finish(kernel, target)
            assert await weekly.start_due(kernel, products, now=week + timedelta(days=6, hours=1)) == {}

            # the attack below the ledger: another host run asks the admission for a second weekly self-test of the same week
            person = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            approval = weekly.approval_of(store, wid)
            second = await weekly._start(kernel, products, person, wid, approval, first[wid]['slot'],
                                         key=weekly.KEY_PREFIX + wid + ':' + first[wid]['slot'] + ':forged')
            assert second['code'] == 'weekly_already_ran', second
            assert len(await _weekly_jobs(kernel, wid)) == 1

            # a final refusal (a cap too small) is still decided once: no retry in the same week
            monkeypatch.setattr(QualityEvaluation, 'admit_weekly', real)
            assert (await _switch(api, wid, 'w-tiny', cap=1)).status_code == 200
            later = kernel.clock() + timedelta(days=7, hours=1)
            assert (await weekly.start_due(kernel, products, now=later))[wid]['code'] == 'cap_too_small'
            assert await weekly.start_due(kernel, products, now=later + tick) == {}
            assert [item.get('code', 'started') for item in weekly.starts_of(store, wid)] == [
                'busy', 'started', 'cap_too_small']
    run_async(scenario())


@pytest.mark.postgres
def test_switching_the_weekly_check_off_stops_a_running_one_which_never_passes_fails_or_sets_a_gate(
        brain_api_db, brain_client, tmp_path):
    from agentogami.hosts.brain_designer import latest_evaluation_id
    settings, client, products, wid, shared = _setup(brain_api_db, brain_client, tmp_path)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), *[Text('Weekly')] * 4])
    target = CensusTransport('anthropic', [Text('Ready')] * 60)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            built = await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            store = products.store()
            person = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
            assert await latest_evaluation_id(kernel.host.units, person, wid, ref) == built.evaluation_id
            card = (await api.get(PATH.format(wid), headers=_headers())).json()['card_cap']
            assert (await _switch(api, wid, 'w-on', cap=card['amount'], currency=card['currency'])).status_code == 200
            started = await weekly.start_due(kernel, products, now=kernel.clock() + timedelta(days=7, hours=1))
            [job] = await _weekly_jobs(kernel, wid)
            assert started[wid]['evaluation_id'] == job.evaluation_id

            # the client switches it off while the weekly self-test is admitted: its task is stopped (the existing stop)
            assert (await _switch(api, wid, 'w-off', on=False)).status_code == 200
            async with kernel.host.engine.connect() as conn:
                task = (await conn.execute(select(tasks.c.state, tasks.c.waiting_reason).where(
                    tasks.c.task_id == job.claim['request']['task']))).one()
            assert tuple(task) == ('stopped', weekly.SWITCHED_OFF), task
            # the next safe point: the scanner closes it; its report says why, and no case ran past the stop
            await _finish(kernel, target)
            async with kernel.host.engine.connect() as conn:
                phase = (await conn.execute(select(evaluation_jobs.c.phase).where(
                    evaluation_jobs.c.evaluation_id == job.evaluation_id))).scalar_one()
                report = (await conn.execute(select(evaluation_reports.c.report).where(
                    evaluation_reports.c.evaluation_id == job.evaluation_id))).scalar_one()
            assert phase == 'incomplete' and report['incomplete_reason'] == weekly.SWITCHED_OFF, (phase, report)
            # never a pass or a fail: no weekly check and no alert is recorded for it
            assert [item for item in quality_weekly._events(store, wid, quality_weekly.CHECK_EVENT, quality_weekly.WeeklyCheck)
                    if item.evaluation_id == job.evaluation_id] == []
            assert [item for item in quality_weekly.alerts_of(store, wid) if item.evaluation_id == job.evaluation_id] == []
            # and it never becomes the report the Go live gate (and the export) reads
            assert await latest_evaluation_id(kernel.host.units, person, wid, ref) == built.evaluation_id
    run_async(scenario())

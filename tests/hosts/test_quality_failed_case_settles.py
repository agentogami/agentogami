"""P22 follow-on: a case run that FAILED and left a held cost never wedges its evaluation.

Live (a-acme, e614e296): a target run failed with one of its embedding attempts cancelled in flight, so its
reservation stayed `held` (unknown spend). Reading the attempt's evidence refused the terminal run with
"task predecessor has unresolved work or accounting", the scanner retried the drive with backoff for ever and
the evaluation never completed. The held cost is a ledger fact recorded in the attempt's usage (P25: the next case
start counts it at its bound, so the other cases run); only an unresolved WRITE keeps evidence unreadable.

A request that failed before its stream opened, and whose retry the run's own allowance could not admit beside the
held bound, ends the run `failed` with the provider's typed `Transient`, no longer `limit_reached(budget)`. So the case takes
P79/P90's rule for any run that failed on the platform's side (not P25's transport list: the gateway already retried the
request): its first attempt is `invalid` and the case runs once more, in a fresh session and world; the rerun fails the same
way and the case ends undecided, named. The money side: the rerun is admitted only with its whole case allowance inside what
is left of the evaluation's cap after the first attempt's held bound (`quality_starter.remaining` counts held as spent;
`task_spent` counts a terminal run's held cost at its whole bound), so the outstanding hold is never admitted past, and both holds stay journaled.
"""
import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _driver_fixture, _index, _journal, _target, brain_api_db  # noqa: F401  (fixture)
from test_quality_recovery import _hook, _no_deployment_judge, _pass, _report, _until_report  # noqa: F401
from test_quality_starter import _published
from test_quality_turns import _runs
from agentogami.kernel.state import tables
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


@pytest.mark.postgres
def test_a_failed_case_run_with_a_held_cost_is_journaled_and_the_evaluation_ends(
        brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    seen = {'n': 0}

    async def provider_down():
        seen['n'] += 1
        raise httpx.ReadTimeout('provider read timed out')  # Unknown outcome, the whole hold stays
    target = _target({'What is the status?': provider_down})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                errors = await _pass(hook)
                assert errors == [], f'the drive must not fail on the failed run: {errors!r}'
                assert await _until_report(kernel, job, hook) is not None, 'the evaluation never ended'
            first, rerun = sorted((item for item in await _journal(kernel, job)
                                   if item.claim.case_index == _index(job, CASE)), key=lambda item: item.claim.retry)
            runs = await _runs(kernel, [first.run_id, rerun.run_id])
            assert {runs[first.run_id]['status'], runs[rerun.run_id]['status']} == {'failed'} and seen['n'] >= 2
            for attempt in (first, rerun):
                async with kernel.host.engine.connect() as conn:
                    reserved = (await conn.execute(select(tables.reservations.c.status).where(
                        tables.reservations.c.run_id == attempt.run_id))).scalars().all()
                assert 'held' in reserved and attempt.usage.held.amount > 0, 'each unknown cost is journaled and stays held'
            # never graded passed/failed from a dead run: the first is rerun (invalid, named), the rerun ends it undecided
            assert first.grade.result == 'invalid' and 'runs once more' in first.grade.evidence[0]
            assert rerun.grade.result == 'indeterminate' and 'also when the case ran again after a wait' in rerun.grade.evidence[0]
            # the rerun was admitted beside the first attempt's outstanding hold, inside the evaluation's cap
            cap = job.claim.request.total_limits.spend
            journaled = sum(item.usage.held.amount + item.usage.settled.amount for item in (first, rerun))
            assert journaled <= cap and rerun.claim.allowance.spend <= cap - first.usage.held.amount - first.usage.settled.amount
            report = await _report(kernel, job)
            assert report.phase in {'completed', 'incomplete'}
    run_async(scenario())

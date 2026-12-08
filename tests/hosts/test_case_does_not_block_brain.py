"""P38: a client's next message to the brain waited 10 minutes behind a self-test case's hung model call.

`QualityCaseStarter.open()` held the workspace binding lock (a `pg_advisory_xact_lock` on `workspace-binding:[client,
tenant, workspace]`, in an open transaction and one binding-pool connection) for the WHOLE case: world creation,
`open_kernel` and every model call of the case ran under it, and `POST /api/sessions/brain:{wid}/runs` takes the same lock.
Now the lock covers only the case's setup (read the committed build, then act on it, as one step); every later action
rechecks the build in its own transaction (`current()` at every admission, bind and finish), so a rebuild during a case is
caught at the next admission or at the finish, and the scanner closes the job `superseded` (P11).

The provider is the only fake (CensusTransport); a gate in its reply holds the model call in flight. Zero live model calls.
"""
import asyncio
import hashlib
import json

import httpx
import pytest
from sqlalchemy import text

from clients.brain.test_asgi_brain import _headers, _who, brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve, _turn
from test_quality_driver import (_driver_fixture, _index, _journal, _target, brain_api_db)  # noqa: F401  (fixture)
from test_quality_judge_native import JUDGED, judge_pin, judge_reply
from test_quality_recovery import _hook, _pass, _report
from test_quality_starter import _approve, _published
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.state.advisory import advisory_key
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


async def _binding_locks(kernel, client_id, workspace_id):
    """`granted` of every advisory lock row on the workspace's binding key (the pool test's pg_locks query)."""
    key = advisory_key('workspace-binding:' + json.dumps([client_id, 't1', workspace_id], separators=(',', ':'))) % (1 << 64)
    async with kernel.host.engine.connect() as conn:
        return list((await conn.execute(text("SELECT granted FROM pg_locks WHERE locktype='advisory' "
            'AND classid=:high AND objid=:low'), {'high': key >> 32, 'low': key & 0xffffffff})).scalars())


class Gate:
    """A model call held in flight: `held` is set when it arrives; it answers only after `release`."""
    def __init__(self, answer):
        self.held, self.release, self.answer = asyncio.Event(), asyncio.Event(), answer

    async def reply(self):
        self.held.set()
        await self.release.wait()
        return await self.answer()


async def _held(gate, case_pass):
    """Wait until the gated call is in flight, or fail with what the case pass died of."""
    waiter = asyncio.ensure_future(gate.held.wait())
    done, _ = await asyncio.wait({waiter, case_pass}, timeout=120, return_when=asyncio.FIRST_COMPLETED)
    waiter.cancel()
    if case_pass in done:
        pytest.fail('the case pass ended before the gated model call: ' + repr(case_pass.result()))
    assert gate.held.is_set(), 'the gated model call never arrived'


@pytest.mark.postgres
@pytest.mark.parametrize('phase', ['case', 'judge'])
def test_brain_admission_is_not_blocked_while_a_case_model_call_is_in_flight(
        phase, brain_api_db, brain_client, tmp_path, monkeypatch):
    """`case`: the case's own model call is held; `judge`: the case answered and its judge attempt's call is held."""
    from agentogami.hosts import quality_judge
    if phase == 'case':
        # code-graded mechanics (as test_quality_recovery): 's deployment judge is switched off here
        monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)
        cases, settings, marker = [CASE], {}, 'What is the status?'

        async def answer():
            return Text('Ready')
    else:
        cases, settings, marker = [JUDGED], judge_pin, 'untrusted-evaluation'

        async def answer():  # the judge's own request: the verdict the judge tests give
            return await judge_reply(target.requests[-1])
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=cases, settings=settings)
    gate = Gate(answer)
    target = _target({marker: gate.reply}, count=60)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                case_pass = asyncio.ensure_future(_pass(hook))
                try:
                    await _held(gate, case_pass)
                    # (a) the call is in flight and the binding lock is NOT held: no advisory row on its key. The same
                    # query sees the lock while a guard holds it (a control, so the empty answer above means something).
                    assert await _binding_locks(kernel, config.client_id, wid) == []
                    async with binding_guard(kernel.host.units, _who(config.client_id), wid):
                        assert await _binding_locks(kernel, config.client_id, wid) == [True]
                    # (b) the brain's next run on this workspace is admitted at once (the same code path as the client's
                    # POST /api/sessions/brain:{wid}/runs): it waited the whole case before this change.
                    try:
                        response = await asyncio.wait_for(api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                            json={'input': 'Is the self-test done yet?', 'request_key': 'p38-next-message'}), 5)
                    except asyncio.TimeoutError:
                        pytest.fail('the brain run admission waited behind the case that is still in flight (P38)')
                    assert response.status_code == 202, response.text
                    assert not case_pass.done(), 'the case is still in flight while the brain was admitted'
                finally:
                    gate.release.set()
                assert await asyncio.wait_for(case_pass, 120) == []
                # the case then finishes normally: its result is recorded and the evaluation completes
                for _ in range(4):
                    hook._failures.clear()
                    if await _report(kernel, job) is not None:
                        break
                    await _pass(hook)
                report = await _report(kernel, job)
                assert report is not None, 'the evaluation completed'
                attempts = [item for item in await _journal(kernel, job) if item.claim.case_index == _index(job, cases[0])]
                assert attempts and all(item.grade for item in attempts), attempts
                assert report.report.get('incomplete_reason') is None, report.report
                [mine] = [item for item in report.report['cases'] if item['id'] == job.claim.schedule[_index(job, cases[0])]]
                assert mine['result'] == 'passed', mine   # the platform pack's own cases are not under test here
    run_async(scenario())


@pytest.mark.postgres
def test_a_rebuild_during_a_case_call_is_caught_without_the_lock_and_the_case_records_nothing(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The rebuild is a binding-lock action itself (build_agent): it completes while the case's call is in flight, and the
    case, which no longer holds the lock, finds the committed build changed at its finish: nothing is recorded for the
    case, and the scanner then closes the job `superseded` (P11)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    second = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case, politely.',
                         'dials': {'max_cost_usd': 0.5}})

    async def rebuild(_):
        products.store().write_file(wid, 'design/proposed-spec.json', second, authority='brain')
        return ToolCall('brain.build_agent', {'workspace_id': wid,
            'spec_hash': 'sha256:' + hashlib.sha256(second.encode()).hexdigest()})
    source._replies.extend([rebuild, Text('Rebuilt')])

    async def ready():
        return Text('Ready')
    gate = Gate(ready)
    target = _target({'What is the status?': gate.reply})

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                hook = _hook(kernel, http)
                case_pass = asyncio.ensure_future(_pass(hook))
                try:
                    await _held(gate, case_pass)
                    assert products.store().status(wid)['spec_current'] == 1
                    run = await asyncio.wait_for(_turn(api, kernel, wid, 'p38-rebuild'), 20)
                    await asyncio.wait_for(_approve(api, kernel, run, 'p38-rebuild'), 20)
                    assert products.store().status(wid)['spec_current'] == 2, 'the rebuild committed during the case'
                    assert not case_pass.done()
                finally:
                    gate.release.set()
                assert await asyncio.wait_for(case_pass, 120) == []
                # the drive found the committed build changed (current(): a guard's fixed sentence) and did not finish
                assert hook._reasons[job.evaluation_id][0] == 'evaluation current committed target changed', hook._reasons
                # nothing was recorded for the case in flight (the platform pack's cases ran first and are recorded)
                journal = await _journal(kernel, job)
                assert journal and [item for item in journal if item.claim.case_index == _index(job, CASE)
                                    and item.grade is not None] == [], journal
                assert await _report(kernel, job) is None
                # the scanner then closes the job superseded (P11): a closing starter starts no model call, only settles the
                # run that was in flight from its own durable evidence, and the report stays pinned to the old build
                calls = len(target.requests)
                hook._failures.clear()
                assert [(item.evaluation_id, closing) for item, closing in await hook.candidates()] == [
                    (job.evaluation_id, 'superseded')]
                await hook.scan()
                assert [item for item in await hook.idle() if item is not None] == []
                report = await _report(kernel, job)
                assert report is not None and await hook.candidates() == [], 'closed for good, no retry'
                assert report.report['pins']['agent_spec_ref'] == job.claim.request.agent_version.model_dump(mode='json')
                assert len(target.requests) == calls, 'the closing starter made no model call'
    run_async(scenario())

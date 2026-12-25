"""The self-test a build card promised starts by itself when the approved build stands and nobody started it.

The card says that its one approval covers building the agent and testing it. A turn that built the version and ended without calling
`eval_run` left that promise unkept: whether the test ran was the model's choice. The scanner's pass now starts it under the same
approval, through the admission every self-test shares, once per build; where it cannot start, the client is told why.

No live model: the Brain and the agent under test are scripted (CensusTransport). Postgres tests need the test database.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_autopilot_window import _drive, _execute, _no_deployment_judge  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_improve_after_build import _build_call, _built, _origin
from test_rebuild_selftest import _jobs, _versions
from test_report_after_self_test import _default_card, _inputs, _operations
from test_selftest_evicted import _script
from agentogami.contracts import GuardViolation
from agentogami.hosts.scanner import Scanner
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


async def _pass(kernel):
    """One whole pass of the scanner, as the running host makes it (the drives of the evaluations are held back)."""
    kernel.runtime._evaluation_scan.scan = _nothing
    await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()


async def _nothing():
    return None


async def _publish(api, kernel, wid):
    for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish'):
        await _turn(api, kernel, wid, 'promised-' + name)


async def _rebuilt(api, kernel, wid, key='promised-rebuild'):
    """The client asks for a change, approves its card, and the turn that built ends without a test. Returns (run, approval id)."""
    run = await _turn(api, kernel, wid, key)
    [pending] = (await api.get('/api/approvals', headers=_headers())).json()
    decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                             json={'decision': 'approve', 'revision': pending['revision']})
    assert decided.status_code == 200, decided.text
    [lease] = await kernel.runtime.claim('promised-build', 1)
    assert lease.run_id == run
    await kernel.runtime.execute(lease)
    return run, pending['approval_id'], pending


STARTS_ITSELF = ('not started yet; the platform starts it by itself when this turn ends: the build card the client approved covers it')


def _facts(request):
    """The newest platform facts block of a request (an earlier one of the turn stays above it, as history)."""
    return request.body.decode('utf-8').rsplit('## Platform facts', 1)[1]


async def _records(api, wid):
    transcript = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
    return [part['record'] for message in transcript['messages'] for part in message['parts'] if part['kind'] == 'record']


def _changed(products, wid, text='Answer the supplied case, politely.'):
    return _build_call(products, wid, text)


@pytest.mark.postgres
def test_the_promised_self_test_of_a_rebuilt_agent_starts_once_and_is_reported(brain_api_db, brain_client, tmp_path):
    """The turn builds the new version, writes a note and ends. On the old code no evaluation ever exists for it."""
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], _changed(products, wid),
                                           Text('Built. It has not been self-tested.'), Text('It passed.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            _, approval_id, pending = await _rebuilt(api, kernel, wid)
            # the Brain's words after the build are written from this: the test it would call missing starts by itself
            assert STARTS_ITSELF in _facts(source.requests[-1])
            assert 'self_test_started' not in await _records(api, wid)
            assert 'self_test_follows' not in json.dumps(pending), 'this card promised the test'
            assert await _jobs(kernel, wid) == []
            view = (await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())).json()
            assert (view['self_test_due'], view['self_test']) == (True, None), 'an open page follows the start'
            asked = len(source.requests)
            await _pass(kernel)
            [job] = await _jobs(kernel, wid)
            assert job.claim.approval_id == approval_id
            assert job.claim.request.agent_version.model_dump(mode='json') == products.store().status(wid)['spec_ref']
            published = await _versions(kernel, wid)
            assert (job.claim.request.set_sha256, job.claim.request.fixture_sha256) == (
                published['set']['sha256'], published['fixture']['sha256']), 'the set and world the client already approved'
            assert len(source.requests) == asked, 'no model was asked'
            assert await _origin(kernel, job.claim.run_id) == 'unclassified'
            assert await _operations(kernel, job.claim.run_id) == []
            assert (await _records(api, wid)).count('self_test_started') == 1, 'the conversation says the platform started it'
            # an open page follows this run while it works: its result says that a host drove it, so its own text is never shown as a message
            shown = (await api.get(f'/api/workspaces/{wid}/brain/runs/{job.claim.run_id}', headers=_headers())).json()
            assert shown['status'] == 'completed' and shown['host_started'] is True
            asked_by = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()['latest_run_id']
            spoken = (await api.get(f'/api/workspaces/{wid}/brain/runs/{asked_by}', headers=_headers())).json()
            assert spoken['status'] == 'completed' and 'host_started' not in spoken, 'a turn of the conversation is answered as before'
            await _pass(kernel)
            assert len(await _jobs(kernel, wid)) == 1, 'one self-test per build'
            await _drive(kernel, products, job)
            [report] = await kernel.runtime._evaluation_scan.wake_designers()
            await _execute(kernel, report)
            from agentogami.hosts.autopilot import REPORT_INPUT
            assert (await _inputs(kernel, wid)).count(REPORT_INPUT) == 1, 'the Brain reports the result as ever'
            await _pass(kernel)
            assert len(await _jobs(kernel, wid)) == 1
            assert [kind for kind in await _records(api, wid) if kind.startswith('self_test')] == ['self_test_started', 'self_test']
            assert STARTS_ITSELF not in _facts(source.requests[-1]), 'nothing is due any more'
            view = (await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())).json()
            assert view['self_test'] is None and view['self_test_due'] is False and view['report']['evaluation_id'] == job.evaluation_id
    run_async(scenario())


@pytest.mark.postgres
def test_two_passes_at_once_start_one_and_a_test_the_brain_started_gets_no_second(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), _changed(products, wid), Text('Built.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            await _turn(api, kernel, wid, 'promised-eval')
            [first] = await _jobs(kernel, wid)
            assert 'self_test_started' not in await _records(api, wid), 'a test the Brain started is said by its own call'
            await _pass(kernel)
            assert [job.evaluation_id for job in await _jobs(kernel, wid)] == [first.evaluation_id], 'the Brain started it itself'
            await _rebuilt(api, kernel, wid)
            scan = kernel.runtime._evaluation_scan
            await asyncio.gather(scan.start_promised_tests(), scan.start_promised_tests())
            await _pass(kernel)
            assert len(await _jobs(kernel, wid)) == 2
    run_async(scenario())


@pytest.mark.postgres
def test_a_card_that_promised_no_test_starts_none_and_says_so(brain_api_db, brain_client, tmp_path, monkeypatch):
    """An agent the test world cannot build: the card does not carry the promise, and the platform starts nothing."""
    from agentogami.hosts import quality_evidence
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], _changed(products, wid), Text('Built.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            monkeypatch.setattr(quality_evidence, 'world_unsupported', lambda spec, **_: ['capability deep_search'])
            _, _, pending = await _rebuilt(api, kernel, wid)
            assert 'self_test_follows' in json.dumps(pending), pending
            before = await _inputs(kernel, wid)
            await _pass(kernel)
            assert await _jobs(kernel, wid) == [] and await _inputs(kernel, wid) == before, 'no run, no test'
            view = (await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())).json()
            assert (view['self_test_due'], view['self_test']) == (False, None)
    run_async(scenario())


@pytest.mark.postgres
def test_a_promise_that_cannot_be_kept_is_told_in_the_conversation_the_facts_and_the_tests_page(brain_api_db, brain_client, tmp_path):
    """No test questions exist: the start is refused, the Tests page says why, and the Brain gets one turn with the reason in its facts.
    That turn makes the questions and ends again without a test: the platform then starts it."""
    from agentogami.hosts.promised_test import PLAIN, UNTESTED_EVENT, UNTESTED_INPUT
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    script = _script(products, wid, shared, settings)
    calls = [item for item in script[2:-2] if isinstance(item, ToolCall)]
    source = CensusTransport('anthropic', [*script[:2], *calls, Text('The test questions are ready.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            await _pass(kernel)
            assert await _jobs(kernel, wid) == []
            view = (await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())).json()
            assert view['self_test'] == {'evaluation_id': None, 'state': 'not_started', 'reason': PLAIN['no_test_set'],
                                         'retrying': False}
            await _pass(kernel)      # the refusal is answered by one turn of the Brain
            assert (await _inputs(kernel, wid)).count(UNTESTED_INPUT) == 1
            asked = len(source.requests)
            [lease] = await kernel.runtime.claim('promised-turn', 1)
            assert await _origin(kernel, lease.run_id) == 'unclassified', "never a person's message"
            await kernel.runtime.execute(lease)
            body = source.requests[asked].body.decode('utf-8')
            assert UNTESTED_INPUT in body and 'not started: ' + PLAIN['no_test_set'] in body
            assert STARTS_ITSELF not in body, 'without questions it would not start: the Brain is not told that it will'
            last = _facts(source.requests[-1])     # the questions and the test data are there now
            assert STARTS_ITSELF in last and 'not started: ' + PLAIN['no_test_set'] not in last
            transcript = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
            parts = [part for message in transcript['messages'] for part in message['parts']]
            assert sum(part.get('event') == UNTESTED_EVENT for part in parts) == 1
            assert not any(part.get('text') == UNTESTED_INPUT for part in parts)
            await _pass(kernel)
            [job] = await _jobs(kernel, wid)
            assert (await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())).json()['self_test'] is None
            for _ in range(3):
                await _pass(kernel)
            assert len(await _jobs(kernel, wid)) == 1 and (await _inputs(kernel, wid)).count(UNTESTED_INPUT) == 1
    run_async(scenario())


@pytest.mark.postgres
def test_without_room_in_the_budget_nothing_starts_and_the_words_say_so_once(brain_api_db, brain_client, tmp_path):
    """The shared admission still decides: today's room is used up. The build, its set and its receipts are left as they were."""
    from agentogami.hosts.promised_test import UNTESTED_INPUT
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], _changed(products, wid), Text('Built.'),
                                           Text('The test could not run today.')])

    async def used_up(principal):
        return (0, None)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            await _rebuilt(api, kernel, wid)
            evaluation = kernel._quality_evaluation
            evaluation.day_room_of = used_up
            evaluation.answer_need = lambda spec: SimpleNamespace(amount=1000, currency='USD')
            from agentogami.capabilities.quality.tables import drafts

            async def receipts():
                async with kernel.host.engine.connect() as conn:
                    return sorted((await conn.execute(select(drafts.c.draft_id).where(drafts.c.workspace_id == wid))).scalars().all())
            before = await receipts()
            await _pass(kernel)
            assert await _jobs(kernel, wid) == [] and await receipts() == before, 'a refused start leaves nothing behind'
            reason = (await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())).json()['self_test']['reason']
            assert 'today' in reason or 'day' in reason, reason
            await _pass(kernel)
            [lease] = await kernel.runtime.claim('promised-turn', 1)
            await kernel.runtime.execute(lease)
            assert reason in source.requests[-1].body.decode('utf-8')
            for _ in range(4):
                await _pass(kernel)
            assert await _jobs(kernel, wid) == [] and (await _inputs(kernel, wid)).count(UNTESTED_INPUT) == 1, 'told once'
            view = (await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())).json()
            assert view['self_test_due'] is False and view['self_test']['reason'] == reason, 'it rests, and still says why'
    run_async(scenario())


@pytest.mark.postgres
def test_a_self_test_that_only_claims_to_be_the_promised_one_is_refused(brain_api_db, brain_client, tmp_path):
    """The attacks on the starter's proof: a claim with another run, approval or digest, and a source run that is a person's message with
    the same words, another conversation's, another worker's or not the one that named this evaluation."""
    from agentogami.hosts.promised_test import PROMISED_INPUT, promised_key, promised_op_id, promised_result, require_promised_source
    from agentogami.kernel.policy import scope_of
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], _changed(products, wid), Text('Built.'),
                                           Text('I cannot do that by myself.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            await _rebuilt(api, kernel, wid)
            await _pass(kernel)
            [job] = await _jobs(kernel, wid)
            typed = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                   json={'input': PROMISED_INPUT, 'request_key': 'typed'})
            assert typed.status_code == 202, typed.text
            await _execute(kernel, typed.json()['run_id'])
            async with kernel.host.units(scope_of(_who(settings.client_id))) as uow:
                run = await uow.runs.get(job.claim.run_id)
                person = await uow.runs.get(typed.json()['run_id'])
                await require_promised_source(uow, job, run)      # the real one is accepted
                claim = job.claim
                forged = [(job.model_copy(update={'claim': claim.model_copy(update=change)}), run) for change in (
                    {'approval_id': 'approval_other'}, {'digest': 'sha256:' + '0' * 64}, {'idempotency_key': 'other'},
                    {'op_id': 'route:' + claim.run_id})]
                forged += [(job, run.model_copy(update=change)) for change in (
                    {'session_id': 'agent:' + wid}, {'result': promised_result('another')}, {'input': 'Run it.'},
                    {'parent_run_id': 'run_parent'})]
                forged.append((job.model_copy(update={'claim': claim.model_copy(update={'run_id': person.run_id,
                    'op_id': promised_op_id(person.run_id), 'idempotency_key': promised_key(person.run_id)})}),
                    person.model_copy(update={'result': promised_result(job.evaluation_id)})))
                for item, source_run in forged:
                    with pytest.raises(GuardViolation):
                        await require_promised_source(uow, item, source_run)
    run_async(scenario())


def test_what_a_build_gets_next_is_bounded():
    from datetime import datetime, timedelta, timezone
    from agentogami.hosts.promised_test import MAX_TRIES, REFUSED, next_step
    start = datetime(2027, 1, 1, tzinfo=timezone.utc)

    def at(minute, result=None, status='completed'):
        return {'status': status, 'result': result, 'created_at': start + timedelta(minutes=minute)}
    refused, lost = at(1, REFUSED + 'why'), at(1, status='failed')
    assert next_step([], None) == 'start'
    assert next_step([lost], None) == 'start' and next_step([lost] * MAX_TRIES, None) is None
    assert next_step([refused], None) == 'tell'
    assert next_step([refused], at(2)) == 'start', "once more after the Brain's turn"
    assert next_step([refused, at(3, REFUSED + 'why')], at(2)) is None, 'then it rests'

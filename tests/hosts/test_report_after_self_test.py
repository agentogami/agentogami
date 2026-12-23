"""After every self-test the Brain reports it in the conversation (D-893).

Fixing by itself is off by default, so a finished self-test left only a row and buttons on the screen and the Brain said nothing
until the person wrote. Now the host starts ONE turn of the Brain when a self-test ends and no autopilot window is open for it
(the wake's own path, `Runtime._start_host_continuation`): it says the result, what failed and what it suggests. The turn is a
report: its scope holds two reads, so a write, a build or a test asked for in it is refused by dispatch and recorded. With the
window open the wake runs as before and no report follows it.

No live model: the Brain and the agent under test are scripted (CensusTransport). Postgres tests need the test database.
"""
import asyncio
import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_autopilot_window import (_admitted_origin, _drive, _drive_baseline_and_wake, _execute, _fixture, _no_deployment_judge,  # noqa: F401
                                   _tasks, _tool_results, _woken_runs)
from test_brain_mounting_union import _serve, _turn
from test_improve_after_build import _build_call
from test_rebuild_selftest import _jobs
from test_selftest_evicted import _script
from agentogami.hosts import autopilot, improve_after_build
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

REPORT = 'The self-test ended: the status question was not answered. You can go live now, or let me fix it.'


def _default_card(*args):
    """The starter's workspace with fixing by itself never turned on (the default), and an owner who holds the task reads beside
    the task writes, as every deployment's sign-in grants them."""
    settings, client, *rest = _fixture(*args, window=False)
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'tasks.read')})
    identity = client.deploy.identity.model_copy(update={'tokens': (owner, *others)})
    return settings, replace(client, deploy=client.deploy.model_copy(update={'identity': identity})), *rest


def _offered(request):
    return {tool['name'] for tool in json.loads(request.body).get('tools', [])}


async def _denied(kernel, run_id):
    """Dispatch's own record of each call it refused in the run."""
    from agentogami.kernel.state import tables
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.outbox_events.c.payload).where(tables.outbox_events.c.run_id == run_id,
            tables.outbox_events.c.type == 'tool.denied').order_by(tables.outbox_events.c.seq))).scalars().all()


async def _operations(kernel, run_id):
    from agentogami.kernel.state import tables
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.operations.c.tool).where(tables.operations.c.run_id == run_id))).scalars().all()


async def _inputs(kernel, wid):
    from agentogami.kernel.state import tables
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.runs.c.input).where(tables.runs.c.session_id == f'brain:{wid}')
                .order_by(tables.runs.c.created_at))).scalars().all()


def test_the_report_text_is_a_platform_event_and_never_one_of_the_turns_that_may_write():
    text = autopilot.REPORT_INPUT
    assert text.startswith('[Platform event, not a message from the client]')
    assert 'go live' in text and 'designer' not in text
    assert text not in improve_after_build.PLATFORM_INPUTS, 'no workbench exception'
    assert autopilot.REPORT_KEY != autopilot.WAKE_KEY


@pytest.mark.postgres
def test_a_finished_self_test_without_the_window_gets_one_report_in_the_conversation(brain_api_db, brain_client, tmp_path):
    """The default card (fixing by itself off): the self-test ends, the scanner's pass starts one turn of the Brain, whose answer is
    an ordinary message; the platform's text is an event. On the old code nothing starts a turn."""
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
                                           ToolCall('read_agent_quality', {}), Text(REPORT)])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            committed = products.store().status(wid)['spec_ref']
            view = (await api.get(f'/api/workspaces/{wid}/designer/autopilot', headers=_headers())).json()
            assert (view['bound'], view['open'], view['wake']) == (False, False, 'report'), 'Studio waits for the report'
            [run_id] = await kernel.runtime._evaluation_scan.wake_designers()
            assert await autopilot.wake_due(kernel, products) == [], 'one report per finished self-test'
            assert await improve_after_build.continue_due(kernel, products) == []
            assert await _admitted_origin(kernel, run_id) == 'unclassified', "never a person's message"
            asked = len(source.requests)
            await _execute(kernel, run_id)
            # its reads and the question card, and no "recommend Work" in place of an answer
            assert _offered(source.requests[asked]) - {'final_result'} == autopilot.REPORT_TOOLS
            # what the engine recorded reaches the Brain: the evaluation with its counts, and each case that did not pass with why
            body = source.requests[asked].body.decode('utf-8')
            assert autopilot.REPORT_INPUT in body and job.evaluation_id in body
            read = json.dumps(_tool_results(source)[-1])
            assert 'failed_cases' in read and 'What is the status?' in read, read
            transcript = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
            parts = [part for message in transcript['messages'] for part in message['parts']]
            assert sum(part.get('kind') == 'event' and part.get('event') == autopilot.REPORT_EVENT for part in parts) == 1
            assert not any(part.get('text') == autopilot.REPORT_INPUT for part in parts)
            assert sum(part.get('kind') == 'text' and part.get('text') == REPORT for part in parts) == 1
            assert products.store().status(wid)['spec_ref'] == committed
            assert [item.evaluation_id for item in await _jobs(kernel, wid)] == [job.evaluation_id]
            view = (await api.get(f'/api/workspaces/{wid}/designer/autopilot', headers=_headers())).json()
            assert view['wake'] is None
    run_async(scenario())


@pytest.mark.postgres
def test_the_report_turn_is_told_that_the_plans_live_place_is_taken(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The report suggested going live, and that no other agent need be stopped, while the panel said the plan's one place was taken. The
    turn now holds the panel's own fact. The name of the agent that has the place stays out of every turn of this one: a design
    conversation is erased with its own workspace, so another agent's name must never be stored in it."""
    from types import SimpleNamespace
    from agentogami.hosts import agent_home
    from brain.phases import live_place_fact
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), Text(REPORT)])
    real = agent_home.home_agents

    async def with_another_live(*args, **kwargs):
        found = await real(*args, **kwargs)
        [mine] = found.agents
        other = mine.model_copy(update={'workspace_id': 'ws_0000000000aa', 'name': 'Menu helper', 'status': 'live', 'live_version': 1})
        return found.model_copy(update={'agents': (mine, other)})
    monkeypatch.setattr(agent_home, 'home_agents', with_another_live)

    async def one_place(tenant_id):
        return 1

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            object.__setattr__(kernel, '_billing', SimpleNamespace(live_agents_allowed=one_place))
            shared['kernel'] = kernel
            await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            [run_id] = await kernel.runtime._evaluation_scan.wake_designers()
            asked = len(source.requests)
            await _execute(kernel, run_id)
            body = source.requests[asked].body.decode('utf-8')
            assert autopilot.REPORT_INPUT in body
            assert live_place_fact((1, 1)) in body
            assert not any(b'Menu helper' in request.body for request in source.requests)
    run_async(scenario())


@pytest.mark.postgres
def test_the_report_turn_cannot_write_build_or_test_and_each_refusal_is_recorded(brain_api_db, brain_client, tmp_path):
    """The attack: the model asks for a build of a changed design, a test and a write in the report turn. Dispatch refuses each one and
    records it; no operation, card, evaluation or build comes from it."""
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)

    async def evaluate(_):
        request = shared['baseline'].claim.request.model_dump(mode='json')
        return ToolCall('eval_run', {key: request[key] for key in ('workspace_id', 'set_version', 'set_sha256', 'fixture_version',
            'fixture_sha256', 'agent_version', 'total_limits', 'case_limits')})

    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
        _build_call(products, wid, 'Answer the supplied case in two short lines.'), evaluate,
        ToolCall('record_needs', {'statements': 'S1: Answer questions about the status.'}), Text(REPORT)])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            committed = products.store().status(wid)['spec_ref']
            [run_id] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, run_id)
            denied = [payload['tool'] for payload in await _denied(kernel, run_id)]
            assert denied == ['brain.build_agent', 'eval_run', 'record_needs'], (denied, _tool_results(source)[-3:])
            assert await _operations(kernel, run_id) == []
            assert (await api.get('/api/approvals', headers=_headers())).json() == [], 'no card'
            assert [item.evaluation_id for item in await _jobs(kernel, wid)] == [job.evaluation_id], 'no test'
            assert products.store().status(wid)['spec_ref'] == committed, 'no build'
    run_async(scenario())


@pytest.mark.postgres
def test_with_the_window_open_the_wake_runs_and_no_report_follows(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), Text('Nothing to fix.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            [run_id] = await autopilot.wake_due(kernel, products)
            asked = len(source.requests)
            await _execute(kernel, run_id)
            assert 'eval_run' in _offered(source.requests[asked]), 'the wake keeps its tools'
            assert await autopilot.wake_due(kernel, products) == []
            inputs = await _inputs(kernel, wid)
            assert inputs.count(autopilot.WAKE_INPUT) == 1 and autopilot.REPORT_INPUT not in inputs
    run_async(scenario())


@pytest.mark.postgres
def test_the_report_waits_for_a_busy_conversation_and_two_passes_at_once_start_one(brain_api_db, brain_client, tmp_path):
    """A turn the person started before the test ended holds the conversation: nothing starts and nothing is lost; when it ends the
    report comes, once, whichever worker's pass is first."""
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), Text('Still running.'), Text(REPORT)])

    async def scenario():
        from test_selftest_evicted import _built_and_admitted
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            sent = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                  json={'input': 'Is it done?', 'request_key': 'person-during'})
            assert sent.status_code == 202, sent.text
            await _drive(kernel, products, job)
            assert await autopilot.wake_due(kernel, products) == [], 'the conversation is busy'
            assert (await _tasks(kernel))['self-test']['waiting_reason'] == autopilot.REPORT_MARK + job.evaluation_id
            await _execute(kernel, sent.json()['run_id'])
            first, second = await asyncio.gather(autopilot.wake_due(kernel, products), autopilot.wake_due(kernel, products))
            assert len(set(first) | set(second)) == 1, (first, second)
            assert (await _inputs(kernel, wid)).count(autopilot.REPORT_INPUT) == 1
    run_async(scenario())


@pytest.mark.postgres
def test_a_person_who_already_spoke_after_the_test_gets_no_report(brain_api_db, brain_client, tmp_path):
    """As for the wake: the person's own turn after the end read the result; no second message about it."""
    settings, client, products, wid, shared, _ = _default_card(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), Text('Here is the result.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            await _turn(api, kernel, wid, 'person-after')
            assert await autopilot.wake_due(kernel, products) == []
            assert (await _tasks(kernel))['self-test']['waiting_reason'] is None
            assert autopilot.REPORT_INPUT not in await _inputs(kernel, wid)
    run_async(scenario())


def test_the_report_is_told_the_clients_language():
    """The report turn's own input is the platform's English text, so the facts name the language the client wrote in."""
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    from agentogami.hosts.brain import _with_language
    said = ModelRequest(parts=[UserPromptPart('لطفاً یک دستیار برای پاسخ به مشتری‌های فروشگاه من بساز')])
    event = ModelRequest(parts=[UserPromptPart(autopilot.REPORT_INPUT)])
    assert _with_language(None, [said, event]) == 'The client writes in Persian.'
    assert _with_language(None, [said]) is None, 'no other turn gets a new line'


@pytest.mark.postgres
def test_a_test_that_ends_after_the_window_closed_is_reported(brain_api_db, brain_client, tmp_path):
    """The window closed (its budget was used up by the first self-test, whose end woke the Brain once); the self-test the person's
    turn starts afterwards ends with no window open, so it is reported."""
    from test_self_test_task_end import _admit_two_evaluations, _build_and_publish, _job_and_task
    settings, client, products, wid, shared, source = _admit_two_evaluations(brain_api_db, brain_client, tmp_path, 40_240)
    replies = list(source._replies)
    source = CensusTransport('anthropic', [*replies[:-2], Text('The budget is used up.'), *replies[-2:], Text(REPORT)])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _build_and_publish(api, kernel, wid, shared, 'closed')
            first, _ = await _job_and_task(kernel, settings, wid, nth=0)
            assert (await _drive(kernel, products, first)).report['incomplete_reason'] == 'cap_reached'
            [woken] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, woken)
            await _turn(api, kernel, wid, 'closed-again')
            [second] = [job for job in await _jobs(kernel, wid) if job.evaluation_id != first.evaluation_id]
            await _drive(kernel, products, second)
            [reported] = await autopilot.wake_due(kernel, products)
            inputs = await _inputs(kernel, wid)
            assert inputs.count(autopilot.WAKE_INPUT) == 1 and inputs.count(autopilot.REPORT_INPUT) == 1
            assert reported != woken
    run_async(scenario())

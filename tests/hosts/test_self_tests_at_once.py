"""Two self-tests of one client run at the same time, beside the owner's conversation, and none of them loses a question.

Every claim, admission and finish of every question of a client takes the client's one task-controls lock, whichever agent it tests, and
a waiter gets 2 s. The agents under test and the Brain are scripted (CensusTransport); the locks and the database are real.
"""
import asyncio
import json

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_autopilot_window import _drive, _no_deployment_judge  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_evaluation_route import _fixture, _jobs, _post, _published
from test_selftest_evicted import _script
from test_self_test_lock_work import _statements
from agentogami.capabilities.quality.tables import evaluation_attempts, evaluation_attempt_states, evaluation_reports
from agentogami.hosts.quality_starter import QualityCaseStarter
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

QUESTIONS = ('What is the status?', 'Is it done?', 'And now?')


def _questions(script):
    for call in script:
        payload = getattr(call, 'args', {}).get('payload', {})
        if 'cases' in payload:
            payload['cases'] = [{**payload['cases'][0], 'input': question} for question in QUESTIONS]
    return script[:-2]


@pytest.mark.postgres
def test_two_self_tests_of_one_client_at_once_beside_a_conversation_lose_no_question(brain_api_db, brain_client, tmp_path):
    settings, client, products, first, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    second = products.create(_who(settings.client_id))
    products.store().write_file(second, 'design/proposed-spec.json', json.dumps(
        {'v': 1, 'toggles': {}, 'system_prompt': 'Answer the other case.', 'dials': {'max_cost_usd': 0.5}}), authority='brain')
    agents = (first, second)
    source = CensusTransport('anthropic', [*(item for wid in agents for item in _questions(_script(products, wid, shared, settings))),
                                           *[Text('Noted.')] * 40])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            for wid in agents:
                await _published(api, kernel, wid, 'at-once-' + wid)
                assert (await _post(api, wid, 'at-once-' + wid)).status_code == 202
            [one], [two] = [await _jobs(kernel, wid) for wid in agents]

            async def step(job):
                """The statements of one step of a question of `job`, sent by this task only."""
                async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http:
                    async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                        async def current():
                            async with case._build_read(), case.target.host.units(scope_of(case.principal)) as uow:
                                await case.current(uow)
                        await current()   # the first proof of the conversation is made once
                        return await _statements(kernel, current)
            alone, talked = await step(two), 0

            async def talk():
                nonlocal talked
                while not tests.done():
                    await _turn(api, kernel, first, f'beside-{talked}')
                    talked += 1

            async def both():
                running = asyncio.ensure_future(_drive(kernel, products, one))
                assert await step(two) == alone, 'a step of one test reads nothing more because another test runs'
                assert not running.done(), 'the second test starts while the first runs'
                await asyncio.gather(running, _drive(kernel, products, two))
            tests = asyncio.ensure_future(both())
            await asyncio.gather(tests, talk())
            assert talked, 'the conversation went on beside the tests'

            async with kernel.host.engine.connect() as conn:
                for job in (one, two):
                    mine = evaluation_attempts.c.evaluation_id == job.evaluation_id
                    claims = (await conn.execute(select(evaluation_attempts.c.claim).where(mine))).scalars().all()
                    assert len(claims) >= len(QUESTIONS)
                    assert all(claim['retry'] == 0 for claim in claims), 'no question had to be asked a second time'
                    states = (await conn.execute(select(evaluation_attempt_states).where(
                        evaluation_attempt_states.c.evaluation_id == job.evaluation_id))).mappings().all()
                    assert len(states) == len(claims) and {row['phase'] for row in states} == {'finished'}
                    assert all(row['outcome']['result'] != 'invalid' for row in states), [row['outcome'] for row in states]
                    runs = (await conn.execute(select(tables.runs.c.status, tables.runs.c.result).where(
                        tables.runs.c.run_id.in_([row['run_id'] for row in states])))).all()
                    assert len(runs) == len(states) and {row.status for row in runs} == {'completed'}
                    [phase] = (await conn.execute(select(evaluation_reports.c.phase).where(
                        evaluation_reports.c.evaluation_id == job.evaluation_id))).scalars().all()
                    assert phase == 'completed'
    run_async(scenario())

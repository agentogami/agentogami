"""P13 (live gate 5 on 9f8a42b8): an eval_run whose limits a model sent as JSON integers could never start.

The starter compared the operation's stored arguments (the model's JSON: `"active_time_s": 120`) with the claim's request
(validated at admission: `120.0`) byte for byte, so "evaluation exact consumed build approval unavailable" refused every
such job forever. The stored arguments are now validated the same way first. When a self-test cannot start, the
designer's status line and the report card say so, with the guard's own reason. No live model: the designer and the
agent are scripted; the eval call carries integer limits exactly as a model sends them.
"""
import json

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_starter import _fixture
from test_rebuild_selftest import _report
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """These tests prove the evaluation mechanics (journal, attempts, recovery, request counts) with code-graded cases and
    no judge. 's deployment judge default (pinned on a set staged without one) would add judge attempts to every
    undecided case, so it is switched off here; the judged chain is tests/ladder/test_tools_only_chain.py."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)

# exactly as a model's tool call carries them: every number a JSON integer
TOTAL = {'model_requests': 20, 'tool_calls': 20, 'active_time_s': 600, 'policy_denials': 8, 'spend': 1000000}
CASE = {'model_requests': 2, 'tool_calls': 2, 'active_time_s': 120, 'policy_denials': 1, 'spend': 100000}


def _int_script(products, wid, shared, settings, *tail):
    replies = _script(products, wid, shared, settings)
    evaluate = replies[-2]

    async def with_ints(sent):
        call = await evaluate(sent)
        return ToolCall(call.name, {**call.args, 'total_limits': dict(TOTAL), 'case_limits': dict(CASE)})
    return [*replies[:-2], with_ints, Text('Admitted'), *tail]


@pytest.mark.postgres
def test_a_self_test_admitted_with_integer_limits_starts_and_completes(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _int_script(products, wid, shared, settings))
    target = CensusTransport('anthropic', [Text('Ready')] * 12)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            from agentogami.kernel.state import tables
            from sqlalchemy import select
            async with kernel.host.engine.connect() as conn:
                args = (await conn.execute(select(tables.operations.c.args).where(
                    tables.operations.c.op_id == job.claim.op_id))).scalar_one()
            assert type(args['case_limits']['active_time_s']) is int, 'the stored call carries the integer as sent'
            assert type(job.claim.request.case_limits.active_time_s) is float
            hook = kernel.runtime._evaluation_scan
            async with httpx.AsyncClient(transport=target) as http:
                hook.http_client = http
                await hook.scan()
                assert [item for item in await hook.idle() if item is not None] == []
                assert not hook._failures, hook._reasons
            report = await _report(kernel, job)
            assert report is not None and report.phase == 'completed', report
    run_async(scenario())


@pytest.mark.postgres
def test_a_self_test_that_cannot_start_is_a_fact_on_the_status_line_and_the_report_card(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """P13 (2): the drive's guard refuses (here: the stored call no longer matches its claim); the designer's next status
    line and the Quality report card state that the self-test did not start, and why."""
    from agentogami.hosts import quality_starter
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _int_script(products, wid, shared, settings, Text('Waiting')))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            monkeypatch.setattr(quality_starter, '_same_request', lambda args, request: False)
            hook = kernel.runtime._evaluation_scan
            async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http:
                hook.http_client = http
                await hook.scan()
                await hook.idle()
            reason = 'evaluation exact consumed build approval unavailable'
            assert hook._reasons[job.evaluation_id] == (reason, False)
            view = (await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())).json()
            assert view['self_test'] == {'evaluation_id': job.evaluation_id, 'state': 'not_started',
                                         'reason': reason, 'retrying': True}, view
            from test_brain_mounting_union import _turn
            await _turn(api, kernel, wid, 'p13-status')
            body = source.requests[-1].body.decode('utf-8')
            assert f'Self-test not started: {reason}.' in body, body[-3000:]   # 's facts block; the host still retries it
    run_async(scenario())

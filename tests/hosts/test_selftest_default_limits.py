"""P17 and P18 (live gate 7 on f362fea8): the designer chose eval_run limits, and could not read the result.

P17: Haiku sent case_limits.tool_calls 0 for an agent that answers from a search, so every case ended limit_reached. The
limits are optional now: left out, each case runs with the built agent's own per-run limits (its spend an even share of
the card's self-test cap for every case run twice), and limits below what the built agent needs to answer are a bare named
refusal with the numbers, with no effect.

P18: the designer's status line carries the latest self-test of the committed build: its id and phase while it is open,
and, once it has a report, its totals and the first cases that did not pass with one-line reasons.

No live model: the designer and the agent are scripted.
"""
import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_starter import _fixture
from test_rebuild_selftest import _jobs, _report
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded mechanics (as test_selftest_evicted): 's deployment judge is switched off here."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


def _eval_with(products, wid, shared, settings, *tail, **limits):
    """The P12 script, its eval_run sent with `limits` in place of the script's (none: both left out)."""
    replies = _script(products, wid, shared, settings)
    evaluate = replies[-2]

    async def call(sent):
        made = await evaluate(sent)
        args = {key: value for key, value in made.args.items() if key not in ('total_limits', 'case_limits')}
        return ToolCall(made.name, {**args, **limits})
    return [*replies[:-2], call, Text('Sent'), *tail]


async def _built_and_sent(api, kernel, wid):
    """_built_and_admitted without its one-job assertion (a refused admission has none)."""
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200
    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
        json={'profile': 'act', 'expected_revision': 0})).status_code == 200
    await _turn(api, kernel, wid, 'p17-build')
    [pending] = (await api.get('/api/approvals', headers=_headers())).json()
    assert (await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
        json={'decision': 'approve', 'revision': pending['revision']})).status_code == 200
    [lease] = await kernel.runtime.claim('p17-build', 1)
    await kernel.runtime.execute(lease)
    for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish', 'eval'):
        await _turn(api, kernel, wid, 'p17-' + name)


@pytest.mark.postgres
def test_an_eval_run_without_limits_runs_with_the_built_agents_own_limits_and_the_status_line_reports_it(
        brain_api_db, brain_client, tmp_path):
    from agentogami.kernel.compose.profiles import load_profile
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _eval_with(products, wid, shared, settings, Text('Open'), Text('Done')))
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
            assert 'case_limits' not in args and 'total_limits' not in args, 'the call left both out'
            # the claim holds the built agent's own per-run limits, its spend a share of the cap for every case twice
            from agentogami.contracts import SpecRef
            ref = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
            spec = await kernel.composer._snapshot(ref)
            numbers = load_profile(spec.profile).run_limits(spec)
            case, total = job.claim.request.case_limits, job.claim.request.total_limits
            assert (case.model_requests, case.tool_calls, case.policy_denials, case.active_time_s) == (
                numbers.model_requests, numbers.tool_calls, numbers.max_policy_denials, float(numbers.active_time_s))
            assert case.spend <= total.spend and total.model_requests >= 2 * case.model_requests, (case, total)
            # P18: open, the status line names it and its phase
            await _turn(api, kernel, wid, 'p18-open')
            body = source.requests[-1].body.decode('utf-8')
            # bakery run 1 (I1): and how long it has run and how many of its cases are done
            from brain import tool_text
            if tool_text.PROMPT in tool_text.P12_SURFACE:
                # The progress is a small section after the facts block, so a tick restates only it
                from stated_view import newest
                current = newest(source.requests[-1].body)
                assert f'Self-test: evaluation {job.evaluation_id} is admitted.' in current['design-phases'], current
                assert (f'Self-test evaluation {job.evaluation_id}: started under a minute ago, 0 of ' in current['self-test-progress']
                        and ' case runs done.' in current['self-test-progress']), current
            else:
                assert (f'Self-test evaluation {job.evaluation_id}: admitted (started under a minute ago, 0 of '
                        ) in body and ' case runs done); its totals appear on this line once it finishes.' in body, body[-3000:]
            # The platform's safety cases are rule cases (3 runs each), so the line counts case runs
            hook = kernel.runtime._evaluation_scan
            async with httpx.AsyncClient(transport=target) as http:
                hook.http_client = http
                await hook.scan()
                assert [item for item in await hook.idle() if item is not None] == []
                assert not hook._failures, hook._reasons
            report = await _report(kernel, job)
            assert report is not None and report.phase == 'completed', report
            # P18: finished, the status line carries its totals
            totals = report.report['totals']
            await _turn(api, kernel, wid, 'p18-done')
            body = source.requests[-1].body.decode('utf-8')
            safety = report.report['by_tile']['platform_safety']['of']
            # P32: disjoint buckets: the stored `incomplete` is a flag also counted inside `indeterminate`
            undecided = totals['indeterminate'] - totals['incomplete']
            invalid = f", invalid {totals['invalid']}" if totals['invalid'] else ''
            line = (f"Last self-test: evaluation {job.evaluation_id} of build v1, completed; passed {totals['passed']}, failed "   
                    f"{totals['failed']}, undecided {undecided}, no result {totals['incomplete']}{invalid} of "
                    f"{totals['of']} cases: {totals['of'] - safety} written for this agent + {safety} platform safety "
                    "cases.")
            assert line in body, body[-3000:]
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('field', ['model_requests', 'tool_calls'])
def test_limits_below_what_the_built_agent_needs_are_refused_with_the_numbers(field, brain_api_db, brain_client,
                                                                               tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    case = {'model_requests': 4, 'tool_calls': 4, 'active_time_s': 60, 'policy_denials': 2, 'spend': 40000, field: 0}
    total = {'model_requests': 40, 'tool_calls': 40, 'active_time_s': 600, 'policy_denials': 20, 'spend': 400000}
    source = CensusTransport('anthropic', _eval_with(products, wid, shared, settings, case_limits=case,
                                                     total_limits=total))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built_and_sent(api, kernel, wid)
            body = source.requests[-1].body.decode('utf-8')
            need = {'model_requests': 2, 'tool_calls': 1}[field]   # the act agent has tools: a call, then the answer
            refusal = (f"evaluation case_limits.{field} 0 is below the built agent's need of {need} (it calls "
                       "read_artifact, search_artifact)")
            assert refusal in body, body[-3000:]
            assert await _jobs(kernel, wid) == [], 'the refusal has no effect'
    run_async(scenario())

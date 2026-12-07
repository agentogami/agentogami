"""H3 (the full-stack run, lane B, 2026-10-18): a host restart between the build and its self-test made the self-test fail
with SpecRejected "candidate task controls differ from deployment". P12 (hosts/quality_applicability.py: the self-test's
applicability check assembles the committed build under its committed proof) fixed it for a composer that dropped the
build's surface (tests/hosts/test_selftest_evicted.py evicts it in the same process). This is the restart shape itself: the
first kernel stops after the build admitted the self-test, a second one (new bootstrap, new composer, nothing assembled)
starts on the same state, and its scanner runs the self-test to a report. No live model: the agent is scripted.
"""
import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_starter import _fixture
from test_rebuild_selftest import _report
from test_selftest_evicted import _built_and_admitted, _no_deployment_judge, _script  # noqa: F401  (autouse: code-graded, no judge)
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_the_self_test_runs_in_a_fresh_process_after_the_host_restarted_between_build_and_self_test(
        brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    assert 'tasks' in client.spec.capabilities, 'the deployment carries task controls, as the live stack does'
    designer = CensusTransport('anthropic', _script(products, wid, shared, settings))
    target = CensusTransport('anthropic', [Text('Ready')] * 12)

    async def scenario():
        async with _serve(settings, client, products, designer) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            assert await _report(kernel, job) is None, 'the self-test has not run yet'
            first = kernel.composer
        # the host restarts: a new bootstrap and a new composer that has assembled nothing
        async with _serve(settings, client, products, CensusTransport('anthropic', [])) as (_api, restarted):
            assert restarted.composer is not first
            hook = restarted.runtime._evaluation_scan
            async with httpx.AsyncClient(transport=target) as http:
                hook.http_client = http
                await hook.scan()
                assert [item for item in await hook.idle() if item is not None] == []
                assert not hook._failures, hook._failures
            report = await _report(restarted, job)
            assert report is not None and report.phase == 'completed', report
    run_async(scenario())

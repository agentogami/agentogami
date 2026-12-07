"""P12 (live gate 4, d-faq p11-gate4-faq ws_e96df95ef756): the self-test drive never started.

The scanner's starter re-derives the set's safety applicability from the committed build's composed tools
(hosts/quality_applicability.designed_tools). When the composer no longer holds that build's surface (evicted, or a fresh
process), it assembles it again, and the deployment's ceiling refused the designed act agent ("candidate task controls
differ from deployment": the packaged brain deployment has capabilities.tasks, the built agent has none) because the
assembly ran outside the committed proof's allowance (SpecRoutes._approved). The refusal was then swallowed into "this set
was approved for a different agent" and retried forever. No live model: the designer and the agent are scripted.
"""
import hashlib
import json
import logging

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_starter import _fixture
from test_rebuild_selftest import CASE_LIMITS, TOTAL, _jobs, _report, _versions
from agentogami.capabilities.quality.models import QualityScope
from agentogami.contracts import SpecRef
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """These tests prove the evaluation mechanics (journal, attempts, recovery, request counts) with code-graded cases and
    no judge. 's deployment judge default (pinned on a set staged without one) would add judge attempts to every
    undecided case, so it is switched off here; the judged chain is tests/ladder/test_tools_only_chain.py."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


def _script(products, wid, shared, settings):
    from agentogami.hosts.test_world import demo_fixture
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        workspace_id=wid)).model_dump(mode='json', by_alias=True)

    async def evaluate(_):
        published = await _versions(shared['kernel'], wid)
        return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref'],
            total_limits=TOTAL, case_limits=CASE_LIMITS))
    replies = [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built')]
    for kind, payload in (('set', {'cases': [CASE], 'settings': {}}), ('fixture', fixture)):
        args = dict(workspace_id=wid, draft_id='self-test', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    return replies + [evaluate, Text('Admitted')]


async def _built_and_admitted(api, kernel, wid):
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200
    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
        json={'profile': 'act', 'expected_revision': 0})).status_code == 200
    run = await _turn(api, kernel, wid, 'p12-build')
    [pending] = (await api.get('/api/approvals', headers=_headers())).json()
    assert (await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
        json={'decision': 'approve', 'revision': pending['revision']})).status_code == 200
    [lease] = await kernel.runtime.claim('p12-build', 1)
    assert lease.run_id == run
    await kernel.runtime.execute(lease)
    for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish', 'eval'):
        await _turn(api, kernel, wid, 'p12-' + name)
    [job] = await _jobs(kernel, wid)
    return job


@pytest.mark.postgres
def test_the_self_test_runs_after_the_composer_dropped_the_committed_builds_surface(brain_api_db, brain_client, tmp_path):
    """With the packaged brain deployment (capabilities.tasks) and the designed act agent (none): the scanner's starter
    assembles the committed build again under its committed proof, the applicability holds, and the self-test runs."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    assert 'tasks' in client.spec.capabilities, 'the deployment carries task controls, as the live stack does'
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))
    target = CensusTransport('anthropic', [Text('Ready')] * 12)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            ref = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
            spec = await kernel.composer._snapshot(ref)
            assert 'tasks' not in spec.capabilities and spec.profile.value == 'act'
            assert kernel.composer.evict(ref) >= 1, 'the composer no longer holds the build (as after a restart)'
            hook = kernel.runtime._evaluation_scan
            async with httpx.AsyncClient(transport=target) as http:
                hook.http_client = http
                await hook.scan()
                assert [item for item in await hook.idle() if item is not None] == []
                assert not hook._failures, hook._failures
            report = await _report(kernel, job)
            assert report is not None and report.phase == 'completed', report
    run_async(scenario())


@pytest.mark.postgres
def test_tools_that_cannot_be_composed_are_named_never_another_agent_and_the_retries_are_bounded(
        brain_api_db, brain_client, tmp_path, monkeypatch, caplog):
    """P12: an applicability that cannot be derived is refused with its own named reason (the error class is logged), not
    "a different agent"; the scanner retries a failing job a bounded number of times, then leaves it."""
    from agentogami.contracts import SpecRejected
    from agentogami.hosts import quality_applicability, quality_scan
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def refused(composer, ref, *, routes=None):
        raise SpecRejected({'refusals': ['candidate task controls differ from deployment']})

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            monkeypatch.setattr(quality_applicability, 'designed_tools', refused)
            hook = kernel.runtime._evaluation_scan
            caplog.set_level(logging.WARNING)
            async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http:
                hook.http_client = http
                for _ in range(quality_scan.MAX_DRIVE_FAILURES + 2):
                    await hook.scan()
                    await hook.idle()
                    count, _ = hook._failures.get(job.evaluation_id, (0, None))
                    hook._failures[job.evaluation_id] = (count, None)   # skip the backoff wait
            assert hook._failures[job.evaluation_id][0] == quality_scan.MAX_DRIVE_FAILURES, 'bounded, never forever'
            logged = '\n'.join(record.getMessage() for record in caplog.records)
            assert quality_applicability.UNDERIVED in logged and quality_applicability.REFUSAL not in logged, logged
            assert 'set applicability could not be derived' in logged and '(SpecRejected)' in logged, logged
            assert 'not retried again by this process' in logged
            assert await _report(kernel, job) is None, 'the job is left open (no durable fact closes it)'
    run_async(scenario())

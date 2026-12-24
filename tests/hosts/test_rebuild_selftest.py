"""P11 (live gate 3, d-faq p11-gate3-faq ws_a65526e7a4e4): a rebuild leaves the earlier set and evaluation behind.

The client's later answers made the designer change the design and rebuild (card #2). The published set and the running
evaluation were bound to build v1, and the scanner retried that evaluation forever ("this set was approved for a
different agent", "evaluation current committed target changed"); nothing reached the designer or the client.
Now: the old evaluation is closed as `superseded` (terminal, on its report, no retry); eval_run refuses by name a set
published for an earlier build; the status line says which build the published set is for; publishing the same set
again under the new build's approval makes it that build's first version, and its self-test runs. No live model.
"""
import hashlib
import json

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_starter import _fixture
from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.tables import evaluation_jobs, versions
from agentogami.contracts import GuardViolation
from agentogami.kernel.policy import scope_of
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

TOTAL = dict(model_requests=20, tool_calls=20, active_time_s=600., policy_denials=8, spend=1_000_000)
CASE_LIMITS = dict(model_requests=2, tool_calls=2, active_time_s=60., policy_denials=1, spend=100_000)


async def _versions(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        return {row['kind']: row for row in (await conn.execute(select(versions).where(
            versions.c.workspace_id == wid, versions.c.kind.in_(('set', 'fixture'))))).mappings()}


async def _jobs(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid)
                .order_by(evaluation_jobs.c.evaluation_id))).mappings().all()
    return [evaluation_rows._job(row) for row in rows]


async def _report(kernel, job):
    async with kernel.host.units(scope_of(_who(kernel.spec_ref.client_id))) as uow:
        try:
            return await evaluation_rows.read_report(uow.session, job.claim.scope, job.evaluation_id)
        except GuardViolation:
            return None


@pytest.mark.postgres
def test_a_rebuild_closes_the_old_self_test_and_the_set_published_again_runs_under_the_new_build(
        brain_api_db, brain_client, tmp_path):
    from agentogami.hosts.test_world import demo_fixture
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    first = products.store().read_file(wid, 'design/proposed-spec.json')
    second = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case, politely.',
                         'dials': {'max_cost_usd': 0.5}})
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    payloads = {'set': {'cases': [CASE], 'settings': {}}, 'fixture': fixture}

    def build(content):
        return ToolCall('brain.build_agent', {'workspace_id': wid,
            'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})

    async def rebuild(_):
        products.store().write_file(wid, 'design/proposed-spec.json', second, authority='brain')
        return build(second)

    third = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case, briefly.',
                        'dials': {'max_cost_usd': 0.5}})

    async def rebuild_again(_):
        products.store().write_file(wid, 'design/proposed-spec.json', third, authority='brain')
        return build(third)

    async def evaluate(_):
        published = await _versions(shared['kernel'], wid)
        return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref'],
            total_limits=TOTAL, case_limits=CASE_LIMITS))

    def publish(revision):
        replies = []
        for kind in ('set', 'fixture'):
            args = dict(workspace_id=wid, draft_id='self-test', payload=payloads[kind])
            replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': revision}), Text('Draft'),
                        ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0 if revision is None
                                                             else revision + 1}), Text('Published')]
        return replies
    source = CensusTransport('anthropic', [build(first), Text('Built'), *publish(None), evaluate, Text('Admitted'),
        rebuild, Text('Rebuilt'), evaluate, Text('Refused'), *publish(1), evaluate, Text('Admitted'),
        rebuild_again, Text('Rebuilt again'), Text('Status')])
    target = CensusTransport('anthropic', [Text('Ready')] * 12)

    async def card(api, kernel, run, name):
        [pending] = (await api.get('/api/approvals', headers=_headers())).json()
        assert pending['run_id'] == run
        decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
            json={'decision': 'approve', 'revision': pending['revision']})
        assert decided.status_code == 200, decided.text
        [lease] = await kernel.runtime.claim(name, 1)
        await kernel.runtime.execute(lease)
        return pending

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            v1 = await card(api, kernel, await _turn(api, kernel, wid, 'p11-build'), 'p11-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish', 'eval-v1'):
                await _turn(api, kernel, wid, 'p11-' + name)
            [old] = await _jobs(kernel, wid)
            assert old.claim.approval_id == v1['approval_id']
            v2 = await card(api, kernel, await _turn(api, kernel, wid, 'p11-rebuild'), 'p11-rebuild')
            assert products.store().status(wid)['spec_current'] == 2
            # (a) the old evaluation can never run: the scanner closes it as superseded, terminal, with no retry
            hook = kernel.runtime._evaluation_scan
            async with httpx.AsyncClient(transport=target) as http:
                hook.http_client = http
                assert [(job.evaluation_id, closing) for job, closing in await hook.candidates()] == [
                    (old.evaluation_id, 'superseded')]
                await hook.scan()
                assert [item for item in await hook.idle() if item is not None] == []
                report = await _report(kernel, old)
                assert report is not None and report.phase == 'incomplete'
                assert report.report['incomplete_reason'] == 'superseded', report.report
                assert not hook._failures and await hook.candidates() == [], 'no retry loop'
                # (b) a self-test of the set published for build v1 is refused by name, before any job exists
                published = await _versions(kernel, wid)
                await _turn(api, kernel, wid, 'p11-eval-stale')
                shown = json.dumps(_results(source)[-1])
                assert (f"the self-test set version {published['set']['version_id']} was published for build v1; "
                        "the committed build is v2") in shown, shown
                assert len(await _jobs(kernel, wid)) == 1
                # (c) the status line states which build the published set is for
                body = source.requests[-1].body.decode('utf-8')
                assert (f"Self-test set: version {published['set']['version_id']} (sha256 {published['set']['sha256']}) "
                        "published for build v1; the committed build is v2") in body
                # (d) the same set and world, published again under build v2's approval, are v2's first versions
                for name in ('set-draft-2', 'set-publish-2', 'fixture-draft-2', 'fixture-publish-2'):
                    await _turn(api, kernel, wid, 'p11-' + name)
                again = await _versions(kernel, wid)
                assert {kind: row['version_id'] for kind, row in again.items()} == {
                    kind: row['version_id'] for kind, row in published.items()}, 'the same immutable versions'
                assert all(row['approval_id'] == v1['approval_id'] for row in again.values()), 'immutable rows'
                body = source.requests[-1].body.decode('utf-8')
                assert (f"Self-test set: version {published['set']['version_id']} (sha256 {published['set']['sha256']}) "
                        "published for build v2") in body
                # The earlier status line stays where it was stated; the newest statement is the v2 one
                assert body.rindex("published for build v2") > body.rindex(
                    f"(sha256 {published['set']['sha256']}) published for build v1"), "the v2 line is not the newest statement"
                eval_run = await _turn(api, kernel, wid, 'p11-eval-v2')
                assert 'evaluation_id' in json.dumps(_results(source)[-1]), json.dumps(_results(source)[-1])
                new = [job for job in await _jobs(kernel, wid) if job.evaluation_id != old.evaluation_id]
                assert len(new) == 1 and new[0].claim.approval_id == v2['approval_id']
                assert (await kernel.runtime.result(eval_run, _who(settings.client_id))).status.value == 'completed'
                await hook.scan()
                assert [item for item in await hook.idle() if item is not None] == []
                result = await _report(kernel, new[0])
                assert result is not None and result.phase == 'completed', result
                # P50 (live R7 run 1): a third build. The completed report of build v2 is now an earlier build's figures: one
                # fact, labelled as not the current build's result; build v3 has no report of its own yet
                from agentogami.hosts.brain import _case_buckets, graded
                earlier = {key: count for key, count in _case_buckets(result.report['cases']).items() if key in ('passed', 'failed', 'of')}
                await card(api, kernel, await _turn(api, kernel, wid, 'p11-rebuild-3'), 'p11-rebuild-3')
                assert products.store().status(wid)['spec_current'] == 3
                await _turn(api, kernel, wid, 'p11-status-3')
                body = source.requests[-1].body.decode('utf-8')
                assert (f"Not the current build's result; earlier build: {graded.said(earlier)} "
                        f"(evaluation {new[0].evaluation_id[:8]}).") in body, body
                assert 'Self-test set' in body and 'published for build v2' in body, body
    run_async(scenario())

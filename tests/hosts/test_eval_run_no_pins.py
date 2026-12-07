"""Eval_run with no pins runs the committed build with the current approved set and test world, as run_exam does.

Live lean9 uc09 on p13 (B.txt): eval_run was refused five times in one run for one wrong character in a 64-character hash, and
the designer spent nine more calls looking hashes up. The pins it had to copy are the ones the admission accepts anyway: the
committed build and the workspace's current set and world (P10, `quality_unchanged.final_report_now`; the Quality tab's start
names them the same way, `QualityEvaluation.route`). Left out, the host names them; given, they are checked as before. A half
pin (a version without its sha256) is refused by name, nothing admitted. No live model: the designer is scripted.
"""
import hashlib
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_starter import _fixture
from test_rebuild_selftest import _jobs, _versions
from test_selftest_run_exam import _built
from test_quality_unchanged_retest import _finish, _stored_report
from agentogami.capabilities.quality.models import QualityScope
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

pytestmark = pytest.mark.postgres


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


def _last(source):
    content = _results(source)[-1]['content']
    text = content if isinstance(content, str) else content[0]['text']
    try:
        return json.loads(text)
    except ValueError:
        return {'text': text}


def test_eval_run_with_no_pins_runs_the_committed_build_with_the_current_set_and_world(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    from agentogami.hosts.test_world import demo_fixture
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        workspace_id=wid)).model_dump(mode='json', by_alias=True)

    async def half(_):
        published = await _versions(shared['kernel'], wid)
        return ToolCall('eval_run', {'set_version': published['set']['version_id']})
    replies = [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built'),
        ToolCall('eval_run', {}), Text('Nothing to test with yet')]
    for kind, payload in (('set', {'cases': [CASE], 'settings': {}}), ('fixture', fixture)):
        args = dict(draft_id='self-test', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [half, Text('Half a pin'), ToolCall('eval_run', {}), Text('Admitted')]
    source = CensusTransport('anthropic', replies)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid, 'np-build')
            await _turn(api, kernel, wid, 'np-early')
            early = _last(source)
            assert 'test set' in json.dumps(early) and await _jobs(kernel, wid) == [], early
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish'):
                await _turn(api, kernel, wid, 'np-' + name)
            await _turn(api, kernel, wid, 'np-half')
            refused = _last(source)
            assert 'set_sha256' in json.dumps(refused) and await _jobs(kernel, wid) == [], refused
            await _turn(api, kernel, wid, 'np-eval')
            admitted = _last(source)
            [job] = await _jobs(kernel, wid)
            assert admitted.get('evaluation_id') == job.evaluation_id, admitted
            published = await _versions(kernel, wid)
            request = job.claim.request
            assert (request.set_version, request.set_sha256) == (published['set']['version_id'], published['set']['sha256'])
            assert (request.fixture_version, request.fixture_sha256) == (published['fixture']['version_id'],
                                                                          published['fixture']['sha256'])
            assert request.agent_version.model_dump(mode='json') == products.store().status(wid)['spec_ref']
            # the starter's fence (`_same_request`) takes the stored call without pins as this claim's request: the cases run
            await _finish(kernel, CensusTransport('anthropic', [Text('Ready')] * 40))
            [(_, phase, report)] = await _stored_report(kernel, wid)
            assert phase == 'completed' and report['cases'], report
    run_async(scenario())

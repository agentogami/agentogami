"""c: after the client's one build approval, the designer runs the self-test with no further card.

The build card carries the self-test cap (deployment budget.self_test_cap, default USD 1.00) and its approval binds it;
an eval_run that names no task runs under the build approval's own host-made task (hosts/self_test_task.py), whose
spend limit is that cap; a larger total is refused by name. The case then starts and runs through the real TaskStarter.
No live model: the designer and the target agent are scripted.
"""
import hashlib
import json
from datetime import timedelta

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
from agentogami.contracts import SpecRef
from agentogami.hosts.task_schema import links, tasks
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

from agentogami.hosts.buildspec_destination import SELF_TEST_CAP_DEFAULT  # noqa: E402
CAP = dict(SELF_TEST_CAP_DEFAULT)   # The card's default (USD 29.83; it was USD 8.00)


@pytest.mark.postgres
def test_the_self_test_runs_under_the_build_approval_and_its_cap_with_no_other_card(brain_api_db, brain_client, tmp_path):
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from agentogami.hosts.self_test_task import self_test_task_id
    from agentogami.hosts.test_world import demo_fixture
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    purpose = 'An FAQ helper that answers Blue Door Cafe customers about hours, delivery and returns'
    products.store().write_file(wid, 'needs/user-needs.md', f'- [S1] {purpose}\n', authority='brain')
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        workspace_id=wid)).model_dump(mode='json', by_alias=True)

    def evaluate(spend):
        async def call(_):
            async with shared['kernel'].host.engine.connect() as conn:
                published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                    versions.c.workspace_id == wid))).mappings()}
            limits = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=spend)
            return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
                set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
                fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref'],
                total_limits=limits, case_limits={**limits, 'spend': min(spend, 500_000)}))
        return call
    replies = [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built')]
    for kind, payload in [('set', {'cases': [CASE], 'settings': {}}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='self-test', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [evaluate(CAP['amount'] + 1), Text('Refused'), evaluate(500_000), Text('Admitted')]
    source = CensusTransport('anthropic', replies)
    target = CensusTransport('anthropic', [Text('Ready')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            build_run = await _turn(api, kernel, wid, 'self-test-build')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            shown = json.loads(card['description'])
            assert shown['self_test_cap'] == CAP, 'the build card shows the self-test cap'
            # g2: the one build card's structured fields (the UI reads description.card)
            assert shown['card'] == {'purpose': purpose,
                'audience': {'value': 'customer', 'allowed': ['customer', 'internal'], 'default': True, 'revision': 0, 'needed_by_design': False, 'rule': None, 'needs_client_choice': False},
                'profile': {'value': 'act', 'allowed': ['assist', 'act'], 'default': False, 'revision': 1, 'needed_by_design': False, 'rule': None, 'needs_client_choice': False},
                'knowledge_sources': [], 'connections': [],
                'self_test_cap': {**CAP, 'display': f"USD {CAP['amount'] / 1_000_000:.2f}"},
                'per_run_budget': {'amount': '0.50', 'currency': 'USD', 'display': 'USD 0.50'},
                'per_day_budget': None,   # the card's day limit line: none set in this design
                # RF-21: the autopilot window the approval authorizes: off by default (offered, not automatic)
                'autopilot': {'on': False, 'rounds': None, 'revision': 0},
                'changes': None,   # A first build changes nothing the client approved before
                # RF-06 (B4): no needs beyond the purpose were recorded, so the card shows no needs-coverage audit
                'needs_coverage': None}, shown['card']
            decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                json={'decision': 'approve', 'revision': card['revision']})
            assert decided.status_code == 200, decided.text
            [lease] = await kernel.runtime.claim('self-test-build', 1)
            assert lease.run_id == build_run
            await kernel.runtime.execute(lease)
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish', 'eval-over-cap'):
                await _turn(api, kernel, wid, 'self-test-' + name)
            assert 'evaluation total spend exceeds the self-test cap the client approved' in json.dumps(_results(source)[-1])
            # A's expires_at is its pending card's deadline (the build run's), never the self-test's: a passed one closes nothing
            from sqlalchemy import update
            from agentogami.kernel.state import tables
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(tables.approvals).where(tables.approvals.c.approval_id == card['approval_id'])
                    .values(expires_at=kernel.clock() - timedelta(hours=1)))
            eval_run = await _turn(api, kernel, wid, 'self-test-eval')
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'a card after the build card'
            async with kernel.host.engine.connect() as conn:
                [row] = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).mappings().all()
                job = evaluation_rows._job(row)
                [task] = (await conn.execute(select(tasks).where(tasks.c.task_id == job.claim.request.task))).mappings().all()
                link = (await conn.execute(select(links).where(links.c.task_id == task['task_id']))).mappings().one()
            assert job.claim.approval_id == card['approval_id'], 'the self-test runs under the build approval'
            assert job.claim.request.task == self_test_task_id(settings.client_id, 't1', card['approval_id'])
            assert (task['owner_subject_id'], task['spend_limit'], task['state']) == ('u1', CAP['amount'], 'open')
            assert set(task['scope_snapshot']['allowed_tools']) <= {'eval_run', 'run_agent_test'}
            assert link['kind'] == 'conversation' and link['target'] == f'brain:{wid}'
            result = await kernel.runtime.result(eval_run, _who(settings.client_id))
            assert result.status.value == 'completed'
            async with httpx.AsyncClient(transport=target) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    await case.start()
                    evidence = await case.execute()
            assert evidence.result.status.value == 'completed' and evidence.result.output == 'Ready'
            # live P7: approving the card recorded the audience it showed (the unchosen default) as the client's choice
            choices = products.owned(_who(settings.client_id), wid)
            audience = choices.build_audience(wid)
            assert (audience['audience'], audience['revision'], audience['actor']['subject_id']) == ('customer', 1, 'u1')
            assert 'audience customer (chosen by the client, revision 1)' in source.requests[-1].body.decode('utf-8')
            # g2: the build card's approval confirmed the purpose line it showed (no purpose card was answered)
            assert 'Purpose confirmed by the client.' in source.requests[-1].body.decode('utf-8')
            review = (await api.get(f'/api/workspaces/{wid}/designer/review', headers=_headers())).json()
            assert {item['phase']: item['status'] for item in review['phases']}['learn'] == 'passed'
    run_async(scenario())


@pytest.mark.postgres
def test_an_eval_naming_another_workspace_is_refused_before_its_build_approval_is_read(brain_api_db, brain_client, tmp_path):
    """Review (cross-workspace A): a run attributed to workspace Y that names workspace X (the same owner's, with its own
    approved build) is refused at admission by the workspace check, before X's build approval is read; no job exists.
    P23: that refusal is a named tool error with no effect, never an outcome that ends or sticks the run."""
    from agentogami.testing.quality_build import commit_build
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    other = products.create(_who(settings.client_id))
    limits = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=500_000)
    async def across(_):
        return ToolCall('eval_run', dict(workspace_id=other, set_version='0' * 64, set_sha256='0' * 64,
            fixture_version='0' * 64, fixture_sha256='0' * 64, agent_version=products.store().status(other)['spec_ref'],
            total_limits=limits, case_limits=limits))
    source = CensusTransport('anthropic', [Text('Hello'), across, Text('Refused')])
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            first = await _turn(api, kernel, wid, 'across-hello')
            await commit_build(kernel, products, _who(settings.client_id), other, first, profile='act')
            run = await _turn(api, kernel, wid, 'across-eval')
            # fix 1: the host fills the quality tools' workspace; another agent's id is refused by name when the call is
            # prepared (before: the admission's attribution check, 'evaluation workspace attribution changed'), still with no job
            from agentogami.capabilities.quality.workspace_arg import OTHER_WORKSPACE
            assert OTHER_WORKSPACE in json.dumps(_results(source)[-1])
            status = (await api.get(f'/api/runs/{run}', headers=_headers())).json()
            assert status['status'] == 'completed' and not status.get('unresolved_operations'), status
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(evaluation_jobs).where(
                    evaluation_jobs.c.client_id == settings.client_id))).mappings().all()
    run_async(scenario())


@pytest.mark.postgres
def test_changing_a_choice_on_the_build_card_refreshes_it_and_the_old_card_is_refused(brain_api_db, brain_client, tmp_path):
    """The client changes the audience on the pending build card; POST .../composition/build-card/refresh re-prepares
    that same call for the stored choice (no designer turn): a new card (revision, description, manifest hash), the old
    card's revision is refused, a second refresh changes nothing, and approving the new card builds with the new choice."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    source = CensusTransport('anthropic', [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built')])
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            build_run = await _turn(api, kernel, wid, 'refresh-build')
            [old] = (await api.get('/api/approvals', headers=_headers())).json()
            assert json.loads(old['description'])['card']['audience']['value'] == 'customer'
            chosen = await api.put(f'/api/workspaces/{wid}/composition/audience', headers=_headers(),
                json={'audience': 'internal', 'expected_revision': 0})
            assert chosen.status_code == 200, chosen.text
            refresh = f'/api/workspaces/{wid}/composition/build-card/refresh'
            first = await api.post(refresh, headers=_headers())
            assert first.status_code == 200, first.text
            new = first.json()
            assert new['refreshed'] and new['approval_id'] == old['approval_id'] and new['revision'] == old['revision'] + 1
            card = json.loads(new['description'])['card']
            assert card['audience'] == {'value': 'internal', 'allowed': ['customer', 'internal'], 'default': False,
                                        'revision': 1, 'needed_by_design': False, 'rule': None,
                                        'needs_client_choice': False}
            assert new['build_manifest_hash'] != json.loads(old['description'])['build_manifest_hash']
            again = (await api.post(refresh, headers=_headers())).json()
            assert not again['refreshed'] and again['revision'] == new['revision'], 'a second refresh changes nothing'
            [listed] = (await api.get('/api/approvals', headers=_headers())).json()
            assert listed['revision'] == new['revision'] and json.loads(listed['description'])['card']['audience']['value'] == 'internal'
            stale = await api.post(f"/api/approvals/{old['approval_id']}", headers=_headers(),
                json={'decision': 'approve', 'revision': old['revision']})
            assert stale.status_code == 409, stale.text   # the old card can no longer be approved
            decided = await api.post(f"/api/approvals/{new['approval_id']}", headers=_headers(),
                json={'decision': 'approve', 'revision': new['revision']})
            assert decided.status_code == 200, decided.text
            [lease] = await kernel.runtime.claim('refresh-build', 1)
            assert lease.run_id == build_run
            await kernel.runtime.execute(lease)
            status = products.store().status(wid)
            assert status.get('spec_ref'), 'the refreshed card built'
            built = await kernel.composer._snapshot(SpecRef.model_validate(status['spec_ref']))
            assert built.audience == 'internal', 'the build used the choice on the refreshed card'
            assert (await api.post(refresh, headers=_headers())).status_code == 404, 'no card is waiting once it is built'
    run_async(scenario())

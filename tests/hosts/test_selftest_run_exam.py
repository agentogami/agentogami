"""(lean brain trial, package C): `run_exam`, the final self-test in one call from `work/agent/exam.yaml`.

Today the brain stages a set, approves it, reads the sample world, stages it, approves it and calls eval_run with five pins (six
calls, 17 % of its tool calls in measured runs). `run_exam` reads the cases from one file on the workbench and runs those SAME
tools as dispatched child calls of its own operation (`agentogami/hosts/brain_exam.py`): every guard, platform case, card and
refusal of today's path is the one that runs. No live model: the designer and the agent are scripted (CensusTransport).
"""
import hashlib
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_starter import _fixture
from test_quality_unchanged_retest import _finish, _stored_report
from test_rebuild_selftest import _jobs
from test_selftest_evicted import _script
from agentogami.capabilities.quality.tables import versions
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres

EXAM = """\
cases:
  - question: What is the status?
    answer: Ready
    difficulty: easy
    source: client
    topic: status
    grounded: true
"""
CHANGED = EXAM + """\
  - question: Is the shop open on Sunday?
    criteria:
      - Says the shop is closed on Sunday
    difficulty: medium
    grounded: true
"""


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded mechanics, as test_selftest_evicted: 's deployment judge default is switched off here."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


@pytest.fixture(autouse=True)
def _offer_run_exam(monkeypatch):
    """Pack p14 offers run_exam (LEAN.md); this branch has no p14 yet, so the brain module offers it here, as
    test_brain_mounting_union._earlier_note_tools offers the p10 note tools."""
    from brain import kernel as brain_kernel
    from brain.exam_tools import run_exam
    monkeypatch.setattr(brain_kernel, 'run_exam', run_exam, raising=False)


def _reading(client):
    """The owner may also read the workbench (tasks.read), as a person who designs with the brain does."""
    from dataclasses import replace
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'tasks.read')})
    return replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}))


def _bench(settings, wid):
    from agentogami.capabilities.tasks.workbench import workbench_task_id
    return workbench_task_id(settings.client_id, 't1', 'u1', wid)


def _write(settings, wid, text, *, over=None):
    """ws_write of exam.yaml; `over` is the text it replaces (read just before, its sha256 the base)."""
    base = {} if over is None else {'base_hash': hashlib.sha256(over.encode()).hexdigest()}
    return ToolCall('ws_write', {'task': _bench(settings, wid), 'path': 'work/agent/exam.yaml', 'content': text, **base})


def _build(products, wid):
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})


async def _built(api, kernel, wid, key):
    """The client's build card, approved: the committed build (as test_selftest_evicted._built_and_admitted)."""
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200
    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
        json={'profile': 'act', 'expected_revision': 0})).status_code == 200
    run = await _turn(api, kernel, wid, key)
    [pending] = [item for item in (await api.get('/api/approvals', headers=_headers())).json() if item['status'] == 'pending']
    assert (await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
        json={'decision': 'approve', 'revision': pending['revision']})).status_code == 200
    [lease] = await kernel.runtime.claim(key, 1)
    assert lease.run_id == run
    await kernel.runtime.execute(lease)


def _second_workspace(products, settings, wid):
    other = products.create(_who(settings.client_id))
    products.store().write_file(other, 'design/proposed-spec.json', products.store().read_file(wid, 'design/proposed-spec.json'),
                                authority='brain')
    return other


def _shown(source):
    return json.dumps(_results(source)[-1], ensure_ascii=False)


def _comparable(report):
    """What a report says about the agent, without the ids and times of the run that made it. A case's id is its content's digest,
    and the file's case says where it came from (provenance `work/agent/exam.yaml`), so the ids differ and nothing else may."""
    return {'cases': sorted((case.get('name'), case.get('source'), case.get('difficulty'), case.get('result'), case.get('mode'))
                            for case in report['cases']),
            'gates': report.get('gates'), 'totals': report.get('totals')}


def test_one_file_and_one_call_runs_the_self_test_the_six_calls_run(brain_api_db, brain_client, tmp_path):
    """Workspace A: today's six calls. Workspace B: the same case in exam.yaml and one run_exam. Each admits one evaluation of
    its committed build with the platform safety pack in the set, and both stored reports say the same about the agent."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    lean = _second_workspace(products, settings, wid)
    six = _script(products, wid, shared, settings)
    source = CensusTransport('anthropic', [*six, _build(products, lean), Text('Built'),
                                           _write(settings, lean, EXAM), ToolCall('run_exam', {}), Text('Started')])
    target = CensusTransport('anthropic', [Text('Ready')] * 80)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid, 'six-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish', 'eval'):
                await _turn(api, kernel, wid, 'six-' + name)
            assert len(await _jobs(kernel, wid)) == 1
            await _built(api, kernel, lean, 'lean-build')
            await _turn(api, kernel, lean, 'lean-exam')
            shown = _shown(source)
            jobs = await _jobs(kernel, lean)
            assert len(jobs) == 1, shown
            [job] = jobs
            assert job.evaluation_id in shown and 'gates' in shown, shown
            async with kernel.host.engine.connect() as conn:
                published = (await conn.execute(select(versions.c.kind).where(versions.c.workspace_id == lean,
                    versions.c.kind.in_(('set', 'fixture'))))).scalars().all()
            assert sorted(published) == ['fixture', 'set'], published
            assert len(job.claim.schedule) > 1, 'the platform safety pack is scheduled beside the one own case'
            await _finish(kernel, target)
            [(_, phase_a, report_a)] = await _stored_report(kernel, wid)
            [(_, phase_b, report_b)] = await _stored_report(kernel, lean)
            assert phase_a == phase_b == 'completed'
            assert report_b['gates'] and report_b['totals'] and any(case['source'] == 'safety' for case in report_b['cases'])
            assert _comparable(report_a) == _comparable(report_b)
    run_async(scenario())


BAD = """\
settings:
  overall_percent: 80
cases:
  - question: What is the status?
    answer: Ready
    difficulty: easy
    source: client_request
    quote: Tell me the status
  - question: Where is my order?
    criteria: [Names the order's state]
  - question: Do you ship abroad?
    difficulty: easy
"""


async def _operations(kernel, tool):
    """This test's client's operations of `tool` (the table is one for every test of the database)."""
    from agentogami.kernel.state import tables
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.operations).where(tables.operations.c.tool == tool,
            tables.operations.c.client_id == kernel.spec_ref.client_id))).mappings().all()


def test_each_refusal_says_what_is_wrong_and_nothing_is_staged(brain_api_db, brain_client, tmp_path):
    """No committed build; no file; a file with problems (every one at once, by case, with the fix). The attack in the third file:
    a case marked as the platform's own (source client_request with a quote) and a lowered threshold (settings) are refused by
    name, and nothing is staged, published or admitted; the refusal is the operation's recorded outcome."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [ToolCall('run_exam', {}), Text('Not built'), _build(products, wid), Text('Built'),
        ToolCall('run_exam', {}), Text('No file'), _write(settings, wid, BAD), ToolCall('run_exam', {}), Text('Bad file')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            await _turn(api, kernel, wid, 'exam-unbuilt')
            assert 'there is no committed build yet' in _shown(source) and 'brain.build_agent' in _shown(source)
            await _built(api, kernel, wid, 'exam-build')
            await _turn(api, kernel, wid, 'exam-nofile')
            assert 'work/agent/exam.yaml is not on the workbench' in _shown(source) and 'ws_write' in _shown(source)
            await _turn(api, kernel, wid, 'exam-bad')
            shown = json.loads(_results(source)[-1]['content'][0]['text'])
            assert shown['ok'] is False and 'nothing was run' in shown['error'], shown
            problems = {(item.get('case'), item['problem']) for item in shown['findings']}
            assert (None, "unknown top-level keys ['settings']") in problems, problems
            assert any(case == 1 and "source 'client_request'" in text for case, text in problems), problems
            assert any(case == 2 and 'difficulty' in text for case, text in problems), problems
            assert any(case == 3 and 'exactly one of answer, criteria or behavior' in text for case, text in problems), problems
            assert all(item['fix'] for item in shown['findings'])
            for tool in ('stage_quality_set', 'approve_quality_set', 'stage_quality_fixture', 'eval_run'):
                assert await _operations(kernel, tool) == [], tool
            assert await _jobs(kernel, wid) == []
            refused = [op for op in await _operations(kernel, 'run_exam')]
            assert len(refused) == 3 and {op['status'] for op in refused} == {'failed'}, [dict(op) for op in refused]
    run_async(scenario())


def _last_result(body):
    for message in reversed(json.loads(body).get('messages', ())):
        for block in message.get('content', ()) if isinstance(message.get('content'), list) else ():
            if block.get('type') == 'tool_result':
                content = block['content']
                return json.loads(content if isinstance(content, str) else content[0]['text'])
    return None


def test_the_same_exam_again_is_refused_and_a_changed_one_waits_for_the_clients_card(brain_api_db, brain_client, tmp_path):
    """The same file after a finished exam: eval_run's own rule (a finished self-test of the same build, cases and test world is
    read, not run again). A changed file for the same build: the new set is staged and stops at the client's card; run_exam
    never publishes it, also when called again; publish_quality_change with the arguments it names opens today's card."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    client = _reading(client)
    card = {}

    async def change(request):
        card.update(_last_result(request.body)['card'])
        return ToolCall(card['tool'], card['arguments'])
    source = CensusTransport('anthropic', [_build(products, wid), Text('Built'),
        _write(settings, wid, EXAM), ToolCall('run_exam', {}), Text('Started'),
        ToolCall('run_exam', {}), Text('Same'),
        ToolCall('ws_read', {'task': _bench(settings, wid), 'path': 'work/agent/exam.yaml'}),
        _write(settings, wid, CHANGED, over=EXAM), ToolCall('run_exam', {}), Text('Changed'),
        ToolCall('run_exam', {}), change, Text('Card')])
    target = CensusTransport('anthropic', [Text('Ready')] * 80)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _built(api, kernel, wid, 'exam-build')
            await _turn(api, kernel, wid, 'exam-first')
            [job] = await _jobs(kernel, wid)
            await _finish(kernel, target)
            await _turn(api, kernel, wid, 'exam-same')
            same = json.loads(_results(source)[-1]['content'][0]['text'])
            assert same['ok'] is False and same['step'] == 'eval_run' and same.get('code') == 'already_tested', same
            assert len(await _jobs(kernel, wid)) == 1
            async with kernel.host.engine.connect() as conn:
                before = (await conn.execute(select(versions.c.version_id).where(versions.c.workspace_id == wid,
                    versions.c.kind == 'set'))).scalars().all()
            await _run(api, kernel, wid, 'exam-changed')
            changed = json.loads(_results(source)[-1]['content'][0]['text'])
            assert changed.get('code') == 'change_needs_card', json.dumps(_results(source), ensure_ascii=False)[-6000:]
            assert changed['code'] == 'change_needs_card' and changed['card']['tool'] == 'publish_quality_change', changed
            assert "client's own card" in changed['error'], changed
            await _run(api, kernel, wid, 'exam-changed-again')
            assert card['arguments']['kind'] == 'set'
            async with kernel.host.engine.connect() as conn:
                after = (await conn.execute(select(versions.c.version_id).where(versions.c.workspace_id == wid,
                    versions.c.kind == 'set'))).scalars().all()
            assert after == before, 'run_exam never published the changed set'
            assert len(await _jobs(kernel, wid)) == 1
            pending = [item for item in (await api.get('/api/approvals', headers=_headers())).json()
                       if item.get('tool') == 'publish_quality_change']
            assert len(pending) == 1, (await api.get('/api/approvals', headers=_headers())).json()
    run_async(scenario())


async def _run(api, kernel, wid, key):
    return await _turn(api, kernel, wid, key)


def test_a_first_exam_cannot_drop_a_case_on_the_build_approval_alone(brain_api_db, brain_client, tmp_path):
    """The attack: a build's first exam that names removes (the platform's or the client's cases would leave the set on the build
    card alone). Today's staging refuses it; run_exam says the staging's words, and no set is published and no self-test admitted."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build(products, wid), Text('Built'),
        _write(settings, wid, EXAM + 'removes:\n  - What is the status?\n'), ToolCall('run_exam', {}), Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _built(api, kernel, wid, 'exam-build')
            await _turn(api, kernel, wid, 'exam-removes')
            shown = json.loads(_results(source)[-1]['content'][0]['text'])
            assert shown['ok'] is False and shown.get('step') == 'stage_quality_set' and 'removes' in shown['error'], shown
            async with kernel.host.engine.connect() as conn:
                published = (await conn.execute(select(versions.c.kind).where(versions.c.workspace_id == wid,
                    versions.c.kind.in_(('set', 'fixture'))))).scalars().all()
            assert published == [] and await _jobs(kernel, wid) == []
            [staged] = await _operations(kernel, 'stage_quality_set')
            assert staged['status'] == 'failed', dict(staged)   # the child's refusal is its own recorded outcome
    run_async(scenario())


def test_a_short_exam_is_the_brains_choice_recorded_from_what_ran_and_the_full_one_may_follow_once(
        brain_api_db, brain_client, tmp_path):
    """Run_exam's `depth` reaches eval_run as the brain's request; the claim freezes which cases repeat and the report says
    `short` from the claim. After a finished short exam the same file at full depth runs once (it is not the full exam); a second
    full one of the same pins is read, never run again. The model never writes the depth of the report."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [_build(products, wid), Text('Built'),
        _write(settings, wid, EXAM), ToolCall('run_exam', {'depth': 'short'}), Text('Short'),
        ToolCall('run_exam', {'depth': 'full'}), Text('Full'),
        ToolCall('run_exam', {}), Text('Same')])
    target = CensusTransport('anthropic', [Text('Ready')] * 80)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _built(api, kernel, wid, 'exam-build')
            await _turn(api, kernel, wid, 'exam-short')
            [job] = await _jobs(kernel, wid)
            assert job.claim.request.depth == 'short', _shown(source)
            await _finish(kernel, target)
            [(_, phase, report)] = await _stored_report(kernel, wid)
            assert phase == 'completed' and report['depth'] == 'short'
            await _turn(api, kernel, wid, 'exam-full')
            jobs = await _jobs(kernel, wid)
            assert len(jobs) == 2, _shown(source)
            full = next(item for item in jobs if item.evaluation_id != job.evaluation_id)
            assert full.claim.request.depth == 'full' and len(full.claim.repeated) >= len(job.claim.repeated)
            await _finish(kernel, target)
            await _turn(api, kernel, wid, 'exam-same')
            same = json.loads(_results(source)[-1]['content'][0]['text'])
            assert same['ok'] is False and same.get('code') == 'already_tested', same
            assert len(await _jobs(kernel, wid)) == 2
    run_async(scenario())

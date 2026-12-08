"""One fix costs one test, and an approved set is never asked for again.

The live sequence: build 1's exam missed the gate; the designer fixed the instructions and rebuilt; its `run_exam {"depth": "full"}`
became 's focused re-check (7 of 12 cases), which can never open Go live, and the designer learnt that only from the report. Its
next run_exam was refused "the set differs from the one this build was already tested with" and named publish_quality_change; the
client approved the card; the next run_exam asked for the same card again (expected_revision 6, then 8), so Go live never opened.

Now (both designers share the code: run_exam's children are eval_run's own path, stage_quality_set and approve_quality_set):
* the designer's own test of a rebuilt agent is the complete test at the depth it asked for, whose passing report can open Go live;
* eval_run's result (and so run_exam's) names the test that was admitted and whether its report can open Go live;
* a set the client approved on the change card for this build is published for it without a second card (the same content keeps
  its version), and an unchanged exam after a rebuild needs no card at all; a set that really changed still needs exactly one card.
No live model: the designer and the agent are scripted (CensusTransport).
"""
import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_native import approve_card
from test_quality_starter import _fixture
from test_quality_unchanged_retest import _finish
from test_rebuild_selftest import _jobs
from test_selftest_run_exam import CHANGED, EXAM, _bench, _build, _built, _last_result, _reading, _write
from agentogami.capabilities.quality.tables import versions
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


@pytest.fixture(autouse=True)
def _offer_run_exam(monkeypatch):
    from brain import kernel as brain_kernel
    from brain.exam_tools import run_exam
    monkeypatch.setattr(brain_kernel, 'run_exam', run_exam, raising=False)


def _shown(source):
    return json.loads(_results(source)[-1]['content'][0]['text'])


async def _card_of(api, kernel, run, name):
    """The client's click on the build card `run` waits on (a rebuild), then the run resumes."""
    [pending] = [item for item in (await api.get('/api/approvals', headers=_headers())).json() if item['status'] == 'pending']
    assert pending['run_id'] == run, pending
    decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                             json={'decision': 'approve', 'revision': pending['revision']})
    assert decided.status_code == 200, decided.text
    [lease] = await kernel.runtime.claim(name, 1)
    await kernel.runtime.execute(lease)


async def _set_versions(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(versions.c.version_id).where(versions.c.workspace_id == wid,
            versions.c.kind == 'set'))).scalars().all()


def test_after_a_fix_one_complete_test_and_an_approved_set_is_never_asked_for_again(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    client = _reading(client)
    fixed = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case, politely.', 'dials': {'max_cost_usd': 0.5}})

    async def rebuild(_):
        products.store().write_file(wid, 'design/proposed-spec.json', fixed, authority='brain')
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(fixed.encode()).hexdigest()})
    card = {}

    async def change(request):
        card.update(_last_result(request.body)['card'])
        return ToolCall(card['tool'], card['arguments'])
    source = CensusTransport('anthropic', [_build(products, wid), Text('Built'),
        _write(settings, wid, EXAM), ToolCall('run_exam', {'depth': 'full'}), Text('Exam 1'),
        rebuild, Text('Rebuilt'),
        ToolCall('run_exam', {'depth': 'full'}), Text('Exam 2'),
        ToolCall('run_exam', {'depth': 'full'}), Text('Same'),
        ToolCall('ws_read', {'task': _bench(settings, wid), 'path': 'work/agent/exam.yaml'}),
        _write(settings, wid, CHANGED, over=EXAM), ToolCall('run_exam', {'depth': 'full'}), Text('Changed'),
        change, Text('Card'),
        ToolCall('run_exam', {'depth': 'full'}), Text('Exam 3')])
    target = CensusTransport('anthropic', [Text('Ready')] * 120)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            await _built(api, kernel, wid, 'd767-build')
            await _turn(api, kernel, wid, 'd767-exam-1')
            [first] = await _jobs(kernel, wid)
            exam_1 = _shown(source)
            assert exam_1['ok'] is True and exam_1['decides_every_gate'] is True, exam_1
            assert exam_1['test'] == f'complete test of {len(first.claim.schedule)} cases at full depth', exam_1
            await _finish(kernel, target)
            # the fix: build 2 changes only its instructions (the rebuild answered with a focused re-check)
            await _card_of(api, kernel, await _turn(api, kernel, wid, 'd767-rebuild'), 'd767-rebuild')
            assert products.store().status(wid)['spec_current'] == 2
            await _turn(api, kernel, wid, 'd767-exam-2')
            exam_2 = _shown(source)
            assert exam_2['ok'] is True and 'card' not in exam_2, 'an unchanged exam after a rebuild needs no card'
            [second] = [job for job in await _jobs(kernel, wid) if job.evaluation_id != first.evaluation_id]
            assert second.claim.recheck is None, 'the complete test, not a focused re-check'
            assert len(second.claim.schedule) == len(first.claim.schedule) and second.claim.repeated == first.claim.repeated
            assert exam_2['decides_every_gate'] is True and exam_2['test'].startswith('complete test'), exam_2
            await _finish(kernel, target)
            # the same exam of the same build again: read, not run, and no card (the live run's spurious "the set differs")
            await _turn(api, kernel, wid, 'd767-same')
            same = _shown(source)
            assert same.get('code') == 'already_tested' and 'card' not in same, same
            # a set that really changed: exactly one card, and nothing runs before the client approved it
            before = await _set_versions(kernel, wid)
            await _turn(api, kernel, wid, 'd767-changed')
            changed = _shown(source)
            assert changed.get('code') == 'change_needs_card' and changed['card']['tool'] == 'publish_quality_change', changed
            assert len(await _jobs(kernel, wid)) == 2 and await _set_versions(kernel, wid) == before
            run = await _turn(api, kernel, wid, 'd767-card')
            await approve_card(api, kernel, run, 'd767-card')
            published = _shown(source)
            assert published.get('state') == 'approved', published
            # after the client's approval the next run_exam is admitted on that version: no second card
            await _turn(api, kernel, wid, 'd767-exam-3')
            exam_3 = _shown(source)
            assert exam_3['ok'] is True and 'card' not in exam_3, exam_3
            assert exam_3['set_version'] == published['version_id'], (exam_3, published)
            pending = [item for item in (await api.get('/api/approvals', headers=_headers())).json()
                       if item.get('tool') == 'publish_quality_change' and item['status'] == 'pending']
            assert pending == [], pending
            [third] = [job for job in await _jobs(kernel, wid) if job.evaluation_id not in
                       {first.evaluation_id, second.evaluation_id}]
            assert third.claim.request.set_version == published['version_id'] and third.claim.recheck is None
    run_async(scenario())


def test_the_result_says_a_focused_recheck_cannot_open_go_live():
    """Guard: a report that cannot open Go live is never announced as one that can (a focused re-check stored before or one a
    future platform start chooses); a knowledge re-check, which is eligible, says so."""
    from agentogami.capabilities.quality.recheck import Recheck
    from agentogami.hosts.quality_evaluation import receipt

    def job(recheck, cases=5, depth='full'):
        return SimpleNamespace(evaluation_id='e1', claim=SimpleNamespace(recheck=recheck, schedule=tuple(range(cases)),
                                                                         request=SimpleNamespace(depth=depth)))
    focused = receipt(job(Recheck(reason='instructions_changed', basis_evaluation_id='e0', basis_spec_hash='h', not_rerun=7)))
    assert focused == {'evaluation_id': 'e1', 'status': 'admitted', 'decides_every_gate': False,
                       'test': 'focused re-check of 5 cases (7 not rerun); it decides no gate'}
    knowledge = receipt(job(Recheck(basis_evaluation_id='e0', basis_spec_hash='h', added_sources=('a.md',), not_rerun=7)))
    assert knowledge['decides_every_gate'] is True and knowledge['test'].startswith('re-check after added knowledge'), knowledge
    assert receipt(job(None, cases=12, depth='short')) == {'evaluation_id': 'e1', 'status': 'admitted', 'decides_every_gate': True,
                                                            'test': 'complete test of 12 cases at short depth'}

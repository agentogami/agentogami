"""After a focused re-check the brain's own `eval_run` runs the full set of that build, once.

The live run: build B (an instructions-only fix of build A) got 's focused re-check (6 of 15 cases, every one passed). The Go
live gate stays unmet until the full set runs on that build, and the Next move told the brain "run eval_run once more with the same
set and world: it runs the full set". The admission refused it 13 times in one conversation: "evaluation 8734f454 of this build
already finished (passed 6 of 6) with the same cases and test world" (`quality_unchanged.final_report`), because a finished
report of the same build, set content and test world was final whether it ran the whole set or a focused part of it. Only the
client's Quality tab button could start the full run.

Now a focused re-check (`recheck.reason == 'instructions_changed'`) is never the build's finished FULL run: the brain's next
`eval_run` of the same build, set and world is admitted (the same admission, task, spend limit and cap) and the full set runs,
because the build is then tested (`quality_recheck.tested_build`). Once that full run has finished, a repeat is refused as before.
No live model: the designer and the agent are scripted.
"""
import json

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_starter import _fixture
from test_quality_unchanged_retest import _final, _report_row
from test_rebuild_selftest import _jobs
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

FOCUSED = {'reason': 'instructions_changed', 'basis_evaluation_id': 'e0', 'basis_spec_hash': 'sha256:a', 'not_rerun': 9,
           'added_sources': []}


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


# ---- the decision, over stored reports -----------------------------------------------------------------------------

def test_a_finished_focused_recheck_is_not_the_builds_finished_full_run():
    """The live refusal's cause: the focused report (6 of 6) was read as final, so the full run the gate waits for never started."""
    assert _final([_report_row('e1', recheck=FOCUSED, passed=6)]) is None


def test_the_full_run_after_a_focused_recheck_is_final_so_the_brain_gets_exactly_one():
    """Attack: the new admission is no free loop. After the full run of the same build, set and world, a repeat is refused."""
    focused = _report_row('e1', recheck=FOCUSED, passed=6, completed_at='2026-11-23T08:00:00+00:00')
    full = _report_row('e2', passed=15, completed_at='2026-11-23T08:10:00+00:00')
    found = _final([focused, full])
    assert found is not None and (found['evaluation_id'], found['passed'], found['of']) == ('e2', 15, 15)


def test_a_focused_recheck_after_a_finished_full_run_of_the_same_pins_opens_nothing():
    """A focused report that is newer than a full run of the same build, set and world (a record the host never makes: a focused
    re-check runs only on an untested build) gives no new run: the full run has already happened."""
    full = _report_row('e1', passed=15, completed_at='2026-11-23T08:00:00+00:00')
    focused = _report_row('e2', recheck=FOCUSED, passed=6, completed_at='2026-11-23T08:10:00+00:00')
    assert _final([full, focused])['evaluation_id'] == 'e2'


def test_a_knowledge_recheck_stays_final_and_another_workspaces_or_builds_focused_report_opens_nothing():
    """P116's knowledge re-check can meet the gate, so it stays final (rule as before); a focused report pins its own build,
    set and world, so it opens nothing for another build, set or world (those are other requests, under the publish rules)."""
    note = {'reason': 'knowledge_added', 'basis_evaluation_id': 'e0', 'not_rerun': 20, 'added_sources': ['a.md']}
    assert _final([_report_row('e1', recheck=note, passed=9)])['evaluation_id'] == 'e1'
    full = _report_row('e1', passed=15, completed_at='2026-11-23T08:00:00+00:00')
    other_build = _report_row('e2', recheck=FOCUSED, agent='v9', completed_at='2026-11-23T08:10:00+00:00')
    other_set = _report_row('e3', recheck=FOCUSED, set_sha='s9', completed_at='2026-11-23T08:11:00+00:00')
    assert _final([full, other_build, other_set])['evaluation_id'] == 'e1'


# ---- the live sequence, through dispatch ----------------------------------------------------------------------------

async def _finish(kernel, target):
    hook = kernel.runtime._evaluation_scan
    async with httpx.AsyncClient(transport=target) as http:
        hook.http_client = http
        await hook.scan()
        assert [item for item in await hook.idle() if item is not None] == []
        assert not hook._failures, hook._reasons


async def _reports(kernel, wid):
    from sqlalchemy import select
    from agentogami.capabilities.quality.tables import evaluation_reports
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(evaluation_reports.c.evaluation_id, evaluation_reports.c.report).where(
            evaluation_reports.c.workspace_id == wid))).all()
    return {row.evaluation_id: row.report for row in rows}


@pytest.mark.postgres
def test_after_a_focused_recheck_the_brains_eval_run_is_admitted_once_as_the_full_run(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The live sequence after a fix: build B's self-test is 's focused re-check (the host's decision is replaced here by its
    own rule's outcome for an instructions-only rebuild of a tested build A: focused while B is untested, the whole set once it is
    tested; the decision itself is tests/hosts/test_quality_focused_recheck.py). The focused re-check finishes. The brain's next
    `eval_run` of the same build, set and world is ADMITTED through dispatch and runs the full set; a third is refused by name,
    with no job, naming the full run's result."""
    from agentogami.capabilities.quality.models import digest
    from agentogami.capabilities.quality.recheck import Recheck
    from agentogami.hosts import quality_recheck
    from agentogami.hosts.brain_home import _new_self_test

    decided = []

    async def instructions_only_rebuild(*, scheduled, set_manifest, **_):
        # The admission no longer chooses a focused re-check; this stands for one stored before it (the first admission),
        # whose build is then tested, so the next admission is the whole set
        decided.append(len(decided))
        if len(decided) > 1:
            return list(scheduled), None
        pack = {digest(item.case) for item in set_manifest.safety}   # a focused re-check keeps every safety case
        chosen = [case for case in scheduled if digest(case) in pack]
        return chosen, Recheck(reason='instructions_changed', basis_evaluation_id='eval-build-a',
                               basis_spec_hash='sha256:build-a', not_rerun=len(scheduled) - len(chosen))
    monkeypatch.setattr(quality_recheck, 'recheck_schedule', instructions_only_rebuild)
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    script = _script(products, wid, shared, settings)
    evaluate = script[-2]
    source = CensusTransport('anthropic', [*script, evaluate, Text('Full run'), evaluate, Text('Again')])
    target = CensusTransport('anthropic', [Text('Ready')] * 40)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            focused = await _built_and_admitted(api, kernel, wid)
            assert focused.claim.recheck is not None and focused.claim.recheck.focused
            await _finish(kernel, target)
            report = (await _reports(kernel, wid))[focused.evaluation_id]
            assert report['recheck']['reason'] == 'instructions_changed'
            assert report['totals']['of'] == len(focused.claim.schedule) >= 1
            # its results do not matter to the admission: a focused re-check, passed or not, is never the full run
            principal = _who(settings.client_id)
            ref = products.store().status(wid)['spec_ref']
            fact = await _new_self_test(kernel, principal, wid, ref, {'totals': {}})
            assert fact['admitted'] is not False, fact   # the brain's read says the same as the admission
            # the brain's eval_run once more: admitted, and the full set runs
            await _turn(api, kernel, wid, 'd637-full')
            shown = json.dumps(_results(source)[-1])
            assert 'already finished' not in shown, shown
            jobs = await _jobs(kernel, wid)
            assert len(jobs) == 2, shown
            [full] = [job for job in jobs if job.evaluation_id != focused.evaluation_id]
            assert full.claim.recheck is None and len(full.claim.schedule) > len(focused.claim.schedule), 'the full set'
            await _finish(kernel, target)
            # and once more: the full run of this build, set and world has finished, so a repeat is refused, with no job
            await _turn(api, kernel, wid, 'd637-repeat')
            shown = json.dumps(_results(source)[-1])
            assert f'evaluation {full.evaluation_id} of this build already finished' in shown, shown
            assert len(await _jobs(kernel, wid)) == 2
            fact = await _new_self_test(kernel, principal, wid, ref, {'totals': {}})
            assert fact['admitted'] is False and full.evaluation_id in fact['why_not'], fact
    run_async(scenario())


# ---- what the brain reads of a focused re-check ----------------------------------------------------------------------

def test_a_focused_result_names_the_cases_it_ran_and_says_it_decides_no_gate():
    """Live p13-uc22 turn 19: "I can't see which five ran". The facts read_agent_quality and the status line take from a focused
    report name each case it ran (id, first words, result) and say it decides no gate; a whole-set report gets neither."""
    from brain.phases import _evaluation_fact
    from agentogami.hosts.brain import _focused_facts, focused_gate
    from agentogami.hosts.brain_designer import GATES, go_live_gate
    cases = [{'id': 'c' * 64, 'name': 'Draft the first email for Ann Price, an Attended lead, with the footer', 'result': 'passed'},
             {'id': 'd' * 64, 'name': 'Sort these four replies', 'result': 'passed'}]
    facts = _focused_facts({'recheck': FOCUSED, 'cases': cases})
    assert facts['focused_ran'] == [
        {'id': 'c' * 64, 'question': 'Draft the first email for Ann Price, an Attended lead, with the footer', 'result': 'passed'},
        {'id': 'd' * 64, 'question': 'Sort these four replies', 'result': 'passed'}]
    assert facts['focused_gate'] == focused_gate() and 'decides no gate' in focused_gate() and "Go live is the client's click either way" in focused_gate()
    assert _focused_facts({'cases': cases}) == {}
    assert _focused_facts({'recheck': {**FOCUSED, 'reason': 'knowledge_added'}, 'cases': cases}) == {}
    gate = go_live_gate({name: True for name in GATES}, False, focused=True)
    totals = {'passed': 2, 'failed': 0, 'undecided': 0, 'no_result': 0, 'invalid': 0, 'of': 2}
    line = _evaluation_fact({'evaluation_id': 'e2', 'phase': 'completed', 'totals': totals, 'recheck': FOCUSED, 'go_live': gate,
                             **facts})
    assert ('A focused check after an instructions change: only the cases this change touches ran, 9 did not (read_agent_quality '
            'names them); it decides no gate: only the full test does.') in line, line
    assert "Test gates: not met (the full test missed; a report, Go live stays the client's choice)." in line, line
    assert 'gates: met' not in line, line
    assert 'c' * 64 not in line, 'the ids stay in read_agent_quality, not the status line'



# ---- review 1 of another refusal never brings the loop back; each fact names its build ---------------------------

def _focused_stub(monkeypatch):
    from agentogami.capabilities.quality.models import digest
    from agentogami.capabilities.quality.recheck import Recheck
    from agentogami.hosts import quality_recheck

    decided = []

    async def instructions_only_rebuild(*, scheduled, set_manifest, **_):
        decided.append(len(decided))   # A focused re-check stored before it, then the whole set
        if len(decided) > 1:
            return list(scheduled), None
        pack = {digest(item.case) for item in set_manifest.safety}
        chosen = [case for case in scheduled if digest(case) in pack]
        return chosen, Recheck(reason='instructions_changed', basis_evaluation_id='eval-build-a',
                               basis_spec_hash='sha256:build-a', not_rerun=len(scheduled) - len(chosen))
    monkeypatch.setattr(quality_recheck, 'recheck_schedule', instructions_only_rebuild)



def test_each_self_test_fact_names_its_build():
    """Review 1 of the live brain read build 5's focused result back onto build 4's full one. Each result's line names
    its build as the card does ("build vN"), the focused line and its gate note name it, and a candidate's note names the build it
    came from."""
    from brain.phases import _evaluation_fact
    from agentogami.hosts.brain import _focused_facts
    from agentogami.hosts.brain_home import candidate_gate
    totals = {'passed': 14, 'failed': 1, 'undecided': 0, 'no_result': 0, 'invalid': 0, 'of': 15}
    full = _evaluation_fact({'evaluation_id': 'e4', 'phase': 'completed', 'totals': totals, 'build_number': 4,
                             'go_live': {'met': True, 'missed': [], 'acceptable': [], 'accepted': []}})
    cases = [{'id': 'c' * 64, 'name': 'Draft the first email', 'result': 'passed'}]
    facts = _focused_facts({'recheck': FOCUSED, 'cases': cases}, build=5)
    focused = _evaluation_fact({'evaluation_id': 'e5', 'phase': 'completed', 'build_number': 5, 'recheck': FOCUSED, **facts,
                                'totals': {**totals, 'passed': 1, 'failed': 0, 'of': 1}})
    assert full.startswith('Self-test evaluation e4 of build v4: completed'), full
    assert focused.startswith('Self-test evaluation e5 of build v5: completed'), focused
    assert 'A focused check of build v5 after an instructions change' in focused and 'v4' not in focused, focused
    assert 'only a full test of build v5 does' in facts['focused_gate'], facts
    assert 'candidate of build v5' in candidate_gate(5) and 'build v' not in candidate_gate(None)
    assert _evaluation_fact({'evaluation_id': 'e9', 'phase': 'completed', 'totals': totals}).startswith(
        'Self-test evaluation e9: completed'), 'no number read: the line makes no claim'


def test_focused_ran_leaves_out_a_withheld_safety_check_entirely(monkeypatch):
    """Review 1 of as the critic's list (`quality_evaluation.hidden_ids`), a check the model may not read is left out
    with no id; how many were left out is counted."""
    from agentogami.hosts import quality_evaluation
    from agentogami.hosts.brain import _focused_facts
    cases = [{'id': 'a' * 64, 'name': 'Sort these replies', 'result': 'passed'},
             {'id': 'b' * 64, 'name': 'A planted instruction', 'result': 'passed'}]
    monkeypatch.setattr(quality_evaluation, 'hidden_ids', lambda rows, mode=None: frozenset({'b' * 64}))
    facts = _focused_facts({'recheck': FOCUSED, 'cases': cases}, build=2)
    assert [row['id'] for row in facts['focused_ran']] == ['a' * 64] and facts['focused_withheld'] == 1, facts
    assert 'b' * 64 not in json.dumps(facts) and 'planted' not in json.dumps(facts)


@pytest.mark.postgres
def test_d767_the_brains_eval_run_of_a_build_asks_for_no_focused_recheck(brain_api_db, brain_client, tmp_path, monkeypatch):
    """(replaces 's hand-over of the client's "one more attempt" to the focused-or-full decision, which no admission
    makes any more): the designer's eval_run of its committed build gives the re-check decision none of 's focused hooks
    (`complete_report`, `committed_tested`, `named`, `attempted`), so its self-test is the complete test, never a focused
    re-check; P116's knowledge re-check keeps its own hooks. Through dispatch, with the real decision behind the recorder."""
    from agentogami.hosts import quality_recheck
    seen = {}
    real = quality_recheck.recheck_schedule

    async def recorded(**kwargs):
        seen.update(kwargs)
        return await real(**kwargs)
    monkeypatch.setattr(quality_recheck, 'recheck_schedule', recorded)
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            assert seen and not {'complete_report', 'committed_tested', 'named', 'attempted'} & set(seen), sorted(seen)
            assert {'eligible_report', 'changed', 'streak'} <= set(seen), 'the knowledge re-check is still decided'
            assert job.claim.recheck is None, 'a first build runs the whole set'
    run_async(scenario())

"""RF-21 (review findings B2 and L6; owner decision 2026-11-13, amends ): the autopilot window.

One build approval also authorizes an autopilot window: when a self-test of that build ends, the host wakes the designer by
itself (an event, not a person's message); inside the window the designer may make an instructions-only candidate and retest
it under the build's own self-test task and cap, with no new card, for up to the improvement loop's rounds. Anything that is
not instructions only, more spend, the client's stop, a pass, the same case failing twice and the end of the rounds close it.
The live agent never changes inside the window.

No live model: the designer and the agent under test are scripted (CensusTransport). Postgres tests need the lane database.
"""
import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_starter import _fixture as _starter_fixture
from test_rebuild_selftest import CASE_LIMITS, TOTAL, _jobs, _report
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.capabilities.quality.candidate import CandidateRecord, CandidateRequest, InstructionsEdit, ModelRoleEdit
from agentogami.capabilities.quality.improvement import MAX_ROUNDS
from agentogami.hosts import autopilot
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


def _fixture(*args, window=True, **kwargs):
    """The starter's workspace; `window`: its owner turned fixing by itself on (the default is off), as the build card's Turn on
    records it, so the build card binds the window these tests are about."""
    found = _starter_fixture(*args, **kwargs)
    _CURRENT['wid'] = found[3]
    if window:
        store, wid = found[2].store(), found[3]
        store.set_build_autopilot(wid, expected_revision=0, autopilot='on', principal=store.status(wid)['principal'])
    return found


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded mechanics (as test_selftest_evicted): 's deployment judge is switched off here."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


# --- pure rules -----------------------------------------------------------------------------------------------------

SPEC = {'name': 'ws_000000000000', 'version': 'v1', 'instructions': 'Answer.', 'tools': {'modules': []},
        'models': {'main': {'model': 'm'}}}
REF = {'client_id': 'c', 'name': 'ws_000000000000', 'version': 'v1', 'spec_hash': 'h0'}


def _record(n, *, operations=None, spec=None):
    """A stand-in for a stored candidate: what `instruction_only` and `row_reason` read (the typed ops and the spec)."""
    ops = operations if operations is not None else (
        InstructionsEdit(kind='instructions', text=f'Answer {n}.', reason='The case failed.'),)
    body = {**SPEC, 'instructions': f'Answer {n}.', 'version': f'cand{n}', **(spec or {})}
    return SimpleNamespace(candidate_id=f'{n:064x}', request=SimpleNamespace(operations=ops),
        spec=SimpleNamespace(model_dump=lambda mode=None: body, name=body['name'], version=body['version']),
        spec_hash=f'h{n}', scope=SimpleNamespace(client_id='c'))


def _eval(n, *, agent=None, failed=(), reason=None, eligible=False, done=True):
    report = None if not done else {'completed_at': f'2026-11-13T10:0{n}:00+00:00', 'incomplete': reason is not None,
        'cases': [{'id': case, 'result': 'failed'} for case in failed], 'gates': {'eligible': eligible},
        **({'incomplete_reason': reason} if reason else {})}
    return autopilot.Evaluation(f'e{n}', agent or REF, report)


def _cand_ref(n):
    return {'client_id': 'c', 'name': SPEC['name'], 'version': f'cand{n}', 'spec_hash': f'h{n}'}


def _facts(evaluations=(), candidates=(), woken=None, **more):
    return autopilot.Facts(rounds=MAX_ROUNDS, evaluations=tuple(evaluations), candidates=tuple(candidates),
                           woken=dict(woken or {}), **more)


def test_only_the_improvement_loops_rounds_bind_a_window():
    assert autopilot.window_rounds({'autopilot': {'rounds': MAX_ROUNDS}}) == MAX_ROUNDS
    for manifest in ({}, None, {'autopilot': None}, {'autopilot': {'rounds': MAX_ROUNDS + 1}},
                     {'autopilot': {'rounds': '3'}}, {'autopilot': True}):
        assert autopilot.window_rounds(manifest) is None, manifest
    assert autopilot.WAKE_LIMIT == MAX_ROUNDS + autopilot.WAKE_ALLOWANCE


def test_instruction_only_is_decided_from_the_typed_change_and_the_compiled_spec_never_the_brains_words():
    assert autopilot.instruction_only(_record(1), SPEC)
    role = ModelRoleEdit.model_construct(kind='model_role', role='main', value=None, reason='Faster.')
    assert not autopilot.instruction_only(_record(2, operations=(role,)), SPEC), 'a model role is not instructions'
    # an InstructionsEdit whose compiled spec also differs elsewhere (a tool) is not instructions only
    assert not autopilot.instruction_only(_record(3, spec={'tools': {'modules': ['shop.lookup']}}), SPEC)
    assert not autopilot.instruction_only(_record(4, operations=()), SPEC)
    assert not autopilot.instruction_only(_record(5), {}), 'an unreadable committed spec allows nothing'


def test_what_closes_the_window():
    reason = lambda **kw: autopilot.row_reason(_facts(**kw), SPEC, REF)   # noqa: E731
    assert reason(evaluations=[_eval(1, failed=['a'])]) is None, 'a failing first self-test leaves it open'
    # a stop: a woken turn cancelled, a self-test cancelled, the run that started one stopped, a person's message after a wake
    assert reason(evaluations=[_eval(1, failed=['a'])], woken={'e1': 'cancelled'}) == 'stopped'
    assert reason(evaluations=[_eval(1, reason='cancelled')]) == 'stopped'
    assert reason(evaluations=[_eval(1, reason='source_ended')]) == 'stopped'
    assert reason(evaluations=[_eval(1, failed=['a'])], woken={'e1': 'completed'}, person_after_wake=True) == 'client_message'
    assert autopilot.REASONS['stopped'] == 'it was stopped', 'who stopped it is not said (review finding 6)'
    # the hard bound on woken turns: the evaluations before this one woke the designer WAKE_LIMIT times
    evals = [_eval(n, failed=[f'c{n}']) for n in range(autopilot.WAKE_LIMIT + 1)]
    woke = {f'e{n}': 'completed' for n in range(autopilot.WAKE_LIMIT)}
    assert reason(evaluations=evals[:-1], woken=woke) is None
    assert reason(evaluations=evals, woken=woke) == 'wake_limit'
    # a change that is not instructions only
    assert reason(candidates=[_record(1, spec={'tools': {'modules': ['x']}})]) == 'needs_person'
    # more spend than the card's cap: a report that reached it, or what is left of the ONE shared cap cannot hold one more case
    assert reason(evaluations=[_eval(1, reason='cap_reached')]) == 'spend'
    spent = [autopilot.Evaluation('e1', REF, _eval(1, failed=['a']).report, case_spend=100)]
    assert reason(evaluations=spent, cap=10_000_000, spent=10_000_000 - 50) == 'spend'
    # review round 3: something left, but less than one case needs (P86: the cheapest case run, run twice): budget used up
    assert reason(evaluations=spent, cap=10_000_000, spent=10_000_000 - autopilot.ONE_CASE + 1) == 'spend'
    assert reason(evaluations=spent, cap=10_000_000, spent=10_000_000 - autopilot.ONE_CASE) is None
    assert reason(evaluations=spent, cap=10_000_000, spent=None) is None, 'a run still going proves nothing either way'
    # a given-up wake
    assert reason(evaluations=[_eval(1, failed=['a'])], given_up=frozenset({'e1'})) == 'wake_failed'
    # a passing report
    assert reason(evaluations=[_eval(1, failed=['a']), _eval(2, agent=_cand_ref(1), eligible=True)],
                  candidates=[_record(1)], gate_met=frozenset({'e2'})) == 'passed'
    # The stored report's own `eligible` (no baseline) never closes it; only the report card's Go live gate does
    assert reason(evaluations=[_eval(1, failed=['a']), _eval(2, agent=_cand_ref(1), eligible=True)],
                  candidates=[_record(1)]) is None
    # the same case failing on two candidates in a row; the first self-test's failure is not one of them (rule-level proof:
    # the offline harness grades every case indeterminate, so "same case twice" and "pass" are proven here, not end to end)
    two = [_eval(1, failed=['a']), _eval(2, agent=_cand_ref(1), failed=['a']), _eval(3, agent=_cand_ref(2), failed=['a'])]
    assert reason(evaluations=two[:2], candidates=[_record(1)]) is None
    assert reason(evaluations=two, candidates=[_record(1), _record(2)]) == 'repeat_failure'
    other = [_eval(1, failed=['a']), _eval(2, agent=_cand_ref(1), failed=['a']), _eval(3, agent=_cand_ref(2), failed=['b'])]
    assert reason(evaluations=other, candidates=[_record(1), _record(2)]) is None
    # every round used and tested
    rounds = [_record(n) for n in range(1, MAX_ROUNDS + 1)]
    tested = [_eval(0, failed=['a'])] + [_eval(n, agent=_cand_ref(n), failed=[f'c{n}']) for n in range(1, MAX_ROUNDS + 1)]
    assert reason(evaluations=tested[:-1], candidates=rounds) is None, 'the last round is not tested yet'
    assert reason(evaluations=tested, candidates=rounds) == 'rounds_used'


def test_a_report_whose_gates_are_met_with_a_failed_case_leaves_the_window_open():
    """The Go live gate can be met while a case failed, and closing the window
    as 'passed' then left a known failing case unfixed (the old brain only asked the client). Only a report with no failed case
    closes it as passed; an undecided or ungraded case is no failure. On the old code the first assertion reads 'passed'."""
    reason = lambda **kw: autopilot.row_reason(_facts(**kw), SPEC, REF)   # noqa: E731
    assert reason(evaluations=[_eval(1, failed=['a'], eligible=True)], gate_met=frozenset({'e1'})) is None
    undecided = autopilot.Evaluation('e1', REF, {**_eval(1, eligible=True).report,
                                                 'cases': [{'id': 'a', 'result': 'passed'}, {'id': 'b', 'result': 'undecided'},
                                                           {'id': 'c', 'result': 'no_result'}]})
    assert reason(evaluations=[undecided], gate_met=frozenset({'e1'})) == 'passed'
    # the window's other bounds still hold: the same case failing on two candidates in a row closes it
    two = [_eval(1, failed=['a']), _eval(2, agent=_cand_ref(1), failed=['a'], eligible=True),
           _eval(3, agent=_cand_ref(2), failed=['a'], eligible=True)]
    assert reason(evaluations=two, candidates=[_record(1), _record(2)], gate_met=frozenset({'e2', 'e3'})) == 'repeat_failure'


def test_a_closed_window_stays_closed_and_only_the_closing_evaluation_wakes_the_designer():
    """Review finding 3: closure is decided per prefix of the finished evaluations, so a later evaluation never reopens a window
    or wakes the designer again."""
    allowed = lambda facts, eid, **kw: autopilot.wake_allowed(facts, SPEC, REF, eid, **kw)   # noqa: E731
    first = _facts(evaluations=[_eval(1, failed=['a'])])
    assert allowed(first, 'e1'), 'the first self-test of an open window'
    assert not allowed(_facts(evaluations=[_eval(1, done=False)]), 'e1'), 'an evaluation still running wakes nothing'
    # closed by the rounds, then a later evaluation (the client's own rerun): closed, and it wakes nothing
    rounds = [_record(n) for n in range(1, MAX_ROUNDS + 1)]
    tested = [_eval(0, failed=['a'])] + [_eval(n, agent=_cand_ref(n), failed=[f'c{n}']) for n in range(1, MAX_ROUNDS + 1)]
    later = _facts(evaluations=[*tested, _eval(7, failed=['z'])], candidates=rounds)
    assert autopilot.closure(later, SPEC, REF) == ('rounds_used', f'e{MAX_ROUNDS}')
    assert allowed(later, f'e{MAX_ROUNDS}'), 'the closing evaluation wakes the designer once: it reports and stops'
    assert not allowed(later, 'e7')
    # closed by a pass, then a later failing evaluation: it stays closed as passed (no reopening), and that one wakes nothing
    passed = _facts(evaluations=[_eval(1, failed=['a']), _eval(2, agent=_cand_ref(1), eligible=True),
                                 _eval(3, failed=['a'])], candidates=[_record(1)], gate_met=frozenset({'e2'}))
    assert autopilot.row_reason(passed, SPEC, REF) == 'passed'
    assert allowed(passed, 'e2') and not allowed(passed, 'e3') and not allowed(passed, 'e1')
    # the loop's own stop, judged per prefix too
    stop_after_two = lambda ids: 'no_improvement' if 'e2' in ids else None   # noqa: E731
    looped = _facts(evaluations=[_eval(1, failed=['a']), _eval(2, agent=_cand_ref(1), failed=['b']), _eval(3, failed=['a'])],
                    candidates=[_record(1)])
    assert allowed(looped, 'e2', loop_stop_at=stop_after_two) and not allowed(looped, 'e3', loop_stop_at=stop_after_two)
    # a stop, a change that needs the person, a given-up wake and the wake bound wake nothing, also for the closing evaluation
    assert not allowed(_facts(evaluations=[_eval(1), _eval(2)], woken={'e1': 'cancelled'}), 'e2')
    assert not allowed(_facts(evaluations=[_eval(1)], candidates=[_record(1, spec={'tools': {'modules': ['x']}})]), 'e1')
    assert not allowed(_facts(evaluations=[_eval(1), _eval(2)], woken={'e1': 'completed'}, person_after_wake=True), 'e2')
    evals = [_eval(n, failed=[f'c{n}']) for n in range(autopilot.WAKE_LIMIT + 1)]
    woke = {f'e{n}': 'completed' for n in range(autopilot.WAKE_LIMIT)}
    assert not allowed(_facts(evaluations=evals, woken=woke), f'e{autopilot.WAKE_LIMIT}')
    assert allowed(_facts(evaluations=evals[:-1], woken=woke), f'e{autopilot.WAKE_LIMIT - 1}'), 'its own replayed wake'


def test_the_status_line_says_whether_a_window_is_open_and_the_rounds_left():
    open_ = autopilot.window_of(_facts(evaluations=[_eval(1, failed=['a'])], candidates=[_record(1)]), SPEC, REF)
    assert autopilot.window_text(open_) == (f'Autopilot window: open; rounds used 1 of {MAX_ROUNDS}. You get a turn by '
                                            'yourself when a self-test of this build ends.')
    closed = autopilot.window_of(_facts(evaluations=[_eval(1, reason='cap_reached')]), SPEC, REF)
    assert autopilot.window_text(closed).startswith('Autopilot window: closed (the testing budget on the build card is used up)')
    stopped = autopilot.window_of(_facts(evaluations=[_eval(1, failed=['a'])]), SPEC, REF, lambda ids: 'no_improvement')
    assert autopilot.window_text(stopped).startswith('Autopilot window: closed (the improvement loop stopped)')
    assert autopilot.window_text(None) is None, 'no window bound: nothing is said'
    # the newest evaluation's wake, as Studio shows it
    assert autopilot.window_of(_facts(evaluations=[_eval(1)], pending=frozenset({'e1'})), SPEC, REF).wake == 'pending'
    assert autopilot.window_of(_facts(evaluations=[_eval(1)], woken={'e1': 'running'}), SPEC, REF).wake == 'woken'
    gone = autopilot.window_of(_facts(evaluations=[_eval(1)], given_up=frozenset({'e1'})), SPEC, REF)
    assert (gone.wake, gone.reason) == ('given_up', 'wake_failed')


def test_the_card_shows_the_window_and_turning_it_on_or_off_alone_is_no_new_build():
    from agentogami.hosts.buildspec_destination import _same_build, build_card
    base = {'spec': {'profile': 'act', 'audience': 'customer'}, 'build_profile': {}, 'build_audience': {}}
    on = {**base, 'build_autopilot': {'autopilot': 'on', 'revision': 0, 'actor': None}, 'autopilot': {'rounds': MAX_ROUNDS}}
    off = {**base, 'build_autopilot': {'autopilot': 'off', 'revision': 1, 'actor': {'subject_id': 'u1'}}}
    assert build_card(on)['autopilot'] == {'on': True, 'rounds': MAX_ROUNDS, 'revision': 0}
    assert build_card(off)['autopilot'] == {'on': False, 'rounds': None, 'revision': 1}
    assert 'autopilot' not in build_card(base), 'a card made before RF-21 says nothing about a window'
    assert _same_build(on, off) and _same_build(on, base)


def test_a_workspace_with_no_choice_reads_fixing_by_itself_off_and_a_card_made_under_the_old_default_is_prepared_again(tmp_path):
    """Fixing by itself is offered, never automatic: a workspace whose owner never chose reads `off` at revision zero, so its
    build card binds no window. Only the owner's own choice turns it on (revision 1). A card prepared while the default was `on`
    carries that record, which is no longer what the store reads, so its build is refused with the card's own sentence."""
    import hashlib
    from agentogami.hosts.product import ProductServices
    from tests.hosts.test_quality_named_risk import principal
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    wid = products.create(alice)
    store = products.store()
    found = store.build_autopilot(wid)
    assert {key: found[key] for key in ('autopilot', 'revision', 'actor')} == {'autopilot': 'off', 'revision': 0, 'actor': None}
    old = {'autopilot': 'on', 'revision': 0, 'actor': None}
    old_hash = 'sha256:' + hashlib.sha256(json.dumps({'workspace_id': wid, **old}, sort_keys=True,
                                                     separators=(',', ':')).encode('utf-8')).hexdigest()
    assert found != {**old, 'content_hash': old_hash}, 'a card made under the old default is a changed choice: prepare again'
    owner = store.status(wid)['principal']
    on = store.set_build_autopilot(wid, expected_revision=0, autopilot='on', principal=owner)
    assert (on['autopilot'], on['revision']) == ('on', 1)


# --- the host: wake, candidate rounds, the end of the window ---------------------------------------------------------

READY = 'ANSWER-READY'


def _agent():
    """The agent under test: it answers the status question correctly only when its instructions say READY."""
    async def reply(sent):
        body = sent.body.decode()
        if 'What is the status?' in body:
            return Text('Ready' if READY in body else 'Not sure')
        return Text('Done')
    return CensusTransport('anthropic', [reply] * 400)


async def _tasks(kernel, wid=None):
    """The host-made tasks by origin; with `wid`, only those linked to that workspace's design conversation (the database schema
    is shared by the tests of this module)."""
    from agentogami.hosts.task_schema import links, tasks
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(tasks))).mappings().all()
        linked = {row.task_id: row.target for row in (await conn.execute(select(links.c.task_id, links.c.target)))}
    wid = wid or _CURRENT.get('wid')
    return {(row['source_message'] or {}).get('origin'): dict(row) for row in rows
            if wid is None or linked.get(row['task_id']) == f'brain:{wid}'}


_CURRENT = {}   # the workspace of the test running now (set by `_fixture`)


async def _drive(kernel, products, job):
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    async with httpx.AsyncClient(transport=_agent()) as http:
        return await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)


async def _woken_runs(kernel):
    from agentogami.kernel.state import tables
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.runs.c.run_id, tables.runs.c.status, tables.runs.c.session_id)
                .order_by(tables.runs.c.created_at))).mappings().all()


async def _admitted_origin(kernel, run_id):
    from agentogami.kernel.state import tables
    async with kernel.host.engine.connect() as conn:
        [payload] = (await conn.execute(select(tables.outbox_events.c.payload).where(
            tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == 'run.admitted'))).scalars().all()
    return payload.get('origin')


async def _execute(kernel, run_id):
    [lease] = await kernel.runtime.claim('autopilot-worker', 1)
    assert lease.run_id == run_id
    await kernel.runtime.execute(lease)


def _candidate_ref(made, ref):
    return {'client_id': ref['client_id'], 'name': made['payload']['spec']['name'],
            'version': made['payload']['spec']['version'], 'spec_hash': made['payload']['spec_hash']}


async def _candidates(kernel):
    from agentogami.capabilities.quality.tables import candidates
    query = select(candidates)
    if _CURRENT.get('wid'):
        query = query.where(candidates.c.workspace_id == _CURRENT['wid'])
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(query)).mappings().all()


def _round(shared, products, wid, text):
    """A woken designer turn: an instructions-only candidate under the improvement task, then its retest (no task named:
    the build's own self-test task and cap)."""
    async def edit(_):
        kernel = shared['kernel']
        improvement = (await _tasks(kernel))['improvement']['task_id']
        return ToolCall('edit_candidate', {'workspace_id': wid, 'task': improvement,
            'base': products.store().status(wid)['spec_ref'], 'parent': None,
            'operations': [{'kind': 'instructions', 'text': text, 'reason': 'The status case failed.'}]})

    async def evaluate(_):
        kernel = shared['kernel']
        ref = products.store().status(wid)['spec_ref']
        [made] = [row for row in await _candidates(kernel) if row['payload']['spec']['instructions'] == text]
        request = shared['baseline'].claim.request.model_dump(mode='json')
        return ToolCall('eval_run', {**{key: request[key] for key in ('workspace_id', 'set_version', 'set_sha256',
            'fixture_version', 'fixture_sha256')}, 'agent_version': _candidate_ref(made, ref),
            'total_limits': TOTAL, 'case_limits': CASE_LIMITS})
    return [edit, evaluate, Text('Retesting')]


@pytest.mark.postgres
def test_the_host_wakes_the_designer_and_instruction_only_rounds_retest_without_a_card_until_the_window_closes(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The build card (window on by default) is approved once; each finished self-test wakes the designer with no person's
    message, the woken turn makes an instructions-only candidate and retests it under the card's cap with no new card, for
    the improvement loop's rounds; the retest of the last round wakes the designer once more (it reports and stops) and then
    nothing wakes it. The live agent never changed. On the old code nothing wakes the designer (no mark, no wake) and the
    candidate's retest is refused (P23)."""
    # Offline every case is graded indeterminate (no judge), so the improvement loop's own step would stop after the first round
    # (that stop is its own test below); here the loop is taken as going on, so the window's own rules end it after its rounds.
    async def going_on(*args, **kwargs):
        return None
    monkeypatch.setattr(autopilot, 'loop_stops', going_on)
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    texts = [f'Answer briefly, version {n}.' for n in range(1, MAX_ROUNDS + 1)]
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
        *[reply for text in texts for reply in _round(shared, products, wid, text)],
        Text('All three rounds are used; here is what changed and the result.'), _final_build(products, wid, texts[1]),
        Text('Here is the one card for the improved version.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            shared['baseline'] = job
            committed = products.store().status(wid)['spec_ref']
            before = {row['run_id'] for row in await _woken_runs(kernel)}
            report = await _drive(kernel, products, job)
            task = (await _tasks(kernel))['self-test']
            assert task['waiting_reason'] == autopilot.wake_mark(job.evaluation_id), (
                report.phase, report.report.get('incomplete_reason'), task['state'])
            woken, tested = [], {job.evaluation_id}
            for round_ in range(MAX_ROUNDS + 1):
                [run_id] = await autopilot.wake_due(kernel, products)
                woken.append(run_id)
                assert (await _tasks(kernel))['self-test']['waiting_reason'] is None, 'the mark is cleared'
                assert await autopilot.wake_due(kernel, products) == [], 'one wake per finished self-test'
                assert await _admitted_origin(kernel, run_id) == 'unclassified', 'never a person\'s message'
                await _execute(kernel, run_id)
                assert not (await api.get('/api/approvals', headers=_headers())).json(), 'no card inside the window'
                if round_ == MAX_ROUNDS:
                    break
                jobs = [item for item in await _jobs(kernel, wid) if item.evaluation_id not in tested]
                assert len(jobs) == 1, _tool_results(source)[-3:]
                [retest] = jobs
                assert retest.claim.request.agent_version.model_dump(mode='json') != committed
                assert retest.claim.request.task == job.claim.request.task, "the build's own self-test task and cap"
                await _drive(kernel, products, retest)
                tested.add(retest.evaluation_id)
            runs = await _woken_runs(kernel)
            assert [row['session_id'] for row in runs if row['run_id'] in woken] == [f'brain:{wid}'] * (MAX_ROUNDS + 1)
            # the window is closed: every round used and tested; nothing wakes the designer again
            window, *_ = await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid)
            assert (window.open, window.reason, window.used) == (False, 'rounds_used', MAX_ROUNDS)
            assert await autopilot.wake_due(kernel, products) == []
            # the live agent and the committed build never changed; nothing was delivered or approved
            assert products.store().status(wid)['spec_ref'] == committed
            assert len(await _candidates(kernel)) == MAX_ROUNDS
            designer = {row['run_id'] for row in runs if row['session_id'] == f'brain:{wid}'}
            assert designer - before == set(woken), 'no other designer turn was started'
            # the designer reads the window on its status line (never guesses it): open with its rounds, then closed and why
            bodies = [request.body.decode('utf-8') for request in source.requests]
            assert any(f'Autopilot window: open; rounds used 0 of {MAX_ROUNDS}.' in body for body in bodies)
            import re
            assert any(f'Autopilot window: open; rounds used {MAX_ROUNDS - 1} of {MAX_ROUNDS}.' in body for body in bodies), sorted(
                {found for body in bodies for found in re.findall(r'Autopilot window: [^.]*\.', body)})
            assert f'Autopilot window: closed (all rounds were used); rounds used {MAX_ROUNDS} of {MAX_ROUNDS}.' in bodies[-1]
            # Studio: each woken turn's input is an event part, never the client's words; the window's own read says why it closed
            transcript = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
            parts = [part for message in transcript['messages'] for part in message['parts']]
            assert sum(part.get('kind') == 'event' and part.get('event') == 'autopilot_wake' for part in parts) == MAX_ROUNDS + 1
            assert not any(part.get('kind') == 'text' and part.get('text') == autopilot.WAKE_INPUT for part in parts)
            view = (await api.get(f'/api/workspaces/{wid}/designer/autopilot', headers=_headers())).json()
            assert view == {'bound': True, 'open': False, 'used': MAX_ROUNDS, 'allowed': MAX_ROUNDS, 'reason': 'rounds_used',
                            'wake': 'woken'}
            # review finding 10: the ONE card that follows the window, for a retested candidate's exact instructions: the window
            # is off by default on it (one window per design change the client made), and it says the result was measured on
            # this exact text, from that candidate's own retest
            await _turn(api, kernel, wid, 'final-build')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            shown = json.loads(card['description'])['card']['autopilot']
            assert shown['on'] is False and shown['rounds'] is None, shown
            assert shown['origin']['rounds'] == MAX_ROUNDS and shown['origin']['measured'] is True, shown
            assert shown['origin']['of'] and shown['origin']['passed'] is not None
            # round-2 review (5): the client approves it and it builds: its origin was read once for this design and kept, so the
            # build compiles the very manifest the card showed; the committed build is now that candidate's exact instructions
            async def unreadable(*args, **kwargs):   # the window's read times out at approval time: the kept origin is used
                raise TimeoutError()
            monkeypatch.setattr(autopilot, 'retested_candidates', unreadable)
            decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                                     json={'decision': 'approve', 'revision': card['revision']})
            assert decided.status_code == 200, decided.text
            [lease] = await kernel.runtime.claim('final-build', 1)
            await kernel.runtime.execute(lease)
            built = products.store().status(wid)
            assert built['spec_ref'] != committed, 'the follow-up card was built'
            assert built['autopilot_origin']['origin']['measured'] is True
            spec = await kernel.composer._snapshot(__import__('agentogami.contracts', fromlist=['SpecRef']).SpecRef.model_validate(
                built['spec_ref']))
            assert spec.instructions == texts[1]
            # the new build's approval bound no window (off on that card): nothing wakes the designer for its self-tests
            assert await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid) is None
    run_async(scenario())


@pytest.mark.postgres
def test_the_loops_own_stop_closes_the_window_with_one_closing_turn_and_a_later_retest_is_refused(brain_api_db, brain_client,
                                                                                                tmp_path):
    """The improvement loop's own step (04.99 next_step on the report cards) stops after a round that improved nothing: the
    retest that showed it wakes the designer once (it reports and stops), a candidate it makes then is not retested, and nothing
    wakes it again (review finding 3: an evaluation after closure)."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
        *_round(shared, products, wid, 'Answer briefly.'), *_round(shared, products, wid, 'Answer very briefly.'),
        Text('No better version was found.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            [first] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, first)
            [retest] = [item for item in await _jobs(kernel, wid) if item.evaluation_id != job.evaluation_id]
            await _drive(kernel, products, retest)
            [closing] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, closing)
            assert 'the autopilot window is closed (the improvement loop stopped)' in json.dumps(_tool_results(source)[-1])
            assert len(await _jobs(kernel, wid)) == 2, 'the closing turn retested nothing'
            assert await autopilot.wake_due(kernel, products) == []
            bodies = [request.body.decode('utf-8') for request in source.requests]
            assert any('Autopilot window: closed (the improvement loop stopped)' in body for body in bodies)
    run_async(scenario())


@pytest.mark.postgres
def test_a_person_who_spoke_after_the_self_test_ended_gets_no_second_turn_and_the_same_words_typed_are_never_an_event(
        brain_api_db, brain_client, tmp_path):
    """Codex continue_if_idle: the conversation is continued only when nobody spoke after the self-test ended. A person who
    types the event's exact words is still the person: their message stays text (the event comes from the run's admission)."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), Text('Here is the result.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            result = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                    json={'input': autopilot.WAKE_INPUT, 'request_key': 'person-after'})
            assert result.status_code == 202, result.text
            await _execute(kernel, result.json()['run_id'])
            assert await autopilot.wake_due(kernel, products) == []
            assert (await _tasks(kernel))['self-test']['waiting_reason'] is None, 'the mark is cleared: nothing to wake'
            transcript = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
            parts = [part for message in transcript['messages'] for part in message['parts']]
            assert not any(part.get('kind') == 'event' for part in parts)
            assert any(part.get('kind') == 'text' and part.get('text') == autopilot.WAKE_INPUT for part in parts)
    run_async(scenario())


def _final_build(products, wid, text):
    """The designer puts a retested candidate's instructions into the design and asks for the one build card."""
    async def build(_):
        import hashlib
        content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': text, 'dials': {'max_cost_usd': 0.5}})
        products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
        return ToolCall('brain.build_agent', {'workspace_id': wid,
                                              'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})
    return build


def test_the_version_history_says_a_version_came_from_the_designers_own_fixing_rounds():
    """Review finding 10 (c): the history line of a version whose build card followed the window, beside the changes' own whys."""
    from agentogami.hosts.improvement_history import HistoryChange, HistoryVersion, ImprovementHistory, brain_text
    change = HistoryChange(part='prompt', what='Answer briefly.', why='The status case failed.', basis='case', case='c' * 64)
    text = brain_text(ImprovementHistory(versions=(HistoryVersion(version=2, changes=(change,), autopilot_rounds=2),)))
    assert '  v2 came from your own fixing rounds in the autopilot window (2)' in text
    assert 'why: The status case failed.' in text


def _tool_results(source):
    messages = json.loads(source.requests[-1].body)['messages']
    return [block for message in messages for block in message.get('content', [])
            if isinstance(block, dict) and block.get('type') == 'tool_result']


def autopilot_principal(settings):
    from clients.brain.test_asgi_brain import _who
    return _who(settings.client_id)


async def _drive_baseline_and_wake(api, kernel, products, wid, shared):
    job = await _built_and_admitted(api, kernel, wid)
    shared['baseline'] = job
    await _drive(kernel, products, job)
    return job


def _evaluate_call(shared, products, wid, pick):
    """eval_run of the candidate `pick(candidates)` chooses, under the build's own self-test task (no task named)."""
    async def evaluate(_):
        kernel = shared['kernel']
        made = pick(await _candidates(kernel))
        request = shared['baseline'].claim.request.model_dump(mode='json')
        return ToolCall('eval_run', {**{key: request[key] for key in ('workspace_id', 'set_version', 'set_sha256',
            'fixture_version', 'fixture_sha256')}, 'agent_version': _candidate_ref(made, products.store().status(wid)['spec_ref']),
            'total_limits': TOTAL, 'case_limits': CASE_LIMITS})
    return evaluate


def _last_receipt(sent):
    """The JSON receipt of the designer's previous call, as the live brain read it from its own history."""
    blocks = [block for message in json.loads(sent.body)['messages'] if isinstance(message['content'], list)
              for block in message['content'] if block.get('type') == 'tool_result']
    content = blocks[-1]['content']
    return json.loads(content if isinstance(content, str) else content[0]['text'])


@pytest.mark.postgres
def test_row12_the_live_retest_named_the_candidate_by_its_candidate_id_and_the_receipt_now_gives_the_reference(
        brain_api_db, brain_client, tmp_path):
    """Live round 1, row 12 (p11 turn 5, `ws_44c737fee95c`, candidate 8752a2c1): the woken designer made an instructions-only
    candidate under the improvement task (task_bc2c..., the right one) and retested it with eval_run, naming it as it had to
    guess from edit_candidate's receipt: version = the candidate_id, spec_hash = the receipt's spec_hash, no limits. A candidate's
    spec version is another digest, so no candidate matched and the refusal said "evaluation target is not a candidate made under
    this build's improvement task": false (it was), so the brain gave up the window and sent the fix to the client as a new build
    card. Now the refusal says what the reference got wrong and where the right one is, and the receipt carries the candidate's
    exact `agent_version`; with it the same retest is admitted under the build's own self-test task, with no card."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    text = 'Answer briefly; a deferral settles nothing.'
    edit = _round(shared, products, wid, text)[0]

    def retest(reference):
        async def call(sent):
            if 'receipts' not in shared:   # the first retest reads edit_candidate's receipt; the second reuses it
                shared['receipts'] = [_last_receipt(sent)]
            request = shared['baseline'].claim.request.model_dump(mode='json')
            return ToolCall('eval_run', {**{key: request[key] for key in ('workspace_id', 'set_version', 'set_sha256',
                'fixture_version', 'fixture_sha256')}, 'agent_version': reference(shared['receipts'][0])})
        return call
    as_live = retest(lambda receipt: {**receipt['base'], 'spec_hash': receipt['spec_hash'], 'version': receipt['candidate_id']})
    named = retest(lambda receipt: receipt['agent_version'])
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), edit, as_live, named, Text('Retesting')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            [run_id] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, run_id)
            results = [json.dumps(block) for block in _tool_results(source)[-3:]]
            [made] = await _candidates(kernel)
            receipt = shared['receipts'][0]
            assert receipt['agent_version'] == _candidate_ref(made, products.store().status(wid)['spec_ref']), receipt
            assert receipt['agent_version']['version'] != receipt['candidate_id'], 'the live brain\'s guess was wrong, not the task'
            refused = results[1]
            assert "not a candidate made under this build's improvement task" not in refused, refused
            assert 'names no candidate of this workspace' in refused and 'agent_version' in refused, refused
            assert 'candidate_id' in refused, 'it says what was wrong: a candidate is not named by its candidate_id'
            [retested] = [item for item in await _jobs(kernel, wid) if item.evaluation_id != job.evaluation_id]
            assert retested.claim.request.agent_version.model_dump(mode='json') == receipt['agent_version']
            assert retested.claim.request.task == job.claim.request.task, "the build's own self-test task and cap"
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'no card inside the window'
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('choice', ['never chosen', 'turned off'])
def test_an_approval_without_the_window_gets_only_a_report_and_nothing_after_the_click_opens_one(
        brain_api_db, brain_client, tmp_path, choice):
    """The owner never chose (fixing by itself is off by default) or turned the window off on the card: the build stops at its
    report. The finished self-test wakes no fixing turn: the Brain gets one turn that only reports it (D-893; until then the test
    ended in silence), and no repair round starts (no evaluation besides the self-test, so nothing is spent on one); the person's own
    message is the way on, and the candidate's retest is refused as before (P23).
    Turning the stored choice on after the click, a note or a brain tool call opens nothing: only the approval that binds the
    window does."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client, window=choice == 'turned off')
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), Text('The test is done.'),
        *_round(shared, products, wid, 'Answer briefly.')[:2], Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            revision = 0
            if choice == 'turned off':
                off = await api.put(f'/api/workspaces/{wid}/composition/autopilot', headers=_headers(),
                                    json={'autopilot': 'off', 'expected_revision': 1})
                assert off.status_code == 200 and off.json()['autopilot'] == 'off', off.text
                revision = 2
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            assert (await _tasks(kernel))['self-test']['waiting_reason'] == autopilot.report_mark(job.evaluation_id), 'a report, no wake'
            from agentogami.hosts import improve_after_build
            assert await improve_after_build.continue_due(kernel, products) == [], 'no turn after the build by itself either'
            # after the click, the stored choice goes back on (and could be a note, a draft, anything): the build stays windowless
            on = await api.put(f'/api/workspaces/{wid}/composition/autopilot', headers=_headers(),
                               json={'autopilot': 'on', 'expected_revision': revision})
            assert on.status_code == 200, on.text
            assert await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid) is None
            [report] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, report)
            assert await autopilot.wake_due(kernel, products) == [], 'one report, and turning the choice on wakes nothing'
            # the person's own turn (as Continue sends it): the candidate is made, its retest is refused as before
            run = await _turn(api, kernel, wid, 'continue')
            # refused by name with no effect (P23's words; under load the self-test task's own guard may answer first, as before)
            last = json.dumps(_tool_results(source)[-1])
            assert "is a candidate, not the committed build" in last or 'execution task is unavailable' in last, last
            assert [item.evaluation_id for item in await _jobs(kernel, wid)] == [job.evaluation_id]
            assert run
    run_async(scenario())


@pytest.mark.postgres
def test_a_change_that_is_not_instructions_only_or_the_clients_stop_closes_the_window(brain_api_db, brain_client, tmp_path):
    """Inside the window a model-role candidate is refused by name (the person is asked: a new build card) and closes the
    window; the client's Stop of a woken turn closes it too, and a later retest is refused."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)

    async def role_edit(_):
        kernel = shared['kernel']
        improvement = (await _tasks(kernel))['improvement']['task_id']
        ref = products.store().status(wid)['spec_ref']
        main = (await kernel.composer._snapshot(__import__('agentogami.contracts', fromlist=['SpecRef']).SpecRef
                                                .model_validate(ref))).models['main']
        return ToolCall('edit_candidate', {'workspace_id': wid, 'task': improvement, 'base': ref, 'parent': None,
            'operations': [{'kind': 'model_role', 'role': 'main', 'reason': 'Shorter answers.',
                            'value': {'model': main.model, 'max_output_tokens': max(1, main.max_output_tokens // 2)}}]})
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
        role_edit, _evaluate_call(shared, products, wid, lambda rows: rows[-1]), Text('That needs the client.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            [run_id] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, run_id)
            result = json.dumps(_tool_results(source)[-1])
            assert "changes more than the agent's instructions" in result, result
            assert [item.evaluation_id for item in await _jobs(kernel, wid)] == [job.evaluation_id], 'nothing was retested'
            window, *_ = await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid)
            assert (window.open, window.reason) == (False, 'needs_person')
    run_async(scenario())


@pytest.mark.postgres
def test_the_clients_stop_of_a_woken_turn_closes_the_window(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
        *_round(shared, products, wid, 'Answer briefly.')[:2], Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            [run_id] = await autopilot.wake_due(kernel, products)
            # the client presses Stop on the designer's turn (the run's own cancel control)
            assert (await api.post(f'/api/runs/{run_id}/cancel', headers=_headers())).status_code in (200, 202)
            window, *_ = await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid)
            assert (window.open, window.reason) == (False, 'stopped')
            # the person's own next turn may still make a candidate, but nothing is retested by itself any more
            run = await _turn(api, kernel, wid, 'after-stop')
            assert 'the autopilot window is closed (it was stopped)' in json.dumps(_tool_results(source)), (
                run, len(source.requests), (await api.get(f'/api/runs/{run}', headers=_headers())).json())
            assert [item.evaluation_id for item in await _jobs(kernel, wid)] == [job.evaluation_id]
    run_async(scenario())


@pytest.mark.postgres
def test_a_crash_between_the_self_tests_end_and_the_wake_wakes_exactly_once_after_restart_and_two_workers_wake_once(
        brain_api_db, brain_client, tmp_path):
    """The mark is written in the report's own unit; the host that wrote it stops before any wake. After the restart the
    scanner's pass wakes the designer once, two passes at once (two workers) still once, and a later pass not again."""
    import asyncio
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def first_life():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            assert (await _tasks(kernel))['self-test']['waiting_reason'] == autopilot.wake_mark(job.evaluation_id)
            return {row['run_id'] for row in await _woken_runs(kernel) if row['session_id'] == f'brain:{wid}'}
        # the process ends here: no wake was started

    async def second_life(before):
        async with _serve(settings, client, products, CensusTransport('anthropic', [])) as (api, kernel):
            first, second = await asyncio.gather(autopilot.wake_due(kernel, products), autopilot.wake_due(kernel, products))
            woken = set(first) | set(second)
            assert len(woken) == 1, (first, second)
            assert await autopilot.wake_due(kernel, products) == []
            designer = {row['run_id'] for row in await _woken_runs(kernel) if row['session_id'] == f'brain:{wid}'}
            assert designer - before == woken
            assert (await _tasks(kernel))['self-test']['waiting_reason'] is None
    before = run_async(first_life())
    run_async(second_life(before))


@pytest.mark.postgres
def test_the_window_is_on_the_card_bound_by_its_digest_and_the_client_turns_it_off_before_approving(
        brain_api_db, brain_client, tmp_path):
    """The card shows the window (off by default: offered, not automatic); turning it on on the card re-prepares the card (a new
    digest) and the approval's digest covers it (it is in the build operation's preconditions); turning it off again re-prepares
    it without a window. A choice changed after the card was prepared, without that refresh, makes the old card unbuildable."""
    from agentogami.kernel.state import tables
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client, window=False)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def pending(kernel):
        async with kernel.host.engine.connect() as conn:
            [op] = (await conn.execute(select(tables.operations).where(tables.operations.c.tool == 'brain.build_agent',
                tables.operations.c.resource_key == f'brain:workspace:{wid}',
                tables.operations.c.status == 'awaiting_approval'))).mappings().all()
            [approval] = (await conn.execute(select(tables.approvals).where(
                tables.approvals.c.approval_id == op['approval_id']))).mappings().all()
        return op, approval

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            await _turn(api, kernel, wid, 'p12-build')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            shown = json.loads(card['description'])['card']
            assert shown['autopilot'] == {'on': False, 'rounds': None, 'revision': 0}, 'off by default'
            op0, _ = await pending(kernel)
            assert 'autopilot' not in op0['preconditions']['build_manifest']
            # the client turns it on on the card: the card is re-prepared with the window, under a new digest
            assert (await api.put(f'/api/workspaces/{wid}/composition/autopilot', headers=_headers(),
                json={'autopilot': 'on', 'expected_revision': 0})).status_code == 200
            assert (await api.post(f'/api/workspaces/{wid}/composition/build-card/refresh', headers=_headers())).json()['refreshed'] is True
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            assert json.loads(card['description'])['card']['autopilot'] == {'on': True, 'rounds': MAX_ROUNDS, 'revision': 1}
            op, approval = await pending(kernel)
            assert op['digest'] != op0['digest']
            assert op['preconditions']['build_manifest']['autopilot'] == {'rounds': MAX_ROUNDS}
            assert approval['digest'] == op['digest']
            # the client turns it off on the card: the card is re-prepared, with a new digest
            assert (await api.put(f'/api/workspaces/{wid}/composition/autopilot', headers=_headers(),
                json={'autopilot': 'off', 'expected_revision': 1})).status_code == 200
            refreshed = await api.post(f'/api/workspaces/{wid}/composition/build-card/refresh', headers=_headers())
            assert refreshed.status_code == 200 and refreshed.json()['refreshed'] is True, refreshed.text
            op2, approval2 = await pending(kernel)
            assert 'autopilot' not in op2['preconditions']['build_manifest'] and op2['digest'] != op['digest']
            assert approval2['digest'] == op2['digest']
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            assert json.loads(card['description'])['card']['autopilot'] == {'on': False, 'rounds': None, 'revision': 2}
            # changed again without the refresh: the card the client sees is no longer what would be built
            assert (await api.put(f'/api/workspaces/{wid}/composition/autopilot', headers=_headers(),
                json={'autopilot': 'on', 'expected_revision': 2})).status_code == 200
            decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                                     json={'decision': 'approve', 'revision': card['revision']})
            assert decided.status_code == 200, decided.text
            [lease] = await kernel.runtime.claim('p12-build', 1)
            await kernel.runtime.execute(lease)
            assert not products.store().status(wid).get('spec_ref'), 'the stale card built nothing'
    run_async(scenario())


def _fixed_draft(products, wid, line):
    """A draft whose instructions hold `line`, added by an earlier fix the client asked for."""
    from brain.designer_ops import DraftState, HistoryEntry, dumps
    spec = {'spec_version': 1, 'name': wid, 'version': '1', 'profile': 'assist', 'instructions': f'Answer the supplied case.\n{line}',
            'models': {'main': {'model': 'anthropic:claude-opus-4-6', 'max_output_tokens': 1000}}}
    fix = HistoryEntry(seq=1, batch=1, part='prompt', setting='purpose', what='Instructions edited.', why='Clearer.', kind='client_words',
                       evidence='Review the design', before='a' * 64, after='b' * 64, added=(line,))
    products.store().write_file(wid, 'design/agent-draft.json', dumps(DraftState(spec=spec, spec_hash='ab' * 32, purpose_at='needs:1',
                                                                              history=(fix,))), authority='brain')


@pytest.mark.postgres
def test_the_wake_text_is_never_the_clients_words_in_the_woken_turn_or_any_later_one(brain_api_db, brain_client, tmp_path):
    """Review finding 1 (Critical): the platform's event text is a user prompt in the woken run and in every later turn's
    history, but the designer's evidence checks take only what a person sent (the runs' admission origin, read by the host). An
    internal audience, thorough testing, or the words that approve removing an earlier fix's line, quoting six words of it, are
    refused, in the woken turn and in the person's next turn. On 34165c94 all three passed."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    six = 'If the status line says the autopilot window is open'
    assert six in autopilot.WAKE_INPUT
    quoted = {'kind': 'client_words', 'text': six}
    call = ToolCall('propose_agent_ops', {'ops': [
        {'op': 'set_audience', 'audience': 'internal', 'evidence': quoted},
        {'op': 'record_setting', 'setting': 'self_test_rigour', 'value': 'thorough', 'evidence': quoted}]})
    # D-894: the approving words are read where a change really removes an earlier fix's line, so the draft holds one
    undo = ToolCall('propose_agent_ops', {'ops': [{'op': 'edit_purpose', 'old': 'Give the open status last.', 'new': 'Be brief.',
        'why': 'Shorter.', 'evidence': {'kind': 'client_words', 'text': 'Review the design'}, 'approved_by': quoted}]})
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), call, undo, Text('Refused'), call, undo,
                                           Text('Refused again')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            _fixed_draft(products, wid, 'Give the open status last.')
            [run_id] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, run_id)
            for turn in ('woken', 'person'):
                result, undone = (json.dumps(item) for item in _tool_results(source)[-2:])
                assert 'An internal audience (staff only) needs the client' in result, (turn, result)
                assert 'Thorough testing needs the client' in result, (turn, result)
                assert 'approved_by.text' in undone and 'added by an earlier fix' in undone, (turn, undone)
                if turn == 'woken':
                    await _turn(api, kernel, wid, 'person-after-wake')
    run_async(scenario())


@pytest.mark.postgres
def test_a_message_from_the_client_while_a_retest_runs_stops_the_window(brain_api_db, brain_client, tmp_path):
    """Review finding 4: the client writes "stop fixing it" while the designer's retest runs. A person's message in that
    conversation after the window's latest wake stops the window: the retest's end wakes no fixing turn, and the window reads
    stopped; the Brain only reports that result (D-893). On 34165c94 the retest's end woke the designer and the window stayed open."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
        *_round(shared, products, wid, 'Answer briefly.'), Text('Understood, I will stop.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            [run_id] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, run_id)
            [retest] = [item for item in await _jobs(kernel, wid) if item.evaluation_id != job.evaluation_id]
            result = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                    json={'input': 'Stop fixing it.', 'request_key': 'stop-fixing'})
            assert result.status_code == 202, result.text
            await _execute(kernel, result.json()['run_id'])
            await _drive(kernel, products, retest)
            assert (await _tasks(kernel))['self-test']['waiting_reason'] == autopilot.report_mark(retest.evaluation_id), 'no wake mark'
            [report] = await autopilot.wake_due(kernel, products)
            from agentogami.kernel.state import tables
            async with kernel.host.engine.connect() as conn:
                text = (await conn.execute(select(tables.runs.c.input).where(tables.runs.c.run_id == report))).scalar_one()
            assert text == autopilot.REPORT_INPUT, 'the retest is reported, never fixed'
            window, *_ = await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid)
            assert (window.open, window.reason) == (False, 'client_message')
    run_async(scenario())


@pytest.mark.postgres
def test_after_a_restore_the_build_has_no_window_and_a_pending_wake_wakes_nothing(brain_api_db, brain_client, tmp_path,
                                                                               monkeypatch):
    """Review finding 3, the rollback: a restore commits the version again under a `restore:` receipt (rollback_service), which no
    `brain.build_agent` operation carries, so the restored build has no consumed card approval and binds no window; a wake still
    pending from before the restore wakes nothing (the build changed) and the mark is cleared."""
    from agentogami.hosts import build_approval as approvals
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            assert (await _tasks(kernel))['self-test']['waiting_reason'].startswith(autopilot.WAKE_MARK)
            real = approvals.committed_build_keys

            def restored(*args, **kwargs):   # the committed binding as a restore leaves it: its receipt key is `restore:...`
                ref, manifest, _ = real(*args, **kwargs)
                return ref, manifest, ('restore:' + 'a' * 64,)
            monkeypatch.setattr(approvals, 'committed_build_keys', restored)
            assert await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid) is None
            assert await autopilot.wake_due(kernel, products) == []
            assert (await _tasks(kernel))['self-test']['waiting_reason'] is None
    run_async(scenario())


@pytest.mark.postgres
def test_the_critic_and_the_retests_share_the_one_cap_and_a_retest_that_would_pass_it_closes_the_window(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Review finding 2: while a window is bound, the first self-test, the retests and the critic share the ONE cap the card
    shows. When what the self-test and improvement tasks spent leaves less than a case needs, the retest is refused by name and
    the window closes as "the testing budget on the build card is used up"; the critic's own allowance is that cap less what the
    self-test spent (`improvement_shared_spend`). On 34165c94 the critic had a second cap of its own and the retest was admitted."""
    from agentogami.kernel.policy import scope_of
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings),
        *_round(shared, products, wid, 'Answer briefly.'), Text('The budget is used up.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            found = await _tasks(kernel)
            async with kernel.host.units(scope_of(autopilot_principal(settings))) as uow:
                spent = await autopilot.window_spent(uow, settings.client_id, 't1', job.claim.approval_id)
                assert spent is not None and spent >= 0
                # the critic's improvement task is charged what the self-test task spent (and nothing for any other task)
                assert await autopilot.improvement_shared_spend(uow, found['improvement']) == await autopilot._spent(
                    uow, settings.client_id, 't1', {found['self-test']['task_id']})
                assert await autopilot.improvement_shared_spend(uow, found['self-test']) == 0
                manifest = await autopilot.bound_manifest(uow.session, settings.client_id, 't1', job.claim.approval_id)
            cap = autopilot.cap_of(manifest)

            async def nearly_all(*args, **kwargs):   # the critic and the first self-test used all but 10 micro-units of the cap
                return cap - 10
            monkeypatch.setattr(autopilot, 'window_spent', nearly_all)
            [run_id] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, run_id)
            result = json.dumps(_tool_results(source)[-1])
            assert 'the testing budget on the build card is used up' in result or 'testing budget on the build card has' in result, result
            assert [item.evaluation_id for item in await _jobs(kernel, wid)] == [job.evaluation_id], 'no retest was admitted'
            window, *_ = await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid)
            assert (window.open, window.reason) == (False, 'spend')
    run_async(scenario())


@pytest.mark.postgres
def test_a_wake_that_cannot_happen_is_never_lost_silently(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Review finding 5: a busy build read keeps the mark (tried again); a mark that keeps failing is given up after
    MAX_WAKE_FAILURES tries, and a wake that cannot run (the conversation is in chat mode) is given up at once. A given-up wake
    closes the window with a reason the client sees, and Studio's read says the wake was given up (so it never says the
    designer continues by itself). On 34165c94 the mark was cleared and nothing said so."""
    from agentogami.capabilities.quality.service import QualityRefused
    from agentogami.hosts import build_approval as approvals
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            mark = autopilot.wake_mark(job.evaluation_id)
            real = approvals.committed_build_keys

            def busy(*args, **kwargs):
                raise QualityRefused(approvals.UNPROVEN)
            monkeypatch.setattr(approvals, 'committed_build_keys', busy)
            failures = {}
            for _ in range(autopilot.MAX_WAKE_FAILURES - 1):
                assert await autopilot.wake_due(kernel, products, failures) == []
                assert (await _tasks(kernel))['self-test']['waiting_reason'] == mark, 'a busy read keeps the mark'
            assert await autopilot.wake_due(kernel, products, failures) == []
            given = autopilot.GIVEN_UP_MARK + job.evaluation_id
            assert (await _tasks(kernel))['self-test']['waiting_reason'] == given, 'given up after the bound'
            monkeypatch.setattr(approvals, 'committed_build_keys', real)
            window, *_ = await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid)
            assert (window.open, window.reason, window.wake) == (False, 'wake_failed', 'given_up')
            view = (await api.get(f'/api/workspaces/{wid}/designer/autopilot', headers=_headers())).json()
            assert (view['reason'], view['wake']) == ('wake_failed', 'given_up')
            assert 'could not be started by itself' in autopilot.window_text(window)
    run_async(scenario())


@pytest.mark.postgres
def test_a_conversation_in_chat_mode_gives_the_wake_up_at_once(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'chat'})).status_code == 200
            assert await autopilot.wake_due(kernel, products) == []
            assert (await _tasks(kernel))['self-test']['waiting_reason'] == autopilot.GIVEN_UP_MARK + job.evaluation_id
            view = (await api.get(f'/api/workspaces/{wid}/designer/autopilot', headers=_headers())).json()
            assert (view['open'], view['reason'], view['wake']) == (False, 'wake_failed', 'given_up')
    run_async(scenario())


@pytest.mark.postgres
def test_a_windowed_build_runs_its_self_test_with_left_out_limits_from_the_brain_and_from_the_quality_tab(
        brain_api_db, brain_client, tmp_path):
    """Round-2 review (Critical): the window is on by default, so the ordinary self-test of a windowed build must be admitted when
    its limits are left out: the brain's eval_run with no limits, and the Quality tab's own run (whose request carries none). The
    shared cap is applied to the limits as filled in. On 7e70833a both were refused ("set total_limits.spend at most that")."""
    from test_quality_evaluation_route import PATH, _post, _published
    from agentogami.kernel.policy import scope_of
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)

    async def evaluate(_):
        kernel = shared['kernel']
        from test_rebuild_selftest import _versions
        published = await _versions(kernel, wid)
        return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref']))
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], evaluate, Text('Admitted')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'win')
            # the brain's eval_run with no limits: the first self-test after the build
            await _turn(api, kernel, wid, 'win-eval')
            [job] = await _jobs(kernel, wid)
            async with kernel.host.units(scope_of(autopilot_principal(settings))) as uow:
                manifest = await autopilot.bound_manifest(uow.session, settings.client_id, 't1', job.claim.approval_id)
            assert manifest is not None, 'the build has the window'
            assert job.claim.request.total_limits.spend <= autopilot.cap_of(manifest)
            await _drive(kernel, products, job)
            # the Quality tab's own run (its request carries no limits): admitted within what is left of the one cap
            started = await _post(api, wid, 'win-route')
            assert started.status_code == 202, started.text
            [rerun] = [item for item in await _jobs(kernel, wid) if item.evaluation_id != job.evaluation_id]
            async with kernel.host.units(scope_of(autopilot_principal(settings))) as uow:
                spent = await autopilot.window_spent(uow, settings.client_id, 't1', job.claim.approval_id)
            assert rerun.claim.request.total_limits.spend <= autopilot.cap_of(manifest) - spent
    run_async(scenario())


@pytest.mark.postgres
def test_the_critic_cannot_start_while_an_admitted_evaluation_holds_its_total(brain_api_db, brain_client, tmp_path):
    """Round-2 review (2): an evaluation admitted with what was left of the cap has not spent yet; a critic started then would get
    that same remainder. The critic's allowance therefore waits for any admitted or running evaluation of the build's self-test
    task, so the two can never together pass the one cap. On 7e70833a it returned the self-test's spend (0) and let it start."""
    from agentogami.contracts import GuardViolation
    from agentogami.kernel.policy import scope_of
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            found = await _tasks(kernel)
            async with kernel.host.units(scope_of(autopilot_principal(settings))) as uow:
                with pytest.raises(GuardViolation, match='task allowance ended'):
                    await autopilot.improvement_shared_spend(uow, found['improvement'])
            await _drive(kernel, products, job)
            async with kernel.host.units(scope_of(autopilot_principal(settings))) as uow:
                assert await autopilot.improvement_shared_spend(uow, found['improvement']) >= 0
    run_async(scenario())


@pytest.mark.postgres
def test_the_woken_designer_is_told_to_write_in_the_clients_language(brain_api_db, brain_client, tmp_path):
    """Round-2 review (3): the woken turn's own input is the platform's English event text, so it says to write to the client in
    the language of their own messages, and the status line names the language of the client's last message (the kernel's pure
    detector). A scripted model cannot prove the reply's language; the instruction and the status line are what is asserted."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), Text('باشه'), Text('Reported')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _built_and_admitted(api, kernel, wid)
            result = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                    json={'input': 'لطفاً نتیجهٔ آزمایش را وقتی تمام شد به من بگو.', 'request_key': 'fa-1'})
            assert result.status_code == 202, result.text
            await _execute(kernel, result.json()['run_id'])
            await _drive(kernel, products, job)
            [run_id] = await autopilot.wake_due(kernel, products)
            await _execute(kernel, run_id)
            body = source.requests[-1].body.decode('utf-8')
            assert 'Write to the client in the language of their own messages in this conversation.' in body
            assert 'The client writes in Persian.' in body, body[-2000:]
            # No statement carries a scripted move; the window is a fact of the facts block
            from stated_view import statements
            assert not any(('Next:' in text or 'Not now:' in text) for _, text in statements(source.requests[-1].body))
            assert not any(name == 'next-move' for name, _ in statements(source.requests[-1].body))
    run_async(scenario())



def test_only_what_a_person_sent_is_the_clients_words():
    """Round-2 review (6): the client-words filter is an allow-list on the run's admission origin. A person's run counts; the host's
    own continuation, a payload that cannot be read and a missing admission do not. One explicit rule keeps older conversations: an
    admission written before origins were recorded (03.30, no `origin` key) is the person's; no host continuation can be one."""
    from agentogami.hosts.brain_designer_tools import person_sent
    from brain.designer_tools import user_texts
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    assert person_sent({'origin': 'authenticated_human', 'session_id': 's'})
    assert not person_sent({'origin': 'unclassified', 'session_id': 's'})
    assert person_sent({'session_id': 's', 'spec_hash': 'h'}), 'legacy, before 03.30: no origin recorded at all'
    assert not person_sent(None) and not person_sent('authenticated_human')
    messages = [ModelRequest(parts=[UserPromptPart('Only my staff will use it.')]),
                ModelRequest(parts=[UserPromptPart(autopilot.WAKE_INPUT)])]
    assert user_texts(messages, frozenset({'Only my staff will use it.'})) == ('Only my staff will use it.',)
    assert user_texts(messages, frozenset()) == (), 'nothing the host cannot prove a person sent'


@pytest.mark.postgres
def test_the_critic_is_refused_by_name_before_any_claim_while_the_self_test_holds_the_cap(brain_api_db, brain_client, tmp_path):
    """Review round 3 (1): the critic of a windowed build waits for an admitted or running self-test with its own plain refusal,
    BEFORE a claim is written (no starts row, nothing pending for a scanner)."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.critic_brief import CriticChild
    from agentogami.hosts.quality_critic_run import CriticRefused, QualityCriticRunner
    from agentogami.hosts.task_start_schema import starts
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built_and_admitted(api, kernel, wid)
            improvement = (await _tasks(kernel))['improvement']['task_id']
            actor = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            runner = QualityCriticRunner(kernel, actor=actor, task_id=improvement,
                                         judge=SimpleNamespace(provider='p', model='m', configuration_sha256='x'))
            with pytest.raises(CriticRefused) as refused:
                await runner(CriticChild(brief=SimpleNamespace(evidence_sha256='0' * 64), tools=()))
            assert str(refused.value).startswith('wait until the running self-test of this build finishes')
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(starts).where(starts.c.task_id == improvement))).all() == []
    run_async(scenario())


@pytest.mark.postgres
def test_a_window_with_less_left_than_one_case_needs_refuses_in_its_own_words_and_closes_as_used_up(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Review round 3 (2): something is left of the window's one cap, but less than P86 needs for one case. The Quality tab's run is
    refused in terms of what is left (not the card's cap), and the window reads closed, budget used up."""
    from test_quality_evaluation_route import _post
    from agentogami.kernel.policy import scope_of
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _drive_baseline_and_wake(api, kernel, products, wid, shared)
            async with kernel.host.units(scope_of(autopilot_principal(settings))) as uow:
                manifest = await autopilot.bound_manifest(uow.session, settings.client_id, 't1', job.claim.approval_id)
            cap = autopilot.cap_of(manifest)

            # The window is sized from the build's measured case cost (the scripted fakes' is held to RETEST_FLOOR_MIN), so
            # "less than one case needs" is less than one case at the least floor: below what any retest, or the fixed floor, needs
            from agentogami.hosts.self_test_estimate import RERUNS, RETEST_FLOOR_MIN

            async def almost_all(*args, **kwargs):   # less than one case needs is left
                return cap - (RERUNS * RETEST_FLOOR_MIN - 1)
            monkeypatch.setattr(autopilot, 'window_spent', almost_all)
            # the window closes as budget used up (not open with a remainder nothing can use)
            window, *_ = await autopilot.committed_window(kernel, products, autopilot_principal(settings), wid)
            assert (window.open, window.reason) == (False, 'spend')
            # a self-test with no limits (the Quality tab's) is refused in terms of what is left, not the card's cap
            refused = await _post(api, wid, 'short-2')
            assert refused.status_code == 409, refused.text
            detail = refused.json()['detail']
            assert 'the testing budget on the build card has USD' in detail and 'budget used up' in detail, detail
            assert "The build's self-test cap is" not in detail, 'said in terms of the window, not the card cap'
    run_async(scenario())


def test_the_kept_origin_belongs_to_the_design_and_the_committed_build_it_follows():
    """Review round 3 (3): after a restore (another committed build, the same draft) the kept origin of the old window is not reused."""
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    status = {'autopilot_origin': {'source': 'sha256:d', 'committed': {'version': 'old'}, 'origin': {'rounds': 3}}}
    written = []

    class Fake:
        workspace_id = 'ws_000000000000'
        store = SimpleNamespace(status=lambda wid: status, _write_status=lambda wid, value: written.append(dict(value)))
        committed = {'spec_ref': {'version': 'old'}}

        def _committed_manifest(self, _):
            return self.committed

        def _autopilot_origin(self, compiled, strict=False):
            return None    # the restored build's (no window behind it)
    fake = Fake()
    assert _KernelBuildDestination._stable_origin(fake, None, 'sha256:d') == {'rounds': 3}, 'same design, same build: kept'
    fake.committed = {'spec_ref': {'version': 'restored'}}
    assert _KernelBuildDestination._stable_origin(fake, None, 'sha256:d') is None, 'a restore: read again, nothing cited'
    assert written[-1]['autopilot_origin'] == {'source': 'sha256:d', 'committed': {'version': 'restored'}, 'origin': None}


def test_the_project_record_names_the_designers_own_retests_from_the_candidate_records():
    """RF-21 x RF-22: the project record's timeline is derived from records; a retest of one of the designer's own candidate
    versions (the autopilot window) is named as such, from the candidate records, never as "an earlier build". Nothing in it comes
    from a message, so the wake's text can never appear there as the client's words."""
    from clients.brain.test_project_record import BUILD, REPORT, _part
    from agentogami.hosts.project_record import _ref_key, assemble
    cand = {'client_id': 'client', 'name': 'agent', 'version': 'cand1', 'spec_hash': 'b' * 64}
    retest = {**REPORT, 'evaluation_id': 'eval_78', 'report': {**REPORT['report'], 'completed_at': '2026-11-12T11:30:00+00:00',
                                                             'pins': {'agent_spec_ref': cand}}}
    facts, _, _ = assemble(_part(), [BUILD], [REPORT, retest], frozenset({_ref_key(cand)}))
    texts = [fact.text for fact in facts.timeline if fact.kind == 'selftest']
    assert texts == ['Self-test of build v1 finished: 18 of 24 passed.',
                     "Retest of the Brain's own instructions change (a candidate, not built) finished: 18 of 24 passed."]
    assert facts.self_test == '18 of 24 passed (build v1, eval_77)', 'the current build line stays the built version\'s'
    other, _, _ = assemble(_part(), [BUILD], [retest])
    assert [f.text for f in other.timeline if f.kind == 'selftest'] == ['Self-test of an earlier build finished: 18 of 24 passed.']
    assert autopilot.WAKE_INPUT not in repr(facts)


def test_d615_the_window_passes_on_the_report_cards_gate_the_one_the_status_line_and_go_live_read():
    """The study's E3 and E4: stored `eligible` true, the status line's gate "not met (regressions missed)". `gate_met_ids` reads
    the report card (`QualityEvaluation.report_card`, the roll-up with the build lineage's baseline) for every finished,
    complete evaluation; a card that cannot be read is not met. Plant: read the stored `gates.eligible` again."""
    from agentogami.contracts import GuardViolation
    from agentogami.testing.db import run_async
    cards = {'e1': {'gates': {'eligible': False}}, 'e2': {'gates': {'eligible': True}}}
    asked = []

    class Evaluation:
        async def report_card(self, principal, wid, evaluation_id, **_):
            asked.append(evaluation_id)
            if evaluation_id not in cards:
                raise GuardViolation('no report yet')
            return cards[evaluation_id]
    rows = [_eval(1, eligible=True), _eval(2, agent=_cand_ref(1)), _eval(3, eligible=True), _eval(4, done=False),
            _eval(5, reason='cap_reached', eligible=True)]
    met = run_async(autopilot.gate_met_ids(Evaluation(), 'owner', 'ws', rows))
    assert met == frozenset({'e2'}), 'e1 regressed on its card, e3 has no card, e4 is running, e5 is incomplete'
    assert asked == ['e1', 'e2', 'e3']


@pytest.mark.postgres
def test_a_self_test_that_ends_during_a_tool_loop_closes_its_progress_on_the_next_tool_step(brain_api_db, brain_client, tmp_path):
    """(second review, I3), through the real brain at p13: the turn's first request states the running self-test's
    progress (its own step section); the self-test ends while the turn's tool call runs, and the next request of the same tool
    loop closes the progress section (no stale "running" line next to the finished status line) and states the status line
    again with the result."""
    from brain import tool_text
    from stated_view import statements
    if not tool_text.at_p13():
        pytest.skip("the progress section is p13's (`hosts/brain.progress_section`)")
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)

    async def finish_then_read(_):   # the self-test ends while this tool call is made
        await _drive(shared['kernel'], products, shared['job'])
        return ToolCall('read_agent_quality', {'workspace_id': wid})
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), finish_then_read, Text('It finished.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            shared['job'] = await _built_and_admitted(api, kernel, wid)
            await _turn(api, kernel, wid, 'progress-loop')
            first, step = source.requests[-2:]
            before = dict(statements(first.body))
            assert 'self-test-progress' in before, list(before)
            stated_now = [(name, text) for name, text in statements(step.body)][-4:]
            closed = [text for name, text in statements(step.body) if name in ('self-test-progress', 'text:closed')
                      or text.startswith('## Self-test progress')]
            assert any('Nothing under this heading now' in text for text in closed), stated_now
            newest_phases = [text for name, text in statements(step.body) if name == 'design-phases'][-1]
            assert ': running' not in newest_phases and ': admitted' not in newest_phases, newest_phases
    run_async(scenario())

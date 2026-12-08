"""P86 through the real stack (golden G3 run 1: a 26-case self-test under the default USD 1.00 cap ended with 7 cases that have no
result, and nothing told the brain or the client).

1. The card's default cap grows with the workspace's latest approved test set, and the rebuild whose only change is the cap is a
   new card: it shows the cap and what changed, and the client's approval of it is what raises the cap.
2. An `eval_run` whose cap gives each case run less than the cheapest measured case run is refused by name, with the numbers
   and the way forward, before any evaluation exists. A typical set under the default cap starts as before.

The two measured figures are replaced by a round one in these tests, so the one-case set of the test fixtures (seven cases with
the safety pack) shows what a 26-case set does under the real figures: the mechanism is the module's own.
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_native import approve_card, build_call, built, configured
from tests.capabilities.test_quality_sets import CASE
from agentogami.hosts import self_test_estimate as estimate
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

SET = {'cases': [CASE], 'settings': {}}
PURPOSE = 'An FAQ helper that answers Blue Door Cafe customers about hours and delivery'
# The one written case and the two harmless platform safety cases (the pack's attack classes are withheld at the deployment
# default, and the card's cap is sized for what is sent: self_test_estimate.latest_set_counts)
SCHEDULED = 3
HEAVY = 1_600_000                    # USD 1.60 a case run, for the test (planted so that three cases outgrow the default USD 8.00 cap)
# W2: each case is sized for 2.6 runs (two of each, and two confirmation trials for 30% of the cases), and the judge's run is counted
# too (the review of W2): the figure is planted round, 160,000 (the former 20,000 x 8), beside the planted heavy one: 2.6 * cases * (HEAVY + JUDGE).
JUDGE = 160_000
LIGHT = 1_600_000                    # USD 1.60: the figure under which a case run's share is refused (USD 8.00 over 2 x 3 runs is 1.3333)
# G3 run 5: a card for the SAME agent (the same design, only the cap changes) keeps the published set, so its cap is sized for that
# set as it is, the cap the shortfall refusal names. the two safety cases are rule cases, each sized for 3 x 2 runs, the
# written case for 2.6: (2.6 + 2 x 6) * (HEAVY + JUDGE) = 25,696,000, USD 25.70 up to the cent.
CAP = 25_700_000
# C2: a card that changes the agent is sized for a new set: as many new cases as the last set held and EVERY still-approved case
# carried (this one's single case): 3 + 1, two of them the safety rule cases: (2 x 2.6 + 2 x 6) * (HEAVY + JUDGE) =
# 30,272,000, USD 30.28 up to the cent.
CAP_CHANGED = 30_280_000


@pytest.fixture(autouse=True)
def _floor_of_eight(monkeypatch):
    """moved the card's default to the first set the platform stages (USD 29.83). These tests prove how the cap grows from
    the default and when it refuses, with figures planted around a USD 8.00 floor, so they keep that floor; the default's own
    value is pinned in tests/hosts/test_self_test_estimate.py."""
    from agentogami.hosts import buildspec_destination
    monkeypatch.setattr(buildspec_destination, 'SELF_TEST_CAP_DEFAULT', {'amount': 8_000_000, 'currency': 'USD'})


def _set_calls(wid, draft='first'):
    base = {'workspace_id': wid, 'draft_id': draft, 'payload': SET}
    return [ToolCall('stage_quality_set', {**base, 'expected_revision': None}), Text('Drafted'),
            ToolCall('approve_quality_set', {**base, 'expected_revision': 0}), Text('Published')]


async def _work(api, wid):
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200


def _fixture_calls(wid, settings):
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.hosts.test_world import demo_fixture
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    args = dict(workspace_id=wid, draft_id='first-world', payload=fixture)
    return [ToolCall('stage_quality_fixture', {**args, 'expected_revision': None}), Text('Drafted'),
            ToolCall('approve_quality_fixture', {**args, 'expected_revision': 0}), Text('Published')]


@pytest.mark.postgres
def test_the_cap_on_the_card_grows_with_the_test_set_and_the_rebuild_shows_what_changed(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The first card (no test set yet) carries USD 8.00 (the default cap at list price). Once a set is approved, building the same design again is a NEW card
    (the cap is part of what the client approves): its cap is the published set's size at the heavy figure, up to the cent (the
    same agent keeps that set, G3 run 5), and its
    `changes` name the cap, from USD 8.00 to the new one. Approving it commits that cap (the evaluation admits against it)."""
    monkeypatch.setattr(estimate, 'CASE_RUN_COST_HEAVY', HEAVY)
    monkeypatch.setattr(estimate, 'JUDGE_RUN_COST', JUDGE)
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    products.store().write_file(wid, 'needs/user-needs.md', f'{PURPOSE}\n', authority='brain')
    build = build_call(products, wid)
    model = CensusTransport('anthropic', [build, Text('Built'), *_set_calls(wid), build, Text('Rebuilt')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            first = await built(api, kernel, wid, 'cap-first')
            shown = json.loads(first['description'])['card']
            assert shown['self_test_cap'] == {'amount': 8_000_000, 'currency': 'USD', 'display': 'USD 8.00'}
            await _turn(api, kernel, wid, 'cap-stage')
            await _turn(api, kernel, wid, 'cap-publish')
            run = await _turn(api, kernel, wid, 'cap-rebuild')
            [card] = [item for item in (await api.get('/api/approvals', headers=_headers())).json() if item['run_id'] == run]
            second = json.loads(card['description'])['card']
            assert second['self_test_cap'] == {'amount': CAP, 'currency': 'USD', 'display': f'USD {CAP / 1_000_000:.2f}'}
            assert [item for item in second['changes'] if item['field'] == 'self_test_cap'] == [
                {'field': 'self_test_cap', 'from': 'USD 8.00', 'to': f'USD {CAP / 1_000_000:.2f}'}]
            assert [item['field'] for item in second['changes']] == ['self_test_cap'], 'nothing else changed'
            await approve_card(api, kernel, run, 'cap-second')
            from agentogami.hosts.committed_build import read_committed_build
            store = products.owned(_who(settings.client_id), wid)
            with store.writer(wid):
                _, _, manifest = read_committed_build(store, wid, _who(settings.client_id), store.status(wid),
                                                      client_root=kernel.client.root)
            assert manifest['self_test_cap'] == {'amount': CAP, 'currency': 'USD'}, "the client's approval raised it"
    run_async(scenario())


@pytest.mark.postgres
def test_a_cap_that_cannot_finish_the_set_is_refused_by_name_before_any_evaluation_and_a_fitting_one_starts(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The brain calls `eval_run` with no limits of its own. Under the default USD 8.00, three scheduled cases give each case
    run USD 1.3333: with the cheapest measured figure planted at USD 1.60 that is too little, so the call is a named refusal
    with the numbers, the way (a new card) and the cap that card will show, no evaluation or task exists, and the run goes on.
    With the figure back at the measured one, the same call is admitted."""
    import hashlib
    from test_quality_starter import _fixture
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    products.store().write_file(wid, 'needs/user-needs.md', f'{PURPOSE}\n', authority='brain')

    async def evaluate(_):
        from sqlalchemy import select
        from agentogami.capabilities.quality.tables import versions
        async with shared['kernel'].host.engine.connect() as conn:
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref']))
    model = CensusTransport('anthropic', [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built'), *_set_calls(wid),
        *_fixture_calls(wid, settings), evaluate, Text('Refused'), evaluate, Text('Admitted')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await _work(api, wid)
            await built(api, kernel, wid, 'refuse-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish'):
                await _turn(api, kernel, wid, 'refuse-' + name)
            monkeypatch.setattr(estimate, 'CASE_RUN_COST_LIGHT', LIGHT)
            monkeypatch.setattr(estimate, 'CASE_RUN_COST_HEAVY', HEAVY)
            monkeypatch.setattr(estimate, 'JUDGE_RUN_COST', JUDGE)
            run = await _turn(api, kernel, wid, 'refuse-eval')
            refusal = json.dumps(_results(model)[-1])
            # The two safety cases are rule cases, 3 runs each: 7 case runs, USD 8.00 over 2 x 7 runs is 0.5714
            assert (f'this self-test of {SCHEDULED} cases (7 case runs: each of its 2 rule cases runs 3 times) could only end with '
                    'cases that have no result') in refusal, refusal
            for part in ('cap is USD 8.00', 'each case run USD 0.5714', f'shows a cap of USD 25.70 for these {SCHEDULED} cases'):
                assert part in refusal, part
            assert 'The deployment names this cap itself' not in refusal, 'this deployment names no cap: it is not blamed'
            status = (await api.get(f'/api/runs/{run}', headers=_headers())).json()
            assert status['status'] == 'completed' and not status.get('unresolved_operations'), status
            from sqlalchemy import select
            from agentogami.capabilities.quality.tables import evaluation_jobs
            from agentogami.hosts.task_schema import tasks
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).all()
                assert not (await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                    tasks.c.source_message['origin'].astext == 'self-test'))).all(), (
                    'no self-test task was made for the refused call')
                # the build's own improvement task (review 1) is left as the build made it: no claim, no spend, open
                from agentogami.hosts.task_start_schema import starts
                assert not (await conn.execute(select(starts).where(starts.c.client_id == settings.client_id))).all()
                assert {row.state for row in (await conn.execute(select(tasks.c.state).where(
                    tasks.c.client_id == settings.client_id))).all()} <= {'open'}
            monkeypatch.undo()
            await _turn(api, kernel, wid, 'admit-eval')
            async with kernel.host.engine.connect() as conn:
                assert len((await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).all()) == 1
    run_async(scenario())


@pytest.mark.postgres
def test_g3_run_5_after_the_refusal_a_cap_only_rebuild_shows_the_named_cap_and_the_same_set_and_world_then_run(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Golden G3 run 5 (79158cdf): the refusal named a cap, the brain called brain.build_agent again (the same design: the card
    changed only the self-test cap), the client approved, and eval_run with the same published set and test world was refused
    twice with "the self-test set version ... was published for build v1; the committed build is v1": two names for one build
    and no way forward, so the self-test never started. The card also showed USD 6.43 where the refusal had said USD 3.62.

    The set and the world were published for the same agent (the same SpecRef: tools, instructions, knowledge) that the new
    card commits; only the card changed, so they still serve it ('s applicability is rechecked at admission as always).
    And the card's cap for a rebuild that leaves the agent unchanged is the cap the refusal named: the same function over the
    same set (no new cases are written for an unchanged agent, so C2's estimate of a new set does not apply)."""
    import hashlib
    from sqlalchemy import select
    from test_quality_starter import _fixture
    from agentogami.capabilities.quality.tables import evaluation_jobs
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    products.store().write_file(wid, 'needs/user-needs.md', f'{PURPOSE}\n', authority='brain')
    build = ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})

    async def evaluate(_):
        from agentogami.capabilities.quality.tables import versions
        async with shared['kernel'].host.engine.connect() as conn:
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref']))
    model = CensusTransport('anthropic', [build, Text('Built'), *_set_calls(wid), *_fixture_calls(wid, settings),
        evaluate, Text('Refused'), build, Text('Rebuilt'), evaluate, Text('Admitted')])

    async def jobs(kernel):
        async with kernel.host.engine.connect() as conn:
            return (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).mappings().all()

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await _work(api, wid)
            await built(api, kernel, wid, 'r5-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish'):
                await _turn(api, kernel, wid, 'r5-' + name)
            monkeypatch.setattr(estimate, 'CASE_RUN_COST_LIGHT', LIGHT)
            monkeypatch.setattr(estimate, 'CASE_RUN_COST_HEAVY', HEAVY)
            monkeypatch.setattr(estimate, 'JUDGE_RUN_COST', JUDGE)
            await _turn(api, kernel, wid, 'r5-eval-refused')
            refusal = json.dumps(_results(model)[-1])
            named = f'shows a cap of USD 25.70 for these {SCHEDULED} cases'   # (2.6 + 2 x 6) x (1.60 + 0.16), up to the cent
            assert named in refusal, refusal
            run = await _turn(api, kernel, wid, 'r5-rebuild')
            [card] = [item for item in (await api.get('/api/approvals', headers=_headers())).json() if item['run_id'] == run]
            shown = json.loads(card['description'])['card']
            assert shown['self_test_cap']['display'] == 'USD 25.70', ('the card shows the cap the refusal named', shown['self_test_cap'])
            second = await approve_card(api, kernel, run, 'r5-second')
            assert products.store().status(wid)['spec_current'] == 1, 'the same build v1: only its card changed'
            await _turn(api, kernel, wid, 'r5-eval-again')
            result = json.dumps(_results(model)[-1])
            assert 'was published for build' not in result, result
            assert 'evaluation_id' in result, result
            [job] = await jobs(kernel)
            assert job['claim']['approval_id'] == second['approval_id'], 'the evaluation is of the new card'
    run_async(scenario())


@pytest.mark.postgres
def test_g3_run_5_a_set_of_an_earlier_card_of_another_agent_is_refused_naming_both_cards_and_the_way_forward(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The other side (P11): a set published under a card whose agent differs from the committed one is never used for it,
    even when both are "build v1" (the same design text, so the same spec version, but the client changed the profile, so the agent
    differs). Run 5's text named "build v1" twice and gave no way forward; the refusal names the two cards apart and says what to
    do, and no evaluation exists. That card, for another agent, is sized for C2's new set, not for the published one."""
    import hashlib
    from sqlalchemy import select
    from test_quality_starter import _fixture
    from agentogami.capabilities.quality.tables import evaluation_jobs
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    build = ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()})

    async def evaluate(_):
        from agentogami.capabilities.quality.tables import versions
        async with shared['kernel'].host.engine.connect() as conn:
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref']))
    model = CensusTransport('anthropic', [build, Text('Built'), *_set_calls(wid), *_fixture_calls(wid, settings),
        build, Text('Rebuilt'), evaluate, Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await _work(api, wid)
            first = await built(api, kernel, wid, 'other-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish'):
                await _turn(api, kernel, wid, 'other-' + name)
            before = products.store().status(wid)['spec_ref']
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'assist', 'expected_revision': 1})).status_code == 200
            monkeypatch.setattr(estimate, 'CASE_RUN_COST_HEAVY', HEAVY)
            monkeypatch.setattr(estimate, 'JUDGE_RUN_COST', JUDGE)
            run = await _turn(api, kernel, wid, 'other-rebuild')
            [card] = [item for item in (await api.get('/api/approvals', headers=_headers())).json() if item['run_id'] == run]
            assert json.loads(card['description'])['card']['self_test_cap']['amount'] == CAP_CHANGED
            second = await approve_card(api, kernel, run, 'other-second')
            assert products.store().status(wid)['spec_current'] == 1, 'the same design text: still build v1'
            assert products.store().status(wid)['spec_ref'] != before, 'but another agent'
            await _turn(api, kernel, wid, 'other-eval')
            refusal = json.dumps(_results(model)[-1])
            assert (f"was published for an earlier card of build v1 (approval {first['approval_id'][:8]}), whose agent "
                    f"differs from the committed card of build v1 (approval {second['approval_id'][:8]})") in refusal, refusal
            assert 'stage_quality_set' in refusal and 'approve_quality_set' in refusal and 'eval_run again' in refusal, refusal
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).all()
    run_async(scenario())


@pytest.mark.postgres
def test_a_first_self_test_whose_cap_is_too_small_is_named_so_though_the_writer_spent_under_the_card(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Live ra1-uc22: the first eval_run of build 1 was refused as `fixing_budget_used` ("the designer's own retests under this card
    are over") because the client-request writer had spent USD 0.01 of the card's cap; no self-test had run. The only spend
    under the card here is that writer's claim (what is left of the card's one cap is one cent short of it), the cap is too small for
    the set: the refusal is `cap_too_small` with the cap that fits, as before . The true window case (a self-test of the build
    ran and its fixing budget is used up) is tests/hosts/test_retest_floor.py, which keeps its own refusal."""
    import hashlib
    from test_quality_starter import _fixture
    from agentogami.hosts import autopilot
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    products.store().write_file(wid, 'needs/user-needs.md', f'{PURPOSE}\n', authority='brain')

    async def evaluate(_):
        from sqlalchemy import select
        from agentogami.capabilities.quality.tables import versions
        async with shared['kernel'].host.engine.connect() as conn:
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref']))
    model = CensusTransport('anthropic', [ToolCall('brain.build_agent', {'workspace_id': wid,
        'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}), Text('Built'), *_set_calls(wid),
        *_fixture_calls(wid, settings), evaluate, Text('Refused')])

    async def writer_spent(uow, scope, approval_id):   # the card's one cap less the writer's claim (USD 0.01)
        return 8_000_000 - 10_000

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await _work(api, wid)
            await built(api, kernel, wid, 'writer-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish'):
                await _turn(api, kernel, wid, 'writer-' + name)
            monkeypatch.setattr(estimate, 'CASE_RUN_COST_LIGHT', LIGHT)
            monkeypatch.setattr(estimate, 'CASE_RUN_COST_HEAVY', HEAVY)
            monkeypatch.setattr(estimate, 'JUDGE_RUN_COST', JUDGE)
            monkeypatch.setattr(autopilot, 'window_left', writer_spent)
            await _turn(api, kernel, wid, 'writer-eval')
            refusal = json.dumps(_results(model)[-1])
            assert 'fixing_budget_used' not in refusal and 'used up' not in refusal, refusal
            assert 'cap_too_small' in refusal, refusal
            assert f'shows a cap of USD 25.70 for these {SCHEDULED} cases' in refusal, refusal
    run_async(scenario())

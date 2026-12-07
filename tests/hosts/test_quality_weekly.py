"""04.99 triggers T04.99e: a new failure of the weekly check reaches the Inbox reader with the critic's findings.

The alert is a workspace-ledger event written once per evaluation; only failures not already alerted are new.
Native flow for the facts and the real stored card; the ledger itself is the real WorkspaceStore.
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _driver_fixture, brain_api_db  # noqa: F401  (fixture)
from test_quality_driver import _no_deployment_judge  # noqa: F401  (autouse: code-graded mechanics, no judge)
from test_quality_improvement import (SEEDED, _candidate, _drive, _evaluate, _host, _owner, _seeded_target, _task)
from test_quality_starter import _published
from agentogami.capabilities.quality import critic_brief, triggers
from agentogami.hosts import quality_weekly
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE


@pytest.mark.postgres
def test_weekly_check_failure_reaches_inbox(brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, SEEDED], settings={}, task_tools=('eval_run', 'edit_candidate'))
    target = _seeded_target()
    async def scenario():
        from agentogami.hosts.quality_critic import QualityCriticReader
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            baseline_job = await _published(api, kernel, wid)
            await _drive(kernel, baseline_job, products, target)       # the weekly evaluation of the committed build
            actor, task = await _owner(kernel), await _task(kernel, kernel.spec_ref.client_id)
            host, evaluation = _host(kernel, products)
            store = products.owned(actor, wid)
            assert quality_weekly.alerts_of(store, wid) == ()
            seen = await QualityCriticReader(kernel, products=products).evidence(
                actor, wid, baseline_job.evaluation_id, provider='p')
            wrong = next(item for item in seen.failed if item.question == SEEDED['input'])
            spec = await kernel.composer._snapshot(baseline_job.claim.request.agent_version)
            finding = {'category': 'instructions', 'failed_check': 'The answer must give the ship status.',
                'expected_vs_observed': 'Expected Shipped; the agent said Done.', 'cases': [wrong.case_version_id],
                'evidence': [{'case_version_id': wrong.case_version_id, 'event_ids': [], 'quotes': ['Done']}],
                'hypothesis': 'The case was never decided (the run has no judge), so the instructions may not be at fault.',
                'proposal': {'kind': 'client_question', 'question': 'Should the agent state the shipping status first?'},
                'risk': 'None: it only asks.'}
            finding['category'] = 'test_looks_wrong'    # C3: an instructions patch on this indeterminate case would be dropped

            async def runner(child):
                return json.dumps({'findings': [finding]})
            critique = await critic_brief.critique(runner, seen, critic_brief.design_of(spec, ()), ())
            alert = await quality_weekly.weekly_alert(evaluation, actor, wid, baseline_job.evaluation_id, critique)
            # the Inbox reader gets the failing case and the critic's findings
            [stored] = quality_weekly.alerts_of(store, wid)
            assert stored == alert and stored.evaluation_id == baseline_job.evaluation_id
            assert SEEDED['input'] in {item.name for item in stored.new_failures}
            assert stored.findings['findings'][0]['proposal']['question'] == 'Should the agent state the shipping status first?'
            # a replay returns the same alert and writes nothing more
            assert await quality_weekly.weekly_alert(evaluation, actor, wid, baseline_job.evaluation_id, critique) == alert
            assert len(quality_weekly.alerts_of(store, wid)) == 1
            # a later check whose only failures were already failing in the previous check: no second alert
            ref = await _candidate(api, kernel, source, products, wid, task['task_id'])
            job = await _evaluate(api, kernel, source, wid, task['task_id'], baseline_job, ref)
            await _drive(kernel, job, products, target)
            assert await quality_weekly.weekly_alert(evaluation, actor, wid, job.evaluation_id, None) is None
            facts = await quality_weekly.trigger_facts(evaluation, host, actor, wid,
                improvement_task_id=task['task_id'], baseline_evaluation_id=baseline_job.evaluation_id)
            assert facts.has_committed_build and facts.current_set_sha256 == facts.baseline_set_sha256
            assert facts.improvement_running            # kept below the threshold: the loop has not stopped
            assert triggers.decide('improve', facts).action == 'nothing'
            idle = await quality_weekly.trigger_facts(evaluation, host, actor, wid)   # no task: nothing is running
            assert not idle.improvement_running and triggers.decide('improve', idle).action == 'start_improvement'
    run_async(scenario())


def test_alert_ledger_is_idempotent_and_ignores_forged_events(tmp_path):
    from agentogami.hosts.product import ProductServices
    from agentogami.contracts import Principal, PrincipalKind
    products = ProductServices(tmp_path / 'products')
    who = Principal(client_id='c', tenant_id='t', subject_id='u', kind=PrincipalKind.USER, scopes=frozenset({'tools.read'}))
    wid = products.create(who)
    store = products.owned(who, wid)
    alert = triggers.WeeklyAlert(evaluation_id='eval-1', report_sha256='a' * 64, findings={'findings': []},
        new_failures=(triggers.FailedCaseRef(id='b' * 64, name='Q', result='failed', tile='orders'),))
    first = quality_weekly.record_alert(store, wid, alert)
    assert quality_weekly.record_alert(store, wid, alert) == first
    with pytest.raises(ValueError):
        quality_weekly.record_alert(store, wid, alert.model_copy(update={'report_sha256': 'c' * 64}))
    store.record_event(wid, quality_weekly.ALERT_EVENT, {'evaluation_id': 'x', 'junk': 1}, subject=quality_weekly.ALERT_SUBJECT)
    store.record_event(wid, quality_weekly.ALERT_EVENT, alert.model_dump(mode='json'), subject='someone-else')
    assert quality_weekly.alerts_of(store, wid) == (alert,)


def test_a_case_that_fails_passes_and_fails_again_alerts_again(tmp_path):
    """F4: new means not failing in the PREVIOUS weekly check, not never-alerted-before."""
    import asyncio
    from types import SimpleNamespace
    from agentogami.hosts.product import ProductServices
    from agentogami.contracts import Principal, PrincipalKind
    products = ProductServices(tmp_path / 'products')
    who = Principal(client_id='c', tenant_id='t', subject_id='u', kind=PrincipalKind.USER, scopes=frozenset({'tools.read'}))
    wid = products.create(who)
    store = products.owned(who, wid)

    def card(evaluation_id, *names):
        return {'report_sha256': (evaluation_id[-1] * 64), 'failures': [
            {'id': str(index) * 64, 'name': name, 'result': 'failed', 'tile': 'orders'} for index, name in enumerate(names)]}
    cards = {'week-1': card('week-1', 'Q'), 'week-2': card('week-2'), 'week-3': card('week-3', 'Q'),
             'week-4': card('week-4', 'Q', 'R'), 'week-5': card('week-5', 'Q', 'R')}

    class Evaluation:
        async def _human(self, actor, workspace_id):
            return store

        async def report_card(self, actor, workspace_id, evaluation_id):
            return cards[evaluation_id]

    async def week(name):
        alert = await quality_weekly.weekly_alert(Evaluation(), who, wid, name, None)
        return None if alert is None else sorted(item.name for item in alert.new_failures)
    results = [asyncio.run(week(name)) for name in cards]
    # week 1: Q is new. week 2: nothing failing. week 3: Q failed again, so it alerts AGAIN. week 4: only R is new.
    # week 5: the same two failures as the week before: nothing new.
    assert results == [['Q'], None, ['Q'], ['R'], None]
    assert [sorted(item.name for item in alert.new_failures) for alert in quality_weekly.alerts_of(store, wid)] == [
        ['Q'], ['Q'], ['R']]
    assert asyncio.run(week('week-3')) == ['Q']                    # a replay of week 3 is the same alert, not a new one
    assert len(quality_weekly.alerts_of(store, wid)) == 3

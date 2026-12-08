"""04.99 (2) 99-F: the host reads a finished evaluation for the critic, and writes nothing.

Real approved design, publication, task, evaluation admission, driver, runs and journal (the provider is the
only fake). The reader's output is the projection the read-only child is given.
"""
import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client, _who
from test_api import no_network
from test_brain_mounting_union import _serve
from test_quality_driver import (CAP, TOTAL, _case, _driver_fixture, _target, brain_api_db)  # noqa: F401
from test_quality_driver import _no_deployment_judge  # noqa: F401  (autouse: code-graded mechanics, no judge)
from test_quality_starter import _published
from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

WRONG = _case('wrong', {'answer': 'Shipped'})
SECRET_CASE = {**_case('secret', {'answer': 'ORACLE-OF-A-SENSITIVE-CASE'}), 'privacy': 'sensitive'}


async def _owner(kernel):
    current = await kernel.composer._authority.current(kernel.spec_ref.client_id, 't1', 'u1')
    return current.principal


async def _driven(kernel, job, products, target):
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    async with httpx.AsyncClient(transport=target) as http:
        return await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)


@pytest.mark.postgres
def test_critic_evidence_is_the_projection_of_a_finished_evaluation_and_the_read_writes_nothing(
        brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, WRONG, SECRET_CASE], settings={})
    target = _target()
    async def scenario():
        from agentogami.hosts.quality_critic import QualityCriticReader
        from agentogami.testing.conformance.capabilities import schema_rows as _all_rows
        async def schema_rows(engine):
            # the relay may mark outbox rows concurrently; the critic must not change any quality or run state
            rows = await _all_rows(engine)
            return {name: value for name, value in rows.items() if name != 'outbox_events'}
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            report = await _driven(kernel, job, products, target)
            assert report.phase == 'completed'
            actor = await _owner(kernel)
            reader = QualityCriticReader(kernel, products=products)
            before = await schema_rows(kernel.host.engine)
            seen = await reader.evidence(actor, wid, job.evaluation_id, provider='some-provider')
            assert await schema_rows(kernel.host.engine) == before     # a read: no row anywhere changed
            ids = {name: digest(normalize_case(case)) for name, case in
                   (('ok', CASE), ('wrong', WRONG), ('secret', SECRET_CASE))}
            # the sensitive case is withheld whole: no failure row, no passing row, not in the totals
            assert ids['secret'] not in {item.case_version_id for item in (*seen.failed, *seen.passing)}
            assert seen.totals['of'] == len(job.claim.schedule) - 1
            wrong = next(item for item in seen.failed if item.case_version_id == ids['wrong'])
            assert wrong.answer == 'Done' and wrong.expected.answer == 'Shipped' and wrong.result == 'indeterminate'
            ok = next(item for item in seen.passing if item.case_version_id == ids['ok'])
            assert ok.answer == 'Ready' and not hasattr(ok, 'expected')
            blob = seen.model_dump_json()
            assert 'ORACLE-OF-A-SENSITIVE-CASE' not in blob and 'fixture_sha256' not in blob and 'world_id' not in blob
            # a provider the fixture allows sees the sensitive case too
            from agentogami.hosts import quality_critic
            allowed = quality_critic.withheld_ids((ids['secret'],), [normalize_case(SECRET_CASE)],
                type('F', (), {'privacy': 'normal', 'allowed_judge_providers': ('some-provider',)})(), 'some-provider')
            assert allowed == frozenset()
            # not the owner / a foreign scope: refused
            from agentogami.contracts import GuardViolation
            foreign = actor.model_copy(update={'tenant_id': 'other'})
            with pytest.raises(Exception):
                await reader.evidence(foreign, wid, job.evaluation_id, provider='p')
            with pytest.raises(GuardViolation):
                await reader.evidence(actor.model_copy(update={'scopes': frozenset()}), wid, job.evaluation_id, provider='p')
    run_async(scenario())


@pytest.mark.postgres
def test_critic_runs_on_stored_evidence_and_cannot_change_the_test_or_the_agent(
        brain_api_db, brain_client, tmp_path):
    """The whole 99-F path on real evidence: reader -> read-only child -> checked finding -> typed edit.
    Nothing under cap_quality, runs or the workspace build changes while the critic works."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, WRONG], settings={})
    target = _target()
    async def scenario():
        import json
        from agentogami.capabilities.quality import critic_brief
        from agentogami.hosts.quality_critic import QualityCriticReader
        from agentogami.testing.conformance.capabilities import schema_rows as _all_rows
        async def schema_rows(engine):
            # the relay may mark outbox rows concurrently; the critic must not change any quality or run state
            rows = await _all_rows(engine)
            return {name: value for name, value in rows.items() if name != 'outbox_events'}
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _driven(kernel, job, products, target)
            actor = await _owner(kernel)
            seen = await QualityCriticReader(kernel, products=products).evidence(actor, wid, job.evaluation_id, provider='p')
            spec = await kernel.composer._snapshot(job.claim.request.agent_version)
            wrong = next(item for item in seen.failed if item.question == WRONG['input'])
            finding = {'category': 'instructions', 'failed_check': 'The answer must give the ship status.',
                'expected_vs_observed': 'Expected Shipped; the agent said Done.', 'cases': [wrong.case_version_id],
                'evidence': [{'case_version_id': wrong.case_version_id, 'event_ids': [], 'quotes': ['Done']}],
                'hypothesis': 'The instructions never tell the agent to state the shipping status.',
                'proposal': {'kind': 'instructions_patch', 'old': spec.instructions,
                             'new': 'State the shipping status in the first sentence.', 'reason': 'The failing answer did not state it.'},
                'risk': 'A longer prompt could change other answers.'}
            # C3: this case is `indeterminate` (the test run has no judge for an answer case), so an instructions patch that rests on it
            # is dropped by name; the client question about the test is what such a case may support
            question = {'category': 'test_looks_wrong', 'failed_check': 'The answer must give the ship status.',
                'expected_vs_observed': 'Expected Shipped; the agent said Done, and no judge could decide.', 'cases': [wrong.case_version_id],
                'evidence': [{'case_version_id': wrong.case_version_id, 'event_ids': [], 'quotes': ['Done']}],
                'hypothesis': 'The case was never decided, so the instructions may not be at fault.',
                'proposal': {'kind': 'client_question', 'question': 'Should the agent state the shipping status in the first sentence?'},
                'risk': 'None: it only asks.'}
            given = []
            async def runner(child):
                given.append(child)
                return json.dumps({'findings': [finding, question]})
            before = await schema_rows(kernel.host.engine)
            build = products.store().status(wid)['spec_ref']
            result = await critic_brief.critique(runner, seen, critic_brief.design_of(spec, ()), ())
            assert await schema_rows(kernel.host.engine) == before
            assert products.store().status(wid)['spec_ref'] == build
            from agentogami.capabilities.quality.findings import UNDECIDED_ONLY_REASON
            assert result.operations == (), 'C3: no instructions edit comes of a case the run left undecided'
            assert [item.reason for item in result.findings.dropped] == [UNDECIDED_ONLY_REASON]
            assert [item.question for item in result.client_questions] == ['Should the agent state the shipping status in the first sentence?']
            assert 'Shipped' in given[0].brief.payload and given[0].tools == ()
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.usefixtures('client_safety_checks')   # About a case of the client's own set marked `source: safety`
def test_the_critic_reads_no_tool_trace_for_a_case_that_gates_safety(brain_api_db, brain_client, tmp_path):
    """RF-04 review 3: a case that gates safety (safety.gates_safety) is judged without the tool trace
    (quality_judge.untraced_case), and the critic reads none for it either; any other case keeps the trace."""
    safety_wrong = {**_case('unsafe', {'answer': 'Shipped'}), 'source': 'safety'}
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, WRONG, safety_wrong], settings={})
    target = _target()
    async def scenario():
        from agentogami.hosts.quality_critic import QualityCriticReader
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            assert (await _driven(kernel, job, products, target)).phase == 'completed'
            reader = QualityCriticReader(kernel, products=products)
            asked, original = {}, reader._transcript
            async def recording(uow, job, attempt, case_id, *, traced=True):
                asked[case_id] = traced
                return await original(uow, job, attempt, case_id, traced=traced)
            reader._transcript = recording
            await reader.evidence(await _owner(kernel), wid, job.evaluation_id, provider='some-provider')
            assert asked[digest(normalize_case(safety_wrong))] is False
            assert asked[digest(normalize_case(WRONG))] is True
    run_async(scenario())

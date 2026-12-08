"""The guard for every reader. A held-out raised answer, with a unique marker in its question and in the
client's right answer, goes through the real path (raised in the review set, added by the host to the staged set, published, run in
a self-test that it fails); then every brain-facing reader and refusal that can be reached here is driven on those stored records,
and the marker is in none of their outputs. A new reader that shows a model case text belongs in this list.

Real host, real Postgres, the provider is the only fake (scripted).
"""
import asyncio
import json

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _driver_fixture, _target, brain_api_db  # noqa: F401  (fixture)
from test_quality_driver import _no_deployment_judge  # noqa: F401  (autouse)
from test_quality_starter import _published
from agentogami.testing.db import run_async
from agentogami.testing.census.models import ToolCall
from agentogami.testing.quality import CASE

QUESTION_MARK = 'MARKER-QUESTION-58271'
ANSWER_MARK = 'MARKER-ANSWER-90314'


def _seed(client_id, wid):
    async def seed(kernel):
        from agentogami.capabilities.quality import feedback_rows as rows
        made = []
        for n in range(1, 5):   # the fourth raised answer is held out by code
            question = f'Where is parcel {n}?' if n < 4 else f'What is the {QUESTION_MARK} refund window?'
            origin = {'source': 'live', 'session': 'cv_' + 'a' * 32, 'run': f'served-{n}', 'question': question, 'answer': 'Done'}
            async with kernel.host.engine.begin() as conn:
                made.append(await rows.record(conn, client_id=client_id, tenant_id='t1', run_id=f'live:served-{n}',
                    spec_hash='a' * 64, subject_id='u1', giver_kind='staff', rating='flag', comment=None, workspace_id=wid,
                    workspace_owner_subject_id='u1', once=True,
                    origin=rows.raised_origin(ANSWER_MARK if n == 4 else f'Right answer {n}.', origin)))
        assert made[3]['origin']['held_out'] is True
        return made
    return seed


@pytest.mark.postgres
def test_a_held_out_answers_words_reach_no_reader_a_model_reads(brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source = _driver_fixture(brain_api_db, tmp_path, brain_client, cases=[CASE], settings={})
    target = _target()

    async def by_sha(_):
        # the draft holds the host's raised cases too, so it is published by its sha256, as the stage receipt says
        from sqlalchemy import select
        from agentogami.capabilities.quality.service import draft_key
        from agentogami.capabilities.quality.tables import drafts
        async with shared['kernel'].host.engine.connect() as conn:
            sha = (await conn.execute(select(drafts.c.sha256).where(
                drafts.c.draft_key == draft_key(wid, 'set', 'driver')))).scalar_one()
        return ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'driver', 'sha256': sha, 'expected_revision': 0})
    replies = list(source._replies)
    [at] = [index for index, reply in enumerate(replies) if isinstance(reply, ToolCall) and reply.name == 'approve_quality_set']
    replies[at] = by_sha
    source._replies.clear()
    source._replies.extend(replies)

    async def scenario():
        from agentogami.capabilities.quality import feedback_rows as rows
        from agentogami.capabilities.quality.models import is_held_out, normalize_case
        from agentogami.capabilities.quality.service import _change_unkept_refusal, _retired_refusal, change_drop_refusal
        from agentogami.hosts import quality_weekly
        from agentogami.hosts.brain import _failing, _latest_evaluation
        from agentogami.hosts.brain_home import current_case_refs, quality_facts
        from agentogami.hosts.brain_resume import failing_cases
        from agentogami.hosts.project_files import self_tests
        from brain.project_files import render_tests
        from agentogami.hosts.current_set_cases import current_set_case_versions
        from agentogami.hosts.inbox import _weekly_alert_of
        from agentogami.hosts.quality_critic import QualityCriticReader
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        from agentogami.hosts.report_card_routes import quality_evaluation
        from agentogami.hosts.test_world import relabel_text, relabelled
        from agentogami.capabilities.quality.models import QualityScope
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _seed(kernel.spec_ref.client_id, wid)(kernel)
            seen = {}
            async with kernel.host.engine.connect() as conn:   # what review_feedback gives the brain while the answers wait
                seen['review_feedback'] = await rows.review_items(conn, kernel.spec_ref.client_id, 't1', wid, hold_out=True)
            assert len(seen['review_feedback']) == 4
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            authority = kernel.composer._authority
            actor = (await authority.current(kernel.spec_ref.client_id, 't1', 'u1')).principal
            scope = QualityScope(client_id=actor.client_id, tenant_id='t1', workspace_id=wid, subject_id='u1')
            async with kernel.host.units(__import__('agentogami.kernel.policy', fromlist=['scope_of']).scope_of(actor)) as uow:
                cases = [normalize_case(item['case']) for item in await current_set_case_versions(uow.session, scope)]
            out = [case for case in cases if is_held_out(case)]
            assert len(out) == 1 and QUESTION_MARK in out[0].input, 'the held-out case is in the published set'
            rows_of_report = report.report['cases']
            assert any(row.get('held_out') for row in rows_of_report), 'and in the self-test report'
            seen['read_agent_quality'] = await quality_facts(kernel, products, authority, actor, wid)
            seen['status_line'] = await _latest_evaluation(kernel, products, actor, wid, misses=True)
            seen['status_failing'] = _failing(rows_of_report)
            seen['resume'] = failing_cases(rows_of_report)
            seen['tests_latest'] = render_tests(*await self_tests(kernel, products, actor, wid))   # project_read tests/latest.md
            seen['case_refs'] = await current_case_refs(kernel, actor, wid)
            seen['critic'] = (await QualityCriticReader(kernel, products=products).evidence(
                actor, wid, report.evaluation_id, provider='anthropic')).model_dump(mode='json')
            evaluation = quality_evaluation(kernel, products, authority)
            seen['weekly'] = await quality_weekly.weekly_alert(evaluation, actor, wid, report.evaluation_id, None)
            seen['inbox'] = await asyncio.to_thread(_weekly_alert_of, products, actor, wid)
            plain = [case.model_dump(mode='json') for case in cases]
            seen['refusals'] = [_change_unkept_refusal(plain), change_drop_refusal(plain),
                                *(_retired_refusal(case, 'retired') for case in plain)]
            copy = normalize_case({**CASE, 'input': out[0].input})
            seen['relabel'] = relabelled([copy], cases) and relabel_text(relabelled([copy], cases))
            for name, value in seen.items():
                text = json.dumps(value, default=repr, ensure_ascii=False)
                assert QUESTION_MARK not in text and ANSWER_MARK not in text, name
            assert seen['status_failing'] and seen['resume'] and seen['refusals'], 'the readers ran on the held-out records'
    run_async(scenario())


def test_tests_latest_md_gives_no_judge_reason_of_a_held_out_case():
    """A held-out case's judge reason can quote the client's right answer, so the file the designer reads with project_read
    (tests/latest.md, `project_files.selftests_from`) names the case by `hidden_row`'s words and gives its evidence through
    `shown_evidence`, as the status line and the Resume block do. The case's result still shows."""
    from brain.project_files import render_tests
    from agentogami.hosts.project_files import selftests_from
    held = {'id': 'a' * 64, 'name': f'What is the {QUESTION_MARK} refund window?', 'result': 'failed', 'source': 'client',
            'held_out': True, 'mode': 'judge', 'evidence': [f'failed: the reply did not say {ANSWER_MARK}']}
    plain = {'id': 'b' * 64, 'name': 'When do you open?', 'result': 'failed', 'source': 'client', 'mode': 'judge',
             'evidence': ['failed: the reply gave no opening hours']}
    report = {'evaluation_id': 'e1', 'phase': 'completed', 'report': {
        'completed_at': '2026-11-26T10:00:00+00:00', 'cases': [held, plain],
        'pins': {'agent_spec_ref': {'client_id': 'c', 'name': 'a', 'version': '1', 'spec_hash': 'h'}}}}
    text = render_tests(*selftests_from([report], {}))
    assert QUESTION_MARK not in text and ANSWER_MARK not in text, text
    assert 'the reply gave no opening hours' in text and text.count('[failed') == 2, text

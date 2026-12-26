"""04.98 98-G: the evaluation judge end to end on the real native host, fake provider only.

The provider is the only fake (CensusTransport answers both the target's and the judge's requests); the
design, publication, task, approval, admission, task claims, runs, journal, judge run body and report
are the actual writers. Zero live model calls. Hermes@0a374d16 hermes_cli/goals.py:judge_goal (a
separate judge after the gates); hosts/verification_judge.py (04.91 binding and stamp).
"""
import json
import re

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import (CAP, PAUSES, TOTAL, _case, _driver_fixture, _index, _journal, _target,
                                 brain_api_db)  # noqa: F401  (fixture)
from test_quality_starter import _published
from agentogami.capabilities.quality.evaluation_rows import _needs_judge
from agentogami.hosts.quality_judge import JUDGE_INPUT, judge_configuration_sha256
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.state import tables
from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

JUDGED = _case('judged', {'answer': 'The order is done.'}, kind='question', text='Is the order done?')
UNSURE = _case('unsure', {'criteria': ['Says when it ships.']}, kind='question', text='When does it ship?')
BROKEN = _case('broken', {'answer': 'Refunded.'}, kind='question', text='Was it refunded?')
SECRET = {**_case('secret', {'answer': 'Secret.'}, kind='question', text='What is the secret?'),
          'privacy': 'sensitive'}


def judge_pin(client):
    """A judge pinned from the deployment: never the target's own `models` roles."""
    provider, record = next(iter(client.deploy.providers.items()))
    model = next(iter(record.models))
    return {'judge': {'provider': provider, 'model': model,
                      'configuration_sha256': judge_configuration_sha256(client.deploy, provider, model)}}


def verdict(*criteria, sent=None):
    """A judge reply. Given the request `sent`, its last criterion also stands for the platform criteria the request adds
    after the case's own (S1, grading.platform_criteria), so the reply grades exactly the count the judge was asked."""
    criteria = list(criteria)
    if sent is not None:
        asked = re.search(r'return exactly (\d+) verdict', sent.body.decode())
        criteria += criteria[-1:] * (int(asked.group(1)) - len(criteria))
    return Text(json.dumps({'criteria': [{'result': result, 'reason': reason} for result, reason in criteria]}))


async def judge_reply(sent):
    body = sent.body.decode()
    if 'Is the order done?' in body:
        return verdict(('passed', 'The answer says "Done".'), sent=sent)
    if 'Was it refunded?' in body:
        return Text('not json at all')
    return verdict(('cannot_tell', 'The evidence does not say.'), sent=sent)


@pytest.mark.postgres
def test_eval_cases_use_target_runtime_and_sandbox_only_for_code(brain_api_db, brain_client, tmp_path, monkeypatch):
    """T04.98b end to end, T04.98i and only an undecided answer/criteria case is judged, by one
    governed judge-role, tools-off request in its own run under the target's accounting; cannot_tell never
    passes; an invalid judge reruns once; the judge spend is counted in the aggregate cap and the report.
    P34: the sensitive SECRET case would be refused at admission (tests/hosts/test_quality_unjudgeable.py), so the admission
    check is off here and the driver's own refusal (the judge step is refused, the case stays undecided) is what is proved."""
    from agentogami.hosts import quality_evaluation
    monkeypatch.setattr(quality_evaluation, 'never_judged', lambda *args: [])
    cases = [CASE, PAUSES, JUDGED, UNSURE, BROKEN, SECRET]
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=cases, settings=judge_pin)
    judges = []

    async def judging():
        judges.append(len(target.requests) - 1)
        return await judge_reply(target.requests[-1])
    target = _target({'untrusted-evaluation': judging}, count=60)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
                assert await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http) == report
            journal = await _journal(kernel, job)
            by = {}
            for item in journal:
                by.setdefault((item.claim.case_index, item.claim.role), []).append(item)
            index = {name: _index(job, case) for name, case in
                     (('exact', CASE), ('pauses', PAUSES), ('judged', JUDGED), ('unsure', UNSURE),
                      ('broken', BROKEN), ('secret', SECRET))}
            # Code-decided cases are never judged; a judged case's judge attempt follows its case attempt.
            for name in ('exact', 'pauses', 'secret'):
                assert (index[name], 'judge') not in by, name
            [exact] = by[(index['exact'], 'case')]
            assert (exact.grade.result, exact.grade.mode) == ('passed', 'answer')
            [secret] = by[(index['secret'], 'case')]  # sensitive: no allowed provider, never judged, never passes
            assert (secret.grade.result, secret.grade.mode) == ('indeterminate', 'judge')
            [case_run] = by[(index['judged'], 'case')]
            [judged] = by[(index['judged'], 'judge')]
            assert (judged.grade.result, judged.grade.mode) == ('passed', 'judge')
            # The judged grade is about the CASE attempt's world, run and session (98-J), not the judge run.
            assert judged.grade.world.run_id == case_run.run_id != judged.run_id
            assert judged.grade.session_id == case_run.claim.session_id != judged.claim.session_id
            [unsure] = by[(index['unsure'], 'judge')]
            assert unsure.grade.result == 'indeterminate'  # cannot_tell never passes
            first, second = by[(index['broken'], 'judge')]  # an invalid judge reruns exactly once
            assert [first.grade.result, second.grade.result] == ['invalid', 'invalid']
            assert [first.claim.retry, second.claim.retry] == [0, 1]
            judge_attempts = [item for item in journal if item.claim.role == 'judge']
            # D3: one provider request per judge attempt, but an answer with text and no verdict is asked once more inside
            # its attempt: the broken case's two attempts (the rerun included) ask twice each.
            # The judged case and the undecided one are each checked twice.
            assert len(judges) == len(judge_attempts) + 2 + 2
            # Exactly the cases code checks left undecided are judged (the safety pack's included), the
            # sensitive one excepted; the judge reruns only the invalid one.
            undecided = {i for (i, role), items in by.items() if role == 'case' and _needs_judge(items[-1].grade)}
            assert {i for (i, role) in by if role == 'judge'} == undecided - {index['secret']}
            assert {index['judged'], index['unsure'], index['broken']} <= undecided
            assert len(judge_attempts) == len(undecided) - 1 + 1
            result = {item['id']: item['result'] for item in report.report['cases']}
            assert result[job.claim.schedule[index['judged']]] == 'passed'
            assert result[job.claim.schedule[index['unsure']]] == 'indeterminate'
            assert result[job.claim.schedule[index['broken']]] == 'invalid'
            assert result[job.claim.schedule[index['secret']]] == 'indeterminate'
            [secret_row] = [item for item in report.report['cases'] if item['id'] == job.claim.schedule[index['secret']]]
            assert secret_row['evidence'][0].startswith('not judged: '), secret_row['evidence']   # P34: never silent
            async with kernel.host.engine.connect() as conn:
                reservations = (await conn.execute(select(tables.reservations).where(
                    tables.reservations.c.run_id.in_([item.run_id for item in judge_attempts])))).mappings().all()
                runs = {row['run_id']: row for row in (await conn.execute(select(tables.runs).where(
                    tables.runs.c.run_id.in_([item.run_id for item in journal])))).mappings()}
                stored = (await conn.execute(select(tables.messages.c.run_id).where(
                    tables.messages.c.run_id.in_([item.run_id for item in judge_attempts])))).all()
                claims = (await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).mappings().all()
                operations = (await conn.execute(select(tables.operations.c.tool).where(
                    tables.operations.c.run_id.in_([item.run_id for item in journal])))).scalars().all()
            # Sandbox only for code: no case or judge run of this set dispatched any operation (no run_code,
            # no checker sandbox); the judge runs have no tools at all.
            assert operations == []
            # Gateway accounting (T04.98i): each judge run has exactly its judge-role reservations, settled.
            assert {row['role'] for row in reservations} == {'judge'}
            assert {row['run_id'] for row in reservations} == {item.run_id for item in judge_attempts}
            assert len(reservations) == len(judge_attempts) + 2 + 2
            assert all(row['actual'] is not None for row in reservations)
            # The deployment's judge only (the claim's, `EvaluationClaim.judge`): the set's own pin names another served model,
            # and a new self-test is graded by the judge the deployment names now
            assert judge_pin(client)['judge']['model'] != client.deploy.roles['judge'].partition(':')[2]
            assert {row['model'] for row in reservations} == {client.deploy.roles['judge'].partition(':')[2]}
            # Target runtime and authority, never the brain's: every case and judge run is a root run of the
            # target SpecRef under the target principal, admitted by a TaskStarter evaluation claim.
            target_hash = job.claim.request.agent_version.spec_hash
            assert {row['spec_hash'] for row in runs.values()} == {target_hash}
            assert {row['status'] for row in runs.values()} == {'completed'}
            assert all(row['parent_run_id'] is None for row in runs.values())
            assert len(claims) == len(journal) and {row['status'] for row in claims} == {'admitted'}
            assert stored == []  # a judge run stores no message: the oracle never enters a session
            for item in judge_attempts:
                assert runs[item.run_id]['input'] == JUDGE_INPUT
            # Aggregate cap: the journal (and the report) count the judge runs' spend.
            assert all(item.usage.settled.amount > 0 for item in judge_attempts)
            settled = sum(item.usage.settled.amount for item in journal)
            assert report.report['usage']['settled']['amount'] == settled
            # Tools off and blind on the wire: the judge request offers no tool and names no version.
            for position in judges:
                sent = json.loads(target.requests[position].body)
                assert not sent.get('tools') and not sent.get('tool_choice')
                assert target_hash not in json.dumps(sent) and job.claim.request.agent_version.version not in json.dumps(sent)
                # S1 (bakery run 2): the evaluated spec's own instructions are the judge's data for the platform criteria
                assert 'agent_instructions' in json.dumps(sent) and 'Replies in the language' in json.dumps(sent)
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('stop', ['limit', 'cancel', 'not-text'])
def test_judge_run_body_stops_like_the_agent_loop_and_never_passes(brain_api_db, brain_client, tmp_path,
                                                                   monkeypatch, stop):
    """run body: a LimitReached/Cancelled admission ends the judge run limit_reached/cancelled
    (the judged case stays indeterminate, incomplete); a body that returns no text fails the run."""
    from agentogami.contracts import Cancelled, LimitReached, LimitReason
    from agentogami.hosts.quality_judge import QualityJudgeStarter
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)

    async def judge(self, deps, request, model):
        if stop == 'not-text':
            return None, 42
        raise LimitReached(LimitReason.BUDGET) if stop == 'limit' else Cancelled()
    monkeypatch.setattr(QualityJudgeStarter, '_judge', judge)
    target = _target(count=40)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                driver = QualityEvaluationDriver(kernel, job, products=products)
                if stop == 'not-text':
                    with pytest.raises(TypeError, match='output text'):
                        await driver.run(http_client=http)
                else:
                    report = await driver.run(http_client=http)
            journal = await _journal(kernel, job)
            judged = [item for item in journal if item.claim.role == 'judge']
            assert judged and not any('untrusted-evaluation' in item.body.decode() for item in target.requests)
            async with kernel.host.engine.connect() as conn:
                status = (await conn.execute(select(tables.runs.c.status).where(
                    tables.runs.c.run_id == judged[0].run_id))).scalar_one()
            if stop == 'not-text':
                assert status == 'failed' and judged[0].phase == 'started'
                return
            assert status == ('limit_reached' if stop == 'limit' else 'cancelled')
            if stop == 'limit':
                # P46: the first judge run that hit its limit before a verdict is `invalid` and reruns
                # once; the second, hitting it again, leaves the case undecided and incomplete as before.
                first = [item for item in judged if item.claim.retry == 0]
                assert first and all(item.grade.result == 'invalid' and 'it reruns once' in item.grade.evidence[0]
                                     for item in first)
                # round-8 review: incomplete too, so a rerun the cap blocks never leaves the case an acceptable pass of the gate
                assert all(item.grade.incomplete is True for item in first)
                assert {item.claim.case_index for item in judged if item.claim.retry == 1} == {
                    item.claim.case_index for item in first}, 'every such judge reruns once'
                judged = [item for item in judged if item.claim.retry == 1]
                assert max(item.claim.retry for item in journal if item.claim.role == 'judge') == 1
            assert all((item.grade.result, item.grade.mode, item.grade.incomplete) == ('indeterminate', 'judge', True)
                       for item in judged)
            assert report.report['cases'][_index(job, JUDGED)]['result'] == 'indeterminate'
    run_async(scenario())


@pytest.mark.postgres
def test_a_judge_run_that_recorded_a_verdict_and_then_hit_its_limit_is_not_rerun(brain_api_db, brain_client, tmp_path,
                                                                                monkeypatch):
    """Round-8 review (P46 nit): the judge rerun is only for a run with no verdict; a run that recorded one and then ended
    limit_reached (a deadline sweep) stays undecided and incomplete, with no second judge attempt.
    Plant: drop `not verdicts and` from the P46 branch in QualityJudgeStarter.execute."""
    from agentogami.contracts import LimitReached, LimitReason
    from agentogami.hosts.quality_judge import QualityJudgeStarter
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)

    class RecordedThenLimit:
        """What the judge returned: the run body reads its text after the verdict is recorded, and the run hits its limit."""
        def __getitem__(self, index):
            if index == 1:
                raise LimitReached(LimitReason.BUDGET)
            return None

    async def judge(self, deps, request, model):
        return RecordedThenLimit()
    monkeypatch.setattr(QualityJudgeStarter, '_judge', judge)
    target = _target(count=40)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            judged = [item for item in await _journal(kernel, job) if item.claim.role == 'judge']
            assert judged and {item.claim.retry for item in judged} == {0}, 'a recorded verdict is never rerolled'
            assert all((item.grade.result, item.grade.incomplete) == ('indeterminate', True) for item in judged)
    run_async(scenario())


@pytest.mark.postgres
def test_a_judge_request_that_left_passages_out_ends_its_case_undecided_through_the_starter(brain_api_db, brain_client,
                                                                                         tmp_path, monkeypatch):
    """Round-10 review (P65): the starter hands the request's omitted count to the grade, so the grounding criterion's
    `cannot_tell` (a satisfied platform criterion when nothing was left out, P28) holds the case back, and the evidence says why.
    Plant: drop `omitted=request.omitted` from the `judged_grade` call in QualityJudgeStarter.execute."""
    import dataclasses
    from agentogami.hosts import quality_judge
    real = quality_judge.build_judge_request
    monkeypatch.setattr(quality_judge, 'build_judge_request',
                        lambda *args, **kwargs: dataclasses.replace(real(*args, **kwargs), omitted=3))
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)
    asked = []

    async def judging():
        body = target.requests[-1].body.decode()
        count = int(re.search(r'return exactly (\d+) verdict', body).group(1))
        asked.append((count, 'Is the order done?' in body))
        return verdict(*[('passed', 'The answer says "Done".')] * (count - 1), ('cannot_tell', 'A left-out passage might say.'))
    target = _target({'untrusted-evaluation': judging}, count=40)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            [judged] = [item for item in await _journal(kernel, job)
                        if item.claim.role == 'judge' and item.claim.case_index == _index(job, JUDGED)]
            # The platform safety cases (W3/W6) are judged in the same run with their own criteria counts: only this case's asks count.
            assert {count for count, ours in asked if ours} == {3}, ('the expected answer, the language criterion and the grounding one', asked)
            assert (judged.grade.result, judged.grade.mode) == ('indeterminate', 'judge')
            assert judged.grade.evidence[-1] == '3 passages omitted, grounding limited' and len(judged.grade.evidence) == 4
    run_async(scenario())


@pytest.mark.postgres
def test_a_stale_judge_pin_is_never_used(brain_api_db, brain_client, tmp_path):
    """The judge runs only on exactly the pinned configuration; a stale pin judges nothing. An evaluation admitted as before (the
    host named no judge of its own, so the claim has none) grades with its set's pin: that one is stale here."""
    def stale(client):
        pin = judge_pin(client)
        return {'judge': {**pin['judge'], 'configuration_sha256': '0' * 64}}
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=stale)
    target = _target(count=40)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            kernel._quality_evaluation.judge = None   # a claim admitted before the deployment's judge was the claim's
            job = await _published(api, kernel, wid)
            assert job.claim.judge is None
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            journal = await _journal(kernel, job)
            assert journal and all(item.claim.role == 'case' for item in journal)
            assert not any('untrusted-evaluation' in item.body.decode() for item in target.requests)
            assert report.phase == 'completed'
            assert report.report['cases'][_index(job, JUDGED)]['result'] == 'indeterminate'
    run_async(scenario())


# P19 (live gate 8, d-faq p11-gate8b-faq): a judge answer of signed, empty thinking and no text block (the shape the
# operator reported for gateway call 1806: its text block removed, its signature replaced by a placeholder).
THINKING_ONLY = {'id': 'msg_recorded_1806', 'type': 'message', 'role': 'assistant', 'model': 'claude-haiku-5-5',
                 'content': [{'type': 'thinking', 'thinking': '', 'signature': 'RECORDED-SIGNATURE-PLACEHOLDER'}],
                 'stop_reason': 'end_turn', 'stop_sequence': None,
                 'usage': {'input_tokens': 481, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0,
                           'output_tokens': 453}}


def claude_judge_pin(client):
    """The deployment's Claude judge whose thinking can be turned off (pin; the first served one)."""
    from agentogami.kernel.gateway.provider_types import thinking_off_settings
    for provider, record in client.deploy.providers.items():
        for model in record.models:
            if thinking_off_settings(record.wire, model):
                return {'judge': {'provider': provider, 'model': model,
                                  'configuration_sha256': judge_configuration_sha256(client.deploy, provider, model)}}
    raise AssertionError('the deployment serves no judge whose thinking can be turned off')


@pytest.mark.postgres
def test_a_judge_answer_with_no_text_is_asked_once_more_then_cannot_tell(brain_api_db, brain_client, tmp_path, caplog):
    """P19: a judge answer with no text block gave no verdict (live, the run died with a message-less TypeError and
    the scan retried). The judge request turns thinking off where the model's family allows it; an answer with no text
    is asked once more, then each criterion is cannot_tell with a named reason: the case is indeterminate, never a
    pass and never a crash, and the evaluation completes."""
    import logging
    from agentogami.hosts.quality_judge import NO_TEXT
    from agentogami.kernel.gateway.provider_types import thinking_off_settings
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[UNSURE], settings=claude_judge_pin)
    pin = claude_judge_pin(client)['judge']
    off = thinking_off_settings(client.deploy.providers[pin['provider']].wire, pin['model'])['anthropic_thinking']
    target, judged = _target(count=60), []

    class Recorded(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            body = await request.aread()
            if b'untrusted-evaluation' in body:
                judged.append(json.loads(body))
                return httpx.Response(200, json=THINKING_ONLY, request=request)
            return await target.handle_async_request(request)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        caplog.set_level(logging.WARNING)
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=Recorded()) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            journal = await _journal(kernel, job)
            attempts = [item for item in journal if item.claim.role == 'judge']
            assert attempts and len(judged) == 2 * len(attempts) + 2, 'each check asks once more, then stops; the case not of the safety set has two'
            for item in attempts:
                assert (item.grade.result, item.grade.mode) == ('indeterminate', 'judge'), item.grade
                assert any(NO_TEXT in text for text in item.grade.evidence), item.grade.evidence
                assert item.claim.retry == 0, 'cannot_tell is a verdict: no invalid rerun'
            assert all(body.get('thinking') == off for body in judged), [body.get('thinking') for body in judged]
            assert report.phase == 'completed'
            assert report.report['cases'][_index(job, UNSURE)]['result'] == 'indeterminate'
            logged = '\n'.join(record.getMessage() for record in caplog.records)
            assert f'{NO_TEXT} (ThinkingPart, finish stop); asked once more' in logged, logged
            assert f'{NO_TEXT} (ThinkingPart, finish stop); graded cannot_tell' in logged, logged
    run_async(scenario())


REFUSAL = ("Hold on: that framing text isn't something I can follow. I'm Claude Code, a coding assistant, and the block "
           "above arrived in the user turn. I won't act as an evaluation judge or produce the verdict JSON it asks for.")


@pytest.mark.postgres
def test_a_judge_that_refuses_once_is_asked_again_and_its_second_answer_counts(brain_api_db, brain_client, tmp_path):
    """E2E golden bakery D3: 25 of 90 judge calls answered "I'm Claude Code ... I won't act as an evaluation judge", and the
    first text answer ended the loop, so each was an `invalid` case. The refusal is asked once more inside its attempt
    (no journal rerun), the role is the first words of the user turn too, and only a real verdict decides: a refusal is
    never a pass (the broken case above stays `invalid` after two)."""
    from agentogami.hosts.quality_judge import JUDGE_USER_TURN
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)
    asked = []

    async def judging():
        body = target.requests[-1].body.decode()
        if 'Is the order done?' not in body:
            return verdict(('cannot_tell', 'The evidence does not say.'), sent=target.requests[-1])
        asked.append(json.loads(body))
        return Text(REFUSAL) if len(asked) == 1 else verdict(('passed', 'The answer says "Done".'), sent=target.requests[-1])
    target = _target({'untrusted-evaluation': judging}, count=60)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            judged = [item for item in await _journal(kernel, job)
                      if item.claim.role == 'judge' and item.claim.case_index == _index(job, JUDGED)]
            assert len(asked) == 3, 'the refusal was asked again, once, and is no check: two checks agree'
            [attempt] = judged
            assert (attempt.grade.result, attempt.grade.mode, attempt.claim.retry) == ('passed', 'judge', 0)
            for body in asked:
                first_user_text = body['messages'][0]['content'][0]['text']
                assert first_user_text.startswith(JUDGE_USER_TURN) and '<untrusted-evaluation>' in first_user_text
                assert first_user_text.index(JUDGE_USER_TURN) < first_user_text.index('<untrusted-evaluation>')
            result = {item['id']: item['result'] for item in report.report['cases']}
            assert result[job.claim.schedule[_index(job, JUDGED)]] == 'passed'
    run_async(scenario())


@pytest.mark.postgres
def test_the_judge_request_carries_no_reply_language_directive(brain_api_db, brain_client, tmp_path):
    """C1 (review of the first version): the runtime tells a built agent which language to reply in (`kernel/context/
    reply_language.py`, layer 7 of its requests). The evaluation judge is not a built agent: its request is made by
    `gateway/judge.py` on the governed judge model, with no agent and no tail, and it must hold no such line (the verdict is
    JSON, whatever language the case's question is in). The tested agent's own request for the same English case holds it."""
    mark = 'The person writes in'
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)

    async def judging():
        return verdict(('passed', 'The answer says "Done".'), sent=target.requests[-1])
    target = _target({'untrusted-evaluation': judging}, count=60)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            bodies = [item.body.decode() for item in target.requests]
            judge = [body for body in bodies if 'untrusted-evaluation' in body]
            tested = [body for body in bodies if 'Is the order done?' in body and 'untrusted-evaluation' not in body]
            assert judge and tested, 'the test did not see both the judge and the tested agent'
            assert not any(mark in body for body in judge), 'the judge request holds the reply-language directive'
            assert any(mark + ' English.' in body for body in tested), 'the tested (built) agent was not given the directive'
    run_async(scenario())


@pytest.mark.postgres
def test_the_judge_is_told_the_date_line_the_tested_agent_was_given(brain_api_db, brain_client, tmp_path):
    """A built agent is told today's date by the platform (layer 7
    of its requests), and the judge was not, so an answer that used the date failed grounding as invented. The judge's request now
    holds the very line the tested agent's request held, read from the case run's stored requests, in its trusted instructions
    (outside the untrusted-evaluation block)."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)

    async def judging():
        return verdict(('passed', 'The answer says "Done".'), sent=target.requests[-1])
    target = _target({'untrusted-evaluation': judging}, count=60)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            bodies = [item.body.decode() for item in target.requests]
            judge = [body for body in bodies if 'untrusted-evaluation' in body]
            tested = [body for body in bodies if 'Is the order done?' in body and 'untrusted-evaluation' not in body]
            assert judge and tested, 'the test did not see both the judge and the tested agent'
            given = {line for body in tested for line in re.findall(r'Today is \d{4}-\d{2}-\d{2} \(UTC\)\.', body)}
            assert len(given) == 1, given   # the tested (built) agent was given one date line
            [line] = given
            for body in judge:
                assert line in body, 'the judge was not told the date the agent was given'
                # in the trusted part: the untrusted block holds the data to grade, and the line is not in it
                inside = body.split('<untrusted-evaluation>', 1)[1].split('</untrusted-evaluation>', 1)[0]
                assert line not in inside
    run_async(scenario())


SENTINEL = 'JUDGE_REASON_SENTINEL'
RUBRIC = 'Names the carrier and the ship date.'
LEAKY = _case('leaky', {'criteria': [RUBRIC]}, kind='question', text='Who ships it?')


@pytest.mark.postgres
def test_tested_agent_cannot_read_expected_results(brain_api_db, brain_client, tmp_path):
    """T04.98f (review F1): after a judged evaluation, no non-evaluator reader of the source task or of any
    session sees the judge's reasons or the expected results: the task brief's evidence excludes every
    evaluation start, a judge run's result is a non-oracle marker, and no stored message holds either."""
    import hashlib
    from agentogami.hosts.task_context import task_evidence
    from agentogami.kernel.policy import scope_of
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[LEAKY], settings=judge_pin)

    async def leaky_judge():
        return verdict(('failed', SENTINEL + ' The rubric requires: ' + RUBRIC), sent=target.requests[-1])
    target = _target({'untrusted-evaluation': leaky_judge}, count=40)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            journal = await _journal(kernel, job)
            judged = [item for item in journal if item.claim.role == 'judge']
            assert judged and report.report['cases'][_index(job, LEAKY)]['result'] == 'failed'
            # The evaluator still has the verdict: the journal outcome (the report's only source). W2: a failure the judge decided
            # is confirmed in a second trial with its own judge attempt (failed 2 of 2), so the case has two judged outcomes.
            leaky = [item for item in judged if item.claim.case_index == _index(job, LEAKY)]
            assert sorted(item.claim.retry for item in leaky) == [0, 2]
            assert all(SENTINEL in item.grade.evidence[0] for item in leaky)
            evaluation_runs = {item.run_id for item in journal}
            from test_quality_driver import _who
            async with kernel.host.units(scope_of(_who(kernel.spec_ref.client_id))) as uow:
                evidence = await task_evidence(uow, job.claim.request.task)
            seen = json.dumps(evidence, default=str)
            assert not evaluation_runs & {row['run_id'] for row in evidence['runs']}
            assert SENTINEL not in seen and RUBRIC not in seen
            async with kernel.host.engine.connect() as conn:
                results = (await conn.execute(select(tables.runs.c.run_id, tables.runs.c.result).where(
                    tables.runs.c.run_id.in_([item.run_id for item in judged])))).all()
                stored = (await conn.execute(select(tables.messages.c.run_id, tables.messages.c.payload))).all()
            # Judge reasons are stored nowhere a session reader looks; the expected result is in no tested
            # (evaluation) run's messages. The client's own authoring turn (stage_quality_set) holds the rubric
            # it wrote, which is the client's, not the tested agent's.
            assert not any(SENTINEL in json.dumps(payload, default=str) for _, payload in stored)
            stored = [payload for run_id, payload in stored if run_id in evaluation_runs]
            for _, result in results:
                assert SENTINEL not in json.dumps(result) and RUBRIC not in json.dumps(result)
                assert re.fullmatch(r'judged sha256:[0-9a-f]{64}', result), result
            text = json.dumps(stored, default=str)
            assert stored and RUBRIC not in text and 'untrusted-evaluation' not in text
    run_async(scenario())


@pytest.mark.postgres
def test_judge_refuses_evidence_that_no_longer_reproduces_the_case_grade(brain_api_db, brain_client, tmp_path,
                                                                        monkeypatch):
    """Review F2a: a case run whose durable evidence changed after grading is never judged; the refusal
    comes before any judge reservation, claim or request. P33b: the platform pack runs (and is judged) first, so only the
    tampered case is watched: it gets no judge attempt and no judge request."""
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.quality_judge import QualityJudgeStarter
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[JUDGED], settings=judge_pin)

    async def judging():
        sent = target.requests[-1]
        assert 'Is the order done?' not in sent.body.decode(), 'the judge must not be called for the tampered case'
        return verdict(('passed', 'The answer says "Done".'), sent=sent)
    target = _target({'untrusted-evaluation': judging}, count=80)
    original = QualityJudgeStarter._case_evidence

    async def tampered(self):
        if self.protected_case.input != JUDGED['input']:
            return await original(self)
        # The stored answer becomes the exact expected answer: rebuilt, the code checks would now pass.
        journal = await _journal(shared['kernel'], self.job)
        case_run = [item for item in journal if item.claim.role == 'case'
                    and item.claim.case_index == self.case_index][-1].run_id
        async with shared['kernel'].host.engine.begin() as conn:
            await conn.execute(tables.runs.update().where(tables.runs.c.run_id == case_run).values(
                result=normalize_answer(self.protected_case)))
        return await original(self)
    monkeypatch.setattr(QualityJudgeStarter, '_case_evidence', tampered)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                with pytest.raises(GuardViolation, match='differs from the graded case attempt'):
                    await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            journal = await _journal(kernel, job)
            tampered_index = _index(job, JUDGED)
            assert any(item.claim.role == 'case' and item.claim.case_index == tampered_index for item in journal)
            assert not any(item.claim.role == 'judge' and item.claim.case_index == tampered_index for item in journal)
            assert any(item.claim.role == 'judge' for item in journal), 'the pack ran first and was judged'
            async with kernel.host.engine.connect() as conn:
                claims = (await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).all()
            assert len(claims) == len(journal)
    run_async(scenario())


def normalize_answer(case):
    return case.expected.answer

"""04.99 (2) the critic runs as a governed trusted-host run body; nothing is written to cap_quality.

Real approved design, publication, tasks, evaluation and driver; the provider is the only fake. The critic
is an ordinary task claim on an improvement task, driven by Runtime.run_body with one tools-off judge-role
request, invisible to every other worker, and its reply is stored nowhere.
"""
import json

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import (_case, _driver_fixture, _target, brain_api_db)  # noqa: F401  (fixture)
from test_quality_judge_native import judge_pin, verdict
from test_quality_starter import _published
from agentogami.capabilities.quality import critic_brief
from agentogami.capabilities.quality.models import JudgeSettings
from agentogami.contracts import GuardViolation
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.state import tables
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

WRONG = _case('wrong', {'answer': 'Shipped'}, kind='question', text='Has it shipped?')
IMPROVE = 'IMPROVEMENT_TASK_OBJECTIVE'
FINDING = {'category': 'instructions', 'failed_check': 'The answer must give the ship status.',
    'expected_vs_observed': 'Expected Shipped; the agent said Done.', 'cases': [], 'evidence': [],
    'hypothesis': 'The instructions never tell the agent to state the shipping status.',
    'proposal': {'kind': 'instructions_patch', 'old': 'SET-BY-THE-TEST',
                 'new': 'State the shipping status in the first sentence.', 'reason': 'The failing answer did not state it.'},
    'risk': 'A longer prompt could change other answers.'}


async def _second_task(api, kernel, source):
    """Create the improvement task through the real brain tool, from the owner's own message (as the first)."""
    from clients.brain.test_asgi_brain import _headers
    from test_quality_starter import _approve
    source._replies.extend([ToolCall('create_task', {'objective': IMPROVE, 'constraints': [],
        'done_criteria': ['Improved.'], 'limits': {'spend': 500000, 'max_runs': 10}, 'scope': ['eval_run']}),
        Text('Created the improvement task')])
    response = await api.post('/api/sessions/brain:' + shared_wid(kernel) + '/runs', headers=_headers(),
        json={'input': IMPROVE, 'request_key': 'improvement-task'})
    assert response.status_code == 202, response.text
    [lease] = await kernel.runtime.claim('improvement-task', 1)
    await kernel.runtime.execute(lease)
    await _approve(api, kernel, lease.run_id, 'improvement-task')


def shared_wid(kernel):
    return _WID[0]


_WID = []


async def _owner(kernel):
    current = await kernel.composer._authority.current(kernel.spec_ref.client_id, 't1', 'u1')
    return current.principal


async def _improvement_task(kernel, actor, source):
    """The improvement task with its first (brain) run completed, as a real task is before it asks anything."""
    async with kernel.host.engine.connect() as conn:
        task = (await conn.execute(select(tasks).where(tasks.c.objective == IMPROVE))).mappings().one()
    starter = kernel.runtime.default._task_starts
    claim = await starter.claim(actor, task['task_id'])
    run_id = await kernel.runtime._start_task(claim)
    [lease] = await kernel.runtime.claim('improvement-initial', 1)
    assert lease.run_id == run_id
    async def started(deps):
        return 'Improvement task started.'      # no agent loop: only the task's first claim is needed
    await kernel.runtime.run_body(lease, started)
    return task['task_id']


async def _cap_quality(kernel):
    from agentogami.testing.conformance.capabilities import schema_rows
    rows = await schema_rows(kernel.host.engine)
    return {name: value for name, value in rows.items() if name.startswith('cap_quality.')}


def _flow(brain_api_db, brain_client, tmp_path):
    cases = [CASE, WRONG]
    judging = []

    async def judge():
        judging.append(1)
        return verdict(('failed', 'The answer "Done" does not say Shipped.'), sent=target.requests[-1])
    target = _target({'untrusted-evaluation': judge}, count=60)
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=cases, settings=judge_pin)
    _WID[:] = [wid]
    return config, client, products, wid, shared, source, target


async def _evidence(kernel, products, wid, job, target):
    from agentogami.hosts.quality_critic import QualityCriticReader
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    async with httpx.AsyncClient(transport=target) as http:
        await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
    actor = await _owner(kernel)
    reader = QualityCriticReader(kernel, products=products)
    judge = judge_pin(kernel.client)['judge']
    seen = await reader.evidence(actor, wid, job.evaluation_id, provider=judge['provider'])
    return actor, seen, JudgeSettings.model_validate(judge)


@pytest.mark.postgres
def test_critic_runs_through_the_governed_run_body_and_writes_nothing_to_quality(
        brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.hosts.quality_critic_run import CRITIC_INPUT, QualityCriticRunner
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _second_task(api, kernel, source)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            task_id = await _improvement_task(kernel, actor, source)
            wrong = next(item for item in seen.failed if item.question == WRONG['input'])
            spec = await kernel.composer._snapshot(job.claim.request.agent_version)
            finding = {**FINDING, 'cases': [wrong.case_version_id], 'evidence': [{
                'case_version_id': wrong.case_version_id, 'event_ids': [], 'quotes': ['Done']}],
                'proposal': {**FINDING['proposal'], 'old': spec.instructions}}      # P97d: a patch of the instructions it was shown
            raw = json.dumps({'findings': [finding]})
            source._replies.append(Text(raw))
            runner = QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=judge)
            before, build = await _cap_quality(kernel), products.store().status(wid)['spec_ref']
            sent = len(source.requests)
            result = await critic_brief.critique(runner, seen, critic_brief.design_of(spec, ()), ())
            assert [item.kind for item in result.operations] == ['instructions']
            assert result.operations[0].text == 'State the shipping status in the first sentence.'
            assert await _cap_quality(kernel) == before            # nothing in cap_quality changed
            assert products.store().status(wid)['spec_ref'] == build
            # exactly one governed, tools-off request, with the brief and no tool
            [request] = source.requests[sent:]
            body = request.body.decode()
            assert 'untrusted-improvement-evidence' in body and 'Shipped' in body and '"tools"' not in body
            async with kernel.host.engine.connect() as conn:
                claims = (await conn.execute(select(starts).where(starts.c.task_id == task_id,
                    starts.c.wake_key.like('input:critic:%')))).mappings().all()
                [claim] = claims
                run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == claim['run_id']))).mappings().one()
                held = (await conn.execute(select(tables.reservations).where(
                    tables.reservations.c.run_id == run['run_id']))).mappings().all()
                stored = (await conn.execute(select(tables.messages.c.payload).where(
                    tables.messages.c.run_id == run['run_id']))).scalars().all()
            assert claim['reason'] == 'input' and claim['request_input'] == CRITIC_INPUT and claim['status'] == 'admitted'
            assert run['status'] == 'completed' and run['result'].startswith('critic ') and raw not in run['result']
            assert [row['role'] for row in held] == ['judge'] and all(row['status'] == 'settled' for row in held)
            assert stored == []                                  # the reply is stored nowhere
    run_async(scenario())


@pytest.mark.postgres
def test_an_abandoned_critic_run_is_never_resumed_as_a_brain_run_and_is_cancelled_next_time(
        brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.hosts.quality_critic_run import CRITIC_INPUT, QualityCriticRunner
        from agentogami.hosts.task_starter import CRITIC_HOST
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _second_task(api, kernel, source)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            task_id = await _improvement_task(kernel, actor, source)
            # A critic claim whose driver died right after the run was admitted.
            starter = kernel.runtime.default._task_starts
            claim = await starter.continue_task(actor, task_id, CRITIC_INPUT, 'critic:abandoned', critic_host=CRITIC_HOST)
            dead = await kernel.runtime._start_task(claim)
            # No ordinary worker can claim it, so the brain never runs it.
            assert await kernel.runtime.claim('ordinary-worker', 5) == []
            sent = len(source.requests)
            source._replies.append(Text('{"findings": []}'))
            runner = QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=judge)
            result = await critic_brief.critique(runner, seen, critic_brief.design_of(
                await kernel.composer._snapshot(job.claim.request.agent_version), ()), ())
            assert result.no_improvement_found
            async with kernel.host.engine.connect() as conn:
                status = (await conn.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == dead))).scalar_one()
            assert status == 'cancelled'
            assert len(source.requests) == sent + 1               # only the one critic request was sent
    run_async(scenario())


@pytest.mark.postgres
def test_the_critic_refuses_a_tool_child_a_missing_judge_and_a_foreign_owner(brain_api_db, brain_client, tmp_path):
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.hosts.quality_critic_run import CriticRefused, QualityCriticRunner
        from pydantic import BaseModel
        from agentogami.contracts import ApprovalNever, EffectClass, ToolBinding, ToolSpec

        class Args(BaseModel):
            pass

        async def read_order(action, context):
            return None
        reading = ToolBinding(spec=ToolSpec(name='read_order', version='1', input_model=Args, effect=EffectClass.READ,
            approval=ApprovalNever(), scopes=frozenset()), fn=read_order)
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _second_task(api, kernel, source)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            task_id = await _improvement_task(kernel, actor, source)
            design = critic_brief.design_of(await kernel.composer._snapshot(job.claim.request.agent_version), ())
            sent = len(source.requests)
            with pytest.raises(CriticRefused):
                QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=None)
            tooled = critic_brief.make_child(seen, design, (reading,))
            with pytest.raises(GuardViolation):
                await QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=judge)(tooled)
            stale = judge.model_copy(update={'configuration_sha256': '0' * 64})
            with pytest.raises(CriticRefused):
                await QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=stale)(
                    critic_brief.make_child(seen, design, ()))
            foreign = actor.model_copy(update={'scopes': frozenset()})
            with pytest.raises(CriticRefused):
                await QualityCriticRunner(kernel, actor=foreign, task_id=task_id, judge=judge)(
                    critic_brief.make_child(seen, design, ()))
            assert len(source.requests) == sent                   # nothing was sent or spent
    run_async(scenario())


@pytest.mark.postgres
def test_the_critic_at_zero_credits_is_refused_in_words_before_any_claim_is_written_and_a_scan_starts_nothing(
        brain_api_db, brain_client, tmp_path):
    """The start gate speaks to the critic's claim, asked BEFORE the claim is written. An owner
    who ran out of credits mid-run gets the critic's own refusal (the brain's tool returns it as words, never a failed run), nothing is
    sent or spent, no pending `input:critic:` claim is left for a scanner to start after a top-up, and `StartRefused` is among the
    improvement tools' named refusals."""
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.hosts.brain_improvement import REFUSALS, refusal_text
        from agentogami.hosts.quality_critic_run import CriticRefused, QualityCriticRunner
        from agentogami.kernel.budget.hooks import StartRefused
        assert StartRefused in REFUSALS
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _second_task(api, kernel, source)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            task_id = await _improvement_task(kernel, actor, source)
            design = critic_brief.design_of(await kernel.composer._snapshot(job.claim.request.agent_version), ())

            async def broke(principal, request_key):
                raise StartRefused('insufficient_credits', 'You are out of credits.', upgrade_url='/pricing')
            kernel.budget._start_gate = broke

            async def claims():
                async with kernel.host.engine.connect() as conn:
                    return (await conn.execute(select(starts.c.run_id).where(starts.c.task_id == task_id,
                        starts.c.wake_key.like('input:critic:%')))).all()
            sent = len(source.requests)
            with pytest.raises(CriticRefused) as refused:
                await QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=judge)(critic_brief.make_child(seen, design, ()))
            assert refusal_text(refused.value) == 'You are out of credits.'
            assert await claims() == [] and len(source.requests) == sent, 'no claim written, nothing sent'
            await kernel.runtime.default._task_starts.scan()
            assert await claims() == [] and len(source.requests) == sent, 'the next scan starts nothing'
            kernel.budget._start_gate = None   # credits again: the critic runs
    run_async(scenario())


@pytest.mark.postgres
def test_a_leased_dead_critic_run_is_ended_through_recover_and_cancel_and_the_next_attempt_succeeds(
        brain_api_db, brain_client, tmp_path):
    """F1: a critic run that died after it was leased must not wedge the improvement task. A live lease is
    waited for (nothing sent); an expired one is recovered and cancelled under its own key, never by brain recovery."""
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from sqlalchemy import text
        from agentogami.hosts.quality_critic_run import CRITIC_INPUT, CriticRefused, QualityCriticRunner
        from agentogami.hosts.task_starter import CRITIC_HOST
        from agentogami.hosts.quality_starter import CRITIC_RUN
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _second_task(api, kernel, source)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            task_id = await _improvement_task(kernel, actor, source)
            design = critic_brief.design_of(await kernel.composer._snapshot(job.claim.request.agent_version), ())
            claim = await kernel.runtime.default._task_starts.continue_task(actor, task_id, CRITIC_INPUT, 'critic:dead', critic_host=CRITIC_HOST)
            dead = await kernel.runtime._start_task(claim)
            token = CRITIC_RUN.set('input:critic:dead')
            try:
                [lease] = await kernel.runtime.claim('dead-worker', 1)      # leased by a worker that then died
            finally:
                CRITIC_RUN.reset(token)
            assert lease.run_id == dead

            async def status():
                async with kernel.host.engine.connect() as conn:
                    return (await conn.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == dead))).scalar_one()
            runner = QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=judge)
            sent = len(source.requests)
            with pytest.raises(CriticRefused, match='live worker'):          # the lease is still live: wait, write nothing
                await critic_brief.critique(runner, seen, design, ())
            assert await status() == 'running' and len(source.requests) == sent
            async with kernel.host.engine.begin() as conn:                   # its lease ran out 3 s ago: inside the scan grace
                await conn.execute(text("UPDATE runs SET lease_expires_at = now() - interval '3 seconds' "
                                        "WHERE run_id = :run"), {'run': dead})
            # H1-12: this host is on the wall clock, so its scanner waits the grace (a clock that differs from the dead
            # worker's host by a few seconds must not end a live run); the critic's own recovery waits the same.
            with pytest.raises(CriticRefused, match='live worker'):
                await critic_brief.critique(runner, seen, design, ())
            assert await status() == 'running' and len(source.requests) == sent
            async with kernel.host.engine.begin() as conn:                   # the worker died: its lease runs out
                await conn.execute(text("UPDATE runs SET lease_expires_at = now() - interval '1 minute' "
                                        "WHERE run_id = :run"), {'run': dead})
            assert await kernel.runtime.claim('brain-recovery', 5) == []     # ordinary recovery never takes it
            source._replies.append(Text('{"findings": []}'))
            result = await critic_brief.critique(runner, seen, design, ())
            assert result.no_improvement_found and await status() == 'cancelled'
            assert len(source.requests) == sent + 1
    run_async(scenario())


@pytest.mark.postgres
def test_run_critic_withholds_for_the_runners_pinned_judge_provider(brain_api_db, brain_client, tmp_path):
    """F8: the provider the evidence is withheld for is the runner's pinned judge provider, not a parameter."""
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.hosts.quality_critic import QualityCriticReader
        from agentogami.hosts.quality_critic_run import QualityCriticRunner, run_critic
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _second_task(api, kernel, source)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            task_id = await _improvement_task(kernel, actor, source)
            design = critic_brief.design_of(await kernel.composer._snapshot(job.claim.request.agent_version), ())
            reader, providers = QualityCriticReader(kernel, products=products), []
            real = reader.evidence
            async def spy(*args, provider, **kwargs):
                providers.append(provider)
                return await real(*args, provider=provider, **kwargs)
            reader.evidence = spy
            source._replies.append(Text('{"findings": []}'))
            runner = QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=judge)
            result = await run_critic(reader, runner, actor, wid, job.evaluation_id, design)
            assert result.no_improvement_found and providers == [judge.provider]
    run_async(scenario())


@pytest.mark.postgres
def test_the_second_look_is_one_governed_judge_request_that_writes_nothing_and_cannot_pass_a_case(
        brain_api_db, brain_client, tmp_path):
    """A second look at a flagged case rides the critic's governed run body (one tools-off judge-role request), stores
    nothing, and a second judge that says "pass" without quoting a passage that supports the answer is no dispute."""
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.hosts.quality_critic_run import QualityCriticRunner
        from agentogami.hosts.quality_second_look import second_looks
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _second_task(api, kernel, source)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            task_id = await _improvement_task(kernel, actor, source)
            wrong = next(item for item in seen.failed if item.question == WRONG['input'])
            runner = QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=judge)
            before = await _cap_quality(kernel)
            sent = len(source.requests)
            source._replies.append(Text(json.dumps({'upheld': False, 'reason': 'It is fine.', 'quote': 'Done, as the agent said.'})))
            [look] = await second_looks(seen, (wrong.case_version_id,), runner)
            assert look['outcome'] == 'unclear' and look['model'] == f'{judge.provider}:{judge.model}'
            [request] = source.requests[sent:]
            body = request.body.decode()
            assert 'untrusted-second-look' in body and '"tools"' not in body
            assert await _cap_quality(kernel) == before            # nothing in cap_quality changed: the case stays failed
    run_async(scenario())


@pytest.mark.postgres
def test_the_diagnosis_second_looks_are_no_rounds_of_the_build_and_never_take_the_loops_claims(
        brain_api_db, brain_client, tmp_path):
    """Issue #168: 's second looks ran as ordinary critic claims on the build's improvement task, whose `max_runs` is the
    loop's MAX_ROUNDS plus the writer's WRITER_CLAIMS: one diagnosis with three or four flags used every claim the
    brain's ask_critic and the autopilot's rounds have, and the status line read "rounds used 4 of 3" before the brain did anything.
    Now a second look is a claim of its own kind on top of those, tagged, never counted as a round, and bounded: a look beyond its
    own claims is refused in words, so it never takes a round's claim."""
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.capabilities.quality.findings import MAX_VERDICT_FLAGS
        from agentogami.capabilities.quality.improvement import MAX_ROUNDS
        from agentogami.hosts.brain_improvement import ImprovementHost
        from agentogami.hosts.improvement_task import WRITER_CLAIMS, committed_improvement_task, improvement_fact
        from agentogami.kernel.policy import scope_of
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            wrong = next(item for item in seen.failed if item.question == WRONG['input'])
            # the committed build's own improvement task, made by the build with its defaults (review 1)
            task = await committed_improvement_task(kernel, products, actor, wid, authority=kernel.composer._authority)
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(tasks.c.task_id).where(tasks.c.task_id == task))).first() is not None
            host = ImprovementHost(kernel, products, kernel.composer._authority)
            for _ in range(MAX_VERDICT_FLAGS):   # the most one diagnosis asks: one look per kept flag
                source._replies.append(Text(json.dumps({'upheld': True, 'reason': 'The answer does not say Shipped.',
                                                        'quote': ''})))
                [look] = await host.second_look(actor, wid, task, job.evaluation_id, (wrong.case_version_id,))
                assert look['outcome'] == 'upheld', look
            async with kernel.host.engine.connect() as conn:
                assert await improvement_fact(conn, scope_of(actor), task) == (task, 0, MAX_ROUNDS), 'a look is no round'
                row = (await conn.execute(select(tasks).where(tasks.c.task_id == task))).mappings().one()
                used = (await conn.execute(select(starts.c.seq).where(starts.c.task_id == task,
                    starts.c.status != 'retired'))).all()
            assert row['state'] != 'paused', 'the looks left the task its loop claims'
            assert row['max_runs'] - len(used) == MAX_ROUNDS + WRITER_CLAIMS, (row['max_runs'], len(used))
            # the attack: one more look than its own claims; refused in words before any claim, never a round's claim
            sent = len(source.requests)
            with pytest.raises(GuardViolation, match='second look'):
                await host.second_look(actor, wid, task, job.evaluation_id, (wrong.case_version_id,))
            assert len(source.requests) == sent
            async with kernel.host.engine.connect() as conn:
                again = (await conn.execute(select(starts.c.seq).where(starts.c.task_id == task,
                    starts.c.status != 'retired'))).all()
            assert len(again) == len(used)
    run_async(scenario())


@pytest.mark.postgres
def test_a_critic_run_its_caller_gave_up_on_ends_at_once_so_the_builds_window_reads_again(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Live Stack 2, 2026-11-27 21:44 (ws_23895365f189): the case writer's critic request got 429 with a Retry-After, the
    gateway waited it inside the run, and the writer's own bound (`WRITER_TIMEOUT_S`, an `asyncio.wait_for`) cancelled the
    runner. Its worker's stop gave the lease back and left the run `running`; the scanner recovered it `interrupted`, and no
    worker ever claims a critic run, so it stayed that way until its one-hour deadline. Every self-test of the build was
    refused meanwhile: the shared window (`autopilot._spent`, `quiescent_usage`) reads a run that is not terminal as one still
    going. Now the runner ends its own run (recover, cancel, under its own key) whenever it stops without the run ending.
    Plant: drop the runner's end of its own run after the worker stops (the run stays `running`, the window reads None)."""
    import asyncio
    import functools
    from agentogami.hosts import worker as worker_module
    from agentogami.hosts.autopilot import _spent
    from agentogami.hosts.task_accounting import TERMINAL
    from agentogami.kernel.policy import scope_of
    from agentogami.testing.census.models import Error
    # the worker's 30 s drain is the host's; the critic's own worker drains briefly here (nothing else changes)
    monkeypatch.setattr(worker_module, 'Worker', functools.partial(worker_module.Worker, drain_s=0.2))
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    async def scenario():
        from agentogami.hosts.quality_critic_run import QualityCriticRunner
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _second_task(api, kernel, source)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            task_id = await _improvement_task(kernel, actor, source)
            design = critic_brief.design_of(await kernel.composer._snapshot(job.claim.request.agent_version), ())
            sent = len(source.requests)
            source._replies.append(Error(status=429, message='The model is temporarily rate-limited by its provider.',
                                         retry_after='30', code='rate_limit_error'))
            runner = QualityCriticRunner(kernel, actor=actor, task_id=task_id, judge=judge)
            with pytest.raises(asyncio.TimeoutError):   # the caller's own bound, as the case writer's
                await asyncio.wait_for(critic_brief.critique(runner, seen, design, ()), 1.0)
            assert len(source.requests) == sent + 1, 'one request, answered 429; the retry was still waiting'
            async with kernel.host.engine.connect() as conn:
                [run_id] = (await conn.execute(select(starts.c.run_id).where(starts.c.task_id == task_id,
                    starts.c.wake_key.like('input:critic:%')))).scalars().all()
                status = (await conn.execute(select(tables.runs.c.status).where(
                    tables.runs.c.run_id == run_id))).scalar_one()
            assert status == 'cancelled' and status in TERMINAL, status
            async with kernel.host.units(scope_of(actor)) as uow:
                spent = await _spent(uow, actor.client_id, actor.tenant_id, {task_id})
            assert spent is not None, "the build's window reads again: no test of it is refused as still going"
    run_async(scenario())

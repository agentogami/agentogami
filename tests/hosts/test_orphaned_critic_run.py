"""An orphaned critic run is recovered.

The improvement loop's critic runs as a run of the build's improvement task (wake key `input:critic:`). So that no worker
ever resumes one as an agent-loop run of the brain, every worker, scanner and recovery of the source host excludes it
(`quality_starter.EvaluationOwnership.clause`); only the critic runner's own `_abandoned` ended an earlier one, and only when the
critic ran again for the same task. A process that died mid-critic (a redeploy, a restart) left the run `running` with an expired
lease for good, and its task claim kept a place of the deployment's capacity (`TaskControls._occupied`: a live run). Not the spec
version: the host composes a runtime for every spec that still has live runs (P26) and quarantines one that no longer assembles,
whose expired leases it recovers spec-free.

Now the scanner's recovery paths see critic runs (`EvaluationOwnership.recovery_clause`) and apply the ordinary rule: generation
+ 1 and `interrupted` (nothing replayed), then `limit_reached` once its deadline has passed, which frees its place. Claiming and
executing still exclude them. Attacked: an evaluation attempt's run (its own target host's), a draft trial's run and another
client's run are never taken by this recovery (a trial is settled by its own sweep).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import insert, select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_starter import _fixture
from agentogami.contracts import Limits, RunScope
from agentogami.hosts.scanner import Scanner
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import run_async


def _id(prefix):
    return f'{prefix}-{uuid4().hex[:12]}'


async def _orphan(kernel, *, client_id=None, reason='input', wake='input:critic:writer:', session=None, deadline_in_s=-3600):
    """A task run left `running` by a worker that died two hours ago (lease long expired, its segment still open), with its
    admitted claim and its settled root ledger (so only the live run holds the place). Returns the run id."""
    client_id = client_id or kernel.spec_ref.client_id
    now = datetime.now(timezone.utc)
    who = {'client_id': client_id, 'tenant_id': 't1', 'subject_id': 'u1', 'kind': 'user', 'scopes': []}
    task_id, run_id = _id('task'), _id('run')
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=10_000_000)
    deadline = now + timedelta(seconds=deadline_in_s)
    scope = RunScope(allowed_tools=frozenset(), limits=limits, depth=0, deadline=deadline)
    async with kernel.host.engine.begin() as conn:
        await conn.execute(insert(tasks).values(
            client_id=client_id, tenant_id='t1', revision=0, task_id=task_id, owner_subject_id='u1', principal=who,
            members=[], objective='Improvement of the built agent', source_message={}, constraints=[], done_criteria=[],
            state='open', scope_snapshot={}, spend_limit=10_000_000, max_runs=10, auto_resume=False, resume_cap=0,
            task_session_id=_id('session'), creation_key=_id('key'), fingerprint='f'))
        await conn.execute(insert(tables.runs).values(
            client_id=client_id, tenant_id='t1', run_id=run_id, session_id=session or _id('task_session'), root_run_id=run_id,
            parent_run_id=None, status='running', limit_reason=None, spec_hash=kernel.spec_ref.spec_hash, core_release='0.1.0',
            principal=who, scope=scope.model_dump(mode='json'), deadline=deadline, policy_revision=0, input='Critique.',
            result=None, active_time_s=0.0, active_since=now - timedelta(hours=2), cancel_requested=False, generation=1,
            lease_owner='dead-worker:1', lease_expires_at=now - timedelta(hours=2), revision=0, resume_requested=False,
            policy_denials=0))
        await conn.execute(insert(tables.run_segments).values(   # the segment its dead worker opened
            client_id=client_id, tenant_id='t1', segment_id=_id('seg'), run_id=run_id, generation=1, sdk_run_id=None,
            worker='dead-worker:1', started_at=now - timedelta(hours=2)))
        await conn.execute(insert(tables.budget_scopes).values(
            client_id=client_id, tenant_id='t1', kind='root_run', key=run_id, period='run', currency='USD',
            allowance=10_000_000, settled=0, held=0, max_model_requests=40, max_tool_calls=80, model_requests=0, tool_calls=0))
        await conn.execute(insert(starts).values(
            client_id=client_id, tenant_id='t1', task_id=task_id, seq=1, wake_key=wake + uuid4().hex[:12],
            request_key=_id('request'), session_id=_id('session'), input='Critique.', principal=who, fingerprint='f',
            task_revision=0, reason=reason, status='admitted', run_id=run_id))
    return run_id


async def _status(kernel, run_id):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.runs.c.status, tables.runs.c.lease_owner, tables.runs.c.generation).where(
            tables.runs.c.run_id == run_id))).one()


async def _occupied(kernel):
    """The claims holding a place of this client's task-run capacity, by the capacity rule itself."""
    controls = kernel.runtime.default._task_starts.controls
    async with kernel.host.engine.connect() as conn:
        return {row.run_id for row in (await conn.execute(select(starts.c.run_id).where(
            starts.c.client_id == kernel.spec_ref.client_id, controls._occupied()))).all()}


@pytest.mark.postgres
def test_two_critic_runs_orphaned_by_a_redeploy_are_recovered_and_a_self_test_has_four_places_again(brain_api_db, brain_client,
                                                                                                     tmp_path):
    """Stack 2's shape: two critic runs whose worker died, past their deadlines, held two of the five places, so a self-test ran
    three wide. One scan pass recovers both (generation 2) and ends them `limit_reached`; every place is free again, so a self-test
    has its four beside the brain's own. Plant: the old ownership clause on the recovery paths (they stay `running`)."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(settings, client, products, CensusTransport('anthropic', [])) as (api, kernel):
            orphans = {await _orphan(kernel), await _orphan(kernel)}
            limit = kernel.runtime.default._task_starts.controls.config.max_task_runs_per_deployment
            assert await _occupied(kernel) == orphans and limit - len(orphans) - 1 < 4, 'three self-test places, not four'
            await Scanner(kernel.runtime).scan_once()
            for run_id in orphans:
                status, owner, generation = await _status(kernel, run_id)
                assert (status, owner, generation) == ('limit_reached', None, 2), (run_id, status, owner, generation)
            assert await _occupied(kernel) == set()
            assert limit - 1 >= 4, 'four self-test places beside the brain'
    run_async(scenario())


@pytest.mark.postgres
def test_recovery_takes_only_the_orphaned_critic_runs_never_an_attempt_a_trial_or_another_clients_run(brain_api_db, brain_client,
                                                                                                       tmp_path):
    """A critic run still inside its deadline is recovered `interrupted` at generation 2 (nothing replayed; no worker may claim
    it; the deadline sweep, or the next critic of its task, ends it). Attacks, each with a lease expired two hours ago: an
    evaluation attempt's run (its own target host recovers it) and another client's critic run are untouched, and the host's
    recovery does not list them or a draft trial's run (the trial sweep settles that one by its own ownership, RF-18b).
    Plant: recovery without the evaluation and trial exclusions, or across clients."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(settings, client, products, CensusTransport('anthropic', [])) as (api, kernel):
            fresh = await _orphan(kernel, deadline_in_s=3600)
            plain = await _orphan(kernel, wake='input:task:', deadline_in_s=3600)   # an ordinary task run: recovered before too
            attempt = await _orphan(kernel, reason='evaluation', wake='evaluation:')
            trial = await _orphan(kernel, session='trial:' + uuid4().hex)
            other = await _orphan(kernel, client_id='c-other-' + uuid4().hex[:8])
            listed = set(await kernel.runtime.expired_leases())
            assert {fresh, plain} <= listed and not listed & {attempt, trial, other}, listed
            await Scanner(kernel.runtime).scan_once()
            assert tuple(await _status(kernel, fresh)) == ('interrupted', None, 2), 'recovered, nothing replayed'
            assert tuple(await _status(kernel, plain)) == ('interrupted', None, 2), 'the same rule as any task run'
            for untouched in (attempt, other):
                assert tuple(await _status(kernel, untouched)) == ('running', 'dead-worker:1', 1), untouched
    run_async(scenario())


@pytest.mark.postgres
def test_what_runs_on_the_improvement_task_is_named_by_the_claims_the_engine_wrote(brain_api_db, brain_client, tmp_path):
    """The page's sentence follows the tag of each open claim: a round is named before the platform's own look at a self-test, that before
    the case writer; a claim with any other key is a round, and a run that ended is none. Never read from a run's text."""
    from agentogami.hosts.improvement_task import active_work
    from agentogami.kernel.policy import scope_of
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(settings, client, products, CensusTransport('anthropic', [])) as (api, kernel):
            async def named(*wakes):
                runs = [await _orphan(kernel, wake=wake) for wake in wakes]
                async with kernel.host.units(scope_of(_who(settings.client_id))) as uow:
                    ids = (await uow.session.execute(select(starts.c.task_id).where(starts.c.run_id.in_(runs)))).scalars().all()
                    return await active_work(uow, set(ids))
            writer, look, diagnosis = 'input:critic:writer:', 'input:critic:look:', 'input:critic:diagnosis:'
            assert (await named(writer))[0] == 'test_questions'
            assert (await named(look))[0] == (await named(diagnosis))[0] == (await named(writer, look))[0] == 'diagnosis'
            for wake in ('input:critic:', 'input:round:', 'initial'):
                kind, started = await named(diagnosis, writer, wake)
                assert kind == 'improvement' and started is not None, wake
            assert await named() is None
    run_async(scenario())

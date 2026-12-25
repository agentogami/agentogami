"""W1 / POST /api/workspaces/{ws_id}/quality/evaluations starts the self-test of the committed build with no brain turn.

The only start of a self-test was the brain tool `eval_run`, so the A/A driver (and the Studio's "Test first" button) had to ask the
brain, which costs a turn and may decline. The route admits the same evaluation, for the COMMITTED build, its current approved set and
its current test world, through `QualityEvaluation`'s one admission (the same pins, limits, task, cap and refusals as `eval_run`) from
a host-made governed run that sends no model request. These tests run the real kernel, app, approvals and scanner; the only fakes are
the scripted designer and the scripted target agent, whose request counts prove no model was called.
"""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_starter import _fixture
from test_rebuild_selftest import _jobs, _report
from test_selftest_evicted import _script
from agentogami.contracts import GuardViolation, PolicyApprovalSpec, PolicyControlSpec, Principal, PrincipalKind, ReviewersSpec
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

PATH = '/api/workspaces/{}/quality/evaluations'


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded mechanics (as test_selftest_evicted): 's deployment judge default is switched off here."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


async def _post(api, wid, request_id='r1', *, who='alice', path=None):
    headers = {} if who is None else _headers(who)
    return await api.post(path or PATH.format(wid), headers=headers, json={'request_id': request_id})


async def _prepare(api, kernel, wid, key):
    """The client's side of the work the route builds on: the work mode, the profile, the build card, approved."""
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200
    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
        json={'profile': 'act', 'expected_revision': 0})).status_code == 200
    run = await _turn(api, kernel, wid, key)
    [pending] = (await api.get('/api/approvals', headers=_headers())).json()
    assert (await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
        json={'decision': 'approve', 'revision': pending['revision']})).status_code == 200
    [lease] = await kernel.runtime.claim(key, 1)
    assert lease.run_id == run
    await kernel.runtime.execute(lease)


async def _published(api, kernel, wid, key, *, world=True):
    await _prepare(api, kernel, wid, key + '-build')
    for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish')[:4 if world else 2]:
        await _turn(api, kernel, wid, key + '-' + name)


async def _route_runs(kernel, known=()):
    """The host-made runs the route made (their input is the route's own), oldest first: (run_id, status, result). The database
    is the module's, so a test that follows another names the runs it found at its start (`known`) and sees only its own."""
    from agentogami.hosts.quality_route import ROUTE_INPUT
    async with kernel.host.engine.connect() as conn:
        return [tuple(row) for row in (await conn.execute(select(tables.runs.c.run_id, tables.runs.c.status, tables.runs.c.result)
            .where(tables.runs.c.input == ROUTE_INPUT).order_by(tables.runs.c.created_at))).all() if row[0] not in known]


async def _owner(kernel, settings):
    """Alice as the authority knows her (the staff principal with the evaluate and task scopes)."""
    return (await kernel._quality_evaluation.authority.current(settings.client_id, 't1', 'u1')).principal


async def _count(kernel, table, *where):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(func.count()).select_from(table).where(*where))).scalar_one()


async def _task_count(kernel):
    from agentogami.hosts.task_schema import tasks
    # review 1: the build's own improvement task is made with the build, so it is not one of the route's tasks
    return await _count(kernel, tasks, tasks.c.client_id == kernel.spec_ref.client_id,
                        tasks.c.source_message['origin'].astext.is_distinct_from('improvement'))


@pytest.mark.postgres
def test_the_route_is_the_signed_in_owners_and_names_what_is_missing_with_no_effect(brain_api_db, brain_client, tmp_path):
    """Not authorized (no token, another subject of the tenant, another tenant): refused before anything. A workspace with no
    committed build, then one with a build but no approved set or test world: each a named 409 with no job, no task and no
    model request (the only runs a refused call leaves are host-made ones that sent nothing)."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings)[:6])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            sent = len(source.requests)
            runs = await _count(kernel, tables.runs)
            for who, expected in ((None, 401), ('bob', 404), ('carol', 404)):
                response = await _post(api, wid, 'denied-' + str(who), who=who)
                assert response.status_code == expected, (who, response.status_code, response.text)
            assert await _count(kernel, tables.runs) == runs, 'a refused caller starts nothing at all'
            # the owner of a workspace who is not the client's staff with the evaluate and task scopes (bob owns his own workspace
            # here): refused by name, before the run
            mine = products.create(Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u2', kind=PrincipalKind.USER,
                scopes=frozenset({'tools.read'})))
            response = await _post(api, mine, 'not-staff', who='bob')
            assert response.status_code == 403 and 'owner of this workspace, who may evaluate' in response.json()['detail'], response.text
            assert await _count(kernel, tables.runs) == runs
            response = await _post(api, wid, 'no-build')
            assert response.status_code == 409, response.text
            assert 'requires a committed build of this workspace' in response.json()['detail'], response.text
            # the refusal is the host run's result, and the same request id answers it again without a second run
            [(refused_run, status, result)] = await _route_runs(kernel)
            assert status == 'completed' and result == 'Did not start the self-test: ' + response.json()['detail'], result
            repeat = await _post(api, wid, 'no-build')
            assert repeat.status_code == 409 and repeat.json() == response.json(), repeat.text
            assert [item[0] for item in await _route_runs(kernel)] == [refused_run], 'a repeat makes no second run'
            await _prepare(api, kernel, wid, 'route-missing')
            sent = len(source.requests)
            response = await _post(api, wid, 'no-set')
            assert response.status_code == 409 and 'no approved test set' in response.json()['detail'], response.text
            assert await _jobs(kernel, wid) == [] and await _task_count(kernel) == 0, 'a refusal writes nothing'
            assert len(source.requests) == sent, 'no model request was made'
            # the stored refusal is that request's answer for good (the build exists now), while a new id sees the new state
            assert (await _post(api, wid, 'no-build')).json() == repeat.json()
            # a set without a test world: that is named alone
            for name in ('set-draft', 'set-publish'):
                await _turn(api, kernel, wid, 'route-missing-' + name)
            response = await _post(api, wid, 'no-world')
            assert response.status_code == 409 and 'no approved test world' in response.json()['detail'], response.text
            assert 'no approved test set' not in response.json()['detail']
            assert await _jobs(kernel, wid) == [] and await _task_count(kernel) == 0
    run_async(scenario())


@pytest.mark.postgres
def test_the_route_admits_the_committed_builds_self_test_once_with_no_model_call_and_the_report_appears_like_any_other(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The cap refusal, the admission (202, the same evaluation on a repeat, no model request), the named refusals of a second
    start (already running; the key reused for another workspace is the repo's request_key_reused conflict), then the scanner
    drives it and the report reaches the report card and the designer's status line."""
    from agentogami.hosts import self_test_estimate as estimate
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    other = products.create(_who(settings.client_id))
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], Text('Looked')])
    target = CensusTransport('anthropic', [Text('Ready')] * 12)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'route')
            sent = len(source.requests)
            thread = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
            # cap: the same named refusal eval_run gives (the cheapest measured case run planted above the cap's share)
            real = estimate.CASE_RUN_COST_LIGHT
            # The default schedules three cases (the pack's attack classes withheld); the figure is planted at the whole
            # default cap, above any case run's share of it (it was USD 2.00 against USD 8.00's 1.3333)
            from agentogami.hosts.buildspec_destination import SELF_TEST_CAP_DEFAULT
            monkeypatch.setattr(estimate, 'CASE_RUN_COST_LIGHT', SELF_TEST_CAP_DEFAULT['amount'])
            refused = await _post(api, wid, 'cap')
            assert refused.status_code == 409 and 'could only end with cases that have no result' in refused.json()['detail']
            assert await _jobs(kernel, wid) == [] and await _task_count(kernel) == 0
            monkeypatch.setattr(estimate, 'CASE_RUN_COST_LIGHT', real)
            # the admission
            first = await _post(api, wid, 'start-1')
            assert first.status_code == 202, first.text
            evaluation_id = first.json()['evaluation_id']
            [job] = await _jobs(kernel, wid)
            assert job.evaluation_id == evaluation_id and job.phase == 'admitted'
            assert len(source.requests) == sent and not target.requests, 'the route sent no model request'
            # the start is no turn of the conversation: the turn before it stays the latest one, so the page never shows the host
            # run's own text (with the evaluation's id) as the Brain's words
            [*_, started] = await _route_runs(kernel)
            assert evaluation_id in started[2]
            after = (await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())).json()
            assert after['latest_run_id'] == thread['latest_run_id'] != started[0]
            assert after['messages'] == thread['messages'] and evaluation_id not in json.dumps(after)
            # idempotent on the request id; one job, and the build's two host-made tasks (the self-test's and the improvement's)
            again = await _post(api, wid, 'start-1')
            assert again.status_code == 202 and again.json() == {'evaluation_id': evaluation_id}, again.text
            assert len(await _jobs(kernel, wid)) == 1 and await _task_count(kernel) == 1   # the self-test task; the improvement task is the build's
            # another start while this one is open is refused by name; the key reused elsewhere is a conflict
            busy = await _post(api, wid, 'start-2')
            assert busy.status_code == 409, busy.text
            assert f'evaluation {evaluation_id} of this build is already running' in busy.json()['detail'], busy.text
            reused = await _post(api, other, 'start-1', path=PATH.format(other))
            assert reused.status_code == 409 and reused.json()['kind'] == 'request_key_reused', reused.text
            assert len(await _jobs(kernel, wid)) == 1
            # the scanner drives it like any other evaluation
            hook = kernel.runtime._evaluation_scan
            async with httpx.AsyncClient(transport=target) as http:
                hook.http_client = http
                await hook.scan()
                assert [item for item in await hook.idle() if item is not None] == []
                assert not hook._failures, hook._reasons
            assert len(target.requests) >= 1
            report = await _report(kernel, job)
            assert report is not None and report.phase == 'completed', report
            # the report card, and the designer's status line
            view = await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())
            assert view.status_code == 200 and view.json()['report']['evaluation_id'] == evaluation_id, view.text
            assert view.json()['report']['phase'] == 'completed'
            assert view.json()['report']['took_s'] > 0, 'a test started on the page has its time too'
            await _turn(api, kernel, wid, 'route-look')
            body = source.requests[-1].body.decode('utf-8')
            assert f'Last self-test: evaluation {evaluation_id} of build v1, completed; ' in body and ' passed, ' in body, body[-3000:]
            # a finished evaluation no longer blocks a new one, and the build's own session still takes turns after the host run
            second = await _post(api, wid, 'start-3')
            assert second.status_code == 202 and second.json()['evaluation_id'] != evaluation_id, second.text
    run_async(scenario())


@pytest.mark.postgres
def test_a_route_started_evaluation_has_the_pins_limits_and_task_of_an_eval_run_started_one(brain_api_db, brain_client,
        tmp_path):
    """Pin parity: with the limits left out (as the designer usually leaves them), the claim of a route-started evaluation holds
    the same request (target, set, test world, limits, task), approval, schedule and task revision as an eval_run-started one of
    the same build; only the way it was started (its operation, key, digest and source run) differs."""
    from test_selftest_default_limits import _eval_with
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _eval_with(products, wid, shared, settings, Text('Open')))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'parity')
            await _turn(api, kernel, wid, 'parity-eval')
            [brain] = await _jobs(kernel, wid)
            hook = kernel.runtime._evaluation_scan
            hook._reasons[brain.evaluation_id] = ('evaluation source changed', True)   # given up: it no longer blocks a second
            response = await _post(api, wid, 'parity-route')
            assert response.status_code == 202, response.text
            both = await _jobs(kernel, wid)
            [route] = [job for job in both if job.evaluation_id == response.json()['evaluation_id']]
            assert route.evaluation_id != brain.evaluation_id
            started = ('op_id', 'idempotency_key', 'digest', 'run_id')
            assert route.claim.model_copy(update={key: getattr(brain.claim, key) for key in started}) == brain.claim
            assert route.claim.generation == 1 and route.claim.run_id != brain.claim.run_id
            for key in ('op_id', 'idempotency_key', 'digest'):
                assert getattr(route.claim, key) != getattr(brain.claim, key)
            # the newest evaluation of the build is the route-started one, though it has no operation to order it by (the older
            # job here is an eval_run's, which has one): the designer's go-live and Deliver gates ask for exactly this
            from agentogami.hosts.brain_designer import latest_evaluation_id
            newest = await latest_evaluation_id(kernel.host.units, _who(settings.client_id), wid, route.claim.request.agent_version)
            assert newest == route.evaluation_id != brain.evaluation_id
            await _turn(api, kernel, wid, 'parity-look')
            body = source.requests[-1].body.decode('utf-8')
            assert f'Self-test: evaluation {route.evaluation_id} is admitted.' in body, body[-3000:]   # 's block
    run_async(scenario())


@pytest.mark.postgres
def test_the_policy_decides_the_route_start_as_it_decides_eval_run(brain_api_db, brain_client, tmp_path):
    """Design 10.3: policy may add an approval, never remove one. eval_run is refused under a policy that asks a card for it and
    under an engaged control; the route answered 202 for both (it only checked that a policy revision exists). Now the same
    decision on the same tool spec refuses it, by eval_run's own sentences, with no job, no task and no model request."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], Text('Looked')])

    async def scenario():
        from agentogami.kernel.policy.revisions import record_revision
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'policy')
            sent = len(source.requests)
            known = {item[0] for item in await _route_runs(kernel)}
            evaluation = kernel._quality_evaluation
            base = (await evaluation.snapshot(kernel.spec_ref)).policy
            principal = _who(settings.client_id)

            async def revise(**changes):
                async with kernel.host.units(scope_of(principal)) as uow:
                    await record_revision(uow, principal.client_id, base.model_copy(update=changes), author='offline-policy-owner',
                        effective_at=evaluation.clock())
            await revise(approvals={**base.approvals, 'eval_run': PolicyApprovalSpec(reviewers=ReviewersSpec(role='reviewer'))})
            asked = await _post(api, wid, 'policy-asks')
            assert asked.status_code == 409 and 'this policy asks a card for it' in asked.json()['detail'], asked.text
            await revise(controls=(PolicyControlSpec(mode='emergency_stop', tool='eval_run'),))
            paused = await _post(api, wid, 'policy-paused')
            assert paused.status_code == 409 and paused.json()['detail'] == 'evaluation policy refused', paused.text
            await revise(controls=(PolicyControlSpec(mode='emergency_stop'),))
            stopped = await _post(api, wid, 'policy-stopped')
            assert stopped.status_code == 403 and stopped.json()['detail'] == 'run starts are paused by policy', stopped.text
            assert await _jobs(kernel, wid) == [] and await _task_count(kernel) == 0, 'a refused start writes nothing'
            assert len(source.requests) == sent, 'no model request was made'
            results = [result for _, _, result in await _route_runs(kernel, known)]
            assert results == ['Did not start the self-test: ' + asked.json()['detail'],
                               'Did not start the self-test: evaluation policy refused'], results
    run_async(scenario())


@pytest.mark.postgres
def test_the_starter_refuses_a_route_job_whose_source_run_or_claim_is_not_the_routes_own(brain_api_db, brain_client, tmp_path,
        monkeypatch):
    """The route has no eval_run operation to prove: the starter proves the SOURCE RUN (require_route_source) and the claim's own
    identifiers. Each element of that proof is broken in turn: the result text, the input, the session, the owner, the mode,
    the parent, the kind of principal, the origin of the start (`unclassified`), the digest, the key and the operation id. Each
    is refused, nothing is claimed and no model request is made; a planted no-op in place of the proof passes the other tests."""
    from agentogami.capabilities.quality.tables import evaluation_attempts
    from agentogami.hosts.quality_route import ROUTE_INPUT, require_route_source, route_result
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from agentogami.kernel.runtime import workspace_reads
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], Text('Looked')])
    model = CensusTransport('anthropic', [])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'attack')
            assert (await _post(api, wid, 'attack-1')).status_code == 202
            [job] = await _jobs(kernel, wid)
            run_id = job.claim.run_id
            owner = _who(settings.client_id)
            events = tables.outbox_events

            async def starter_opens(candidate=job):
                async with httpx.AsyncClient(transport=model) as http:
                    async with QualityCaseStarter(kernel, candidate, products=products).open(http_client=http):
                        pass

            async def nothing_claimed():
                assert not model.requests, 'no model request was made'
                assert await _count(kernel, evaluation_attempts, evaluation_attempts.c.evaluation_id == job.evaluation_id) == 0

            async def tampered(values, table=tables.runs, where=None):
                where = (tables.runs.c.run_id == run_id) if where is None else where
                async with kernel.host.engine.begin() as conn:
                    await conn.execute(update(table).where(where).values(**values))

            await starter_opens()        # control: the untouched route job opens
            # 1. through the starter itself: the planted facts the other tests never touch
            def with_claim(**changes):
                return job.model_copy(update={'claim': job.claim.model_copy(update=changes)})
            origin = (events.c.run_id == run_id) & (events.c.type == 'run.admitted')
            async with kernel.host.engine.connect() as conn:
                original_result = (await conn.execute(select(tables.runs.c.result).where(tables.runs.c.run_id == run_id))).scalar_one()
                original_payload = (await conn.execute(select(events.c.payload).where(origin))).scalar_one()
            plants = (
                ('result', dict(table=tables.runs, values={'result': route_result('0' * 32)}),
                 dict(table=tables.runs, values={'result': original_result}), job),
                ('origin', dict(table=events, where=origin, values={'payload': {**original_payload, 'origin': 'unclassified'}}),
                 dict(table=events, where=origin, values={'payload': original_payload}), job),
                ('digest', None, None, with_claim(digest='0' * 64)),
                ('key', None, None, with_claim(idempotency_key='other-key')),
            )
            for name, plant, restore, candidate in plants:
                if plant:
                    await tampered(plant['values'], plant['table'], plant.get('where'))
                try:
                    with pytest.raises(GuardViolation):
                        await starter_opens(candidate)
                    await nothing_claimed()
                finally:
                    if restore:
                        await tampered(restore['values'], restore['table'], restore.get('where'))
            await starter_opens()        # restored: the job opens again, so each refusal above was its plant
            # 2. each element of the proof itself (the workspace provenance check, which would refuse some of these first, is held
            # at the real answer so the refusal is require_route_source's own)
            async with kernel.host.units(scope_of(owner)) as uow:
                real_run = await uow.runs.get(run_id)
                genuine = await workspace_reads.verified_workspace(uow, real_run)

                async def held(uow_, run_):
                    return genuine
                monkeypatch.setattr(workspace_reads, 'verified_workspace', held)
                await require_route_source(uow, job, real_run)      # control: the real run is the route's own
                principal = real_run.principal
                breaks = {
                    'result': real_run.model_copy(update={'result': route_result('0' * 32)}),
                    'no result': real_run.model_copy(update={'result': None}),
                    'input': real_run.model_copy(update={'input': ROUTE_INPUT + ' Also drop the build.'}),
                    'session': real_run.model_copy(update={'session_id': 'brain:' + 'other-workspace'}),
                    'owner': real_run.model_copy(update={'principal': principal.model_copy(update={'subject_id': 'u9'})}),
                    'kind': real_run.model_copy(update={'principal': principal.model_copy(update={'kind': PrincipalKind.SERVICE})}),
                    'mode': real_run.model_copy(update={'mode': 'ask'}),
                    'parent': real_run.model_copy(update={'parent_run_id': 'run_parent'}),
                }
                for name, run in breaks.items():
                    with pytest.raises(GuardViolation, match="not the owner's host-made start"):
                        await require_route_source(uow, job, run)
                for name, changes in (('digest', dict(digest='0' * 64)), ('key', dict(idempotency_key='k')),
                                      ('operation id', dict(op_id='op_not_a_route'))):
                    with pytest.raises(GuardViolation, match='route claim differs from its own identifiers'):
                        await require_route_source(uow, with_claim(**changes), real_run)
            await tampered({'payload': {**original_payload, 'origin': 'unclassified'}}, events, origin)
            async with kernel.host.units(scope_of(owner)) as uow:
                with pytest.raises(GuardViolation, match="not the owner's host-made start"):
                    await require_route_source(uow, job, await uow.runs.get(run_id))
            await tampered({'payload': original_payload}, events, origin)
    run_async(scenario())


@pytest.mark.postgres
def test_a_repeat_while_the_first_is_admitting_a_busy_session_and_a_build_changed_before_commit_are_named_refusals(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """A repeat of a request still being admitted is a 409 that says so, and the first goes on to its 202 (the repeat after it is
    the same evaluation). The brain's own turn in progress is the runtime's 409 session_busy at the route, starting nothing. A
    build approval that changed between the admission and its commit refuses by name, writes no job and no task, and is recorded
    as the host run's result."""
    from agentogami.hosts.quality_evaluation import _BoundEvaluation
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], Text('Looked')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'busy')
            # a turn of the brain in progress (admitted, nobody has claimed it)
            turn = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': 'Look', 'request_key': 'busy-turn'})
            assert turn.status_code == 202, turn.text
            runs = await _route_runs(kernel)
            busy = await _post(api, wid, 'busy-1')
            assert busy.status_code == 409 and busy.json()['kind'] == 'session_busy', busy.text
            assert await _route_runs(kernel) == runs and await _jobs(kernel, wid) == [], 'a busy session starts nothing'
            assert (await api.post(f"/api/runs/{turn.json()['run_id']}/cancel", headers=_headers())).status_code < 300
            # the build approval changes between the admission and its commit (the before-commit fence)
            real = _BoundEvaluation.build_approval

            async def changed(self, uow, principal, workspace_id, *, with_manifest=False):
                found = await real(self, uow, principal, workspace_id, with_manifest=with_manifest)
                return found if with_manifest else SimpleNamespace(approval_id='another-build-approval')
            monkeypatch.setattr(_BoundEvaluation, 'build_approval', changed)
            fenced = await _post(api, wid, 'fence-1')
            monkeypatch.setattr(_BoundEvaluation, 'build_approval', real)
            assert fenced.status_code == 409 and 'build approval changed before commit' in fenced.json()['detail'], fenced.text
            assert await _jobs(kernel, wid) == [] and await _task_count(kernel) == 0, 'the admission rolled back whole'
            assert (await _route_runs(kernel))[-1][1:] == ('completed', 'Did not start the self-test: ' + fenced.json()['detail'])
            # the route's key already used by an ORDINARY start of the same owner and text: the route names it, it leases nothing and
            # the ordinary run stays admitted for a worker (a held start leases only a run its own unit admitted)
            from agentogami.hosts.quality_route import KEY_PREFIX, ROUTE_INPUT
            ordinary = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': ROUTE_INPUT, 'request_key': KEY_PREFIX + 'collide-1'})
            assert ordinary.status_code == 202, ordinary.text
            collided = await _post(api, wid, 'collide-1')
            assert collided.status_code == 409 and 'belongs to another start' in collided.json()['detail'], collided.text
            async with kernel.host.engine.connect() as conn:
                held = (await conn.execute(select(tables.runs.c.status, tables.runs.c.lease_owner)
                    .where(tables.runs.c.run_id == ordinary.json()['run_id']))).one()
            assert tuple(held) == ('admitted', None), held
            assert (await api.post(f"/api/runs/{ordinary.json()['run_id']}/cancel", headers=_headers())).status_code < 300
            # a repeat while the first request is still being admitted
            gate, entered = asyncio.Event(), asyncio.Event()
            admit = _BoundEvaluation.admit_route

            async def slow(self, deps, workspace_id):
                entered.set()
                await gate.wait()
                return await admit(self, deps, workspace_id)
            monkeypatch.setattr(_BoundEvaluation, 'admit_route', slow)
            first = asyncio.create_task(_post(api, wid, 'slow-1'))
            await asyncio.wait_for(entered.wait(), 30)
            again = await _post(api, wid, 'slow-1')
            assert again.status_code == 409 and 'still being admitted' in again.json()['detail'], again.text
            # the attack: a second press (another button, another tab) while the first is on its way starts and queues nothing
            pressed = await asyncio.gather(*(_post(api, wid, f'slow-other-{n}') for n in range(2)))
            assert [answer.status_code for answer in pressed] == [409, 409], [answer.text for answer in pressed]
            gate.set()
            done = await first
            assert done.status_code == 202, done.text
            third = await _post(api, wid, 'slow-1')
            assert third.status_code == 202 and third.json() == done.json(), third.text
            late = await _post(api, wid, 'slow-late')
            assert late.status_code == 409 and 'is already running' in late.json()['detail'], late.text
            assert len(await _jobs(kernel, wid)) == 1
    run_async(scenario())


@pytest.mark.postgres
def test_a_cancelled_request_cannot_orphan_the_held_run_and_a_crash_leaves_no_run_to_resume(brain_api_db, brain_client, tmp_path,
        monkeypatch):
    """The held run is started inside the task the request only awaits, so a request cancelled right after the run was admitted
    still admits the evaluation (it was left leased with no one to drive it). A lease lost mid-drive is answered by name, not
    raised into the handler. A crash after the admission commit (the run's end never written) leaves a run recovery ends
    `cancelled` (never `interrupted`: the owner's explicit resume would hand it to the brain's agent loop on its synthetic
    input), which frees the brain's session."""
    from agentogami.contracts import Conflict, ConflictKind, StaleGeneration
    from agentogami.hosts import quality_route
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], Text('Looked'), Text('Looked again')])

    async def expire_and_recover(kernel, run_id):
        async with kernel.host.engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(
                lease_expires_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 1)))
        return await kernel.runtime.recover(run_id)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'crash')
            sent = len(source.requests)
            known = {item[0] for item in await _route_runs(kernel)}
            alice = await _owner(kernel, settings)
            # 1. the lease is lost while the body is being driven (the keeper cancels the drive): a named answer
            real_body = kernel.runtime.run_body

            async def lease_lost(lease, body):
                asyncio.current_task().cancel()
                await asyncio.sleep(0)
            monkeypatch.setattr(kernel.runtime, 'run_body', lease_lost)
            lost = await _post(api, wid, 'lost-1')
            monkeypatch.setattr(kernel.runtime, 'run_body', real_body)
            assert lost.status_code == 409 and 'could not be started' in lost.json()['detail'], lost.text
            [(lost_run, status, _)] = await _route_runs(kernel, known)
            assert status == 'running'
            assert await expire_and_recover(kernel, lost_run) is quality_route.RunStatus.CANCELLED
            with pytest.raises(Conflict) as resume:
                await kernel.runtime.resume(lost_run, alice)
            assert resume.value.kind is ConflictKind.NOT_RESUMABLE
            assert (await _post(api, wid, 'lost-1')).status_code == 409, 'the same id is not driven again'
            assert await _jobs(kernel, wid) == [], 'nothing was admitted'
            # 2. the request is cancelled right after the run was admitted and leased; the run's end is lost (a crash after commit)
            real_start, real_end = kernel.runtime._start_authenticated, kernel.runtime.default._end
            started = asyncio.Event()

            async def start(*args, **kwargs):
                out = await real_start(*args, **kwargs)
                started.set()
                await asyncio.sleep(0.2)               # the caller is cancelled meanwhile
                return out

            async def dying_end(step, *args, **kwargs):
                if step.lease.worker_id == quality_route.ROUTE_WORKER:
                    raise StaleGeneration('the process died before the run ended')
                return await real_end(step, *args, **kwargs)
            monkeypatch.setattr(kernel.runtime, '_start_authenticated', start)
            monkeypatch.setattr(kernel.runtime.default, '_end', dying_end)
            caller = asyncio.create_task(quality_route.start_evaluation(kernel, alice, wid, 'orphan-1'))
            await asyncio.wait_for(started.wait(), 30)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            await asyncio.gather(*quality_route._TASKS, return_exceptions=True)      # the request only awaited it
            monkeypatch.setattr(kernel.runtime, '_start_authenticated', real_start)
            monkeypatch.setattr(kernel.runtime.default, '_end', real_end)
            [job] = await _jobs(kernel, wid)
            assert job.phase == 'admitted', 'the evaluation was admitted although the request was cancelled'
            orphan = (await _route_runs(kernel, known))[-1]
            assert orphan[1] == 'running' and orphan[0] == job.claim.run_id, 'the run never ended: the crash'
            assert await expire_and_recover(kernel, orphan[0]) is quality_route.RunStatus.CANCELLED
            with pytest.raises(Conflict) as again:
                await kernel.runtime.resume(orphan[0], alice)
            assert again.value.kind is ConflictKind.NOT_RESUMABLE
            assert len(source.requests) == sent, 'no model request: nothing ever drove either run as an agent'
            # the brain's session is free again: a turn of its own is admitted
            turn = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': 'Look', 'request_key': 'after-crash'})
            assert turn.status_code == 202, turn.text
    run_async(scenario())

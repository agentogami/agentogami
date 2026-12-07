"""The weekly check is switched on once by the client and started by the platform every seven days.

Before the check was unreachable: it waited for an 04.80 schedule the brain deployment (no `trg`) could never create or fire,
and a trigger run had no workspace authority anyway. Now the client's switch on the Quality tab (`PUT .../quality/weekly`, the
only writer of the `quality_weekly_approval` ledger event) turns it on with a weekly cap, and the quality scanner starts each due
week once as a host-made run whose body admits the committed build's self-test under the weekly cap (the new source `weekly` in
the starter); the drive's end records the weekly check and any new failure's Inbox alert.

These tests drive that path end to end on the real brain deployment and the test database, with the scripted model, and the
attacks: nothing runs while it is off or not yet due, a week starts once, an approval that is not the owner's or an owner who
may no longer evaluate is refused and recorded, a cap that cannot hold the set is refused and recorded, a self-test already
running is refused and recorded, and a weekly start approves nothing, publishes nothing and changes nothing.
No live model: the provider is the scripted CensusTransport.
"""
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_evaluation_route import _post
from test_quality_unchanged_retest import _finish, _no_deployment_judge, _setup, _state  # noqa: F401  (autouse)
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.capabilities.quality.tables import evaluation_jobs, versions
from agentogami.hosts import quality_weekly, quality_weekly_start as weekly
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

PATH = '/api/workspaces/{}/quality/weekly'


async def _switch(api, wid, request_id, *, on=True, cap=None, currency='USD', who='alice'):
    """The client's press: `on` sends the cap and currency the button showed (review 1: bound to what was shown)."""
    body = {'request_id': request_id, 'on': on, **({} if cap is None else {'cap': cap, 'currency': currency})}
    return await api.put(PATH.format(wid), headers=_headers(who), json=body)


async def _weekly_jobs(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(evaluation_jobs.c.evaluation_id, evaluation_jobs.c.op_id, evaluation_jobs.c.claim)
            .where(evaluation_jobs.c.workspace_id == wid))).all()
    return [row for row in rows if row.op_id.startswith('weekly:')]


async def _untouched(kernel, wid):
    """What a weekly start must never change: the approvals and their states, the published set and world versions, the
    committed build, and the operations (a weekly run dispatches no tool)."""
    async with kernel.host.engine.connect() as conn:
        approvals = (await conn.execute(select(tables.approvals.c.approval_id, tables.approvals.c.status)
            .order_by(tables.approvals.c.approval_id))).all()
        published = (await conn.execute(select(func.count()).select_from(versions).where(
            versions.c.workspace_id == wid))).scalar_one()
        ops = (await conn.execute(select(func.count()).select_from(tables.operations))).scalar_one()
    return {'approvals': [tuple(row) for row in approvals], 'published': published, 'operations': ops,
            'build': kernel._products.store().status(wid)['spec_ref']}


@pytest.mark.postgres
def test_the_weekly_check_runs_once_a_week_after_the_clients_switch_and_never_without_it(brain_api_db, brain_client, tmp_path,
                                                                                      monkeypatch):
    from agentogami.hosts.brain_improvement import ImprovementHost
    from agentogami.hosts.scanner import Scanner
    settings, client, products, wid, shared = _setup(brain_api_db, brain_client, tmp_path)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), *[Text('Weekly')] * 4])
    target = CensusTransport('anthropic', [Text('Ready')] * 90)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            # a workspace with a committed build, an approved set and test world, and a finished self-test of them
            await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            store = products.store()
            host = ImprovementHost(kernel, products, kernel.composer._authority)
            person = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            week = kernel.clock() + timedelta(days=7, hours=1)

            # off by default: a week later nothing starts and nothing is recorded; the brain's weekly tool is refused
            shown = await api.get(PATH.format(wid), headers=_headers())
            assert shown.status_code == 200 and shown.json()['on'] is False, shown.text
            assert not await host.weekly_scheduled(person, wid)
            assert await weekly.start_due(kernel, products, now=week) == {}
            assert await _weekly_jobs(kernel, wid) == [] and weekly.starts_of(store, wid) == []

            # the switch: only the signed-in owner; a cap above the build card's is refused; on, with the card's cap by default
            assert (await _switch(api, wid, 'w-bob', who='bob')).status_code == 404
            card = (await api.get(PATH.format(wid), headers=_headers())).json()['card_cap']
            assert card is not None and card['amount'] > 0
            above = await _switch(api, wid, 'w-above', cap=card['amount'] + 1)
            assert above.status_code == 409 and "not one the build card's self-test cap allows" in above.json()['detail'], above.text
            switched = await _switch(api, wid, 'w-on', cap=card['amount'], currency=card['currency'])
            assert switched.status_code == 200 and switched.json()['cap'] == card, switched.text
            assert await host.weekly_scheduled(person, wid)

            # not a whole week yet: nothing starts
            assert await weekly.start_due(kernel, products, now=kernel.clock() + timedelta(days=6)) == {}

            # a self-test the client started is still running: that week is refused, in words, and starts nothing
            busy = await _post(api, wid, 'tab-busy')
            assert busy.status_code == 202, busy.text
            refused = await weekly.start_due(kernel, products, now=week)
            assert refused[wid]['code'] == 'already_running' and 'already running' in refused[wid]['refused'], refused
            assert await _weekly_jobs(kernel, wid) == []
            assert await weekly.start_due(kernel, products, now=week) == {}, 'a week is decided once'
            await _finish(kernel, target)

            # the next week: the weekly self-test starts, under its own task capped at the weekly cap, with no model request
            before, sent = await _untouched(kernel, wid), len(source.requests)
            started = await weekly.start_due(kernel, products, now=week + timedelta(days=7))
            [job] = await _weekly_jobs(kernel, wid)
            assert started == {wid: {'slot': started[wid]['slot'], 'at': started[wid]['at'], 'evaluation_id': job.evaluation_id}}
            async with kernel.host.engine.connect() as conn:
                task = (await conn.execute(select(tasks).where(tasks.c.task_id == job.claim['request']['task']))).mappings().one()
            assert task['spend_limit'] == card['amount'] and task['source_message']['weekly'] == started[wid]['slot']
            assert job.claim['request']['total_limits']['spend'] <= card['amount']
            assert len(source.requests) == sent, 'no brain turn: the weekly start makes no model request'
            assert await weekly.start_due(kernel, products, now=week + timedelta(days=7, hours=5)) == {}, 'once a week'
            # the drive runs it to its report; its end records the weekly check (and an alert only for a new failure)
            await _finish(kernel, target)
            [check] = [item for item in quality_weekly._events(store, wid, quality_weekly.CHECK_EVENT, quality_weekly.WeeklyCheck)
                       if item.evaluation_id == job.evaluation_id]
            alerts = [item for item in quality_weekly.alerts_of(store, wid) if item.evaluation_id == job.evaluation_id]
            assert bool(alerts) == bool(check.failing), (check, alerts)
            assert await _untouched(kernel, wid) == before, 'nothing approved, published, built or dispatched'
            async with kernel.host.engine.connect() as conn:
                state = (await conn.execute(select(tasks.c.state).where(tasks.c.task_id == task['task_id']))).scalar_one()
            assert state in ('done', 'partial'), 'the weekly task ends with its one evaluation (it never holds a task place)'

            # the scanner's pass calls the hook's weekly step, and the hook starts a due week; a switched-off check starts nothing
            from agentogami.hosts.quality_scan import QualityEvaluationScan
            called = []

            async def recorded(self):
                called.append(self)
                return {}
            with monkeypatch.context() as patch:
                patch.setattr(QualityEvaluationScan, 'weekly_checks', recorded)
                await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()
            assert called == [kernel.runtime._evaluation_scan]
            monkeypatch.setattr(weekly, 'WEEK_S', 0.001)
            assert (await _switch(api, wid, 'w-on-fast', cap=card['amount'], currency=card['currency'])).status_code == 200
            assert wid in await kernel.runtime._evaluation_scan.weekly_checks()
            assert len(await _weekly_jobs(kernel, wid)) == 2, weekly.starts_of(store, wid)
            assert await kernel.runtime._evaluation_scan.weekly_checks() == {}, 'the step looks again only after CHECK_EVERY_S'
            await _finish(kernel, target)
            assert (await _switch(api, wid, 'w-off', on=False)).status_code == 200
            assert not await host.weekly_scheduled(person, wid)
            assert await weekly.start_due(kernel, products, now=kernel.clock() + timedelta(days=30)) == {}
            assert len(await _weekly_jobs(kernel, wid)) == 2
    run_async(scenario())


@pytest.mark.postgres
def test_a_weekly_start_is_refused_and_recorded_for_another_approver_a_lost_owner_and_a_cap_too_small(brain_api_db,
                                                                                                    brain_client, tmp_path):
    settings, client, products, wid, shared = _setup(brain_api_db, brain_client, tmp_path)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), *[Text('Weekly')] * 4])
    target = CensusTransport('anthropic', [Text('Ready')] * 30)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            store = products.store()
            week = kernel.clock() + timedelta(days=7, hours=1)
            before = await _untouched(kernel, wid)

            # an approval event that names someone else than the owner (written past the route): refused, recorded, nothing runs
            forged = {'request_id': 'forged', 'on': True, 'cap': {'amount': 10_000_000, 'currency': 'USD'}, 'by': 'u2',
                      'at': kernel.clock().isoformat(), 'approval_sha256': weekly.approval_sha256(True,
                          {'amount': 10_000_000, 'currency': 'USD'})}
            weekly.record_approval(store, wid, forged)
            refused = await weekly.start_due(kernel, products, now=week)
            assert refused[wid]['code'] == 'owner_gone', refused
            # a malformed newest approval (its hash is not what it says) is never trusted: off (review 1: never the older one)
            weekly.record_approval(store, wid, {**forged, 'request_id': 'bad-hash', 'by': 'u1', 'approval_sha256': '0' * 64})
            assert weekly.approval_of(store, wid) is None

            # the owner's own switch, then the owner may no longer evaluate: refused, recorded
            card = (await api.get(PATH.format(wid), headers=_headers())).json()['card_cap']
            assert (await _switch(api, wid, 'w-on', cap=card['amount'], currency=card['currency'])).status_code == 200
            authority = kernel.composer._authority
            real = authority.current

            async def gone(*args, **kwargs):
                return None
            authority.current = gone
            try:
                refused = await weekly.start_due(kernel, products, now=week)
            finally:
                authority.current = real
            assert refused[wid]['code'] == 'owner_gone', refused

            # a weekly cap that cannot give each case one full run: refused by the shared admission, recorded, no job
            assert (await _switch(api, wid, 'w-tiny', cap=1)).status_code == 200
            refused = await weekly.start_due(kernel, products, now=week)
            assert refused[wid]['code'] == 'cap_too_small', refused
            assert await _weekly_jobs(kernel, wid) == []
            assert [item.get('code') for item in weekly.starts_of(store, wid)] == ['owner_gone', 'owner_gone', 'cap_too_small']
            assert await _untouched(kernel, wid) == before
            # the refused week's host run says so in its result, and starts no worker's agent loop
            async with kernel.host.engine.connect() as conn:
                results = (await conn.execute(select(tables.runs.c.status, tables.runs.c.result).where(
                    tables.runs.c.input == weekly.WEEKLY_INPUT, tables.runs.c.session_id == 'brain:' + wid))).all()
            assert [(status, result.startswith(weekly.REFUSED)) for status, result in results] == [('completed', True)], results
    run_async(scenario())


async def _claims_of(kernel, task_id):
    """The improvement task's claims (each critic run is one: its rounds) and what they hold."""
    from agentogami.hosts.task_start_schema import starts
    async with kernel.host.engine.connect() as conn:
        return [tuple(row) for row in (await conn.execute(select(starts.c.wake_key, starts.c.status, starts.c.run_id).where(
            starts.c.task_id == task_id).order_by(starts.c.wake_key))).all()]


@pytest.mark.postgres
def test_d644_review_the_weekly_path_keeps_to_its_cap_its_shown_cap_its_owner_and_its_weeks(brain_api_db, brain_client, tmp_path,
                                                                                         monkeypatch):
    """review 1: (1) a weekly check with a new failure leaves the build's improvement task (its rounds, its spend) untouched:
    the alert names the failed cases with no findings; (2) the cap recorded is the cap the button showed, never a larger card's;
    (4) an owner without the evaluate right cannot switch it, on or off; (5) a replayed request id answers the current state, a
    start the billing gate refuses is recorded once, and a clock step back does not reopen an earlier week."""
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts.brain_improvement import ImprovementHost
    from agentogami.kernel.budget.hooks import StartRefused
    settings, client, products, wid, shared = _setup(brain_api_db, brain_client, tmp_path)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), *[Text('Weekly')] * 8])
    target = CensusTransport('anthropic', [Text('Ready')] * 30)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            store = products.store()
            person = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            improvement = await ImprovementHost(kernel, products, kernel.composer._authority).improvement_task(person, wid)
            assert improvement is not None

            # (4) an owner of their own workspace without the evaluate right: refused on and off, nothing recorded
            mine = products.create(Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u2',
                                             kind=PrincipalKind.USER, scopes=frozenset({'tools.read'})))
            for on in (False, True):
                response = await _switch(api, mine, f'bob-{on}', on=on, who='bob')
                assert response.status_code == 403, response.text
            assert weekly.approval_of(store, mine) is None

            # (2) on must carry the cap and currency the button showed; what is recorded is exactly that, or it is refused
            card = (await api.get(PATH.format(wid), headers=_headers())).json()['card_cap']
            unshown = await api.put(PATH.format(wid), headers=_headers(), json={'request_id': 'w-unshown', 'on': True})
            assert unshown.status_code in (409, 422), unshown.text
            shown = {'amount': card['amount'] - 1, 'currency': card['currency']}   # the button showed less than the card holds now
            switched = await _switch(api, wid, 'w-shown', cap=shown['amount'], currency=shown['currency'])
            assert switched.status_code == 200 and switched.json()['cap'] == shown, switched.text
            assert weekly.approval_of(store, wid)['cap'] == shown
            assert weekly.approval_of(store, wid)['approval_sha256'] == weekly.approval_sha256(True, shown)
            for request_id, amount, currency in (('w-more', card['amount'] + 1, card['currency']),
                                                 ('w-eur', card['amount'], 'EUR')):
                refused = await _switch(api, wid, request_id, cap=amount, currency=currency)
                assert refused.status_code == 409, refused.text
            assert weekly.approval_of(store, wid)['request_id'] == 'w-shown'

            # (5) a replay of an older request id answers what is on now, never its own stale state
            assert (await _switch(api, wid, 'w-off', on=False)).json()['on'] is False
            assert (await _switch(api, wid, 'w-on', cap=card['amount'], currency=card['currency'])).json()['on'] is True
            replay = await _switch(api, wid, 'w-off', on=False)
            assert replay.status_code == 200 and replay.json()['on'] is True, replay.text

            # (1) the weekly self-test fails a case that passed before: the alert names it, with no findings, and the build's
            # improvement task has no new claim (no round used, nothing spent from the card's cap)
            claims = await _claims_of(kernel, improvement)
            asked = []
            real_critique = ImprovementHost.critique

            async def critique(self, *args, **kwargs):   # a spy that calls through: the fixture's set has no judge, so a critic
                asked.append(args)                       # run is refused before its claim, and the claims alone prove nothing
                return await real_critique(self, *args, **kwargs)
            monkeypatch.setattr(ImprovementHost, 'critique', critique)
            week = kernel.clock() + timedelta(days=7, hours=1)
            started = await weekly.start_due(kernel, products, now=week)
            assert 'evaluation_id' in started[wid], started
            await _finish(kernel, CensusTransport('anthropic', [Text('Something else entirely')] * 30))
            [check] = [item for item in quality_weekly._events(store, wid, quality_weekly.CHECK_EVENT, quality_weekly.WeeklyCheck)
                       if item.evaluation_id == started[wid]['evaluation_id']]
            assert check.failing, 'the plant: a case that passed fails this week'
            [alert] = [item for item in quality_weekly.alerts_of(store, wid) if item.evaluation_id == check.evaluation_id]
            assert alert.findings == {'findings': []}
            assert await _claims_of(kernel, improvement) == claims, 'the weekly check used none of the improvement task'
            assert asked == [], 'no critic is asked on the weekly path'

            # (5) a clock step back into an earlier week of the same switch starts nothing
            later = await weekly.start_due(kernel, products, now=week + timedelta(days=14))
            assert wid in later, later
            await _finish(kernel, target)
            assert await weekly.start_due(kernel, products, now=week + timedelta(days=7)) == {}, 'week 2 after week 3'

            # (5) the billing gate refuses the run before it exists: that week is recorded once, in words, and not retried
            assert (await _switch(api, wid, 'w-on-billing', cap=card['amount'], currency=card['currency'])).status_code == 200

            async def refused_start(*args, **kwargs):
                raise StartRefused('no_credits', 'This account has no credits left.')
            monkeypatch.setattr(kernel.runtime, '_start_with_origin', refused_start)
            billing = await weekly.start_due(kernel, products, now=kernel.clock() + timedelta(days=7, hours=1))
            assert billing[wid]['code'] == 'start_refused' and 'no credits' in billing[wid]['refused'], billing
            assert await weekly.start_due(kernel, products, now=kernel.clock() + timedelta(days=7, hours=2)) == {}
    run_async(scenario())


@pytest.mark.postgres
def test_the_starter_refuses_a_weekly_job_whose_source_run_task_or_claim_is_not_the_weekly_starts_own(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The route's tamper test, ported to the weekly source: each element `require_weekly_source` and the weekly task check prove
    is broken in turn, through the starter itself: the run's result, its admission's origin (`authenticated_human`, a person's
    click) and worker, the weekly task's slot, run and build approval, the claim's digest and key. Each is refused and nothing
    is claimed; removing the proof from the starter fails here. Then the proof's own checks of the run (input, session, owner,
    mode), each refused."""
    import httpx
    from sqlalchemy import update
    from agentogami.capabilities.quality.tables import evaluation_attempts
    from agentogami.contracts import GuardViolation, PrincipalKind
    from agentogami.hosts.quality_route import ROUTE_INPUT
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.runtime import workspace_reads
    from test_rebuild_selftest import _jobs
    settings, client, products, wid, shared = _setup(brain_api_db, brain_client, tmp_path)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings), *[Text('Weekly')] * 4])
    target = CensusTransport('anthropic', [Text('Ready')] * 30)
    model = CensusTransport('anthropic', [])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built_and_admitted(api, kernel, wid)
            await _finish(kernel, target)
            card = (await api.get(PATH.format(wid), headers=_headers())).json()['card_cap']
            assert (await _switch(api, wid, 'w-on', cap=card['amount'], currency=card['currency'])).status_code == 200
            started = await weekly.start_due(kernel, products, now=kernel.clock() + timedelta(days=7, hours=1))
            [job] = [item for item in await _jobs(kernel, wid) if item.evaluation_id == started[wid]['evaluation_id']]
            run_id, events = job.claim.run_id, tables.outbox_events
            admitted = (events.c.run_id == run_id) & (events.c.type == 'run.admitted')
            task_row = tasks.c.task_id == job.claim.request.task

            async def starter_opens(candidate=job):
                async with httpx.AsyncClient(transport=model) as http:
                    async with QualityCaseStarter(kernel, candidate, products=products).open(http_client=http):
                        pass

            async def read(table, column, where):
                async with kernel.host.engine.connect() as conn:
                    return (await conn.execute(select(column).where(where))).scalar_one()

            async def tampered(table, where, values):
                async with kernel.host.engine.begin() as conn:
                    await conn.execute(update(table).where(where).values(**values))

            def with_claim(**changes):
                return job.model_copy(update={'claim': job.claim.model_copy(update=changes)})

            await starter_opens()        # control: the untouched weekly job opens
            result = await read(tables.runs, tables.runs.c.result, tables.runs.c.run_id == run_id)
            payload = await read(events, events.c.payload, admitted)
            task_source = await read(tasks, tasks.c.source_message, task_row)
            plants = (
                (tables.runs, tables.runs.c.run_id == run_id, {'result': weekly.weekly_result('0' * 32)}, {'result': result}),
                (events, admitted, {'payload': {**payload, 'origin': 'authenticated_human'}}, {'payload': payload}),
                (events, admitted, {'payload': {**payload, 'host_body': 'quality-evaluation-route'}}, {'payload': payload}),
                (tasks, task_row, {'source_message': {**task_source, 'weekly': task_source['weekly'] + '0'}},
                 {'source_message': task_source}),
                (tasks, task_row, {'source_message': {**task_source, 'run_id': 'run_other'}}, {'source_message': task_source}),
                (tasks, task_row, {'source_message': {**task_source, 'approval_id': 'appr_other'}}, {'source_message': task_source}),
            )
            for table, where, plant, restore in plants:
                await tampered(table, where, plant)
                try:
                    with pytest.raises(GuardViolation):
                        await starter_opens()
                finally:
                    await tampered(table, where, restore)
            for changes in (dict(digest='0' * 64), dict(idempotency_key='other-key')):
                with pytest.raises(GuardViolation):
                    await starter_opens(with_claim(**changes))
            assert not model.requests, 'no model request was made'
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(func.count()).select_from(evaluation_attempts).where(
                    evaluation_attempts.c.evaluation_id == job.evaluation_id))).scalar_one() == 0, 'nothing claimed'
            await starter_opens()        # restored: each refusal above was its plant
            owner = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            async with kernel.host.units(scope_of(owner)) as uow:
                real = await uow.runs.get(run_id)
                genuine = await workspace_reads.verified_workspace(uow, real)

                async def held(uow_, run_):
                    return genuine
                monkeypatch.setattr(workspace_reads, 'verified_workspace', held)
                await weekly.require_weekly_source(uow, job, real)       # control
                for run in (real.model_copy(update={'input': ROUTE_INPUT}),
                            real.model_copy(update={'session_id': 'brain:ws_000000000000'}),
                            real.model_copy(update={'principal': real.principal.model_copy(update={'subject_id': 'u9'})}),
                            real.model_copy(update={'principal': real.principal.model_copy(update={'kind': PrincipalKind.SERVICE})}),
                            real.model_copy(update={'mode': 'ask'}),
                            real.model_copy(update={'parent_run_id': 'run_parent'})):
                    with pytest.raises(GuardViolation, match="not the platform's weekly start"):
                        await weekly.require_weekly_source(uow, job, run)
    run_async(scenario())


@pytest.mark.postgres
def test_d651_the_weekly_button_offers_one_evaluation_of_the_approved_set_and_nothing_before_a_set(brain_api_db, brain_client,
                                                                                                  tmp_path):
    """The offer
    is the sizing of one self-test of the approved set (`weekly_cap`), at most the card's cap; before a set is approved there is
    nothing to size and nothing is offered; the route still records exactly the cap shown, and a switch keeps its recorded cap."""
    from agentogami.hosts.self_test_estimate import latest_set_counts, weekly_cap
    from agentogami.kernel.policy import scope_of
    from test_brain_mounting_union import _turn
    settings, client, products, wid, shared = _setup(brain_api_db, brain_client, tmp_path)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            run = await _turn(api, kernel, wid, 'p12-build')
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            assert (await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                json={'decision': 'approve', 'revision': pending['revision']})).status_code == 200
            [lease] = await kernel.runtime.claim('p12-build', 1)
            assert lease.run_id == run
            await kernel.runtime.execute(lease)

            # built, no approved set yet: the card has a cap, but nothing is offered
            before = (await api.get(PATH.format(wid), headers=_headers())).json()
            assert before['card_cap'] is not None and before['offer'] is None, before

            for name in ('set-draft', 'set-publish'):
                await _turn(api, kernel, wid, 'p12-' + name)
            shown = (await api.get(PATH.format(wid), headers=_headers())).json()
            card, offer = shown['card_cap'], shown['offer']
            person = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            async with kernel.host.units(scope_of(person)) as uow:
                counts = await latest_set_counts(uow.session, settings.client_id, 't1', wid, with_repeated=True)
            assert counts is not None and offer == weekly_cap(card, counts), (offer, counts)
            assert offer['amount'] < card['amount'], 'one evaluation of a small set is less than the card whole cap'

            # On a model the usual figure was not observed on, nothing is said; on the observed ones, the usual cost of one
            # weekly run of this set, below the offer, is shown beside it (an estimate: the switch still records the offer)
            from agentogami.hosts import self_test_estimate as estimate
            assert shown['usual'] is None, 'the fixture runs a scripted model, not one the figure was observed on'
            real_name = estimate._model_name
            estimate._model_name = lambda ref: 'claude-sonnet-4-6'
            try:
                usual = (await api.get(PATH.format(wid), headers=_headers())).json()['usual']
            finally:
                estimate._model_name = real_name
            assert usual == estimate.usual_cost(counts[0] + counts[1], counts[2], agent_model='x:claude-sonnet-4-6',
                                                judge_model={'model': 'claude-sonnet-4-6'}, cap=offer), usual
            assert usual is not None and usual['amount'] < offer['amount']
            # the switch records exactly the offer shown, and keeps it
            switched = await _switch(api, wid, 'w-offer', cap=offer['amount'], currency=offer['currency'])
            assert switched.status_code == 200 and switched.json()['cap'] == offer, switched.text
            again = (await api.get(PATH.format(wid), headers=_headers())).json()
            assert again['on'] is True and again['cap'] == offer
    run_async(scenario())

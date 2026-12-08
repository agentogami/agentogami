"""W11b (review finding H2-09): a `trg` schedule fires in a served host, not only in tests.

Before W11b, `TriggerScheduler` (04.81) was built only by tests, so `create_schedule` succeeded in a served deployment and
nothing ever ran. Now `open_kernel` builds it for a spec that selects `trg`, and the scanner's pass ticks it, so every
delivery door that runs the host (Go live's app container, the appliance's supervised host, a code export run with
`python -m agentogami.hosts`) fires schedules. These tests drive the real served wiring (no hand-built scheduler):

- one run per occurrence, however many passes see it;
- two hosts on one database never double-fire (I10, the occurrence row);
- a crash in the middle of a tick (after the claim's COMMIT, before admission) neither loses nor duplicates it;
- a scheduled run whose tool needs approval waits on the ordinary approval card, never auto-approved;
- the existing day cap brakes unattended spending: an exhausted cap admits no scheduled run;
- the doors' staff grants and the designing deployment's policy carry what `create_schedule` needs.
"""
import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from test_client_export_guards import export_inputs  # noqa: F401  (fixture)
from agentogami.contracts import AgentSpec
from agentogami.hosts.scanner import Scanner
from agentogami.hosts.trigger_scheduler import TriggerScheduler
from agentogami.kernel.state import tables
from agentogami.testing import schedules, tasks
from agentogami.testing.reference.harness import ReferenceKernel


def _harness(pg_schema, client=None):
    harness = ReferenceKernel(pg_schema, client=client or schedules.fixture_client())
    harness.principal = harness.principal.model_copy(update={
        'scopes': frozenset({'schedules.read', 'schedules.write'})})
    return harness


async def _create(harness, kernel, **changes):
    args = schedules.create_args(harness)
    args['cadence'] = {'interval_s': 60.0, 'anchor_ts': harness.clock().timestamp() - 30}
    args.update(changes)
    created = await schedules.admit(harness, kernel, (('create_schedule', args),),
        session='served-creation', key='served-create')
    await tasks.execute(harness, kernel, created)
    [schedule] = (await schedules.rows(kernel, harness))['schedules']
    return created, schedule


def _scanner(kernel):
    # As `serve` builds it (`hosts/__main__.py:_start_loops`): on the kernel's runtime, the routing facade.
    return Scanner(kernel.runtime, every_s=3600.0, reconcile=kernel.recovery.reconcile_admitted)


async def _trigger_runs(kernel, harness, created):
    async with kernel.host.engine.connect() as connection:
        return (await connection.execute(select(tables.runs).where(
            tables.runs.c.client_id == harness.client_id, tables.runs.c.run_id != created))).mappings().all()


@pytest.mark.postgres
def test_served_host_fires_a_due_schedule_once_per_occurrence(pg_schema):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        assert isinstance(kernel.runtime._trigger_starts, TriggerScheduler), \
            'H2-09: a served host with trg must build its scheduler; nothing fires otherwise'
        created, schedule = await _create(harness, kernel)
        scanner = _scanner(kernel)
        await scanner.scan_once()
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        assert occurrence['status'] == 'admitted' and occurrence['schedule_id'] == schedule['schedule_id']
        [run] = await _trigger_runs(kernel, harness, created)
        assert run['run_id'] == occurrence['run_id'] and run['principal']['kind'] == 'trigger'
        await scanner.scan_once()
        await scanner.scan_once()
        assert (await schedules.rows(kernel, harness))['occurrences'] == [occurrence], 'one run per occurrence'
        assert len(await _trigger_runs(kernel, harness, created)) == 1
        harness.clock.advance(60)
        await scanner.scan_once()
        occurrences = (await schedules.rows(kernel, harness))['occurrences']
        assert len(occurrences) == 2 and len(await _trigger_runs(kernel, harness, created)) == 2, \
            'the next interval is its own occurrence'

    harness._drive(scenario)


@pytest.mark.postgres
def test_two_served_hosts_never_double_fire(pg_schema):
    from agentogami.hosts.wiring import open_kernel
    harness = _harness(pg_schema)

    async def scenario(kernel):
        created, _ = await _create(harness, kernel)
        async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                               clock=lambda: harness.clock() - timedelta(seconds=2)) as left, \
                   open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                               clock=lambda: harness.clock() + timedelta(seconds=2)) as right:
            barrier, ready = asyncio.Event(), []

            async def scan(host):
                ready.append(host)
                if len(ready) == 2:
                    barrier.set()
                await barrier.wait()
                return await _scanner(host).scan_once()

            await asyncio.wait_for(asyncio.gather(scan(left), scan(right)), 30)
            await asyncio.wait_for(asyncio.gather(scan(left), scan(right)), 30)
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        [run] = await _trigger_runs(kernel, harness, created)
        assert occurrence['status'] == 'admitted' and occurrence['run_id'] == run['run_id']

    harness._drive(scenario)


@pytest.mark.postgres
def test_a_crash_mid_tick_neither_loses_nor_duplicates_the_occurrence(pg_schema):
    from agentogami.hosts.wiring import open_kernel
    harness = _harness(pg_schema)

    async def scenario(kernel):
        created, _ = await _create(harness, kernel)
        runtime = kernel.runtime._trigger_starts.runtime
        original = runtime._start_trigger

        async def dies(claim):
            raise ConnectionResetError('the host died after the claim committed, before admission')

        runtime._start_trigger = dies
        try:
            await _scanner(kernel).scan_once()   # the tick isolates the failure; the pass itself goes on
        finally:
            runtime._start_trigger = original
        [pending] = (await schedules.rows(kernel, harness))['occurrences']
        assert pending['status'] == 'pending' and pending['run_id'] is None, 'the claim survives the crash'
        assert await _trigger_runs(kernel, harness, created) == []
        harness.clock.advance(5)
        async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                               clock=harness.clock) as restarted:
            await _scanner(restarted).scan_once()
            await _scanner(restarted).scan_once()
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        [run] = await _trigger_runs(kernel, harness, created)
        assert occurrence['request_key'] == pending['request_key'], 'the same occurrence, never a fresh key'
        assert occurrence['status'] == 'admitted' and occurrence['run_id'] == run['run_id']

    harness._drive(scenario)


@pytest.mark.postgres
def test_a_scheduled_run_that_needs_approval_waits_on_the_card(pg_schema):
    client = schedules.fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw['policy']['approvals']['pause_schedule'] = {'reviewers': {'role': 'supervisor'}}
    harness = _harness(pg_schema, replace(client, spec=AgentSpec.model_validate(raw)))

    async def scenario(kernel):
        created, schedule = await _create(harness, kernel, scope=['pause_schedule'])
        scanner = _scanner(kernel)
        await scanner.scan_once()
        [run] = await _trigger_runs(kernel, harness, created)
        harness._scripts[run['run_id']] = (('pause_schedule', {
            'schedule_id': schedule['schedule_id'], 'expected_revision': 0}),)
        [lease] = await kernel.runtime.claim('served-trigger-worker', 1)
        await kernel.runtime.execute(lease)
        for _ in range(2):
            await scanner.scan_once()   # passes never approve or resume it
        async with kernel.host.engine.connect() as connection:
            [approval] = (await connection.execute(select(tables.approvals).where(
                tables.approvals.c.run_id == run['run_id']))).mappings().all()
            status = (await connection.execute(select(tables.runs.c.status).where(
                tables.runs.c.run_id == run['run_id']))).scalar_one()
            operations = (await connection.execute(select(tables.operations.c.status).where(
                tables.operations.c.run_id == run['run_id']))).scalars().all()
        assert approval['status'] == 'pending' and approval['decided_by'] is None
        assert status == 'waiting_approval'
        assert 'succeeded' not in operations
        assert (await schedules.rows(kernel, harness))['schedules'][0]['state'] == 'active', 'nothing ran unapproved'

    harness._drive(scenario)


@pytest.mark.postgres
def test_the_day_cap_brakes_unattended_scheduled_runs(pg_schema):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        created, _ = await _create(harness, kernel)
        async with kernel.host.engine.begin() as connection:
            # The creator's day row is spent: the cap that brakes a person's own runs brakes their schedule's too.
            spent = (await connection.execute(tables.budget_scopes.update().where(
                tables.budget_scopes.c.client_id == harness.client_id,
                tables.budget_scopes.c.kind == 'principal').values(
                settled=tables.budget_scopes.c.allowance).returning(tables.budget_scopes.c.key))).scalars().all()
        assert spent, 'the fixture deployment has a principal day cap'
        await _scanner(kernel).scan_once()
        [run] = await _trigger_runs(kernel, harness, created)
        harness._scripts[run['run_id']] = (('list_schedules', {}),)
        [lease] = await kernel.runtime.claim('served-trigger-worker', 1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as connection:
            ended = (await connection.execute(select(tables.runs.c.status, tables.runs.c.limit_reason).where(
                tables.runs.c.run_id == run['run_id']))).one()
            reservations = (await connection.execute(select(tables.reservations).where(
                tables.reservations.c.run_id == run['run_id']))).mappings().all()
            operations = (await connection.execute(select(tables.operations).where(
                tables.operations.c.run_id == run['run_id']))).mappings().all()
        # Design section 9.2: the brake refuses new work (the run's first model attempt), never work in flight.
        assert (ended.status, ended.limit_reason) == ('limit_reached', 'budget'), \
            'an exhausted day cap stops the unattended run before any model call'
        assert reservations == [] and operations == [], 'no model attempt was admitted and no tool ran'

    harness._drive(scenario)


def test_the_doors_staff_grant_and_the_designing_policy_carry_schedules():
    """Go live and the appliance give the client's staff the scopes `create_schedule` and `list_schedules` need; the
    designing deployment's policy (which a designed agent carries) names a client reviewer for
    `create_schedule`, and a code export keeps that rule for an agent with `trg`."""
    from agentogami.hosts import golive_deployer, owner_access
    from agentogami.hosts.client_export import exported_policy
    from brain.kernel import brain_agentspec
    for grant in (golive_deployer.STAFF_SCOPES, owner_access.STAFF_SCOPES, owner_access.KEY_SCOPES):
        assert {'schedules.read', 'schedules.write'} <= set(grant)
    brain = brain_agentspec()
    assert {'schedules.read', 'schedules.write'} <= set(brain.policy.roles['client'])
    rule = brain.policy.approvals['create_schedule']
    assert rule.reviewers.role == 'client'
    designed = brain.model_copy(update={'capabilities': {'trg': {'idempotency_window_s': 600.0}}})
    owner = {'create_schedule': 'trg', 'pause_schedule': 'trg', 'cancel_schedule': 'trg', 'list_schedules': 'trg',
             'brain.build_agent': 'brain'}
    policy = exported_policy(designed, owner)
    assert set(policy['approvals']) == {'create_schedule'}
    assert {'schedules.read', 'schedules.write'} <= set(policy['roles']['client'])


# --- review round 1 -------------------------------------------------------------------------------------------------

async def _crash_after_claim(kernel):
    """One pass whose admission dies after the claim's COMMIT: the occurrence is left `pending`."""
    runtime = kernel.runtime._trigger_starts.runtime
    original = runtime._start_trigger

    async def dies(claim):
        raise ConnectionResetError('the host went down after the claim committed')

    runtime._start_trigger = dies
    try:
        await _scanner(kernel).scan_once()
    finally:
        runtime._start_trigger = original


@pytest.mark.postgres
@pytest.mark.parametrize('policy', ['skip', 'run_once'])
def test_a_pending_occurrence_found_after_a_long_outage_keeps_the_missed_policy(pg_schema, policy):
    """Finding 2: a host down for three days does not run the old slot of a `skip` schedule; `run_once` runs it once."""
    harness = _harness(pg_schema)

    async def scenario(kernel):
        created, _ = await _create(harness, kernel, missed_policy=policy,
                                   expires_at=(harness.clock() + timedelta(days=10)).isoformat())
        await _crash_after_claim(kernel)
        [stale] = (await schedules.rows(kernel, harness))['occurrences']
        assert stale['status'] == 'pending'
        harness.clock.advance(3 * 24 * 3600)
        await _scanner(kernel).scan_once()
        await _scanner(kernel).scan_once()
        rows = {row['request_key']: row for row in (await schedules.rows(kernel, harness))['occurrences']}
        runs = await _trigger_runs(kernel, harness, created)
        assert rows[stale['request_key']]['status'] == 'skipped' and rows[stale['request_key']]['run_id'] is None, \
            'the three-day-old slot never runs late'
        if policy == 'skip':
            assert runs == [], 'skip: the missed backlog collapses into a skipped watermark (04.81)'
        else:
            [current] = [row for key, row in rows.items() if key != stale['request_key']]
            assert [run['run_id'] for run in runs] == [current['run_id']], 'run_once: one run for the whole outage'

    harness._drive(scenario)


@pytest.mark.postgres
def test_a_stuck_occurrence_is_told_once_at_warning(pg_schema, monkeypatch, caplog):
    """Finding 2: a creator who lost authority leaves the occurrence pending (never run); the host says so once."""
    import logging
    harness = _harness(pg_schema)

    async def scenario(kernel):
        created, _ = await _create(harness, kernel)
        await _crash_after_claim(kernel)
        authority = kernel.composer._authority
        original = authority.current

        async def current(*args):
            return None if args[-1] == harness.principal.subject_id else await original(*args)

        monkeypatch.setattr(authority, 'current', current)
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger='agentogami.hosts.trigger_scheduler'):
            for _ in range(3):
                await _scanner(kernel).scan_once()
        warnings = [r for r in caplog.records if r.name == 'agentogami.hosts.trigger_scheduler' and r.levelno == logging.WARNING]
        assert len(warnings) == 1 and 'GuardViolation' in warnings[0].getMessage()
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        assert occurrence['status'] == 'pending' and await _trigger_runs(kernel, harness, created) == []

    harness._drive(scenario)


@pytest.mark.postgres
def test_a_stopping_scanner_does_not_wait_behind_further_admissions(pg_schema):
    """Finding 3: the scanner hands its stop to the tick, which ends between schedules."""
    harness = _harness(pg_schema)

    async def scenario(kernel):
        created, _ = await _create(harness, kernel)
        second = schedules.create_args(harness)
        second['cadence'] = {'interval_s': 60.0, 'anchor_ts': harness.clock().timestamp() - 30}
        run = await schedules.admit(harness, kernel, (('create_schedule', second),), session='served-second', key='second')
        await tasks.execute(harness, kernel, run)
        scanner = _scanner(kernel)
        scheduler = kernel.runtime._trigger_starts
        original = scheduler.runtime._start_trigger

        async def admit_then_stop(claim):
            result = await original(claim)
            scanner._stopping.set()   # stop() arrives during the first admission
            return result

        scheduler.runtime._start_trigger = admit_then_stop
        try:
            await scanner.scan_once()
        finally:
            scheduler.runtime._start_trigger = original
        started = [row for row in await _trigger_runs(kernel, harness, created) if row['run_id'] != run]
        assert len(started) == 1, 'the second schedule waits for the next host; stop does not wait behind it'
        assert len((await schedules.rows(kernel, harness))['occurrences']) == 1

    harness._drive(scenario)


def _schedule_tools():
    from agentogami.capabilities.trg.tools import make_tools
    return make_tools(object(), idempotency_window_s=600.0).tools


@pytest.mark.parametrize('audience', ['internal', 'customer'])
def test_under_the_brains_policy_only_an_internal_agent_may_have_schedules(audience):
    """Finding 4: a designed agent carries the brain's policy; its create_schedule has a client reviewer, so an
    internal agent composes; a customer-facing one is refused by write-without-reviewer (customers do not schedule)."""
    from brain.kernel import brain_agentspec
    from agentogami.kernel.compose.validation import _contributed_tools
    raw = brain_agentspec().model_dump(mode='json')
    raw.update(audience=audience, profile='act', capabilities={'trg': {}}, tools={'modules': []})
    refused = _contributed_tools(AgentSpec.model_validate(raw), 'prod', _schedule_tools())
    if audience == 'internal':
        assert refused == ()
    else:
        assert [(item.rule, item.where) for item in refused] == [
            ('write-without-reviewer', 'policy.approvals.create_schedule.reviewers.not_requester')]


def _trg_export(export_inputs, tmp_path, audience='internal'):
    import io
    import json
    import zipfile
    from brain.kernel import brain_agentspec
    from agentogami.contracts import SpecRef
    from agentogami.hosts.client_export import render_project
    from agentogami.kernel.compose.load import spec_hash
    spec, deploy = export_inputs
    raw = spec.model_dump(mode='json')
    raw.update(audience=audience, profile='act', capabilities={'trg': {}},
               policy=brain_agentspec().policy.model_dump(mode='json'))
    spec = AgentSpec.model_validate(raw)
    staging = tmp_path / 'staging-trg'
    staging.mkdir(exist_ok=True)
    ref = SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    owner = {'create_schedule': 'trg', 'pause_schedule': 'trg', 'cancel_schedule': 'trg', 'list_schedules': 'trg',
             'brain.build_agent': 'brain', 'create_task': 'tasks', 'update_order_status': 'woocommerce'}
    data = render_project(spec, deploy, (), client='scheduling-agent', audience=audience,
        channels=('authenticated_api',), staging=staging, spec_ref=ref, tool_owner=owner)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(tmp_path / 'unpacked')
        return spec, ref, data, json.loads(archive.read('export-report.json'))


def test_every_door_carries_a_scheduling_agent(export_inputs, tmp_path):
    """Finding 1: the code export renders a `trg` agent with its schedule rule, the export's own check composes it, Go
    live's deployer accepts that export, and the appliance's bundle keeps it (all three doors start from this export)."""
    from test_golive_deployer import config_of
    from agentogami.hosts.appliance import stage_bundle
    from agentogami.hosts.client import load_client
    from agentogami.hosts.golive_deployer import check_project
    from agentogami.hosts.golive_spool import ServeRequest, request_id_for
    spec, ref, data, report = _trg_export(export_inputs, tmp_path)
    assert report['structural_ok'] is True, report.get('check')
    shipped = load_client(tmp_path / 'unpacked', 'dev').spec
    assert set(shipped.capabilities) == {'trg'} and set(shipped.policy.approvals) == {'create_schedule'}
    assert {'schedules.read', 'schedules.write'} <= set(shipped.policy.roles['client'])
    assert 'schedules' in (tmp_path / 'unpacked' / 'README.md').read_text(encoding='utf-8')
    wid = 'ws_' + 'b' * 12
    request = ServeRequest(request_id=request_id_for(wid, 'e1'), kind='serve', reason='go_live', workspace_id=wid,
                           spec_ref=ref, order=1, audience='internal', export_sha256='0' * 64,
                           requested_at='2026-10-28T10:00:00+00:00')
    agent, _, needs = check_project(tmp_path / 'unpacked', request, config_of(tmp_path))
    assert set(agent['capabilities']) == {'trg'} and needs == ()
    stage_bundle(tmp_path / 'unpacked', tmp_path / 'bundle')
    assert set(load_client(tmp_path / 'bundle', 'dev').spec.capabilities) == {'trg'}


def test_the_export_refuses_a_customer_facing_scheduling_agent(export_inputs, tmp_path):
    from agentogami.hosts.client_export import ExportRefused
    with pytest.raises(ExportRefused, match='schedules ship only to an explicitly internal agent'):
        _trg_export(export_inputs, tmp_path, audience='customer')


def test_the_designer_adds_schedules_with_a_bare_operation():
    """Finding 1: `add_capability trg` (no config: the window has its section 16 default) validates under the brain
    deployment's real rules for an internal agent."""
    from tests.hosts.test_brain_designer_ops import batch, purpose, real_rules, said
    from agentogami.hosts import brain_designer_ops as engine
    base_spec, defaults, validate = real_rules()
    applied = engine.apply_ops(base_spec, batch(purpose('Every Monday, summarise last week\'s orders for the staff.'),
        {'op': 'set_audience', 'audience': 'internal', 'evidence': said('for our staff')},
        {'op': 'add_capability', 'capability': 'trg', 'config': {}, 'evidence': said('every Monday morning')}),
        defaults=defaults, validate=validate)
    assert validate(applied.spec) == []
    assert applied.spec.capabilities['trg'] == {}


def test_the_brains_facts_offer_schedules_truthfully(monkeypatch):
    """Finding 1: what research_what_is_built gives the kernel brain says schedules are usable (by operation), and the
    BuildSpec refusal points to that operation instead of saying nothing runs a scheduler."""
    from brain import facts, kernel_facts
    from types import SimpleNamespace
    monkeypatch.setattr(kernel_facts, 'check_draft', lambda draft: SimpleNamespace(ok=True, refusals=(), composition=None,
                                                                                    catalog=()))
    built = kernel_facts.current_build()
    item = built['kernel_availability']['proactive_triggers']
    assert item['status'] == 'usable' and item['capability'] == 'trg'
    assert 'add_capability trg' in item['reason'] and 'An agent with tasks cannot go live' in item['reason']
    for text in (item['reason'], facts.NOT_USABLE['proactive_triggers']):
        assert 'not running' not in text and 'nothing in this build starts' not in text
    assert 'add_capability trg' in facts.NOT_USABLE['proactive_triggers']


@pytest.mark.postgres
@pytest.mark.parametrize('shape', ['one_shot', 'daily'])
def test_run_once_restores_a_stale_claim_that_no_newer_slot_replaces(pg_schema, shape):
    """Review round 2: under `run_once` a stale pending occurrence is skipped only when a newer slot is due now.
    (a) A one-shot schedule whose host claimed its slot, crashed and came back 5 minutes later runs it once, late.
    (b) A daily schedule claimed at its slot and found 2.5 h later (past its 2 h grace, same day) runs that slot once,
    as a host that was down before claiming would. Repeated passes never run it twice."""
    harness = _harness(pg_schema)

    async def scenario(kernel):
        now = harness.clock().timestamp()
        cadence = ({'at_ts': now - 10} if shape == 'one_shot' else {'interval_s': 86400.0, 'anchor_ts': now - 30})
        created, _ = await _create(harness, kernel, missed_policy='run_once', cadence=cadence)
        await _crash_after_claim(kernel)
        [stale] = (await schedules.rows(kernel, harness))['occurrences']
        assert stale['status'] == 'pending'
        harness.clock.advance(300 if shape == 'one_shot' else 9000)
        for _ in range(3):
            await _scanner(kernel).scan_once()
        [occurrence] = (await schedules.rows(kernel, harness))['occurrences']
        [run] = await _trigger_runs(kernel, harness, created)
        assert occurrence['request_key'] == stale['request_key'], 'the claimed slot itself, never a new key'
        assert occurrence['status'] == 'admitted' and occurrence['run_id'] == run['run_id'], 'run once, late'

    harness._drive(scenario)

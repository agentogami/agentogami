"""N3, N6, N7 (lane A and lane B re-tests): the host's read cost must not grow with the agents, the waiting build cards,
the other people's workspaces or the tasks a capped person leaves open.

Offline, real Postgres, scripted fake model. `world` makes N agents of one person, each with finished chat turns, and
a build card waiting for the person's approval in M of them (the real `brain.build_agent` approval). The reads are
timed with generous bounds (about 3x the targets: Home 300 ms, Inbox 200 ms, approvals 150 ms, blueprint 250 ms), and
counted in statements, which does not flake: a per-card or per-agent N+1 fails the counts however fast the machine is.
"""
import asyncio
import hashlib
import json
import logging
import os
import statistics
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import httpx
import pytest
import yaml
from sqlalchemy import event, select, update
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.contracts import GuardViolation, NotFound, Principal, PrincipalKind
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.scanner import Scanner
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_reads import (
    associated_workspace_runs, associated_workspaces_runs, prime_reads, verified_workspace)
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

AGENTS, CARDS, TURNS = 50, 30, 3   # TURNS: finished chat turns in each agent's conversation, before its card (if any)
# Targets are Home 300 ms, Inbox 200 ms, approvals 150 ms, blueprint 250 ms; these bounds are 3x.
BOUNDS = {'home': 0.9, 'inbox': 0.6, 'approvals': 0.45, 'blueprint': 0.75}
# Statements one read may issue with 50 agents and 30 cards (about 1.5x what it issues: 22, 15, 10 and 67; before the fix:
# Home 1628, Inbox 763, approvals 184, blueprint 591).
STATEMENTS = {'home': 35, 'inbox': 25, 'approvals': 16, 'blueprint': 100}
# One idle scanner pass with 30 waiting cards (it issues 17; before the fix it read every waiting run's history: about 600).
SCAN_STATEMENTS = 28
# the outbox relay's own statements: its look every second, and its mark on what it has just exported
RELAY = ('outbox_events.seq', 'pg_try_advisory_lock', 'pg_advisory_unlock', 'min(outbox_events.ts)', 'UPDATE outbox_events SET exported_at')


def spec_text(n):
    return json.dumps({'v': 1, 'toggles': {}, 'system_prompt': f'Perf agent {n}.', 'dials': {'max_cost_usd': 0.5}})


def foreign(client_id, subject='u2'):
    return Principal(client_id=client_id, tenant_id='t1', subject_id=subject, kind=PrincipalKind.USER,
                     scopes=frozenset({'tools.read'}))


@contextmanager
def statements(kernel):
    """The SQL statements the host issues meanwhile (the outbox relay's own left out)."""
    seen = []
    engine = kernel.host.engine.sync_engine

    def record(conn, cursor, statement, parameters, context, executemany):
        text = ' '.join(statement.split())
        if not any(mark in text for mark in RELAY):
            seen.append(text)

    event.listen(engine, 'before_cursor_execute', record)
    try:
        yield seen
    finally:
        event.remove(engine, 'before_cursor_execute', record)


@asynccontextmanager
async def world(brain_api_db, brain_client, tmp_path, *, agents=AGENTS, cards=CARDS, turns=TURNS, strangers=0, stranger_turns=0):
    """Yield (api, kernel, wids, waiting): `agents` workspaces of alice, each with `turns` finished chat turns, the first
    `cards` of them with a build card waiting for the person's approval after those turns. `strangers` more workspaces
    belong to bob, who is another person of the same client and tenant, each with `stranger_turns` finished turns of his own."""
    deploy_path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    wids = [products.create(_who(settings.client_id)) for _ in range(agents)]
    texts = {wid: spec_text(n) for n, wid in enumerate(wids)}
    for wid, content in texts.items():
        products.store().write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    others = [products.create(foreign(settings.client_id)) for _ in range(strangers)]
    waiting = wids[:cards]
    script = []   # the model's answers in the order the runs below execute
    for wid in wids:
        script += [Text(f'Turn {n} is done.') for n in range(turns)]
        if wid in waiting:
            script.append(ToolCall('brain.build_agent', {
                'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(texts[wid].encode()).hexdigest()}))
    script += [Text(f'Bob turn {n} is done.') for _ in others for n in range(stranger_turns)]
    model = CensusTransport('anthropic', script)
    deps = await host_brain_deps(settings, client, _secrets(), products=products)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                async def turn(wid, key, text, who='alice'):
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(who),
                        json={'input': text, 'request_key': key, 'mode': 'chat'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('perf-worker', 1)
                    await kernel.runtime.execute(lease)

                for n, wid in enumerate(wids):
                    if wid in waiting:
                        selected = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                            json={'profile': 'act', 'expected_revision': 0})
                        assert selected.status_code == 200, selected.text
                    for t in range(turns):
                        await turn(wid, f'perf-{n}-turn-{t}', f'Question {t}')
                    if wid in waiting:
                        await turn(wid, f'perf-{n}-card', 'Build it')
                for n, wid in enumerate(others):
                    for t in range(stranger_turns):
                        await turn(wid, f'bob-{n}-turn-{t}', f'Bob question {t}', 'bob')
                yield api, kernel, wids, waiting


async def timed(api, path, repeats=3):
    """Median seconds of `repeats` reads of `path` (the first read is a warm-up and not counted), and the body."""
    body = None
    spans = []
    for n in range(repeats + 1):
        began = time.perf_counter()
        response = await api.get(path, headers=_headers())
        spans.append(time.perf_counter() - began)
        assert response.status_code == 200, response.text
        body = response.json()
    return statistics.median(spans[1:]), body


async def counted(kernel, api, path):
    with statements(kernel) as seen:
        response = await api.get(path, headers=_headers())
    assert response.status_code == 200, response.text
    return len(seen)


@pytest.mark.postgres
def test_n3_reads_and_the_idle_scanner_do_not_grow_with_waiting_build_cards(brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp('perf-cards')

    async def scenario():
        async with world(brain_api_db, brain_client, tmp_path) as (api, kernel, wids, waiting):
            paths = {'home': '/api/home', 'inbox': '/api/inbox', 'approvals': '/api/approvals',
                     'blueprint': f'/api/workspaces/{wids[0]}/blueprint'}
            seconds, bodies, sql = {}, {}, {}
            for name, path in paths.items():
                seconds[name], bodies[name] = await timed(api, path)
                sql[name] = await counted(kernel, api, path)
            line = ' '.join(f'{name}={value * 1000:.0f}ms/{sql[name]}sql' for name, value in seconds.items())
            print(f'\nPERF agents={AGENTS} cards={CARDS} turns={TURNS} {line}')
            home, inbox, approvals = bodies['home'], bodies['inbox'], bodies['approvals']
            # The reads still say what they said: every card is listed and flagged for this session, every waiting agent needs the person.
            assert len(approvals) == len(inbox['approvals']) == CARDS and inbox['count'] == CARDS
            assert all(card['allow_for_session'] is True for card in approvals)
            assert {row['workspace_id'] for row in inbox['approvals']} == set(waiting)
            assert len(home['agents']) == AGENTS
            assert {agent['workspace_id'] for agent in home['agents'] if agent['status'] == 'needs_you'} == set(waiting)
            assert all(agent['spend'] is not None for agent in home['agents'])

            # The assembled-tool check (a JSON schema for every tool of the spec) runs once for the whole listing, not once per card.
            checks = []
            real = kernel.composer._assembled_surface
            monkeypatch.setattr(kernel.composer, '_assembled_surface', lambda *a, **k: (checks.append(1), real(*a, **k))[1])
            assert len((await api.get('/api/approvals', headers=_headers())).json()) == CARDS
            assert len(checks) == 1, f'{len(checks)} assembled-surface checks for {CARDS} cards'
            monkeypatch.undo()

            # An idle scanner pass reads nothing of the waiting cards' histories, and costs the same with 30 cards as with 3.
            scanner = Scanner(kernel.runtime, every_s=5.0, reconcile=kernel.recovery.reconcile_admitted)
            await scanner.scan_once()
            with statements(kernel) as seen:
                began = time.process_time()
                for _ in range(5):
                    await scanner.scan_once()
                cpu = (time.process_time() - began) / 5
            per_pass = len(seen) / 5
            print(f'PERF scanner cards={CARDS} per idle pass: {per_pass:.0f} statements, {cpu * 1000:.0f} ms cpu')
            if os.environ.get('PERF_LOG'):
                with open(os.environ['PERF_LOG'], 'a') as log:
                    log.write(f'agents={AGENTS} cards={CARDS} turns={TURNS} {line} scanner={per_pass:.0f}sql/{cpu * 1000:.0f}ms-cpu\n')
            assert not [text for text in seen if 'FROM messages' in text], 'an idle pass read a waiting run\'s history'
            assert per_pass <= SCAN_STATEMENTS, f'{per_pass} statements per idle scanner pass with {CARDS} waiting cards'

            slow = {name: round(value, 3) for name, value in seconds.items() if value > BOUNDS[name]}
            assert not slow, f'reads over their bound {BOUNDS}: {slow}'
            many = {name: count for name, count in sql.items() if count > STATEMENTS[name]}
            assert not many, f'reads over their statement bound {STATEMENTS}: {many}'

    run_async(scenario())


@pytest.mark.postgres
def test_n3_bulk_reads_answer_what_the_single_reads_answer_and_the_sweep_still_does_its_work(brain_api_db, brain_client, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('perf-equal')

    async def scenario():
        async with world(brain_api_db, brain_client, tmp_path, agents=4, cards=3, turns=2) as (api, kernel, wids, waiting):
            alice = _who(kernel.spec_ref.client_id)
            async with kernel.host.units(scope_of(alice)) as uow:
                bulk = await associated_workspaces_runs(uow, alice, wids)
                singles = {}
                for wid in wids:
                    singles[wid] = await associated_workspace_runs(uow, alice, wid)
                    assert [(run.run_id, binding) for run, binding in bulk[wid]] == \
                           [(run.run_id, binding) for run, binding in singles[wid]], wid
                assert all(len(rows) == 3 if wid in waiting else len(rows) == 2 for wid, rows in singles.items())
                # A verification that shares a primed memo answers as one that reads each row itself.
                reads = {}
                await prime_reads(uow, reads, {f'brain:{wid}' for wid in wids})
                for rows in singles.values():
                    for run, binding in rows:
                        assert await verified_workspace(uow, run) == await verified_workspace(uow, run, reads=reads) == binding

            # A workspace whose provenance does not hold is refused alone, with the refusal its own read raises.
            broken = wids[3]   # none of the three that wait on a card: a card's own run failing its check fails the Inbox, as it did
            run = singles[broken][0][0]
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(tables.run_requests).where(tables.run_requests.c.run_id == run.run_id)
                    .values(fingerprint='tampered'))
            async with kernel.host.units(scope_of(alice)) as uow:
                bulk = await associated_workspaces_runs(uow, alice, wids)
                with pytest.raises(GuardViolation) as single:
                    await associated_workspace_runs(uow, alice, broken)
                assert isinstance(bulk[broken], GuardViolation) and str(bulk[broken]) == str(single.value)
                assert all(isinstance(bulk[wid], list) and len(bulk[wid]) for wid in wids[:3])
            home = {agent['workspace_id']: agent for agent in (await api.get('/api/home', headers=_headers())).json()['agents']}
            assert home[broken]['status'] == 'unavailable' and home[broken]['spend'] is None
            assert all(home[wid]['status'] == 'needs_you' for wid in waiting)

            # One assembled-surface check serves the whole listing, and the cards still offer the session choice.
            checks = []
            real = kernel.composer._assembled_surface
            kernel.composer._assembled_surface = lambda *a, **k: (checks.append(1), real(*a, **k))[1]
            try:
                with statements(kernel) as seen:
                    cards = (await api.get('/api/approvals', headers=_headers())).json()
            finally:
                del kernel.composer._assembled_surface
            # The advisory session flag is read under the shared policy lock, as the per-card reads were.
            lock = next(n for n, text in enumerate(seen) if 'pg_advisory_xact_lock_shared' in text)
            grants = next(n for n, text in enumerate(seen) if 'FROM session_grants' in text)
            assert lock < grants, (lock, grants)
            assert len(cards) == 3 and len(checks) == 1 and all(card['allow_for_session'] is True for card in cards), (len(checks), cards)

            # The sweep skips a waiting run whose approvals are all pending and unexpired, yet still does the sweep's work:
            # a pending row of another tool version is superseded, and a lapsed one expires.
            runtime = kernel.runtime.default
            woken = []
            real = runtime.approvals_decided
            runtime.approvals_decided = lambda run_id, scope: (woken.append(run_id), real(run_id, scope))[1]
            try:
                with statements(kernel) as seen:
                    await runtime.sweep_approvals(tool_version=lambda name: kernel.composer._assembled_surface(
                        kernel.spec_ref).registry.resolve(name).version)
                assert not woken and not [text for text in seen if 'FROM messages' in text], woken
                mine = tables.approvals.c.client_id == kernel.spec_ref.client_id   # the schema may hold other tests' clients

                async def states():
                    async with kernel.host.engine.connect() as conn:
                        return {row.approval_id: row.status for row in (await conn.execute(
                            select(tables.approvals.c.approval_id, tables.approvals.c.status).where(mine)))}
                assert len(await states()) == 3 and set((await states()).values()) == {'pending'}
                async with kernel.host.engine.begin() as conn:
                    first, second = [row.approval_id for row in (await conn.execute(
                        select(tables.approvals.c.approval_id).where(mine).order_by(tables.approvals.c.approval_id).limit(2)))]
                    await conn.execute(update(tables.approvals).where(tables.approvals.c.approval_id == first)
                        .values(expires_at=kernel.clock().replace(year=2000)))
                await runtime.sweep_approvals(tool_version=lambda name: kernel.composer._assembled_surface(
                    kernel.spec_ref).registry.resolve(name).version)
                after = await states()
                assert after[first] == 'expired' and after[second] == 'pending', after
                await runtime.sweep_approvals(tool_version=lambda name: 'a-version-nobody-registered')
                assert set((await states()).values()) == {'expired', 'superseded'}, await states()
            finally:
                runtime.approvals_decided = real

    run_async(scenario())


@pytest.mark.postgres
def test_n6_home_opens_only_the_callers_workspaces_and_logs_no_refusal_for_the_others(brain_api_db, brain_client, tmp_path_factory, caplog):
    tmp_path = tmp_path_factory.mktemp('perf-foreign')

    async def scenario():
        async with world(brain_api_db, brain_client, tmp_path, agents=2, cards=0, turns=0, strangers=12) as (api, kernel, wids, _):
            products = kernel._products
            opened = []
            real = products._owned
            products._owned = lambda principal, ws_id, *rest: (opened.append(ws_id), real(principal, ws_id, *rest))[1]
            caplog.set_level(logging.WARNING)
            home = await api.get('/api/home', headers=_headers())
            assert home.status_code == 200, home.text
            assert {agent['workspace_id'] for agent in home.json()['agents']} == set(wids)
            assert set(opened) == set(wids), 'Home opened a workspace that is not the caller\'s'
            assert 'product workspace access refused' not in caplog.text
            assert len(products.store().list_readable()[0]) == 14   # the others are there, and unread
            assert {row['workspace_id'] for row in products.list(_who(kernel.spec_ref.client_id))} == set(wids)
            assert products.list(foreign(kernel.spec_ref.client_id, 'nobody')) == []

    run_async(scenario())


def test_n6_a_cancelled_request_tells_its_thread_to_stop():
    from agentogami.hosts.agent_home import in_thread

    async def scenario():
        started, finished, told = threading.Event(), threading.Event(), []

        def worker(stop):
            started.set()
            give_up = time.monotonic() + 3.0   # a worker never told must not hang the suite
            while not stop.is_set() and time.monotonic() < give_up:
                time.sleep(0.005)
            told.append(stop.is_set())
            finished.set()

        task = asyncio.create_task(in_thread(worker))
        while not started.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 5.0)
        assert told == [True], 'the thread was not told to stop'

    asyncio.run(scenario())


@pytest.mark.postgres
def test_n7_a_person_at_the_task_cap_leaves_open_tasks_alone_until_a_slot_frees(brain_api_db, brain_client, tmp_path, caplog):
    from test_brain_mounting_union import _serve
    from test_quality_starter import _approve, _fixture
    from agentogami.hosts.task_schema import tasks
    from agentogami.hosts.task_start_schema import starts
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    goal = 'Write a one line status of the cafe agent project'
    model = CensusTransport('anthropic', [
        ToolCall('create_task', {'objective': goal, 'constraints': [], 'done_criteria': [],
                                 'limits': {'spend': 500000, 'max_runs': 1}}), Text('Task created')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            assert (await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': goal, 'request_key': 'task-create'})).status_code == 202
            [lease] = await kernel.runtime.claim('creator', 1)
            await kernel.runtime.execute(lease)
            await _approve(api, kernel, lease.run_id, 'task')
            async with kernel.host.engine.begin() as conn:
                [task] = (await conn.execute(select(tasks))).mappings().all()
                for n in range(3):   # three more open tasks of the same person
                    await conn.execute(tasks.insert().values(**{**task, 'task_id': f'{task["task_id"]}-more-{n}',
                        'creation_key': f'{task["creation_key"]}-more-{n}',
                        'task_session_id': f'{task["task_session_id"]}-more-{n}'}))
                names = [row.task_id for row in (await conn.execute(select(tasks.c.task_id)))]
            assert len(names) == 4 and {row for row in names} >= {task['task_id']}
            starter = kernel.runtime._task_starts
            real_config = starter.controls.config
            starter.controls.config = SimpleNamespace(max_active_tasks_per_principal=0, max_task_runs_per_deployment=99)
            caplog.set_level(logging.INFO, logger='agentogami.hosts.task_starter')
            try:
                before = len(caplog.records)
                for _ in range(3):
                    with statements(kernel) as seen:
                        await starter.scan()
                    assert not [text for text in seen if 'pg_advisory_xact_lock' in text or 'FOR UPDATE' in text], \
                        'a capped person\'s open task was locked for a claim it cannot get'
                    assert len(seen) <= 12, len(seen)
                told = [record.getMessage() for record in caplog.records[before:] if 'task wake deferred' in record.getMessage()]
                assert told == ['task wake deferred: task principal capacity is full'] * 4, told   # once per task, not once per pass
                async with kernel.host.engine.connect() as conn:
                    assert not (await conn.execute(select(starts))).all()
            finally:
                starter.controls.config = real_config
            await starter.scan()   # a slot is free: the task that can start does
            async with kernel.host.engine.connect() as conn:
                assert [row.task_id for row in (await conn.execute(select(starts.c.task_id)))] == [task['task_id']]
            assert task['task_id'] not in starter._told

    run_async(scenario())


def test_n3_a_tool_input_schema_is_generated_once_per_core_schema_and_follows_a_rebuild():
    from pydantic import BaseModel
    from agentogami.kernel.compose.composer import _input_schema

    class Args(BaseModel):
        text: str

    first = _input_schema(Args)
    assert first == Args.model_json_schema() and _input_schema(Args) is first   # generated once
    Args.model_rebuild(force=True)   # a rebuilt class has a new core schema: the remembered schema is not used for it
    again = _input_schema(Args)
    assert again is not first and again == Args.model_json_schema() and _input_schema(Args) is again


@pytest.mark.postgres
def test_n3_another_person_of_the_same_tenant_is_never_alices_agent_or_run(brain_api_db, brain_client, tmp_path_factory):
    """Bob is in Alice's tenant and has workspaces and finished runs of his own. The bulk reads (which fetch the tenant's
    candidates and verify them together) must give Alice none of them, and must not give her agents' records any of his."""
    from agentogami.hosts.inbox import _agents
    tmp_path = tmp_path_factory.mktemp('perf-bob')

    async def scenario():
        async with world(brain_api_db, brain_client, tmp_path, agents=3, cards=1, turns=2, strangers=2, stranger_turns=2) as (
                api, kernel, wids, waiting):
            client_id = kernel.spec_ref.client_id
            alice, bob = _who(client_id), foreign(client_id)
            bobs = [row['workspace_id'] for row in kernel._products.list(bob)]
            assert len(bobs) == 2 and not set(bobs) & set(wids)
            async with kernel.host.engine.connect() as conn:
                bob_runs = [row.run_id for row in await conn.execute(select(tables.runs.c.run_id).where(
                    tables.runs.c.client_id == client_id, tables.runs.c.principal['subject_id'].astext == 'u2'))]
            assert len(bob_runs) == 4
            async with kernel.host.units(scope_of(alice)) as uow:
                # Alice asks about her own workspaces and Bob's: his come back empty, hers hold only her runs.
                found = await associated_workspaces_runs(uow, alice, [*wids, *bobs])
                assert all(found[wid] == [] for wid in bobs)
                assert {run.run_id for wid in wids for run, _ in found[wid]}.isdisjoint(bob_runs)
                assert all(run.principal.subject_id == 'u1' for wid in wids for run, _ in found[wid])
                assert [len(found[wid]) for wid in wids] == [3, 2, 2]
                for wid in bobs:
                    assert await associated_workspace_runs(uow, alice, wid) == []
            # The Inbox names no agent for a run that is not hers, even when its run id is asked for.
            nobody = {run_id: {'agent_name': 'Agent', 'workspace_id': None} for run_id in bob_runs}
            assert await _agents(kernel, kernel._products, alice, bob_runs) == nobody
            # ... by the run's verified owner, before any name is looked up: names handed in for his workspaces change nothing.
            assert await _agents(kernel, kernel._products, alice, bob_runs, {wid: 'Bob agent' for wid in bobs}) == nobody
            # Home lists her three agents only, and her spend is her runs' alone.
            home = (await api.get('/api/home', headers=_headers())).json()['agents']
            assert len(home) == 3 and {agent['workspace_id'] for agent in home} == set(wids)
            bobs_home = (await api.get('/api/home', headers=_headers('bob'))).json()['agents']
            assert {agent['workspace_id'] for agent in bobs_home} == set(bobs)

    run_async(scenario())


@pytest.mark.postgres
def test_the_status_read_and_a_new_message_grow_with_the_turns_of_a_conversation_never_with_their_square(brain_api_db, brain_client,
                                                                                                        tmp_path_factory):
    """`GET …/next` (the status line, asked again every few seconds) and the start of a turn check that every earlier turn of the
    conversation belongs to the workspace. Each check read the whole conversation again: a turn cost more statements the more
    turns there were (24 turns: 3,512 statements for one status read, now 108), and the line of an agent with a long history came late."""
    from agentogami.kernel.runtime.workspace_reads import check_workspace_history

    async def cost(turns):
        async with world(brain_api_db, brain_client, tmp_path_factory.mktemp(f'perf-{turns}'), agents=1, cards=0, turns=turns) as (
                api, kernel, [wid], _):
            body = (await api.get(f'/api/workspaces/{wid}/next', headers=_headers())).json()
            assert body['run']['status'] == 'completed'
            read = await counted(kernel, api, f'/api/workspaces/{wid}/next')
            actor = _who(kernel.host.settings.client_id)
            async with kernel.host.units(scope_of(actor)) as uow:
                [*_, (newest, binding)] = await associated_workspace_runs(uow, actor, wid)
                with statements(kernel) as seen:
                    await check_workspace_history(uow, newest.principal, newest.session_id, newest.run_id, binding)
            return read, len(seen)

    async def scenario():
        few, many = await cost(6), await cost(24)
        print(f'\nPERF next/history statements: 6 turns {few}, 24 turns {many}')
        assert many[0] - few[0] <= 18 * 3, 'at most a few statements for each further turn'
        assert many[1] <= few[1] + 2, 'the check of the earlier turns reads them together'
    run_async(scenario())


async def _many_other_runs(engine, wid, count=6000):
    """`count` more finished root runs of the same person in other conversations, each with its admission event and a settled model call."""
    from sqlalchemy import text

    async with engine.begin() as conn:
        async def copied(table, where, values):
            names = [name for name in table.c.keys()]
            listed = ', '.join(names)
            taken = ', '.join(values.get(name, f't.{name}') for name in names)
            await conn.execute(text(f'INSERT INTO {table.name} ({listed}) SELECT {taken} FROM (SELECT * FROM {table.name} WHERE {where} LIMIT 1) t, '
                                    f'generate_series(1, {count}) n'), {'session': f'brain:{wid}'})
        ids = {'run_id': "'other' || n", 'root_run_id': "'other' || n", 'session_id': "'another conversation ' || n",
               'created_at': "now() - n * interval '1 minute'"}
        first = '(SELECT run_id FROM runs WHERE session_id = :session LIMIT 1)'
        await copied(tables.runs, 'session_id = :session', {**ids, 'workspace_id': 'NULL', 'workspace_owner_subject_id': 'NULL'})
        await copied(tables.outbox_events, f"type = 'run.admitted' AND run_id = {first}", {**ids, 'event_id': "'other event ' || n",
            'payload': "t.payload - 'workspace'", 'exported_at': 'now()'})
        await copied(tables.reservations, f'run_id = {first}', {key: value for key, value in ids.items() if key != 'session_id'} | {
            'attempt_id': "'other attempt ' || n", 'status': "'settled'"})
    async with engine.connect() as conn:
        await (await conn.execution_options(isolation_level='AUTOCOMMIT')).execute(text('ANALYZE'))


@pytest.mark.postgres
def test_one_page_read_finds_the_runs_of_its_workspace_once(brain_api_db, brain_client, tmp_path_factory):
    """`GET …/next` and the review card asked again and again, for each fact they show, which runs belong to the workspace."""
    async def scenario():
        async with world(brain_api_db, brain_client, tmp_path_factory.mktemp('perf-once'), agents=1, cards=0, turns=3) as (api, kernel, [wid], _):
            for path in (f'/api/workspaces/{wid}/next', f'/api/workspaces/{wid}/designer/review'):
                with statements(kernel) as seen:
                    response = await api.get(path, headers=_headers())
                assert response.status_code == 200, response.text
                asked = [text for text in seen if 'runs.principal ->>' in text]
                assert len(asked) == 1, f'{path}: {len(asked)} reads of the same runs'
            # nothing is kept for the next request: a turn that has started since is there
            before = (await api.get(f'/api/workspaces/{wid}/next', headers=_headers())).json()['run']['run_id']
            started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                     json={'input': 'One more', 'request_key': 'one-more', 'mode': 'chat'})
            assert started.status_code == 202, started.text
            after = (await api.get(f'/api/workspaces/{wid}/next', headers=_headers())).json()['run']['run_id']
            assert after == started.json()['run_id'] != before
    run_async(scenario())


@pytest.mark.postgres
def test_what_one_page_read_found_is_never_another_persons_answer(brain_api_db, brain_client, tmp_path_factory):
    from agentogami.kernel.runtime.workspace_reads import one_page_read

    async def scenario():
        async with world(brain_api_db, brain_client, tmp_path_factory.mktemp('perf-owner'), agents=2, cards=0, turns=2) as (api, kernel, [wid, other], _):
            alice, bob = _who(kernel.spec_ref.client_id), foreign(kernel.spec_ref.client_id)
            async with kernel.host.units(scope_of(alice)) as uow:
                with one_page_read():
                    mine = await associated_workspace_runs(uow, alice, wid)
                    assert len(mine) == 2 and [run.run_id for run, _ in await associated_workspace_runs(uow, alice, wid)] == [run.run_id for run, _ in mine]
                    assert await associated_workspace_runs(uow, bob, wid) == []
                    assert {run.run_id for run, _ in await associated_workspace_runs(uow, alice, other)}.isdisjoint(run.run_id for run, _ in mine)
                    assert await associated_workspace_runs(uow, alice, wid, source_session=f'agent:{wid}') == []
                    with pytest.raises(NotFound):          # someone else's runs still need the operator's scope
                        await associated_workspace_runs(uow, bob, wid, subject_id=alice.subject_id)
    run_async(scenario())


@pytest.mark.postgres
def test_the_go_live_step_of_a_page_read_sees_a_run_that_starts_meanwhile(brain_api_db, brain_client, tmp_path_factory):
    """The status read may package an agent that goes live. Packaging looks twice at the runs that read its knowledge, to notice one
    that changed it meanwhile, so what the page remembers must not answer the second look."""
    from agentogami.hosts.agent_next import NextReads
    from agentogami.kernel.runtime.workspace_reads import one_page_read

    async def scenario():
        async with world(brain_api_db, brain_client, tmp_path_factory.mktemp('perf-live'), agents=1, cards=0, turns=2) as (api, kernel, [wid], _):
            async def view(actor, workspace):
                first = len(await _associated(kernel, workspace))
                started = await api.post(f'/api/sessions/brain:{workspace}/runs', headers=_headers(),
                                         json={'input': 'Read one more page', 'request_key': 'meanwhile', 'mode': 'chat'})
                assert started.status_code == 202, started.text
                return first, len(await _associated(kernel, workspace))
            with one_page_read():
                assert len(await _associated(kernel, wid)) == 2          # the page's facts, read before the go-live step
                reads = NextReads(None, golive=SimpleNamespace(view=view), kernel=kernel)
                assert await reads._live(_who(kernel.spec_ref.client_id), wid) == (2, 3)
                assert len(await _associated(kernel, wid)) == 2          # the page itself still shows one moment
    run_async(scenario())


@pytest.mark.postgres
def test_the_status_read_a_turn_and_the_sweeps_never_scan_every_run_of_the_deployment(brain_api_db, brain_client, tmp_path_factory):
    """Beside a self-test the status line took seconds: each of these reads went through every run ever made. The plans are asked of
    Postgres for the statements the host really sends, with thousands of other runs in the table."""
    async def scenario():
        async with world(brain_api_db, brain_client, tmp_path_factory.mktemp('perf-plans'), agents=1, cards=0, turns=3) as (api, kernel, [wid], _):
            await _many_other_runs(kernel.host.engine, wid)
            sent, engine = {}, kernel.host.engine.sync_engine

            def record(conn, cursor, statement, parameters, context, executemany):
                sent.setdefault(' '.join(statement.split()), parameters)
            event.listen(engine, 'before_cursor_execute', record)
            try:
                assert (await api.get(f'/api/workspaces/{wid}/next', headers=_headers())).status_code == 200
                [(newest, _)] = (await _associated(kernel, wid))[-1:]
                await kernel.runtime.cancel(newest.run_id, _who(kernel.spec_ref.client_id))    # a run's tree and its allocations
                await kernel.runtime._sweep_child_allocations()
            finally:
                event.remove(engine, 'before_cursor_execute', record)
            wanted = {'the runs of the workspace': 'runs.principal ->>', 'the runs of its conversations': 'runs.session_id IN',
                      'the tree of a run': 'runs.root_run_id = %(root_run_id_1)s', 'the allocations of children': 'JOIN reservations ON'}
            async with kernel.host.engine.connect() as conn:
                raw = (await conn.get_raw_connection()).driver_connection
                for what, mark in wanted.items():
                    found = [text for text in sent if mark in text and text.startswith('SELECT') and 'FROM runs' in text]
                    assert found, f'{what}: no statement was sent'
                    for text in found:
                        plan = '\n'.join(row[0] for row in await (await raw.execute('EXPLAIN ' + text, sent[text])).fetchall())
                        for table in ('runs', 'outbox_events', 'reservations'):
                            assert f'Seq Scan on {table}' not in plan, f'{what} reads every row of {table}:\n{plan}'
    run_async(scenario())


async def _associated(kernel, wid):
    actor = _who(kernel.spec_ref.client_id)
    async with kernel.host.units(scope_of(actor)) as uow:
        return await associated_workspace_runs(uow, actor, wid)

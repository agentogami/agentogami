"""reference run 9's hang (2026-10-21): a lock cycle through the client's policy lock and the workspace writer.

The cycle, rebuilt here from the live pg_locks/pg_stat_activity evidence (HANG-ANALYSIS.md section 2) and the code:

- A, an evaluation unit, holds the policy lock SHARED (`current_revision`) and then reads the target build
  (`QualityCaseStarter.current` -> `_target_build` -> `_build`), which takes the workspace writer
  (`WorkspaceStore.writer`, an in-process RLock with no bound, then the bounded OS lock);
- C asks for the policy lock EXCLUSIVE (`lock_exclusive`, publication or a session end) and queues behind A;
- B, the brain's `record_needs` tool, holds the same workspace writer (`BrainNoteDestination.execute`) while its
  host check (`brain_notes.allowed(write=True)`, through `run_coroutine_threadsafe(...).result()`) asks for the
  policy lock SHARED in a unit of its own: Postgres queues that behind C's waiting EXCLUSIVE request.

A waits for B (in Python), B for C (in Postgres), C for A (in Postgres): no one ever ends. Each test bounds its
own wait and breaks the cycle in its cleanup, so a regression fails instead of hanging the suite.
"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from agentogami.contracts import Principal, PrincipalKind, Scope
from agentogami.hosts.product import ProductServices
from agentogami.hosts.quality_starter import QualityCaseStarter
from agentogami.kernel.policy.revisions import current_revision, lock_exclusive
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.advisory import LockBusy
from agentogami.kernel.state.engine import ISOLATION_LEVEL
from agentogami.testing.db import LOCK_NOT_AVAILABLE, isolated_schema, run_async

pytestmark = pytest.mark.postgres

GATE_S = 10.0     # a step that never comes fails the test instead of hanging it
CYCLE_S = 15.0    # every party of the cycle ends well inside this once the waits are bounded


@pytest.fixture(scope="module")
def schema(pg_schema):
    """A schema of its own with the one table `current_revision` reads."""
    with isolated_schema(pg_schema.url) as schema:
        async def create():
            engine = schema.engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(lambda sync: tables.metadata.create_all(sync, tables=[tables.policy_revisions]))
            finally:
                await engine.dispose()
        run_async(create())
        yield schema


def _engine(schema, tag):
    return create_async_engine(schema.url, poolclass=NullPool, isolation_level=ISOLATION_LEVEL,
                               connect_args={"application_name": tag})


async def _until_waiting(watcher, tag):
    """Until a connection tagged `tag` waits on a heavyweight lock (an advisory lock here), or fail."""
    async with watcher.connect() as conn:
        for _ in range(int(GATE_S / 0.01)):
            waiting = (await conn.execute(text(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = :tag AND wait_event_type = 'Lock'"),
                {"tag": tag})).scalar_one()
            await conn.rollback()
            if waiting:
                return
            await asyncio.sleep(0.01)
    raise AssertionError(f"{tag} never waited on a lock")


async def _advisory_held(watcher, tags):
    async with watcher.connect() as conn:
        return (await conn.execute(text(
            "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
            "WHERE l.locktype = 'advisory' AND a.application_name = ANY(:tags)"), {"tags": list(tags)})).scalar_one()


def _who(client_id):
    return Principal(client_id=client_id, tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER,
                     scopes=frozenset({"tasks.write", "workspace.evaluate", "workspace.notes"}))


def _starter(products, workspace_id, root):
    """Just the parts of a QualityCaseStarter its target-build read uses (`_target_build`, `_build`)."""
    starter = QualityCaseStarter.__new__(QualityCaseStarter)
    starter.closing, starter.products = False, products
    starter.scope = SimpleNamespace(workspace_id=workspace_id)
    starter.source = SimpleNamespace(client=SimpleNamespace(root=root))
    starter.request = SimpleNamespace(agent_version=None)
    return starter


def _read_the_build(error):
    """A took the writer and read: this fixture's workspace has no committed build, so the read itself refuses
    (`WorkspaceError`, never the writer's `WorkspaceBusy`)."""
    from brain.ext.workspace import WorkspaceBusy, WorkspaceError
    return (isinstance(error, WorkspaceError) and not isinstance(error, WorkspaceBusy)
            and str(error) == "requires a current committed kernel build")


def _cycle(schema, tmp_path: Path, *, bounded_publisher: bool):
    """Run reference run 9's three parties (the module docstring); (stuck parties, each ended party's exception or None,
    advisory locks left). `bounded_publisher`: C takes the lock with `lock_exclusive` (bounded), else with the raw
    unbounded `pg_advisory_xact_lock`, as `PolicyPublication.publish_revision` and `record_revision` do."""
    from agentogami.kernel.policy.revisions import _LOCK, lock_name
    from agentogami.kernel.state.advisory import advisory_key
    client_id = "c-hang-" + tmp_path.name[-8:]
    who = _who(client_id)
    products = ProductServices(tmp_path)
    workspace_id = products.create(who)
    store = products.owned(who, workspace_id)
    starter = _starter(products, workspace_id, tmp_path)
    scope = Scope(client_id=client_id, tenant_id="t1")
    tags = {name: f"{name}-{tmp_path.name[-8:]}" for name in ("eval", "notes", "publish")}

    async def scenario():
        engines = {name: _engine(schema, tag) for name, tag in tags.items()}
        watcher = schema.engine()
        loop = asyncio.get_running_loop()
        holding, go = asyncio.Event(), asyncio.Event()
        outcomes = {}

        async def evaluation():   # quality_starter.py: _start/current -> current_revision, then _target_build
            async with SqlUnitOfWorkFactory(engines["eval"])(scope) as uow:
                await current_revision(uow)
                holding.set()
                await asyncio.wait_for(go.wait(), GATE_S)
                await starter._target_build(who, uow.session)

        async def publisher():   # pr/skills/session end: lock_exclusive; publish_revision/record_revision: unbounded
            async with SqlUnitOfWorkFactory(engines["publish"])(scope) as uow:
                if bounded_publisher:
                    await lock_exclusive(uow)
                else:
                    await uow.session.execute(_LOCK, {"key": advisory_key(lock_name(client_id))})

        async def allowed():   # brain_notes.py: allowed(write=True) -> its own unit -> current_revision
            async with SqlUnitOfWorkFactory(engines["notes"])(scope) as uow:
                await current_revision(uow)

        def note_write():   # note_destination.py: execute holds store.writer while brain_notes.check() runs
            with store.writer(workspace_id):
                asyncio.run_coroutine_threadsafe(allowed(), loop).result()

        tasks = {}
        try:
            tasks["eval"] = asyncio.create_task(evaluation())
            await asyncio.wait_for(holding.wait(), GATE_S)
            tasks["publish"] = asyncio.create_task(publisher())
            await _until_waiting(watcher, tags["publish"])
            tasks["notes"] = asyncio.create_task(asyncio.to_thread(note_write))
            await _until_waiting(watcher, tags["notes"])
            go.set()
            _, pending = await asyncio.wait(set(tasks.values()), timeout=CYCLE_S)
            stuck = sorted(name for name, task in tasks.items() if task in pending)
            for name, task in tasks.items():
                if task not in pending:
                    outcomes[name] = task.exception()
            left = await _advisory_held(watcher, tags.values())
            return stuck, outcomes, left
        finally:
            # Break a cycle that is still there: the publisher's waiting request is the one Postgres edge a
            # cancel removes; then the notes unit gets its shared lock and the writer comes free.
            if "publish" in tasks and not tasks["publish"].done():
                tasks["publish"].cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            await watcher.dispose()
            for engine in engines.values():
                await engine.dispose()

    return run_async(scenario())


def test_evaluation_build_read_brain_note_write_and_exclusive_policy_waiter_never_deadlock(schema, tmp_path: Path):
    """reference run 9 (HANG-ANALYSIS.md section 2), rebuilt: A holds the policy lock SHARED and reads the target build,
    C waits for the policy lock EXCLUSIVE (bounded, `lock_exclusive`), B holds the workspace writer and waits for the
    policy lock SHARED. All three end within the bound with no advisory lock left behind. C, who asked first, is the
    one refused (its 2 s end first); then B gets its shared lock, frees the writer, and A reads its build.
    Plant: an unbounded wait at every edge (the code before this fix): the cycle never ends and the test fails at its
    bound (the cleanup cancels C, which breaks the cycle)."""
    stuck, outcomes, left = _cycle(schema, tmp_path, bounded_publisher=True)
    assert stuck == [], f"deadlock: {stuck} never ended (reference run 9); ended: {outcomes}"
    assert isinstance(outcomes["publish"], LockBusy), outcomes
    assert outcomes["notes"] is None and _read_the_build(outcomes["eval"]), outcomes
    assert left == 0


def test_the_cycle_ends_with_an_unbounded_exclusive_waiter_by_the_reader_and_build_bounds_alone(schema, tmp_path: Path):
    """Review MINOR-6: C waits EXCLUSIVE with no bound (`publish_revision`, `record_revision`). The other two bounds
    break the cycle by themselves: B's shared request, queued behind C, is refused (`LockBusy`) after 2 s, which frees
    the writer, so A reads its build (or, when its own bounded writer wait ran out first, is refused `WorkspaceBusy`);
    A's unit ends, C gets its lock and commits. The publisher is never the one refused.
    Plant: B's shared wait unbounded and A's writer wait unbounded: nobody ends."""
    from brain.ext.workspace import WorkspaceBusy
    stuck, outcomes, left = _cycle(schema, tmp_path, bounded_publisher=False)
    assert stuck == [], f"deadlock: {stuck} never ended (reference run 9); ended: {outcomes}"
    assert outcomes["publish"] is None, outcomes
    assert isinstance(outcomes["notes"], LockBusy), outcomes
    assert _read_the_build(outcomes["eval"]) or isinstance(outcomes["eval"], WorkspaceBusy), outcomes
    assert left == 0


def test_evaluation_build_read_answers_busy_instead_of_waiting_for_a_held_workspace_writer(tmp_path: Path):
    """The cause, on its own: the evaluation reads its target build while its unit holds the policy lock, so it must
    never wait without a bound for the workspace writer, whose holder may itself be waiting for the policy lock
    (`current_revision`'s rule: an authority reader never waits for a transaction needing that lock, including via
    another session). A writer held by another thread of the same process makes the read answer the writer's existing
    retryable busy ('s bounded OS-lock refusal; a busy resource waits 2 s) instead of blocking.
    Plant: `_build` takes `store.writer` with its unbounded in-process wait: the read never answers."""
    from brain.ext.workspace import WorkspaceBusy
    who = _who("c-busy-" + tmp_path.name[-8:])
    products = ProductServices(tmp_path)
    workspace_id = products.create(who)
    store = products.owned(who, workspace_id)
    starter = _starter(products, workspace_id, tmp_path)
    holding, release = threading.Event(), threading.Event()

    def note_write():
        with store.writer(workspace_id):
            holding.set()
            release.wait(GATE_S)

    holder = threading.Thread(target=note_write, daemon=True)
    holder.start()
    assert holding.wait(GATE_S)
    answered = []
    reader = threading.Thread(target=lambda: answered.append(_answer(starter._build, who)), daemon=True)
    try:
        reader.start()
        reader.join(GATE_S)
        assert answered, "the build read is still waiting for the held workspace writer"
    finally:
        release.set()
        holder.join(GATE_S)
        reader.join(GATE_S)
    [error] = answered
    assert isinstance(error, WorkspaceBusy) and str(error) == "retryable: workspace writer busy"


def _answer(call, *args):
    try:
        return call(*args)
    except Exception as error:  # noqa: BLE001 - the test reads it
        return error


# --- defence in depth: every wait for the policy lock and the task-controls lock is bounded -------------

def _held_against(schema, tag, hold, contend):
    """`hold(uow)` takes a lock in one unit and keeps it; `contend(uow)` then asks for a conflicting one in another.
    Returns (the contender's error, the seconds it waited, its lock_timeout after a granted lock in a third unit)."""
    async def scenario():
        engine = _engine(schema, tag)
        units = SqlUnitOfWorkFactory(engine)
        scope = Scope(client_id="c-" + tag, tenant_id="t1")
        holding, release = asyncio.Event(), asyncio.Event()

        async def holder():
            async with units(scope) as uow:
                await hold(uow)
                holding.set()
                await asyncio.wait_for(release.wait(), GATE_S)

        async def contender():
            async with units(scope) as uow:
                await contend(uow)

        task = asyncio.create_task(holder())
        try:
            await asyncio.wait_for(holding.wait(), GATE_S)
            started = loop_time()
            try:
                await asyncio.wait_for(contender(), GATE_S)
            except asyncio.TimeoutError:
                return "still waiting", loop_time() - started, None
            except Exception as error:  # noqa: BLE001 - the test reads it
                refused = error
            else:
                refused = None
            waited = loop_time() - started
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        async with units(scope) as uow:   # a granted lock leaves the caller's own lock_timeout as it was
            await uow.session.execute(text("SET LOCAL lock_timeout = '7s'"))
            await contend(uow)
            after = (await uow.session.execute(text("SHOW lock_timeout"))).scalar_one()
        await engine.dispose()
        return refused, waited, after

    def loop_time():
        return asyncio.get_running_loop().time()

    return run_async(scenario())


def _lock_timeout(error):
    """The typed refusal of a bounded advisory-lock wait, raised from the store's lock timeout (SQLSTATE 55P03)."""
    return (isinstance(error, LockBusy) and isinstance(error.__cause__, DBAPIError)
            and getattr(error.__cause__.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE)


def test_policy_reader_behind_an_exclusive_holder_is_refused_busy_within_the_bound(schema, tmp_path):
    """`current_revision` waits at most 's 2 s for the policy lock, then the store's lock timeout (55P03, raised as
    the typed `LockBusy`, which admission answers ResourceBusy) rolls its unit back. Plant: no lock_timeout around the shared lock (it waits)."""
    refused, waited, after = _held_against(schema, "pr-" + tmp_path.name[-8:], lock_exclusive, current_revision)
    assert _lock_timeout(refused), refused
    assert 1.5 <= waited < 6, waited
    assert after == "7s"


def test_policy_exclusive_waiter_behind_a_reader_is_refused_busy_within_the_bound(schema, tmp_path):
    """`lock_exclusive` (session ending, PR, skills) waits at most 2 s behind a reader. Plant: an unbounded wait, which
    also queues every later reader behind it."""
    refused, waited, after = _held_against(schema, "px-" + tmp_path.name[-8:], current_revision, lock_exclusive)
    assert _lock_timeout(refused), refused
    assert 1.5 <= waited < 6, waited
    assert after == "7s"


def test_task_controls_lock_behind_its_holder_is_refused_busy_within_the_bound(schema, tmp_path):
    """`TaskControls.lock` (the evaluation's 617984 held it) waits at most 2 s for the task-controls lock.
    Plant: the task-controls advisory lock taken without a bound."""
    from agentogami.hosts.task_controls import TaskControls
    controls = TaskControls(authority=None, config=None, clock=None)
    refused, waited, after = _held_against(schema, "tc-" + tmp_path.name[-8:], controls.lock, controls.lock)
    assert _lock_timeout(refused), refused
    assert 1.5 <= waited < 6, waited
    assert after == "7s"


def test_every_world_store_unit_of_a_prepare_bounds_its_lock_waits(schema, tmp_path):
    """reference run 9's 617985/617986: `TestWorldHost._prepare` bounds only its outer connection (lock_timeout 10s), while
    `_prepare_serial` opens nested world-store units (`_guard`, `reserve_world`, `compare_world`) on connections of their
    own, which waited without a bound. Every world-store unit's first step, its authorize hook, now bounds the unit's lock
    waits with the same 10 s. Plant: the hook leaves the connection's lock_timeout at 0 (no bound)."""
    from agentogami.hosts.test_world import TestWorldHost
    host = TestWorldHost.__new__(TestWorldHost)
    seen = []

    async def authorize(connection, scope, record, **options):
        seen.append((await connection.execute(text("SHOW lock_timeout"))).scalar_one())

    host._authorize = authorize
    host.store = SimpleNamespace(_engine=None)

    async def scenario():
        engine = schema.engine()
        try:
            async with engine.begin() as connection:
                store = host._store_for(SimpleNamespace(), mode='live', worker='worker-a', generation=1)
                await store._authorize(connection, None)
        finally:
            await engine.dispose()

    run_async(scenario())
    assert seen == ["10s"]


def _busy_lines(caplog):
    """The structured busy-refusal lines (re-look I-1(d)), as {key: value} dicts."""
    found = []
    for record in caplog.records:
        message = record.getMessage()
        if message.startswith("busy refusal:"):
            found.append(dict(part.split("=", 1) for part in message[len("busy refusal:"):].split()))
    return found


def test_a_busy_lock_refusal_logs_one_line_naming_the_lock_the_wait_and_the_caller(schema, tmp_path, caplog):
    """Re-look I-1(d) of reference run 9's hang fix: a live run must measure contention, so each bounded lock wait
    that runs out logs ONE line: which lock (and mode), how long it waited (ms) and where it was asked for (the first
    caller outside the lock helpers). Plant: the refusal is raised with no line."""
    caplog.set_level("INFO", logger="agentogami.kernel.state.advisory")

    async def asked_by_a_reader(uow):
        await current_revision(uow)

    refused, waited, _ = _held_against(schema, "lg-" + tmp_path.name[-8:], lock_exclusive, asked_by_a_reader)
    assert _lock_timeout(refused), refused
    [line] = _busy_lines(caplog)
    assert line["lock"] == "policy" and line["mode"] == "shared", line
    assert 1500 <= int(line["waited_ms"]) <= waited * 1000 + 50, (line, waited)
    assert line["where"].endswith(":asked_by_a_reader"), line


def test_a_busy_workspace_writer_logs_one_line_naming_the_lock_the_wait_and_the_caller(tmp_path, caplog):
    """The same line for the workspace writer's bounded wait (`WorkspaceStore.writer(bounded=True)`)."""
    from brain.ext.workspace import WorkspaceBusy
    caplog.set_level("INFO", logger="brain.ext.workspace")
    who = _who("c-wlog-" + tmp_path.name[-8:])
    products = ProductServices(tmp_path)
    workspace_id = products.create(who)
    store = products.owned(who, workspace_id)
    holding, release = threading.Event(), threading.Event()

    def note_write():
        with store.writer(workspace_id):
            holding.set()
            release.wait(GATE_S)

    holder = threading.Thread(target=note_write, daemon=True)
    holder.start()
    assert holding.wait(GATE_S)

    def bounded_reader():
        with store.writer(workspace_id, bounded=True, timeout_s=0.2):
            pass

    try:
        error = _answer(bounded_reader)
    finally:
        release.set()
        holder.join(GATE_S)
    assert isinstance(error, WorkspaceBusy), error
    [line] = _busy_lines(caplog)
    assert line["lock"] == "workspace-writer" and 150 <= int(line["waited_ms"]) < 2000, line
    assert line["where"].endswith(":bounded_reader"), line

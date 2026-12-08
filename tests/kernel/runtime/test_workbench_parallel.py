"""RF-19b (final review M3): parallel calls on one workbench, in one model response.

The brain's next prompt asks it to make independent calls together, so two workbench calls in one response will be common.
Each pair below runs on one workbench whose calls overlap (each run sleeps), and every call must end either succeeded or
cleanly refused before any effect: never an uncertain outcome that stops the design conversation for reconciliation.

The sandbox tests run against the real local image, as tests/kernel/runtime/test_run_code.py does (`docker` mark).
"""
import asyncio
from uuid import uuid4

import httpx
import pytest

from execute_harness import Call, StreamCensus, Turn
from test_workbench import WID, bench, bench_id, bench_rig, files, operations
from test_tasks import tool_returns

SLEEP = "import time\ntime.sleep(2)\nprint('{tag}')\n"


def _code(tag):
    return SLEEP.format(tag=tag)


def _argv(tag):
    return ['python', '-c', f"import time; time.sleep(2); print('{tag}')"]


def _bridge(task, tag):
    return (f"from agentogami_tools import call\nimport time\ntime.sleep(1)\n"
            f"print(call('ws_write', task={task!r}, path='work/{tag}.txt', content='{tag}', base_hash=None))\n"
            f"time.sleep(1)\nprint('{tag}')\n")


PAIRS = {
    'run_code+run_code': lambda task: [('run_code', {'task': task, 'code': _code('A')}),
                                       ('run_code', {'task': task, 'code': _code('B')})],
    'run_in_sandbox+run_in_sandbox': lambda task: [('run_in_sandbox', {'task': task, 'argv': _argv('A')}),
                                                   ('run_in_sandbox', {'task': task, 'argv': _argv('B')})],
    'run_in_sandbox+ws_write': lambda task: [('run_in_sandbox', {'task': task, 'argv': _argv('A')}),
                                             ('ws_write', {'task': task, 'path': 'work/w.txt', 'content': 'w'})],
    'run_code+ws_write': lambda task: [('run_code', {'task': task, 'code': _code('A')}),
                                       ('ws_write', {'task': task, 'path': 'work/w.txt', 'content': 'w'})],
    'bridge_write+run_code': lambda task: [('run_code', {'task': task, 'code': _bridge(task, 'bridged')}),
                                           ('run_code', {'task': task, 'code': _code('B')})],
    'bridge_write+run_in_sandbox': lambda task: [('run_code', {'task': task, 'code': _bridge(task, 'bridged')}),
                                                 ('run_in_sandbox', {'task': task, 'argv': _argv('B')})],
}


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('pair', sorted(PAIRS))
def test_parallel_workbench_calls_never_end_uncertain(runtime_db, monkeypatch, tmp_path, pair):
    """Calls of one model response on one workbench: dispatch holds the run's admission lock from admission to outcome COMMIT
    (kernel/dispatch/capability.py, code_bridge.admission_lock; a run_code's own bridge calls borrow it), so they run one after
    another and every call succeeds. Measured before RF-19b too: the sandbox runs never overlapped."""
    import time
    from agentogami.hosts.task_files import TaskFilePreflight
    from agentogami.hosts.task_sandbox import _TaskSandboxRoute
    spans = []
    for owner, name in ((_TaskSandboxRoute, 'run'), (TaskFilePreflight, 'check')):
        original = getattr(owner, name)

        async def timed(self, *args, _original=original, _name=name, **kwargs):
            start = time.monotonic()
            try:
                return await _original(self, *args, **kwargs)
            finally:
                spans.append((_name, round(start, 2), round(time.monotonic(), 2)))
        monkeypatch.setattr(owner, name, timed)
    rig, _ = bench_rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    bench(rig, [[('ws_write', {'task': task, 'path': 'work/seed.txt', 'content': 'seed'})]])   # the workbench exists
    spans.clear()
    run = bench(rig, [PAIRS[pair](task)])
    rows = operations(runtime_db, run)
    said = '\n'.join(map(str, tool_returns(rig, run)))
    statuses = sorted(row['status'] for row in rows)
    runs = sorted((start, end) for name, start, end in spans if name == 'run')
    assert all(earlier[1] <= later[0] for earlier, later in zip(runs, runs[1:])), (pair, spans)   # never overlapping
    assert all(status == 'succeeded' for status in statuses), (pair, statuses, said, rig.code_errors)
    assert rig.result(run).status.value == 'completed', (pair, statuses, said)
    assert 'work/seed.txt' in files(rig)


# Two runs on one workbench: admission's per-resource intent admits one EXECUTE per workbench at a time.
CROSS_RUNS = {
    'run_in_sandbox|run_in_sandbox': lambda task: ([('run_in_sandbox', {'task': task, 'argv': _argv('A')})],
                                                   [('run_in_sandbox', {'task': task, 'argv': _argv('B')})]),
    'run_code|run_in_sandbox': lambda task: ([('run_code', {'task': task, 'code': _code('A')})],
                                             [('run_in_sandbox', {'task': task, 'argv': _argv('B')})]),
    'run_code|run_code': lambda task: ([('run_code', {'task': task, 'code': _code('A')})],
                                       [('run_code', {'task': task, 'code': _code('B')})]),
}
# A run and another conversation's write that commits while the run is staging (before its launch intent).
CROSS_WRITES = {
    'run_in_sandbox|ws_write': lambda task: ([('run_in_sandbox', {'task': task, 'argv': _argv('A')})],
                                             [('ws_write', {'task': task, 'path': 'work/w.txt', 'content': 'w'})]),
    'run_code|ws_write': lambda task: ([('run_code', {'task': task, 'code': _code('A')})],
                                       [('ws_write', {'task': task, 'path': 'work/w.txt', 'content': 'w'})]),
}
BUSY = '{"error": "resource is busy; retry later"}'
MOVED = "Another call changed the workbench's files while this run was being prepared, so nothing ran."


def _two_conversations(rig, first, second):
    """Two design conversations of the same workspace run at the same time: the designer's `brain:<workspace>` and a fresh
    conversation continued from an earlier turn of it (two browser tabs on one agent). Each makes one workbench call; the
    scripted model answers the first request with `first` and the second with `second`. Returns both run ids."""
    from sqlalchemy import update
    from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
    from agentogami.testing.workspace_registration import register_fixture_workspace
    source = bench(rig, [])
    rig.db.execute(update(tables.runs).where(tables.runs.c.run_id == source).values(status='limit_reached',
                                                                                  limit_reason='context'))
    rig.turns[:] = [Turn(calls=tuple(Call(tool, args) for tool, args in first)),
                    Turn(calls=tuple(Call(tool, args) for tool, args in second)), Turn(text='done'), Turn(text='done')]
    rig.census = StreamCensus(rig.turns)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            runtime._continuation_note = runtime._assembler.continuation_note
            principal = rig.principal()
            attribution = await register_fixture_workspace(SqlUnitOfWorkFactory(engine), principal, WID)
            ran = [await runtime._continue_fresh(source, principal, 'Go on.', 'fresh-' + uuid4().hex),
                   await runtime._start_authenticated(principal, rig.session_id, 'And this.', 'bench-' + uuid4().hex,
                                                      _workspace=attribution)]
            leases = await runtime.claim('bench', 2)
            assert len(leases) == 2
            await asyncio.gather(*(runtime.execute(lease) for lease in leases))
            return ran
    return rig.db.run(go)


def _outcome(rig, db, run):
    """(the conversation's operations as (tool, status), what its tool calls returned)."""
    return [(row['tool'], row['status']) for row in operations(db, run)], [str(item) for item in tool_returns(rig, run)]


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('pair', sorted(CROSS_RUNS))
def test_two_design_conversations_running_code_on_one_workbench(runtime_db, monkeypatch, tmp_path, pair):
    """Calls of ONE run never overlap (dispatch holds the run's admission lock from admission to outcome COMMIT); two runs of
    the same workspace do. Exactly one conversation's run is admitted and succeeds with its own output; the other
    conversation's call is refused by admission before any effect, with "resource is busy; retry later" and no operation."""
    rig, _ = bench_rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    bench(rig, [[('ws_write', {'task': task, 'path': 'work/seed.txt', 'content': 'seed'})]])
    runs = _two_conversations(rig, *CROSS_RUNS[pair](task))
    outcomes = [_outcome(rig, runtime_db, run) for run in runs]
    ran = [index for index, (ops, _) in enumerate(outcomes) if ops]
    assert len(ran) == 1, (pair, outcomes)
    winner, loser = outcomes[ran[0]], outcomes[1 - ran[0]]
    [(tool, status)] = winner[0]
    [said] = winner[1]
    assert status == 'succeeded' and ("'stdout_excerpt': 'A\\n'" in said or "'stdout_excerpt': 'B\\n'" in said), (pair, winner)
    assert loser == ([], [BUSY]), (pair, loser)
    assert [rig.result(run).status.value for run in runs] == ['completed'] * 2, (pair, outcomes)


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.parametrize('pair', sorted(CROSS_WRITES))
def test_another_conversations_write_during_staging_refuses_the_run_cleanly(runtime_db, monkeypatch, tmp_path, pair):
    """The order is fixed: the other conversation's ws_write waits until the run is staging its files, and the run waits in
    staging until that write has succeeded (both gates scoped to this test's own workbench). Then the outcome is exact: the
    write conversation's ws_write succeeds, and the run conversation's call is refused before its launch intent with the
    "nothing ran" reason (MOVED), a no-effect failure with no journal row.
    Never uncertain, never a no-effect failure beside a begun intent (review F1)."""
    from sqlalchemy import select
    from agentogami.contracts import Scope
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    from agentogami.hosts.tasks import TaskPreflight
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    staging = asyncio.Event()
    read_blob, prepare = SandboxOutputs.read_blob, TaskPreflight.prepare

    async def staged_after_the_write(self, principal, file):
        staging.set()

        async def written():
            while True:
                async with self.units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
                    # Scoped to THIS test's client and workbench: the module's database keeps earlier tests' rows.
                    if (await uow.session.execute(select(tables.operations.c.op_id).where(
                            *in_scope(tables.operations, uow.scope), tables.operations.c.tool == 'ws_write',
                            tables.operations.c.status == 'succeeded', tables.operations.c.args['task'].astext == task,
                            tables.operations.c.args['path'].astext == 'work/w.txt'))).first():
                        return
                await asyncio.sleep(0.05)
        await asyncio.wait_for(written(), 20)
        return await read_blob(self, principal, file)

    async def write_once_staging(self, identity, spec, context, registry, args=None):
        if spec.name == 'ws_write' and (args or {}).get('path') == 'work/w.txt':
            await asyncio.wait_for(staging.wait(), 20)   # before its preparation opens a unit: it holds no lock meanwhile
        return await prepare(self, identity, spec, context, registry, args)
    monkeypatch.setattr(SandboxOutputs, 'read_blob', staged_after_the_write)
    monkeypatch.setattr(TaskPreflight, 'prepare', write_once_staging)
    rig, _ = bench_rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    bench(rig, [[('ws_write', {'task': task, 'path': 'work/seed.txt', 'content': 'seed'})]])
    staging.clear()
    runs = _two_conversations(rig, *CROSS_WRITES[pair](task))
    outcomes = {ops[0][0] if ops else None: (ops, said) for ops, said in (_outcome(rig, runtime_db, run) for run in runs)}
    run_tool = pair.split('|')[0]
    assert set(outcomes) == {run_tool, 'ws_write'}, outcomes
    assert outcomes['ws_write'][0] == [('ws_write', 'succeeded')], outcomes
    ops, said = outcomes[run_tool]
    [row] = [row for run in runs for row in operations(runtime_db, run) if row['tool'] == run_tool]
    assert ops == [(run_tool, 'failed')] and len(said) == 1 and MOVED in said[0], outcomes
    assert _journal(runtime_db, row['op_id']) == []                  # refused before its launch intent
    assert [rig.result(run).status.value for run in runs] == ['completed'] * 2, outcomes
    assert 'work/w.txt' in files(rig)


@pytest.mark.postgres
@pytest.mark.docker
def test_a_workbench_run_in_sandbox_finishes_when_another_conversation_writes_during_it(runtime_db, monkeypatch, tmp_path):
    """RF-19b (final review M3), the write landing AFTER the launch: another design conversation's ws_write commits a new
    work/ file while the workbench's run_in_sandbox runs. Before, its promotion compared the whole input list and revision,
    refused, and the finished run ended uncertain; now a workbench run keeps the launch snapshot as its proof (as run_code
    does), and succeeds. The write here is the store's own rows, committed between the run and its promotion."""
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    rig, _ = bench_rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    bench(rig, [[('ws_write', {'task': task, 'path': 'work/seed.txt', 'content': 'seed'})]])
    promote = SandboxOutputs.promote

    async def written_meanwhile(self, principal, req, outputs, scratch):
        await _another_conversation_writes(self.units, task, 'work/other.txt')   # committed before the promotion
        return await promote(self, principal, req, outputs, scratch)
    monkeypatch.setattr(SandboxOutputs, 'promote', written_meanwhile)
    run = bench(rig, [[('run_in_sandbox', {'task': task, 'argv': _argv('A')})]])
    rows = [row for row in operations(runtime_db, run) if row['tool'] == 'run_in_sandbox']
    assert [row['status'] for row in rows] == ['succeeded'], rig.code_errors
    assert rig.result(run).status.value == 'completed'
    assert {'work/seed.txt', 'work/other.txt'} <= set(files(rig))


async def _another_conversation_writes(units, task, path):
    """What another design conversation's ws_write leaves, committed in its own unit: a new current file in the workbench's
    list and the next files revision (the store's own rows, in the shape Workspace.write_many writes them)."""
    from sqlalchemy import insert, select, update
    from agentogami.hosts.task_schema import files as files_table, workspaces
    async with units.sessionmaker.kw['bind'].begin() as conn:
        seed = dict((await conn.execute(select(files_table).where(files_table.c.task_id == task,
            files_table.c.path == 'work/seed.txt'))).mappings().one())
        state = dict((await conn.execute(select(workspaces).where(workspaces.c.task_id == task))).mappings().one())
        other = {**seed, 'file_id': 'other-' + uuid4().hex, 'path': path, 'write_key': 'w-' + uuid4().hex,
                 'files_revision': state['files_revision'] + 1}
        await conn.execute(insert(files_table).values(**other))
        await conn.execute(update(workspaces).where(workspaces.c.task_id == task).values(
            manifest={**state['manifest'], path: other['file_id']},
            files_revision=state['files_revision'] + 1, revision=state['revision'] + 1))


def _journal(db, op_id):
    from sqlalchemy import select
    from agentogami.capabilities.exec.journal import journal
    return [dict(row._mapping) for row in db.execute(select(journal).where(journal.c.op_id == op_id))]


@pytest.mark.postgres
@pytest.mark.docker
def test_files_moved_after_the_launch_intent_never_leave_a_no_effect_failure_beside_a_begun_journal(
        runtime_db, monkeypatch, tmp_path):
    """RF-19b review F1 (reproduces the reviewer's probe with a real move): another conversation's write commits AFTER
    journal.begin, so the launch's post-intent authority recheck sees the workbench's files moved. Past the intent the
    "nothing ran" refusal is not true: the operation is not recorded as a no-effect failure (which would leave the journal
    row `begun` for good and block the workspace's deletion); the journal and the recovery rule decide it, exactly as before
    RF-19b (I7: it stays unknown and the run stops for reconciliation)."""
    from agentogami.capabilities.exec.journal import ExecutionJournal
    rig, _ = bench_rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    bench(rig, [[('ws_write', {'task': task, 'path': 'work/seed.txt', 'content': 'seed'})]])
    begin = ExecutionJournal.begin
    moved = []

    async def begin_then_move(self, *args, **kwargs):
        ref = await begin(self, *args, **kwargs)        # the launch intent is committed
        await _another_conversation_writes(self.units, task, 'work/other.txt')
        moved.append(ref)
        return ref
    monkeypatch.setattr(ExecutionJournal, 'begin', begin_then_move)
    from agentogami.contracts import GuardViolation
    with pytest.raises(GuardViolation, match='workbench files changed'):   # run-deciding: the harness re-raises it
        bench(rig, [[('run_code', {'task': task, 'code': "print('NEVER-SEEN')"})]])
    assert len(moved) == 1
    [run] = [row['run_id'] for row in runtime_db.rows(
        'runs', "client_id=:c AND session_id=:s AND status='needs_reconciliation'", {'c': rig.client_id, 's': rig.session_id})]
    [row] = [row for row in operations(runtime_db, run) if row['tool'] == 'run_code']
    [intent] = _journal(runtime_db, row['op_id'])
    assert intent['state'] == 'begun' and intent['result'] is None
    assert row['status'] == 'unknown', row['status']                 # never 'failed' (no effect) beside a begun intent
    said = '\n'.join(map(str, tool_returns(rig, run)))
    assert 'so nothing ran' not in said and 'could not start' not in said, said
    assert rig.result(run).status.value == 'needs_reconciliation'


@pytest.mark.postgres
@pytest.mark.docker
def test_a_refusal_before_the_launch_intent_leaves_no_journal_row_and_never_blocks_deleting_the_workspace(
        runtime_db, monkeypatch, tmp_path):
    """RF-19b review F1, the other side: the files move while the run is staging, BEFORE journal.begin. That run is the clean
    no-effect refusal the model can act on, no journal row exists for it, and the exec custodian finds nothing busy, so the
    workspace can still be deleted (review C1 holds)."""
    from agentogami.hosts import exec_erasure
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from agentogami.testing.workspace_registration import register_fixture_workspace
    from agentogami.contracts import Scope
    from test_exec_erasure import Probe
    rig, _ = bench_rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    bench(rig, [[('ws_write', {'task': task, 'path': 'work/seed.txt', 'content': 'seed'})]])
    read_blob = SandboxOutputs.read_blob
    moved = []

    async def staging_then_move(self, principal, file):
        if not moved:
            await _another_conversation_writes(self.units, task, 'work/other.txt')
            moved.append(file.path)
        return await read_blob(self, principal, file)
    monkeypatch.setattr(SandboxOutputs, 'read_blob', staging_then_move)
    run = bench(rig, [[('run_code', {'task': task, 'code': "print('NEVER-SEEN')"})]])
    assert moved
    [row] = [row for row in operations(runtime_db, run) if row['tool'] == 'run_code']
    assert row['status'] == 'failed' and _journal(runtime_db, row['op_id']) == []
    said = '\n'.join(map(str, tool_returns(rig, run)))
    assert "Another call changed the workbench's files while this run was being prepared, so nothing ran." in said, said
    assert rig.result(run).status.value == 'completed'
    principal = rig.principal()

    async def census(engine):
        units = SqlUnitOfWorkFactory(engine)
        binding = await register_fixture_workspace(units, principal, WID)
        async with units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
            return await exec_erasure.exec_census(uow, binding, Probe())
    found = runtime_db.run(census)                                    # raises CustodyRefused(busy) for a begun row
    assert row['op_id'] not in found.op_ids

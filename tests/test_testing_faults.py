"""The crash harness's subprocess kill (spec 00 §4 `agentogami/testing/faults/`, row 00.8 as amended by
work item 02.12, whose kill test is its first user).

A child process marks a point with `park(barrier)`; the parent waits for the barrier, kills the child
hard there and reaps it. The work after the barrier never happens, and a barrier that never appears
fails the test at a bounded deadline instead of passing (spec 00 L79: "It never passes vacuously").

T00.4 (`test_crash_point_kills_worker_at_each_F`) drives the real F1-F6 hooks from spec 03's B4
fixture, stopping after the kill and store inspection; B4 owns the recovery matrix.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from agentogami.testing.faults import KILLED, kill_at_barrier, spawn_child

# The child runs its async code with `run_async`, as every sync entry point of the kernel does (
# rule 5), and parks at the barrier from inside it. Without the kill it would go on after `PARK_S`.
CHILD = r"""
import asyncio, os
from pathlib import Path
from agentogami.kernel.state.event_loop import run_async
from agentogami.testing.faults import park

async def main():
    Path(os.environ["CHILD_BEFORE"]).write_text(type(asyncio.get_running_loop()).__name__)
    park(os.environ["CHILD_BARRIER"], seconds=float(os.environ["CHILD_PARK_S"]))
    Path(os.environ["CHILD_AFTER"]).write_text("the work after the barrier ran")

run_async(main())
"""
PARK_S = 2.0  # a missed kill would write the after-file this long after the barrier


def _never_appears(path: Path, *, within: float) -> bool:
    """Whether `path` stays absent for `within` seconds (a bounded wait for a non-event)."""
    end = time.monotonic() + within
    while time.monotonic() < end:
        if path.exists():
            return False
        time.sleep(0.05)
    return not path.exists()


@pytest.mark.slow
def test_the_harness_kills_the_child_at_its_barrier(tmp_path: Path) -> None:
    """The child reaches the barrier, is killed there and reaped; the work after the barrier never
    happens. On Windows a venv's python.exe is a launcher that runs the interpreter as its own child,
    so this also proves the kill reaches the interpreter: a surviving one would write the after-file."""
    before, barrier, after = tmp_path / "before", tmp_path / "barrier", tmp_path / "after"
    child = spawn_child(
        CHILD,
        env={
            "CHILD_BEFORE": str(before),
            "CHILD_BARRIER": str(barrier),
            "CHILD_AFTER": str(after),
            "CHILD_PARK_S": str(PARK_S),
        },
    )
    kill_at_barrier(child, barrier, what="the child at its barrier")

    assert child.returncode is not None  # reaped
    assert barrier.exists()
    assert before.read_text() == asyncio.SelectorEventLoop.__name__  # run_async's loop, on Windows too
    assert _never_appears(after, within=PARK_S + 1.0), "the work after the barrier ran: the kill missed"


def test_a_barrier_never_reached_fails_at_the_deadline(tmp_path: Path) -> None:
    """A crash point the child never reaches fails the test with a clear message at a bounded deadline,
    and the child is still killed and reaped."""
    child = spawn_child("import time\ntime.sleep(60)\n")
    with pytest.raises(AssertionError, match=r"deadline \(0.5s\) waiting for a barrier nobody writes"):
        kill_at_barrier(child, tmp_path / "never", what="a barrier nobody writes", deadline=0.5)
    assert child.returncode is not None


def test_a_child_that_dies_before_its_barrier_fails_at_once(tmp_path: Path) -> None:
    """A child that exits before its barrier fails the wait at once, with its stderr, instead of
    waiting out the deadline."""
    child = spawn_child("raise SystemExit('boom before the barrier')\n")
    started = time.monotonic()
    with pytest.raises(AssertionError, match=r"(?s)exited early.*boom before the barrier"):
        kill_at_barrier(child, tmp_path / "never", what="the barrier", deadline=30.0)
    assert time.monotonic() - started < 20.0
    assert child.returncode is not None


@pytest.mark.parametrize('returncode,cleanup_fails,has_marker,diagnostic_fails', [
    (None, False, True, False), (17, False, True, False), (None, True, True, False),
    (None, False, False, False), (None, False, True, True),
])
def test_reference_first_restart_wait_keeps_diagnostics_and_original_exception(
    tmp_path, monkeypatch, capsys, returncode, cleanup_fails, has_marker, diagnostic_fails,
):
    from types import SimpleNamespace
    from agentogami.testing.reference import harness as reference
    original = AssertionError('controlled first wait failure')
    events = []
    child = SimpleNamespace(returncode=returncode)
    def poll():
        events.append(('poll', child.returncode))
        return child.returncode
    child.poll = poll
    output = b'private child stdout'
    errors = (b'private child stderr\n'
              b'REFERENCE restart phase=imports_complete elapsed=0.010000 pid=123\n'
              b'REFERENCE restart phase=private_payload elapsed=0.020000 pid=123\n')
    marker = tmp_path / 'kill-1.startup'
    if has_marker:
        marker.write_bytes(errors + b'private' * 2000
                           + b'\nREFERENCE restart phase=read_enter elapsed=0.020000 pid=123\n')
    def reap(actual):
        assert actual is child
        events.append(('reap', child.returncode))
        marker.unlink(missing_ok=True)  # phase capture must precede cleanup/removal, never use the pipes
        if cleanup_fails:
            raise RuntimeError('private cleanup failure')
        child.returncode = KILLED
        return output, errors
    def first_wait(*args, **kwargs):
        assert 'deadline' not in kwargs, 'restart wait must retain the existing default deadline'
        assert kwargs['child'] is child
        raise original
    monkeypatch.setattr(reference, 'spawn_child', lambda *args, **kwargs: child)
    monkeypatch.setattr(reference, 'wait_for', first_wait)
    monkeypatch.setattr(reference, 'kill_and_reap', reap)
    if diagnostic_fails:
        class BrokenStderr:
            def write(self, value):
                raise OSError('private diagnostic failure')
        monkeypatch.setattr(reference, 'sys', SimpleNamespace(stderr=BrokenStderr()))
    rig = reference.ReferenceKernel.__new__(reference.ReferenceKernel)
    rig._dir, rig._kills, rig._observed_read, rig.crash_log = tmp_path, 0, None, []
    rig._worker_environ = lambda barrier: {}
    with pytest.raises(AssertionError) as caught:
        rig.kill_worker()
    assert caught.value is original and original.args == ('controlled first wait failure',)
    captured = capsys.readouterr().err
    diagnostic = rig.crash_log[0] if diagnostic_fails else captured.rstrip('\n')
    assert f'child_alive_before_cleanup={returncode is None}' in diagnostic
    assert f'rc_before_cleanup={returncode}' in diagnostic
    assert f'cleanup_failed={cleanup_fails}' in diagnostic
    assert events == [('poll', returncode), ('reap', returncode)]
    assert rig.crash_log == [diagnostic]
    assert bool(captured) is not diagnostic_fails
    if has_marker:
        assert 'phase=imports_complete elapsed=0.010000 pid=123' in diagnostic
    else:
        assert 'phase=' not in diagnostic, 'never fall back to arbitrary stderr on missing sidecar'
    if not cleanup_fails:
        assert f'stdout_bytes={len(output)}' in diagnostic and f'stderr_bytes={len(errors)}' in diagnostic
        assert child.returncode == KILLED
    assert 'private' not in diagnostic


def test_reference_restart_phase_parser_bounds_unknown_malformed_and_oversized_records():
    from agentogami.testing.reference import harness as reference
    records = [f'REFERENCE restart phase=read_enter elapsed=0.{index:06d} pid=123' for index in range(20)]
    invalid = (
        b'REFERENCE restart phase=private_payload elapsed=0.000000 pid=123\n'
        b'REFERENCE restart phase=startup elapsed=nan pid=123\n'
        b'REFERENCE restart phase=startup elapsed=0.000000 pid=123 private\n'
        b'REFERENCE restart phase=startup elapsed=0.000000 pid=123456789012345678901\n'
        b'REFERENCE restart phase=startup elapsed=1234567890123.000000 pid=123\n'
    )
    assert reference._restart_phases(invalid) == ()
    assert reference._restart_phases(b'REFERENCE restart phase=startup elapsed=0.000000 pid=123') == ()
    payload = b'private' * 20_000 + b'\n' + '\n'.join(records).encode('ascii') + b'\n' + invalid
    parsed = reference._restart_phases(payload)
    assert parsed == tuple(records[-8:])
    assert len('\n'.join(parsed)) < 1024


def test_reference_restart_success_keeps_existing_kill_and_cleanup_flow(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from agentogami.testing.reference import harness as reference
    events = []
    child = SimpleNamespace(returncode=None)
    monkeypatch.setattr(reference, 'spawn_child', lambda *args, **kwargs: child)
    monkeypatch.setattr(reference, 'wait_for', lambda *args, **kwargs: events.append('first_wait'))
    def kill(actual, barrier, **kwargs):
        assert actual is child and 'deadline' not in kwargs
        events.append('kill_at_barrier')
        child.returncode = KILLED
    monkeypatch.setattr(reference, 'kill_at_barrier', kill)
    monkeypatch.setattr(reference, 'kill_and_reap', lambda *args, **kwargs: pytest.fail('extra first-wait cleanup'))
    rig = reference.ReferenceKernel.__new__(reference.ReferenceKernel)
    rig._dir, rig._kills, rig._observed_read, rig.crash_log = tmp_path, 0, None, []
    rig._worker_environ = lambda barrier: {}
    rig._log = events.append
    assert rig.kill_worker() == KILLED
    assert events == ['first_wait', 'at the kill point', 'kill_at_barrier', 'after the kill']
    assert rig.crash_log == [] and capsys.readouterr().err == ''


def test_reference_client_worker_keeps_inherited_dependency_path(tmp_path, monkeypatch):
    """A selected client must not discard a required isolated dependency overlay."""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from agentogami.testing.reference import harness as reference
    dependencies, client_root = tmp_path / 'dependencies', tmp_path / 'client'
    monkeypatch.setenv('PYTHONPATH', str(dependencies))
    monkeypatch.setattr(reference, '_store_for', lambda schema: object())
    settings = SimpleNamespace(database_url='postgresql+psycopg://synthetic:synthetic@127.0.0.1:1/reference',
        client_id='reference-path-test', client_root=client_root, env='dev',
        artifacts_dir=tmp_path / 'artifacts', lease_s=30, renew_every_s=10)
    rig = reference.ReferenceKernel.__new__(reference.ReferenceKernel)
    rig._schema, rig._research_plan, rig._catalog, rig._observed_read = None, None, None, None
    rig._settings = lambda store: settings
    rig._scripts, rig._effects = {}, tmp_path / 'effects'
    rig.clock = SimpleNamespace(now=datetime(2001, 2, 3, tzinfo=timezone.utc))
    rig._client = SimpleNamespace(root=client_root, deploy=SimpleNamespace(providers={}),
        spec=SimpleNamespace(capabilities={}))
    selected = rig._worker_environ(tmp_path / 'barrier')
    paths = selected['PYTHONPATH'].split(os.pathsep)
    assert paths[0] == str(client_root), 'the selected client remains first'
    assert str(dependencies) in paths, 'selected client discarded inherited dependency overlay'


def test_brain_restart_marker_prefix_emits_only_four_fixed_records(tmp_path):
    import ast
    from agentogami.testing.reference import harness as reference
    source = ast.parse((Path(__file__).parent / 'clients/brain/test_journeys_stage2.py').read_text(encoding='utf-8'))
    script = next(ast.literal_eval(node.value) for node in source.body if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == 'CHILD' for target in node.targets))
    compile(script, '<brain restart CHILD>', 'exec')
    prefix = script.split('\nimport dataclasses', 1)[0]
    barrier = tmp_path / 'marker'
    child = spawn_child(prefix + "\n_phase('imports_complete')\n_phase('host_ready_claim')\n_phase('read_enter')\n_phase('read_enter')\n_phase('private_payload')\n",
                        env={'AGENTOGAMI_REFERENCE_BARRIER': str(barrier)})
    try:
        out, err = child.communicate(timeout=60)
        assert child.returncode == 0
        phases = reference._restart_phases(err)
        assert [line.split('phase=')[1].split()[0] for line in phases] == [
            'startup', 'imports_complete', 'host_ready_claim', 'read_enter']
        assert out == b'' and len(err) < 1024
        assert Path(str(barrier) + '.startup').read_bytes() == err
    finally:
        if child.poll() is None:
            from agentogami.testing.faults import kill_and_reap
            kill_and_reap(child)


def test_barrier_timeout_keeps_safe_startup_phase_and_precleanup_liveness(tmp_path: Path) -> None:
    """A timeout keeps known startup phases and liveness, omitting unknown marker labels."""
    ready = tmp_path / "ready"
    child = spawn_child(
        "import os, sys, time\nfrom pathlib import Path\n"
        "print('private stdout payload', flush=True)\n"
        "print('private stderr payload', file=sys.stderr, flush=True)\n"
        "print('B4 startup phase=import_crash_child elapsed=0.001 pid=' + str(os.getpid()), "
        "file=sys.stderr, flush=True)\n"
        "print('B4 startup phase=private_payload elapsed=0.002 pid=' + str(os.getpid()), "
        "file=sys.stderr, flush=True)\n"
        "Path(os.environ['READY']).touch()\ntime.sleep(60)\n",
        env={"READY": str(ready)},
    )
    from agentogami.testing.faults import wait_for
    try:
        wait_for(ready.exists, child=child, what="diagnostic child ready")
        with pytest.raises(AssertionError) as failure:
            kill_at_barrier(child, tmp_path / "never", what="startup diagnostic", deadline=0.1)
        message = str(failure.value)
        assert "child_alive_before_cleanup=True" in message
        assert "B4 startup phase=import_crash_child elapsed=0.001 pid=" in message
        assert "private stdout payload" not in message
        assert "private stderr payload" not in message
        assert "private_payload" not in message
        assert child.returncode == KILLED
        assert child.stdout.closed and child.stderr.closed
    finally:
        if child.poll() is None:
            from agentogami.testing.faults import kill_and_reap
            kill_and_reap(child)


@pytest.mark.slow
@pytest.mark.postgres
@pytest.mark.parametrize("point", ("F1", "F2", "F3", "F4", "F5", "F6"))
def test_crash_point_kills_worker_at_each_F(pg_schema, tmp_path: Path, point: str) -> None:
    """T00.4: actual boundary, exact worker, live hard kill/reap, then durable truth.

    One declared idempotent write covers the harness contract; B4 covers every
    effect class and recovery. Generic missing-point/early-death controls above
    independently prove that an unreached point cannot pass.
    """
    from agentogami.testing.conformance.crashes import crashed_worker, entries, snapshot

    with crashed_worker(pg_schema, tmp_path, point, "WRITE_IDEMPOTENT") as (kernel, run_id, child):
        [worker] = entries(tmp_path / "worker")
        [proof] = entries(tmp_path / "barrier-proof")
        assert proof["point"] == point
        assert proof["pid"] == worker["pid"] != os.getpid(), "barrier belongs to another worker"
        assert worker["pid"] == child.pid or (
            os.name == "nt" and worker["parent_pid"] == child.pid
        ), "barrier worker is not the spawned child or its Windows interpreter"
        assert child.poll() == KILLED  # kill_at_barrier also asserts alive immediately before kill
        assert child.stdout.closed and child.stderr.closed  # communicate drained and reaped the interpreter

        state = snapshot(kernel, run_id)
        [operation], [approval] = state["operations"], state["approvals"]
        assert state["runs"][0]["status"] == "running"
        assert operation["status"] == (
            "awaiting_approval" if point == "F1" else "succeeded" if point in {"F5", "F6"} else "admitted"
        )
        assert approval["status"] == ("approved" if point == "F1" else "consumed")
        holds = [row for row in state["reservations"] if row["purpose"] == "tool"]
        assert len(holds) == (0 if point == "F1" else 1)
        if point in {"F2", "F3", "F4"}:
            assert holds[0]["status"] == "held" and holds[0]["actual"] is None
        events = [event["type"] for event in state["outbox_events"]]
        assert events.count("operation.admitted") == (0 if point == "F1" else 1)
        assert events.count("operation.outcome") == (1 if point in {"F5", "F6"} else 0)
        calls, effects = entries(tmp_path / "calls"), entries(tmp_path / "effects")
        assert len(calls) == len(effects) == (0 if point in {"F1", "F2"} else 1)
        assert all(call["committed_before_call"] and call["pid"] == worker["pid"] for call in calls)
        if point == "F4":
            assert [effect["step"] for effect in effects] == [1], "partial effect boundary missed"
        assert not any(part["part_kind"] == "tool-return"
                       for message in state["messages"] for part in message["payload"]["parts"])
        assert not any(entry["results"] for entry in entries(tmp_path / "provider"))
        failures = entries(tmp_path / "spill-failure")
        assert bool(failures) is (point == "F6"), "presentation failure boundary missed"

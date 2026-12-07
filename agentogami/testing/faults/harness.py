"""The crash harness's subprocess kill (spec 00 §4 `agentogami/testing/faults/`, row 00.8 as amended by
work item 02.12, whose kill test is its first user).

A test runs a worker as a child process, waits until the child says it has reached a chosen point,
kills it hard there, reaps it, and then inspects the store::

    child = spawn_child(SCRIPT, env={"BARRIER": str(barrier)})
    kill_at_barrier(child, barrier, what="the worker between the bytes and the row")
    ...  # assert on the database and the files

The child script marks the point with ``park(os.environ["BARRIER"])``: it creates the barrier file,
then waits there to be killed. Every wait is bounded, and a barrier that never appears fails the test
at its deadline (spec 00 L79: a crash point never reached "never passes vacuously"). The kill is
``Popen.kill()`` on every platform: SIGKILL on POSIX, ``TerminateProcess`` on Windows, so no handler,
``finally`` or ``atexit`` in the child runs.

A child that runs async code drives it with `run_async` (the selector loop async psycopg needs on
Windows, rule 5), exactly as the kernel's sync entry points do; ``park`` blocks that loop, which
is what a child waiting for its kill should do.

The named crash points F1-F6 (design §8.4) and their hooks are spec 03's (T00.4); this is the process
part they will drive.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

# The directory that holds the `agentogami` package this process imported, so the child imports the
# same one, from a source tree or an installed wheel alike.
PACKAGE_ROOT = Path(__file__).resolve().parents[3]

# OBSERVED: hermes-agent@0a374d167 tests/conformance/persistence/_harness.py (L30-33): "Generous
# deadlines: heavily-loaded CI boxes stall; correctness never depends on these being tight, they only
# bound a hung child." docs/REFERENCE-PARAMETERS.md has no row for a test harness's waits.
CHILD_DEADLINE = 60.0
POLL_INTERVAL = 0.02

# What `Popen.returncode` reads after `Popen.kill()`: the negated signal on POSIX; on Windows the exit
# code `TerminateProcess` is given (CPython's `Popen.terminate` passes 1).
KILLED = 1 if os.name == "nt" else -signal.SIGKILL


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/_harness.py:spawn_child (L35-54), with
# changes: the child imports agentogami from the directory this process imported it from (Hermes's repo
# root), and it runs `script` with the interpreter of this process (`sys.executable`: the venv's).
def spawn_child(
    script: str, *, env: Mapping[str, str] | None = None, cwd: str | os.PathLike[str] | None = None
) -> subprocess.Popen[bytes]:
    """Run ``script`` (Python source) in a fresh interpreter, with this environment plus ``env``.

    stdout and stderr are pipes: `wait_for` shows the child's stderr when it dies early, and
    `kill_and_reap` drains them. A child that writes more than a pipe holds before its barrier would
    block, so a child script stays quiet.
    """
    child_env = dict(os.environ)
    # Prepend, don't clobber (Hermes): CI images may rely on an inherited PYTHONPATH for dependencies.
    inherited = child_env.get("PYTHONPATH")
    child_env["PYTHONPATH"] = f"{PACKAGE_ROOT}{os.pathsep}{inherited}" if inherited else str(PACKAGE_ROOT)
    child_env["PYTHONUNBUFFERED"] = "1"
    if env:
        child_env.update(env)
    return subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=str(cwd or PACKAGE_ROOT),
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/_harness.py:wait_for (L58-83).
def wait_for(
    predicate: Callable[[], bool],
    *,
    deadline: float = CHILD_DEADLINE,
    what: str = "condition",
    child: subprocess.Popen[bytes] | None = None,
) -> None:
    """Poll ``predicate`` until true or fail loudly at the deadline.

    When ``child`` is given and it exits before the predicate turns true, fail IMMEDIATELY with its
    captured stderr: a crashed writer must be an instant diagnostic, not a 60 s opaque deadline.
    """
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if predicate():
            return
        if child is not None and child.poll() is not None:
            err = b""
            if child.stderr is not None:
                err = child.stderr.read() or b""
            raise AssertionError(
                f"child exited early (rc={child.returncode}) while waiting "
                f"for {what}; stderr:\n{err.decode(errors='replace')[-8000:]}"
            )
        time.sleep(POLL_INTERVAL)
    raise AssertionError(f"deadline ({deadline}s) waiting for {what}")


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/_harness.py:kill9_and_reap (L86-92),
# with changes: `communicate` instead of `wait`, so the pipes are drained and closed. Their end comes
# only when every process holding them has ended: on Windows a venv's python.exe is a launcher that runs
# the interpreter as its own child (in a job that kills it when the launcher dies), so the reap returns
# only once the interpreter itself is gone.
def kill_and_reap(proc: subprocess.Popen[bytes], *, deadline: float = CHILD_DEADLINE) -> tuple[bytes, bytes]:
    """Kill hard, reap within ``deadline``, and return the drained stdout/stderr bytes."""
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    return proc.communicate(timeout=deadline)


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/test_cell5_delivery_outbox_exactly_once.py:
# _Cell5._kill_at (L320-327), with changes: the expected return code is the platform's (`KILLED`).
def kill_at_barrier(
    child: subprocess.Popen[bytes], barrier: str | os.PathLike[str], *, what: str, deadline: float = CHILD_DEADLINE
) -> None:
    """Wait (at most ``deadline`` seconds) for ``child`` to create ``barrier``, then kill and reap it.

    Fails when the barrier never appears, or when the child exits before it or before the kill: the
    kill must hit a LIVE process parked at its point. The child is killed and reaped in every case.
    """
    path = Path(barrier)
    failure = None
    try:
        wait_for(path.exists, deadline=deadline, what=what, child=child)
        assert child.poll() is None, f"{what}: the child exited before the kill (rc={child.returncode})"
    except AssertionError as error:
        failure = error
        raise
    finally:
        before_cleanup = child.poll()
        # communicate() answers None for a stream the caller detached to drain it itself (p5_kill_worker).
        out, err = (stream or b"" for stream in kill_and_reap(child))
        if failure is not None:
            # Only our fixed startup marker grammar is safe to display. Child output may contain
            # arbitrary config/provider exceptions; retain byte counts, never those payloads.
            phases = re.findall(
                rb"(?m)^B4 startup phase=(?:import_crash_child|import_crash_fixture|worker_journal|main)"
                rb" elapsed=[0-9.]{1,24} pid=[0-9]{1,20}\r?$", err[-4000:]
            )[-8:]
            safe_stderr = b"\n".join(phases).decode("ascii")
            failure.args = (f"{failure}; child_alive_before_cleanup={before_cleanup is None}; "
                            f"rc_before_cleanup={before_cleanup}; stdout_bytes={len(out)}; "
                            f"stderr_bytes={len(err)}; startup stderr:\n{safe_stderr}",)
    assert child.returncode == KILLED, f"{what}: not killed (rc={child.returncode})"


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/test_cell5_delivery_outbox_exactly_once.py:
# park (L98-104), with changes: when nobody kills the child in time, `park` returns instead of exiting
# with 4, so the work after the barrier runs and the parent's assertions on it fail; a test can thus
# prove that the kill, not the park, stopped that work.
def park(barrier: str | os.PathLike[str], *, seconds: float = CHILD_DEADLINE - 5.0) -> None:
    """In the child: announce the kill point by creating ``barrier``, then block until the parent kills
    this process. Returns after ``seconds`` if it never does."""
    Path(barrier).touch()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(0.05)

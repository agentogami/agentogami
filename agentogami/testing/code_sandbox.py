"""S1 / a code sandbox server on this machine, for tests (no container).

`local_sidecar()` starts agentogami/adapters/code_sandbox/server.py as a process of its own (its own session, a child
subreaper) on a short socket path, and kills its whole group at the end. It runs with `--trust-local-peers`, since the
test and the server share a PID namespace; the container-only guarantees are tests/adapters/test_code_sandbox_docker.py.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from agentogami.adapters.code_sandbox import server as wire

__all__ = ['LocalSidecar', 'local_sidecar']


class LocalSidecar:
    def __init__(self, root: Path, *, idle_reap_s: float, max_calls: int, environ: dict | None):
        self.root = root
        self.work = root / 'work'
        self.work.mkdir()
        self.socket = str(root / 's.sock')   # AF_UNIX paths are at most 107 bytes: a short root, not tmp_path
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(root), **(environ or {})}
        self.process = subprocess.Popen(
            [sys.executable, '-I', wire.__file__, '--socket', self.socket, '--work', str(self.work),
             '--lib', str(Path(wire.__file__).parent), '--trust-local-peers', '--idle-reap-s', str(idle_reap_s),
             '--max-calls', str(max_calls)], env=env, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 10
        while not os.path.exists(self.socket):
            if self.process.poll() is not None:
                raise RuntimeError('the sandbox server did not start: ' + self.process.stderr.read().decode()[-2000:])
            if time.monotonic() > deadline:
                raise RuntimeError('the sandbox server did not open its socket')
            time.sleep(0.02)

    def stop(self):
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait()


@contextmanager
def local_sidecar(*, idle_reap_s: float = wire.IDLE_REAP_S, max_calls: int = wire.MAX_CONCURRENT_CALLS,
                  environ: dict | None = None):
    root = Path(tempfile.mkdtemp(prefix='aksbx-'))
    sidecar = None
    try:
        sidecar = LocalSidecar(root, idle_reap_s=idle_reap_s, max_calls=max_calls, environ=environ)
        yield sidecar
    finally:
        if sidecar is not None:
            sidecar.stop()
        shutil.rmtree(root, ignore_errors=True)

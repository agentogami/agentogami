"""04.53 supervisor teardown tolerates the host's own `docker exec` RPC helper (04.56).

While runc/AppArmor still set a `docker exec` helper up inside the container, signalling it
fails with EPERM. The supervisor used to crash on that, so no result packet was written and
the operation ended `unknown` ("sandbox result incomplete") and left its session busy.
"""
import json
import subprocess
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from agentogami.adapters import sandbox_process

DIGEST = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'


def fake_proc(tmp_path, pids, comm=b'x', state=b'S'):
    for pid in pids:
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / 'stat').write_bytes(b'%d (%s) %s 1 1 1' % (pid, comm, state))
    (tmp_path / 'self').mkdir()
    return tmp_path


def test_transient_eperm_is_retried_until_the_process_can_be_killed(tmp_path):
    root, denied = fake_proc(tmp_path, [1, 7, 8]), {7: 3}
    killed = []

    def kill(pid, sig):
        if denied.get(pid):
            denied[pid] -= 1
            raise PermissionError(1, 'Operation not permitted')
        killed.append(pid)
        (root / str(pid) / 'stat').write_bytes(b'%d (x) Z 1 1 1' % pid)

    sandbox_process._stop_descendants(root, kill, grace=5)
    assert sorted(killed) == [7, 8] and denied[7] == 0


def test_persistent_eperm_still_fails_closed(tmp_path):
    root = fake_proc(tmp_path, [7])

    def kill(pid, sig):
        raise PermissionError(1, 'Operation not permitted')

    with pytest.raises(RuntimeError, match='descendants did not stop'):
        sandbox_process._stop_descendants(root, kill, grace=.2)


@pytest.mark.parametrize('comm', [b'x) Z', b'a) b) R', b'x) Z) Z', b'\xff\xfe) Z', b'(('], ids=str)
def test_user_controlled_comm_cannot_pose_as_a_zombie(tmp_path, comm):
    root, killed = fake_proc(tmp_path, [7], comm=comm), []

    def kill(pid, sig):
        killed.append(pid)
        (root / str(pid) / 'stat').write_bytes(b'%d (%s) Z 1 1 1' % (pid, comm))

    sandbox_process._stop_descendants(root, kill, grace=5)
    assert killed == [7]


@pytest.mark.parametrize('stat', [b'', b'7 (x', b'7 (x) '], ids=['empty', 'no-close', 'no-state'])
def test_unparseable_stat_counts_as_running(tmp_path, stat):
    root = fake_proc(tmp_path, [7])
    (root / '7' / 'stat').write_bytes(stat)
    with pytest.raises(RuntimeError, match='descendants did not stop'):
        sandbox_process._stop_descendants(root, lambda pid, sig: None, grace=.2)


def supervise(tmp_path, command, *, hammer=False, after=None, **extra):
    """Run the real supervisor source in a production-shaped container; read its packet."""
    (tmp_path / 'workspace').mkdir(exist_ok=True)
    source = Path(sandbox_process.__file__).read_text(encoding='utf-8')
    name = 'agentogami-exec-' + uuid4().hex
    options = json.dumps(dict(argv=['python', '-c', command], scratch_bytes=1 << 20, spill_bytes=1 << 20,
        manifest_bytes=65536, deadline=time.time() + 30, files={}) | extra, separators=(',', ':'))
    argv = ['docker', 'run', '--name', name, '--pull', 'never', '--read-only', '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges', '--user', '65534:65534', '--network', 'none',
        '--mount', f'type=bind,src={tmp_path / "workspace"},dst=/workspace,readonly',
        '--tmpfs', '/scratch:rw,nosuid,nodev,size=8388608,mode=1777', '--entrypoint', 'python',
        f'python@{DIGEST}', '-I', '-u', '-c', source, options]
    stop = threading.Event()

    def hammer_exec():
        while not stop.is_set():
            subprocess.run(['docker', 'exec', '-i', name, 'python', '-I', '-B', '-c', 'pass'],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)

    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    helper = threading.Thread(target=hammer_exec, daemon=True)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:  # the container exists once `docker run` created it
            if subprocess.run(['docker', 'inspect', '-f', '{{.State.Running}}', name],
                    capture_output=True, text=True).stdout.strip() == 'true':
                break
            time.sleep(.01)
        if hammer:
            helper.start()
        head = b''
        while len(head) < 8:
            chunk = proc.stdout.read1(8 - len(head))
            assert chunk, proc.stderr.read1(4096)[-600:]
            head += chunk
        return after(name) if after else None
    finally:
        stop.set()
        subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=30)
        proc.kill()
        proc.wait(timeout=10)
        if hammer:
            helper.join(timeout=60)


@pytest.mark.docker
def test_supervisor_packet_survives_concurrent_docker_exec_helpers(tmp_path):
    """Real container: the host's exec helpers are visible to PID1 during teardown."""
    for attempt in range(8):
        supervise(tmp_path, 'import time; time.sleep(1)', hammer=True)


GRANDCHILD = """
import ctypes, os, subprocess, sys, time
child = (
    "import ctypes, os, time\\n"
    "ctypes.CDLL(None).prctl(15, b'x) Z', 0, 0, 0)\\n"
    "fd = os.open('/scratch/work/alive', os.O_WRONLY | os.O_CREAT | os.O_APPEND)\\n"
    "while True:\\n"
    "    os.write(fd, b'.'); time.sleep(0.01)\\n")
subprocess.Popen([sys.executable, '-c', child], start_new_session=True, stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
while not os.path.exists('/scratch/work/alive') or os.path.getsize('/scratch/work/alive') < 5:
    time.sleep(0.01)
"""


@pytest.mark.docker
def test_setsid_grandchild_renamed_like_a_zombie_is_killed_before_the_packet(tmp_path):
    def sizes(name):
        out = []
        for _ in range(2):
            out.append(int(subprocess.run(['docker', 'exec', name, 'python', '-I', '-B', '-c',
                "import os; print(os.path.getsize('/scratch/work/alive'))"],
                capture_output=True, text=True, timeout=30, check=True).stdout))
            time.sleep(.5)
        return out

    first, second = supervise(tmp_path, GRANDCHILD, after=sizes)
    assert first == second, 'a renamed setsid grandchild kept writing after the result packet'


@pytest.mark.docker
def test_supervisor_ends_its_own_container_after_the_packet_when_the_host_never_does(tmp_path):
    """P1-03: the supervisor used to wait for the host forever; a host that died left the container running for days."""
    def ended(name):
        deadline = time.monotonic() + 30
        state = ''
        while time.monotonic() < deadline:
            state = subprocess.run(['docker', 'inspect', '-f', '{{.State.Running}} {{.State.ExitCode}}', name],
                capture_output=True, text=True, timeout=10).stdout.strip()
            if state.startswith('false'):
                break
            time.sleep(.2)
        return state

    assert supervise(tmp_path, "print('done')", hold_s=1, after=ended) == 'false 0'

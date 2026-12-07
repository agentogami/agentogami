"""04.58 Linux exec-only launcher: parent death is armed before SSH can run.

Called only with trusted deployment arguments, never a shell or RPC entry point.
"""
import ctypes
import os
from pathlib import Path
import signal
import subprocess
import sys


def spawn(argv, **kwargs):
    if sys.platform != 'linux':
        raise RuntimeError('SSH lifetime supervision requires Linux or Windows 10+')
    # The adapter's private pool retains the creating thread until host exit.
    return subprocess.Popen([sys.executable, '-I', '-B', str(Path(__file__).resolve()),
        str(os.getpid()), *argv], **kwargs)


def listener_owned(port, pid):
    """Linux procfs proof for the exact SSH PID; empty evidence never readies."""
    if not Path('/proc/net/tcp').exists():
        return False
    inodes=[]
    for line in Path('/proc/net/tcp').read_text().splitlines()[1:]:
        fields=line.split()
        address,actual_port=fields[1].split(':')
        if int(actual_port,16)==port and fields[3]=='0A':
            if address!='0100007F':
                return False
            inodes.append(fields[9])
    if not inodes:
        return False
    try:
        entries=list(Path(f'/proc/{pid}/fd').iterdir())
    except FileNotFoundError:
        return False  # the exact child is already gone
    owned=set()
    for path in entries:
        try:
            owned.add(os.readlink(path))
        except FileNotFoundError:
            # SSH closes auth/config descriptors while procfs is enumerated.
            # Ignore only the vanished entry; permission/other failures refuse.
            continue
    return bool(inodes) and all('socket:['+inode+']' in owned for inode in inodes)


def main():
    # Ported from codex@a956835d codex-rs/utils/pty/src/process_group.rs:
    # set_parent_death_signal, with changes: SIGKILL cannot be ignored by SSH.
    parent = int(sys.argv[1])
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        return 1
    if os.getppid() != parent:
        return 1  # owner died before arming: never exec/authenticate late
    os.execve(sys.argv[2], sys.argv[2:], os.environ)


if __name__ == '__main__':
    sys.exit(main())

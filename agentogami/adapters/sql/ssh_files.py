"""04.58: one-directory recovery after the trusted host's pipe closes.

Standalone stdlib-only child; no network, command execution or file-content reads.
It creates the directory itself, before acknowledging readiness, so a host killed
at any point before acknowledgement cannot leave credential material behind.
"""
import os
from pathlib import Path
import stat
import sys
import time


def main():
    path = Path(sys.argv[1])
    if not path.is_absolute() or not path.name.startswith('agentogami-sql-ssh-'):
        return 1
    path.mkdir(mode=0o700)  # never adopt, scan or recursively delete an old path
    original = path.lstat()
    try:
        sys.stdout.buffer.write(b'R')
        sys.stdout.buffer.flush()
        sys.stdout.close()
        # Adapted from openclaw@c074824a2 src/process/supervisor/
        # service-child-windows-job-anchor.ts:disconnect cleanup, narrowed to
        # one directory and an EOF-only channel (no commands or credentials).
        # Only the original host owns the write end. SSH has no inherited pipe.
        sys.stdin.buffer.read()
    finally:
        # NET-NEW 5s recovery bound: Windows may briefly retain file handles while
        # its kernel terminates the host-owned Job. No credential content is read.
        deadline = time.monotonic() + 5
        while True:
            try:
                current = path.lstat()
                if (not stat.S_ISDIR(current.st_mode) or stat.S_ISLNK(current.st_mode)
                        or (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino)):
                    return 1
                for name in ('identity', 'known_hosts', 'config'):
                    try:
                        (path / name).unlink()
                    except FileNotFoundError:
                        pass
                path.rmdir()  # unknown entries refuse; no recursive traversal
                return 0
            except FileNotFoundError:
                return 0
            except OSError:
                if time.monotonic() >= deadline:
                    return 1
                time.sleep(.01)


if __name__ == '__main__':
    sys.exit(main())

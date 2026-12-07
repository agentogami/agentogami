"""04.53 trusted container supervisor source, never executed on the host.

Only stdlib; read-only manifest -> disposable scratch. The host owns teardown.
It always reports (P1-01): a missing program is exit 127, an unexecutable one 126, and a file it cannot offer (a
symlink, a hard link, a FIFO, an unreadable file, one past a ceiling) is left out and named on stderr, never a crash.
After its packet it waits at most HOLD_AFTER_PACKET_S for the host, then exits (P1-03).
"""
import base64
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import unicodedata


def _stopped(stat):
    """True only for a zombie. comm (field 2) is user-controlled and may contain ') '."""
    # Ported from codex@a956835 codex-rs/app-server-daemon/src/backend/pid_identity.rs:parse_stat
    # (the final ')' ends comm), on bytes: a comm need not be UTF-8. Anything
    # unparseable counts as running, never as stopped.
    end = stat.rfind(b')')
    fields = stat[end + 1:].split() if end >= 0 else []
    return bool(fields) and fields[0] == b'Z'


def _stop_descendants(proc_dir=Path('/proc'), kill=os.kill, grace=5):
    # This is container PID1, never host process enumeration. Group escape
    # (setsid) cannot leave writers alive while files are offered to the host.
    end = time.monotonic() + grace
    while True:
        alive = []
        for entry in proc_dir.iterdir():
            if entry.name.isdecimal() and int(entry.name) != 1:
                try:
                    if not _stopped((entry / 'stat').read_bytes()):
                        alive.append(int(entry.name))
                        kill(int(entry.name), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except FileNotFoundError:
                    pass
                except PermissionError:
                    # The host's own `docker exec` RPC helper (04.56) is visible here
                    # while runc/AppArmor still set it up; reading or signalling it is
                    # denied until it enters the container profile. Count it alive
                    # and retry: it is killed or gone on a later pass, and a process
                    # that never is still fails closed at the grace limit below.
                    alive.append(int(entry.name))
        if not alive:
            break
        if time.monotonic() >= end:
            raise RuntimeError('sandbox descendants did not stop')
        time.sleep(0.01)


# NET-NEW (P1-03): how long the supervisor keeps the container after its packet is written. The host promotes the
# packet in seconds; two minutes is far past any promotion, and a host that died leaves the container no longer.
HOLD_AFTER_PACKET_S = 120
MEMORY_EVENTS = Path('/sys/fs/cgroup/memory.events')
# NET-NEW: file names listed in one note; the rest are counted ("and N more"). Enough to find the cause, small enough that
# a tree of thousands of symlinks cannot fill the model's stderr excerpt.
_NAMED = 20
_DEVICE = re.compile(r'^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.I)
_CONTROL = re.compile(r'[\x00-\x1f\x7f\u200b-\u200f\u2028-\u202f\u2060\ufeff]')


def _refused_name(value):
    """Why the host would refuse this scratch path, or None. The same rule as adapters/execution.py:_manifest_path,
    which raises on the first bad name and ends the run unknown; here the file is left out instead (a test compares
    the two). Keep them in step."""
    try:
        value.encode('utf-8')
    except UnicodeError:
        return 'name is not UTF-8'
    win = PureWindowsPath(value)
    parts = value.split('/')
    if (not value or unicodedata.normalize('NFC', value) != value or win.drive or win.root or value.startswith('~')
            or '\\' in value or any(c in value for c in '<>:"|?*') or _CONTROL.search(value)
            or any(not p or p in {'.', '..'} or p.endswith(('.', ' ')) or _DEVICE.match(p) for p in parts)
            or PurePosixPath(value).as_posix() != value):
        return 'name the host refuses'
    return None


def _oom_kills(events):
    """The cgroup's oom_kill count (cgroup v2 memory.events), or None where it cannot be read."""
    try:
        for line in Path(events).read_text().splitlines():
            key, _, value = line.partition(' ')
            if key == 'oom_kill':
                return int(value)
    except (OSError, ValueError):
        pass
    return None


def _memory_limit_mib(events):
    try:
        return int((Path(events).parent / 'memory.max').read_text()) // (1 << 20)
    except (OSError, ValueError):
        return None


def _read_file(path, limit):
    """(bytes, None) of a regular, singly linked file (read up to limit + 1 bytes), else (None, why it is left out)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        return None, 'symlink' if error.errno == errno.ELOOP else 'unreadable'
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None, 'not a regular file'
        if info.st_nlink != 1:
            return None, 'hard link'
        return stream.read(limit + 1), None


def _gather(work, options):
    """({path: base64} of the changed files, [(path, why)] of what was left out). Nothing here raises (P1-01)."""
    files, left, total = {}, [], 0

    def relative(path):
        try:
            return Path(path).relative_to(work).as_posix()
        except ValueError:
            return str(path)

    walk = os.walk(work, followlinks=False, onerror=lambda error: left.append((relative(error.filename), 'unreadable directory')))
    for directory, dirs, names in walk:
        for name in sorted(dirs):
            if (Path(directory) / name).is_symlink():  # listed with the directories, never followed
                left.append((relative(Path(directory) / name), 'symlink'))
        for name in sorted(names):
            path = Path(directory) / name
            where = relative(path)
            why = _refused_name(where)
            data = None
            if why is None:
                data, why = _read_file(path, options['scratch_bytes'] - total)
            if why is not None:
                left.append((where, why))
                continue
            total += len(data)
            if total > options['scratch_bytes']:
                left.append((where, 'scratch size limit; no more files collected'))
                return files, left
            if options['files'].get(where) != hashlib.sha256(data).hexdigest():
                files[where] = base64.b64encode(data).decode('ascii')
                if len(json.dumps(list(files))) > options['manifest_bytes']:
                    del files[where]
                    left.append((where, 'too many files; no more files collected'))
                    return files, left
    return files, left


def _notes(left, oom):
    """What the model must know that the command did not say, one line each. `oom` is None, or the limit's text."""
    lines = []
    if oom is not None:
        lines.append(f'[sandbox] out of memory: a process was killed because the sandbox reached its memory limit{oom}.')
    if left:
        shown = ', '.join(f'{path} ({why})' for path, why in left[:_NAMED])
        more = f' and {len(left) - _NAMED} more' if len(left) > _NAMED else ''
        lines.append(f'[sandbox] left out of the offered files: {shown}{more}.')
    return ''.join(line + '\n' for line in lines).encode('utf-8', 'replace')  # a file name need not be UTF-8


def _collect(options, work, stopped, reap=_stop_descendants, events=MEMORY_EVENTS):
    """Run the command in `work`, then collect what it left: the result packet's JSON bytes."""
    output = [bytearray(), bytearray()]
    lock = threading.Lock()
    overflow = threading.Event()

    def read(pipe, index):
        try:
            # Ported from hermes-agent@0a374d167 tools/process_registry.py:_reader_loop.
            while True:
                data = pipe.read1(4096)
                if not data:
                    break
                with lock:
                    remaining = options['spill_bytes'] - sum(map(len, output))
                    output[index].extend(data[:remaining])
                    if len(data) > remaining:
                        overflow.set()
        finally:
            pipe.close()

    oom_before = _oom_kills(events)
    # Ported from hermes-agent@0a374d167 tools/process_registry.py:spawn_local,
    # with changes: argv in an isolated container, binary pipes, no shell/registry.
    try:
        proc = subprocess.Popen(options['argv'], cwd=work, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except (OSError, ValueError) as error:
        # P1-01: a program that is missing or cannot be executed is the command's own result, as a shell reports it.
        code = 127 if isinstance(error, FileNotFoundError) else 126
        output[1].extend(f"{options['argv'][0]}: {getattr(error, 'strerror', None) or error}\n".encode('utf-8', 'replace'))
        proc = None
    readers = []
    if proc is not None:
        try:
            for index, pipe in enumerate((proc.stdout, proc.stderr)):
                reader = threading.Thread(target=read, args=(pipe, index), daemon=True)
                reader.start()
                readers.append(reader)
            while proc.poll() is None and not overflow.wait(0.01):
                if stopped.is_set() or time.time() >= options['deadline']:
                    break
        finally:
            # Ported verbatim from hermes-agent@0a374d167 tools/process_registry.py:_reap_untracked.
            try:
                kill_signal = getattr(signal, 'SIGKILL', signal.SIGTERM)
                os.killpg(os.getpgid(proc.pid), kill_signal)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
            reap()
            proc.wait(timeout=5)
            for reader in readers:
                reader.join(timeout=5)
            if any(reader.is_alive() for reader in readers):
                raise RuntimeError('sandbox output reader did not stop')
        code = proc.returncode

    files, left = _gather(work, options)
    # P1-04: the command's process is what the kernel kills, so Docker's OOMKilled stays false and the exit code is a
    # bare -9; the cgroup's own counter says whether memory was the reason.
    oom_after = _oom_kills(events)
    grew = oom_before is not None and oom_after is not None and oom_after > oom_before
    limit = _memory_limit_mib(events) if grew else None
    note = _notes(left, None if not grew else '' if limit is None else f' ({limit} MiB)')
    if note:
        # In front of the command's own stderr (an excerpt keeps the head), inside the one spill budget.
        output[1][:0] = note
        room = max(0, options['spill_bytes'] - len(output[0]))
        if len(output[1]) > room:
            del output[1][room:]
            overflow.set()
    return json.dumps({'exit_code': code,
        'timed_out': stopped.is_set() or time.time() >= options['deadline'],
        'truncated': overflow.is_set(), 'stdout': base64.b64encode(output[0]).decode('ascii'),
        'stderr': base64.b64encode(output[1]).decode('ascii'), 'files': files},
        separators=(',', ':')).encode('utf-8')


def main():
    options = json.loads(sys.argv[1])
    os.umask(0o077)
    work = Path('/scratch/work')
    shutil.copytree('/workspace', work)
    if 'rpc_source' in options:
        Path('/scratch/rpc').mkdir(mode=0o700)
        Path('/scratch/agentogami').mkdir(mode=0o700)
        Path('/scratch/agentogami/agentogami_tools.py').write_text(options['rpc_source'], encoding='utf-8')
    stopped = threading.Event()
    signal.signal(signal.SIGUSR1, lambda *_: stopped.set())
    if os.getpid() != 1:
        raise RuntimeError('supervisor requires the isolated container PID namespace')
    packet = _collect(options, work, stopped)
    sys.stdout.buffer.write(len(packet).to_bytes(8, 'big') + packet)
    sys.stdout.buffer.flush()
    # Keep tmpfs alive until the host has safely promoted the offered bytes, then end the container ourselves: a host
    # that died first must not leave it running for days (P1-03). The host's own kill finds it gone and is content.
    time.sleep(options.get('hold_s', HOLD_AFTER_PACKET_S))


if __name__ == '__main__':
    main()

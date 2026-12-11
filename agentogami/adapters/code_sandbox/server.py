"""S1 / the code sandbox's server, the one process the sidecar container runs (standard library only).

Never run on the agent's host: the sidecar image copies this file and runs it as the container's PID 1. The container
has no network, no keys, no database and a read-only root. It runs as root with every capability dropped except
SETUID, SETGID, KILL and CHOWN (it checks this, and no-new-privileges, at start), with no-new-privileges and the container's pids, memory and CPU limits
(deploy/code-sandbox, docs/refactor/hermes-class/S1-API.md). The agent's host reaches it over a Unix socket in a
root-owned folder on a volume the two share. The brain's host reaches a self-test sidecar through a `docker exec` relay
(`--relay`) to the same socket.

Users (review round 1, manager's decision): every conversation gets a uid of its own from a pool (`--uid-pool
20000:256`), and its folder is owned by that uid with mode 0700. Every call, and every file tool, runs in a forked child
that drops to that uid (setgroups([]), setgid, setuid: a process of a non-root uid holds no capability) before it
execs. So Unix permissions keep one conversation out of another's folder (even through /proc/<pid>/cwd), code cannot
replace the server's socket (its folder is root's), and a memory blow-up in a file tool kills only that child (raising
its own oom_score_adj makes it the kernel's first choice), never PID 1. A uid returns to the pool only after every
process of it is killed, its SysV IPC objects and every file of its folder are removed and the folder is gone; until
then it stays out of the pool (`pending`), the reaper retries, and `forget` answers `cleanup_failed`. A full pool
refuses with `sandbox_full`. What remains
visible: the command lines of another conversation's running processes in /proc (hidepid needs SYS_ADMIN).

What it guarantees for each call:
- The conversation's own folder under the work root (root-owned 0711, so it cannot be listed), named at random by the
  server. A folder idle for IDLE_REAP_S is removed.
- A new session (process group) as the conversation's uid, with a fixed environment that holds no secret, CPU-time and
  core rlimits, and the folder as its working directory and home.
- A timeout that kills the whole group. At the end of EVERY call (finished or not), the server kills everything the call
  started: its group, then its escaped processes (reparented to this server, PID 1). When no other call of the
  conversation runs, it also kills every process of the conversation's uid (`kill(-1)` from a child of that uid). The
  result is sent only after that.
- Output capped at MAX_STDOUT_BYTES / MAX_STDERR_BYTES: head 40 % and tail 60 % around one marker (Hermes).
- File tools confined to the folder (and read-only `/skills`) by permissions, and also by realpath containment and
  O_NOFOLLOW: `..`, absolute paths elsewhere and links that lead out are refused by name. Reads have a byte bound.
- At most MAX_CONCURRENT_CALLS calls at once for the whole sidecar (one per agent); a call past it is `busy`.

The server is not dumpable. It resets SIGINT (PID 1 then ignores it from inside the container) and reaps every zombie
it inherits. It refuses a client inside its own PID namespace (`SO_PEERCRED` pid != 0) unless it is the relay's user,
so code in the sandbox cannot call it. Without `--uid-pool` (tests on a host without containers) nothing switches user
and nothing kills by uid.

Ported from hermes-agent@89a6e05d with changes:
- tools/tool_output_truncate.py:truncate_head_tail (40/60 split, one marker) on bytes, as
  tools/code_execution_tool.py:_truncate_stdout_text does; no spill file (the sandbox is scratch).
- tools/environments/local.py:_kill_process_group_and_wait (killpg, then a sweep of escaped descendants), with changes:
  SIGKILL at once, the group is killed while its leader is still an unreaped zombie, escapees are this server's own
  children of the call's uid, and a kill of the whole uid ends a conversation.
- tools/code_execution_env.py:_scrub_child_env (a safe-prefix filter), with changes: fixed values only.
- tools/code_execution_tool.py (execute_code: a script whose tool calls go over a private channel, at most 50 calls,
  300 s), with changes: one fresh interpreter per call, the channel an inherited socketpair, each call relayed to the
  host's dispatch.
"""
import base64
import binascii
import ctypes
import difflib
import errno
import fnmatch
import json
import os
import re
import secrets
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

PROTOCOL = 1

# OBSERVED: hermes-agent@89a6e05d tools/terminal_tool.py TERMINAL_SCHEMA ("default 180") and FOREGROUND_MAX_TIMEOUT 600.
TERMINAL_TIMEOUT_S, TERMINAL_MAX_TIMEOUT_S = 180, 600
# OBSERVED: hermes-agent@89a6e05d tools/code_execution_tool.py DEFAULT_TIMEOUT, DEFAULT_MAX_TOOL_CALLS, MAX_STDOUT_BYTES,
# MAX_STDERR_BYTES.
CODE_TIMEOUT_S, CODE_MAX_TOOL_CALLS = 300, 50
MAX_STDOUT_BYTES, MAX_STDERR_BYTES = 50_000, 10_000
# OBSERVED: hermes-agent@89a6e05d tools/tool_output_truncate.py HEAD_RATIO.
HEAD_RATIO = 0.4
# OBSERVED: hermes-agent@89a6e05d tools/file_tools.py READ_FILE_SCHEMA (limit default and max 2000 lines) and
# _DEFAULT_MAX_READ_CHARS (100,000); SEARCH_FILES_SCHEMA (limit default 50).
READ_LIMIT_LINES, READ_MAX_CHARS, SEARCH_LIMIT = 2000, 100_000, 50
# NET-NEW (review P5): the bytes read_file takes of one line; the rest of a longer line is skipped, never held.
READ_LINE_BYTES = 4 * READ_MAX_CHARS
# NET-NEW: the largest search page; Hermes has no ceiling, a page past it would not fit the model's result budget anyway.
SEARCH_MAX_LIMIT = 1000
# NET-NEW: files a search reads before it stops and says so (P1-01: a tree of thousands of files must not crash it) and
# the bytes of one file it reads (a larger file is skipped, named).
SEARCH_MAX_FILES, SEARCH_MAX_FILE_BYTES = 10_000, 2_097_152
# NET-NEW: a file tool runs as a child of its own, killed at this bound (a catastrophic regular expression or a huge file
# cannot hold a slot).
FILE_TOOL_TIMEOUT_S = 25
# NET-NEW (review P5): a file tool child's address space; a read that would hold more fails in the child alone.
FILE_TOOL_AS_BYTES = 512 << 20
# NET-NEW: the answer a file tool child may print (100,000 characters of read_file, JSON-escaped, fit with room).
FILE_RESULT_BYTES = 4 << 20
# NET-NEW (= hosts/custom_tools.MAX_ANSWER_BYTES, NET-NEW 1 MiB there): the largest file write_file or patch writes.
WRITE_MAX_BYTES = 1_048_576
# NET-NEW (S2): the raw bytes one `put` or `get` moves (its base64 is about 1.4 MB: inside the 8 MiB frame and the 4 MiB
# file tool answer). Hermes (tools/environments/file_sync.py) syncs whole trees by tar; a chunk per call keeps one call
# small and lets the host name a failed or changed transfer.
TRANSFER_CHUNK_BYTES = 1_048_576
# NET-NEW (S2): the largest file `put` or `get` moves, under the host's own request cap (hosts/settings.py
# max_body_bytes, 10,000,000): a person's upload and the agent's hand-back are small documents, not datasets.
TRANSFER_MAX_BYTES = 8_388_608
# NET-NEW: one frame on the host connection (a 1 MiB write in JSON escapes stays under it).
MAX_FRAME_BYTES = 8_388_608
# NET-NEW (= hosts/run_code.REQUEST_BYTES, NET-NEW there): one tool request from the script.
RPC_REQUEST_BYTES = 65_536
# NET-NEW (manager, S1 answer 3): calls at once in one sidecar, so one conversation cannot starve the others.
MAX_CONCURRENT_CALLS = 4
# NET-NEW (step 0): a conversation's folder is removed after an hour without a call; a conversation pauses that long
# between turns, and Hermes's 300 s (terminal_tool.py TERMINAL_LIFETIME_SECONDS) is the life of a whole container.
IDLE_REAP_S = 3600
# NET-NEW (review round 1): the conversation uids, 20000 + n. 256 is the conversations one internal agent holds folders
# for at once: a uid comes back when its folder is reaped after an hour idle, so this is 256 staff conversations within
# an hour per agent, far past an internal agent's use; a full pool says so by name (`sandbox_full`). The range stays
# clear of root, the relay (65533) and nobody (65534).
UID_POOL_BASE, UID_POOL_SIZE = 20000, 256
# NET-NEW: how often the reaper looks for idle folders and inherited zombies.
REAP_INTERVAL_S = 1.0
# NET-NEW: the longest the end-of-call sweep waits for the killed processes to go (they are SIGKILLed; this is ample).
SWEEP_S = 5.0
# NET-NEW: the docker-exec relay's user; sandboxed code runs as a pool uid and cannot become it (no capability).
RELAY_UID = 65533
# NET-NEW: how long a new connection may take to send its request.
REQUEST_WAIT_S = 30
# NET-NEW: the largest command, code or pattern accepted.
MAX_TEXT_BYTES = 1_048_576

MEMORY_EVENTS = '/sys/fs/cgroup/memory.events'
_HEX_KEY = re.compile(r'[0-9a-f]{32,64}')
_OPS = frozenset({'ping', 'terminal', 'execute_code', 'read_file', 'write_file', 'patch', 'search_files', 'put', 'get', 'stat',
                  'forget'})


class Refused(Exception):
    """A named refusal: `code` is a stable word the host maps, `message` is for the model (never a traceback)."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


# --- output -----------------------------------------------------------------------------------------------------------


# Ported from hermes-agent@89a6e05d tools/tool_output_truncate.py:truncate_head_tail (with changes: bytes, streamed)
class _Capture:
    """Reads one pipe to its end, keeping at most `cap` bytes: the first 40 % and a rolling last 60 %."""

    def __init__(self, stream, cap):
        self.stream, self.total = stream, 0
        self.head_cap = int(cap * HEAD_RATIO)
        self.tail_cap = cap - self.head_cap
        self.head, self.tail = bytearray(), bytearray()
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self):
        try:
            while True:
                chunk = self.stream.read1(65536) if hasattr(self.stream, 'read1') else self.stream.read(65536)
                if not chunk:
                    return
                self.total += len(chunk)
                room = self.head_cap - len(self.head)
                if room > 0:
                    self.head += chunk[:room]
                    chunk = chunk[room:]
                if chunk:
                    self.tail += chunk
                    if len(self.tail) > self.tail_cap:
                        del self.tail[:len(self.tail) - self.tail_cap]
        except (OSError, ValueError):
            return

    def raw(self):
        return bytes(self.head) + bytes(self.tail), self.total > len(self.head) + len(self.tail)

    def text(self):
        kept = len(self.head) + len(self.tail)
        if self.total <= kept:
            return (bytes(self.head) + bytes(self.tail)).decode('utf-8', errors='replace'), False
        notice = (f"\n\n... [OUTPUT TRUNCATED - {self.total - kept:,} bytes omitted out of {self.total:,} total] ...\n\n")
        return (bytes(self.head).decode('utf-8', errors='replace') + notice
                + bytes(self.tail).decode('utf-8', errors='replace')), True


# --- processes --------------------------------------------------------------------------------------------------------


def _proc_children(parent):
    """[(pid, state, uid)] of the live processes whose parent is `parent`, from /proc (comm may hold ') ', so the stat
    line is split after its last ')'). The uid is the real one from `status`, which a process cannot hide by making
    itself non-dumpable (that only changes who owns its /proc folder)."""
    found = []
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            with open(f'/proc/{name}/stat', 'rb') as handle:
                line = handle.read()
            with open(f'/proc/{name}/status', 'rb') as handle:
                uid = next((int(row.split()[1]) for row in handle if row.startswith(b'Uid:')), -1)
        except (OSError, ValueError, IndexError):
            continue
        fields = line[line.rfind(b')') + 1:].split()
        if len(fields) >= 2 and int(fields[1]) == parent:
            found.append((int(name), fields[0].decode('ascii', 'replace'), uid))
    return found


def _children_of(parent):
    """[(pid, state)] of `parent`'s live children (kept for the tests' own checks)."""
    return [(pid, state) for pid, state, _uid in _proc_children(parent)]


# Runs as the conversation's uid (Popen switched user before exec): it enters the folder (which only that uid may open),
# sets its rlimits, makes itself the OOM killer's first choice, then execs the call's program.
_TRAMPOLINE = (
    "import os,resource,sys\n"
    "folder,cpu,mem=sys.argv[1],int(sys.argv[2]),int(sys.argv[3])\n"
    "os.chdir(folder)\n"
    "resource.setrlimit(resource.RLIMIT_CPU,(cpu,cpu))\n"
    "resource.setrlimit(resource.RLIMIT_CORE,(0,0))\n"
    "if mem: resource.setrlimit(resource.RLIMIT_AS,(mem,mem))\n"
    "try:\n"
    "    open('/proc/self/oom_score_adj','w').write('1000')\n"
    "except OSError:\n"
    "    pass\n"
    "try:\n"
    "    os.execvp(sys.argv[4],sys.argv[4:])\n"
    "except FileNotFoundError:\n"
    "    sys.stderr.write('program not found: '+sys.argv[4]+'\\n');os._exit(127)\n"
    "except PermissionError:\n"
    "    sys.stderr.write('program not executable: '+sys.argv[4]+'\\n');os._exit(126)\n")

# The script runs as __main__ from the code it reads on stdin; `sandbox_tools` (its tool channel) is importable.
_CODE_BOOT = (
    "import os,sys\n"
    "lib=sys.argv[1]\n"
    "if lib: sys.path.insert(0,lib)\n"
    "source=sys.stdin.buffer.read().decode('utf-8')\n"
    "sys.stdin.close();sys.stdin=open(os.devnull)\n"
    "sys.argv=['<execute_code>']\n"
    "exec(compile(source,'<execute_code>','exec'),{'__name__':'__main__','__builtins__':__builtins__})\n")

# Kills every process of its own uid (the caller's, after the user switch) until none is left alive: kill(-1) signals
# every process the caller may signal, which for a pool uid is exactly that conversation's processes. A killed process
# stays a zombie until PID 1 reaps it, and kill(-1) still "finds" a zombie, so the loop ends when no LIVE process of the
# uid is left (found by the first round-2 Docker run: the loop ran out on zombies and every cleanup failed).
_KILL_UID = (
    "import os,signal,time\n"
    "me,uid=os.getpid(),os.getuid()\n"
    "def live():\n"
    "    for p in os.listdir('/proc'):\n"
    "        if not p.isdigit() or int(p)==me: continue\n"
    "        try:\n"
    "            st=open('/proc/'+p+'/stat','rb').read(); state=st[st.rfind(b')')+2:st.rfind(b')')+3]\n"
    "            owner=int([l for l in open('/proc/'+p+'/status') if l.startswith('Uid:')][0].split()[1])\n"
    "        except (OSError,IndexError,ValueError): continue\n"
    "        if owner==uid and state!=b'Z': return True\n"
    "    return False\n"
    "for _ in range(200):\n"
    "    try:\n"
    "        os.kill(-1,signal.SIGKILL)\n"
    "    except ProcessLookupError:\n"
    "        os._exit(0)\n"
    "    time.sleep(0.01)\n"
    "    if not live(): os._exit(0)\n"
    "os._exit(1)\n")


def _oom_kills():
    try:
        with open(MEMORY_EVENTS) as handle:
            for line in handle:
                key, _, value = line.partition(' ')
                if key == 'oom_kill':
                    return int(value)
    except (OSError, ValueError):
        pass
    return None


class Server:
    def __init__(self, *, work_root, skills_root=None, lib_dir=None, trust_local_peers=False,
                 idle_reap_s=IDLE_REAP_S, max_calls=MAX_CONCURRENT_CALLS, uid_pool=None, switch_users=None):
        self.work_root = os.path.realpath(work_root)
        self.skills_root = None if skills_root is None else os.path.realpath(skills_root)
        self.lib_dir = lib_dir or ''
        self.trust_local_peers = trust_local_peers
        self.idle_reap_s = idle_reap_s
        self.slots = threading.BoundedSemaphore(max_calls)
        self.uid_pool = uid_pool  # None, or (base, size)
        self.switch_users = uid_pool is not None if switch_users is None else switch_users
        self.lock = threading.Lock()           # the folder map, its uids and last-use times
        self.spawn_lock = threading.Lock()     # spawning + registering a leader vs. reaping an unknown child
        self.folders, self.used, self.active, self.uids = {}, {}, {}, {}
        self.pending, self.cleaning = {}, set()   # folder name -> uid awaiting a full cleanup; names being cleaned
        self.cleaned = threading.Condition(self.lock)
        self.leaders = set()
        self.pid = os.getpid()
        self.shell = '/bin/bash' if os.path.exists('/bin/bash') else '/bin/sh'
        self.stopping = threading.Event()

    # --- conversations --------------------------------------------------------------------------------------------

    def _free_uid(self):
        base, size = self.uid_pool
        # A uid whose cleanup has not fully succeeded stays out of the pool (review round 2, S1): `pending`.
        taken = set(self.uids.values()) | {uid for uid in self.pending.values() if uid is not None}
        return next((uid for uid in range(base, base + size) if uid not in taken), None)

    def folder(self, key):
        """(folder, uid) of the conversation; on first use a random folder and a free pool uid, the folder owned by
        that uid with mode 0700. uid is None without a pool."""
        if not isinstance(key, str) or not _HEX_KEY.fullmatch(key):
            raise Refused('bad_request', 'conversation key refused')
        # A full pool answers at once (review round 3): retrying stubborn cleanups is the reaper thread's work only,
        # never a request's (one retry can take a file tool's timeout).
        with self.lock:
            name = self.folders.get(key)
            if name is not None and os.path.isdir(os.path.join(self.work_root, name)):
                self.used[key] = time.monotonic()
                self.active[key] = self.active.get(key, 0) + 1
                return os.path.join(self.work_root, name), self.uids.get(key)
            uid = None
            if self.uid_pool is not None:
                uid = self._free_uid()
                if uid is None:
                    raise Refused('sandbox_full', f'the sandbox holds {self.uid_pool[1]} conversations already; '
                                  'try again when an idle one has been cleared')
            name = secrets.token_hex(16)
            path = os.path.join(self.work_root, name)
            os.mkdir(path, 0o700)
            if uid is not None and self.switch_users:
                os.chown(path, uid, uid)
            self.folders[key], self.used[key] = name, time.monotonic()
            self.active[key] = self.active.get(key, 0) + 1
            if uid is not None:
                self.uids[key] = uid
            return path, uid

    def release(self, key):
        with self.lock:
            self.used[key] = time.monotonic()
            self.active[key] = max(0, self.active.get(key, 1) - 1)

    def _remove(self, name, uid):
        """End a conversation's folder and uid: kill every process of the uid, remove its SysV IPC objects and every file
        of its folder (as that uid), remove the folder, and check again that no process of the uid is left. True only
        when all of it succeeded; otherwise the uid stays in `pending` (out of the pool) and the reaper tries again."""
        path = os.path.join(self.work_root, name)
        switching = uid is not None and self.switch_users
        failed = []
        if switching and not self.kill_uid(uid):
            failed.append('kill')
        wipe = [sys.executable, '-I', os.path.abspath(__file__), '--wipe', path] + (['--wipe-ipc'] if switching else [])
        done = self.run(wipe, self.work_root, uid, timeout=FILE_TOOL_TIMEOUT_S)
        if done['exit_code'] != 0:
            failed.append(f'wipe {done["exit_code"]}: {done["err"].text()[0][-300:]!r}')
        try:
            os.rmdir(path)
        except FileNotFoundError:
            pass
        except OSError as error:
            failed.append(f'rmdir {error.errno}')
        if switching and not self.kill_uid(uid):
            failed.append('kill after')
        if failed:
            print(f'code sandbox: cleanup of a folder failed at: {", ".join(failed)}', file=sys.stderr, flush=True)
        return not failed

    def _retire(self, key):
        """Under the lock: move a conversation out of the live map into `pending`; returns its folder name or None."""
        name = self.folders.pop(key, None)
        uid = self.uids.pop(key, None)
        self.used.pop(key, None)
        self.active.pop(key, None)
        if name is not None:
            self.pending[name] = uid
        return name

    def _cleanup(self, name):
        with self.lock:
            # Another thread (the reaper, or a forget) may be cleaning this folder: wait for it, then decide from the
            # outcome (found by the first round-2 Docker run: forget raced the reaper and reported a failure).
            while name in self.cleaning:
                self.cleaned.wait()
            if name not in self.pending:
                return True
            self.cleaning.add(name)
            uid = self.pending[name]
        ok = False
        try:
            ok = self._remove(name, uid)
        finally:
            with self.lock:
                self.cleaning.discard(name)
                if ok:
                    self.pending.pop(name, None)   # only now may the uid serve another conversation
                self.cleaned.notify_all()
        return ok

    def forget(self, key):
        with self.lock:
            if self.active.get(key):
                raise Refused('busy', 'the conversation has a call running; try again when it ends')
            name = self._retire(key)
        if name is None:
            return {'forgotten': False}
        if not self._cleanup(name):
            raise Refused('cleanup_failed', 'the conversation\'s sandbox could not be fully cleared yet; its slot stays '
                          'closed and the sandbox keeps trying')
        return {'forgotten': True}

    def reap(self):
        """One pass: retire folders idle past `idle_reap_s`, clean every pending one (returning its uid only when the
        cleanup fully succeeded), and reap zombies that are not a call's leader."""
        now = time.monotonic()
        with self.lock:
            idle = [key for key, last in self.used.items()
                    if not self.active.get(key) and now - last >= self.idle_reap_s]
            for key in idle:
                self._retire(key)
            names = list(self.pending)
        for name in names:
            self._cleanup(name)
        with self.spawn_lock:
            for pid, state, _uid in _proc_children(self.pid):
                if state == 'Z' and pid not in self.leaders:
                    try:
                        os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        pass

    def reaper(self):
        while not self.stopping.wait(min(REAP_INTERVAL_S, max(self.idle_reap_s / 2, 0.05))):
            try:
                self.reap()
            except Exception as error:  # the reaper never dies of one bad pass
                print(f'code sandbox: reaper pass failed: {type(error).__name__}', file=sys.stderr)

    # --- processes ------------------------------------------------------------------------------------------------

    @property
    def env(self):
        return {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
                'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUNBUFFERED': '1'}

    def run(self, argv, folder, uid, *, timeout, stdin=None, pass_fds=(), env_extra=None, cancelled=None,
            after_spawn=None, out_cap=MAX_STDOUT_BYTES, memory=0, key=None):
        """Run one call's program as the conversation's uid to its end or timeout, then kill everything it started.
        Returns the result dict."""
        full = [sys.executable, '-I', '-c', _TRAMPOLINE, folder, str(int(timeout) + 1), str(memory), *argv]
        oom_before = _oom_kills()
        # Ported from hermes-agent@89a6e05d tools/code_execution_env.py:_scrub_child_env (with changes: fixed values only)
        env = {**self.env, 'HOME': folder, 'TMPDIR': folder, **(env_extra or {})}
        switch = {} if uid is None or not self.switch_users else {'user': uid, 'group': uid, 'extra_groups': []}
        with self.spawn_lock:
            proc = subprocess.Popen(full, cwd=self.work_root, env=env, stdin=subprocess.PIPE if stdin is not None else
                                    subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True, close_fds=True, pass_fds=pass_fds, **switch)
            self.leaders.add(proc.pid)
        if after_spawn is not None:
            after_spawn()
        try:
            out, err = _Capture(proc.stdout, out_cap), _Capture(proc.stderr, MAX_STDERR_BYTES)
            if stdin is not None:
                threading.Thread(target=_feed, args=(proc.stdin, stdin), daemon=True).start()
            exited = threading.Event()

            def wait_leader():
                # WNOWAIT: the leader stays an unreaped zombie, so its group id stays reserved until the kill below.
                try:
                    os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
                except ChildProcessError:
                    pass
                exited.set()
            threading.Thread(target=wait_leader, daemon=True).start()
            deadline = time.monotonic() + timeout
            timed_out = stopped = False
            while not exited.wait(0.05):
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                if cancelled is not None and cancelled():
                    stopped = True
                    break
            self.kill_group(proc.pid)
            code = proc.wait()
        finally:
            with self.spawn_lock:
                self.leaders.discard(proc.pid)
        self.sweep(uid)
        if uid is not None and self.switch_users and key is not None:
            with self.lock:
                alone = self.active.get(key, 0) <= 1
            if alone:
                self.kill_uid(uid)
        for capture in (out, err):
            capture.thread.join(SWEEP_S)
            if capture.thread.is_alive():
                # Something still holds the pipe. Closing a buffered pipe that a thread is reading blocks on that
                # thread's lock (found by the no-sweep mutation): answer with what was read and leave the daemon reader.
                continue
            try:
                capture.stream.close()
            except OSError:
                pass
        oom_after = _oom_kills()
        result = {'exit_code': code, 'out': out, 'err': err, 'timed_out': timed_out}
        notes = []
        if timed_out:
            notes.append(f'[the call ran past its {int(timeout)} s limit and was stopped; every process it started '
                         'was ended]')
        if stopped:
            notes.append('[the call was cancelled by the host; every process it started was ended]')
        if oom_before is not None and oom_after is not None and oom_after > oom_before:
            result['out_of_memory'] = True
            notes.append('[a process ran out of the sandbox\'s memory and was killed]')
        result['notes'] = notes
        return result

    @staticmethod
    def shown(result):
        stdout, cut_out = result['out'].text()
        stderr, cut_err = result['err'].text()
        for note in result['notes']:
            stderr = (stderr + '\n' + note).lstrip('\n')
        shown = {'exit_code': result['exit_code'], 'stdout': stdout, 'stderr': stderr,
                 'truncated': cut_out or cut_err, 'timed_out': result['timed_out']}
        if result.get('out_of_memory'):
            shown['out_of_memory'] = True
        return shown

    # Ported from hermes-agent@89a6e05d tools/environments/local.py:_kill_process_group_and_wait (with changes: SIGKILL
    # while the leader is an unreaped zombie, then `sweep` instead of a psutil descendant snapshot)
    def kill_group(self, pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def kill_uid(self, uid):
        """Every process of `uid`, killed from a child of that uid (`kill(-1)`), so nothing of a conversation outlives
        it: double forks, setsid and process-group hops included."""
        if uid is None or not self.switch_users:
            return True
        with self.spawn_lock:
            proc = subprocess.Popen([sys.executable, '-I', '-c', _KILL_UID], cwd='/', env=self.env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True, close_fds=True, user=uid, group=uid, extra_groups=[])
            self.leaders.add(proc.pid)
        try:
            code = proc.wait(SWEEP_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = proc.wait()
        finally:
            with self.spawn_lock:
                self.leaders.discard(proc.pid)
        self.sweep(uid)
        return code == 0

    def sweep(self, uid=None):
        """Kill the processes that escaped a call's group: this server's own children (an escapee's parent died, so the
        kernel reparented it here) that no running call leads, of the call's uid when there is one. Repeat until none
        is left alive."""
        deadline = time.monotonic() + SWEEP_S
        while True:
            with self.spawn_lock:
                strays = [(pid, state) for pid, state, owner in _proc_children(self.pid)
                          if pid not in self.leaders and (uid is None or not self.switch_users or owner == uid)]
                for pid, state in strays:
                    if state != 'Z':
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                    try:
                        os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        pass
            if not strays or time.monotonic() >= deadline:
                return
            time.sleep(0.02)

    # --- ops ------------------------------------------------------------------------------------------------------

    def terminal(self, key, folder, uid, args, cancelled):
        command = _text(args, 'command')
        timeout = args.get('timeout', TERMINAL_TIMEOUT_S)
        if type(timeout) is not int or not 1 <= timeout <= TERMINAL_MAX_TIMEOUT_S:
            raise Refused('bad_request', f'timeout is a whole number of seconds from 1 to {TERMINAL_MAX_TIMEOUT_S}')
        return self.shown(self.run([self.shell, '-c', command], folder, uid, timeout=timeout, cancelled=cancelled,
                                   key=key))

    def execute_code(self, key, folder, uid, args, cancelled, relay):
        code = _text(args, 'code')
        timeout = args.get('timeout', CODE_TIMEOUT_S)
        if type(timeout) is not int or not 1 <= timeout <= CODE_TIMEOUT_S:
            raise Refused('bad_request', f'timeout is a whole number of seconds from 1 to {CODE_TIMEOUT_S}')
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        channel = _ToolChannel(ours, relay)
        try:
            return self.shown(self.run([sys.executable, '-I', '-c', _CODE_BOOT, self.lib_dir], folder, uid,
                                       timeout=timeout, stdin=code.encode('utf-8'), pass_fds=(theirs.fileno(),),
                                       env_extra={'AGENTOGAMI_TOOLS_FD': str(theirs.fileno())},
                                       cancelled=lambda: cancelled() or channel.lost, after_spawn=theirs.close,
                                       key=key))
        finally:
            theirs.close()
            channel.close()

    def file_tool(self, key, folder, uid, op, args, cancelled):
        """A file tool in a forked child as the conversation's uid, with an address-space limit and a timeout: the
        child decides and prints `{"result"}` or `{"error"}` (see `file_op`)."""
        request = json.dumps({'op': op, 'args': args, 'folder': folder, 'skills': self.skills_root})
        done = self.run([sys.executable, '-I', os.path.abspath(__file__), '--file-op'], folder, uid,
                        timeout=FILE_TOOL_TIMEOUT_S, stdin=request.encode('utf-8'), cancelled=cancelled,
                        out_cap=FILE_RESULT_BYTES, memory=FILE_TOOL_AS_BYTES, key=key)
        if done['timed_out']:
            raise Refused('timeout', f'{op} ran past {FILE_TOOL_TIMEOUT_S} s; narrow the path, the pattern or the file')
        raw, cut = done['out'].raw()
        try:
            answer = json.loads(raw) if not cut else None
        except ValueError:
            answer = None
        if not isinstance(answer, dict) or not ({'result'} == set(answer) or {'error'} == set(answer)):
            if done.get('out_of_memory') or done['exit_code'] in (-9, 137):
                raise Refused('too_large', f'{op} needed more memory than a file tool may use; work on a smaller part')
            raise Refused('internal', f'{op} ended without an answer')
        if 'error' in answer:
            error = answer['error'] if isinstance(answer['error'], dict) else {}
            raise Refused(str(error.get('code', 'internal'))[:40], str(error.get('message', ''))[:2000])
        return answer['result']

    def handle(self, request, conn):
        if not isinstance(request, dict) or request.get('v') != PROTOCOL or request.get('op') not in _OPS:
            raise Refused('bad_request', 'unknown request')
        op, args = request['op'], request.get('args', {})
        if op == 'ping':
            return {'ok': True, 'protocol': PROTOCOL}
        if not isinstance(args, dict):
            raise Refused('bad_request', 'args is an object')
        key = request.get('conversation')
        if op == 'forget':
            if not isinstance(key, str) or not _HEX_KEY.fullmatch(key):
                raise Refused('bad_request', 'conversation key refused')
            return self.forget(key)
        if not self.slots.acquire(blocking=False):
            raise Refused('busy', f'the sandbox is running {MAX_CONCURRENT_CALLS} calls already; try again shortly')
        try:
            folder, uid = self.folder(key)
            try:
                cancelled = conn.closed if conn is not None else (lambda: False)
                if op == 'terminal':
                    return self.terminal(key, folder, uid, args, cancelled)
                if op == 'execute_code':
                    return self.execute_code(key, folder, uid, args, cancelled, conn)
                return self.file_tool(key, folder, uid, op, args, cancelled)
            finally:
                self.release(key)
        finally:
            self.slots.release()


def _text(args, name):
    value = args.get(name)
    if not isinstance(value, str) or not value or len(value.encode('utf-8', errors='replace')) > MAX_TEXT_BYTES:
        raise Refused('bad_request', f'{name} is required text of at most {MAX_TEXT_BYTES:,} bytes')
    if '\x00' in value:
        raise Refused('bad_request', f'{name} contains a NUL character')
    return value


def _feed(pipe, data):
    try:
        pipe.write(data)
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


# --- the file tools, in their child -----------------------------------------------------------------------------------
# These run as the conversation's uid (`--file-op`), so permissions confine them; the containment below is defence in
# depth.


def _path(folder, skills, value, *, write=False):
    """The real path of `value` inside the folder (or, to read, inside /skills), refusing the rest by name."""
    if not isinstance(value, str) or not value or '\x00' in value or len(value) > 4096:
        raise Refused('bad_request', 'path refused')
    roots = [folder] if write or skills is None else [folder, skills]
    candidate = value if os.path.isabs(value) else os.path.join(folder, value)
    real = os.path.realpath(candidate)
    for root in roots:
        if real == root or real.startswith(root + os.sep):
            return real
    raise Refused('outside_folder', f'{value} is outside this conversation\'s folder'
                  + ('' if write or skills is None else ' and /skills'))


def _open_read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise Refused('not_found', 'no such file') from None
    except OSError as error:
        raise Refused('outside_folder' if error.errno == errno.ELOOP else 'unreadable',
                      'the path is a link' if error.errno == errno.ELOOP else 'the file cannot be read') from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused('not_a_file', 'the path is not a regular file')
    return fd


def _atomic_write(target, data):
    if os.path.islink(target) or os.path.isdir(target):
        raise Refused('not_a_file', 'the path is a link or a folder')
    temporary = os.path.join(os.path.dirname(target), f'.agentogami-write-{secrets.token_hex(8)}')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _read_file(folder, skills, args):
    path = _path(folder, skills, _text(args, 'path'))
    offset, limit = args.get('offset', 1), args.get('limit', READ_LIMIT_LINES)
    if type(offset) is not int or offset < 1 or type(limit) is not int or not 1 <= limit <= READ_LIMIT_LINES:
        raise Refused('bad_request', f'offset starts at 1; limit is 1 to {READ_LIMIT_LINES} lines')
    fd = _open_read(path)
    with os.fdopen(fd, 'rb') as handle:
        if b'\x00' in handle.read(8192):
            raise Refused('binary_file', f'{args["path"]} is not a text file')
        handle.seek(0)
        lines, chars, number, next_offset, cut = [], 0, 0, None, False
        while True:
            # A byte bound on every line (review P5): the rest of a longer line is read through, never held.
            raw = handle.readline(READ_LINE_BYTES)
            if not raw:
                break
            if not raw.endswith(b'\n') and len(raw) == READ_LINE_BYTES:
                cut = True
                while True:
                    rest = handle.readline(READ_LINE_BYTES)
                    if not rest or rest.endswith(b'\n'):
                        break
            number += 1
            if number < offset or next_offset is not None:
                continue
            if len(lines) >= limit:
                next_offset = number
                continue
            line = raw.decode('utf-8', errors='replace').rstrip('\r\n')
            entry = f'{number}|{line}'[:READ_MAX_CHARS]
            if chars + len(entry) + 1 > READ_MAX_CHARS and lines:
                next_offset = number
                continue
            lines.append(entry)
            chars += len(entry) + 1
    result = {'content': '\n'.join(lines), 'total_lines': number}
    if next_offset is not None:
        result['next_offset'] = next_offset
    if cut:
        result['note'] = f'lines longer than {READ_LINE_BYTES:,} bytes are cut'
    return result


def _write_file(folder, skills, args):
    target = _path(folder, skills, _text(args, 'path'), write=True)
    content = args.get('content')
    if not isinstance(content, str):
        raise Refused('bad_request', 'content is text')
    data = content.encode('utf-8')
    if len(data) > WRITE_MAX_BYTES:
        raise Refused('too_large', f'content is over {WRITE_MAX_BYTES:,} bytes; write the file in parts with '
                      'terminal or execute_code')
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    _atomic_write(target, data)
    return {'path': os.path.relpath(target, folder), 'bytes_written': len(data)}


_UPLOAD_ID = re.compile(r'[0-9a-f]{32}')


def _put(folder, skills, args):
    """S2 (files in): `data_b64` (at most one chunk) written at `offset` of a file in the conversation's folder, atomically.
    The bytes are staged in a hidden file beside the target (`.upload-<id>`, the host's `upload` id; one id per upload) and
    renamed over the target by the chunk that says `final`, so a reader never sees a half file and two uploads of one name
    never mix: the later rename wins whole (Hermes tools/environments/file_sync.py stages a sync the same way, then applies
    it). Offset 0 starts the staged file afresh; any other offset must be its current size, so a lost or repeated chunk is
    named. Without `upload`, the one call is the whole file (offset 0, final)."""
    target = _path(folder, skills, _text(args, 'path'), write=True)
    encoded, offset = args.get('data_b64'), args.get('offset', 0)
    upload, final = args.get('upload'), args.get('final', True)
    if not isinstance(encoded, str) or type(offset) is not int or offset < 0 or type(final) is not bool:
        raise Refused('bad_request', 'data_b64 is base64 text; offset is a whole number from 0; final is true or false')
    if upload is None:
        upload = secrets.token_hex(16)
        if offset != 0 or not final:
            raise Refused('bad_request', 'a chunked upload names its upload id')
    elif not isinstance(upload, str) or not _UPLOAD_ID.fullmatch(upload):
        raise Refused('bad_request', 'upload is 32 hex characters')
    if len(encoded) > 4 * (TRANSFER_CHUNK_BYTES // 3 + 1) + 4:
        raise Refused('too_large', f'a put moves at most {TRANSFER_CHUNK_BYTES:,} bytes; send the file in chunks')
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise Refused('bad_request', 'data_b64 is not base64') from None
    if len(data) > TRANSFER_CHUNK_BYTES:
        raise Refused('too_large', f'a put moves at most {TRANSFER_CHUNK_BYTES:,} bytes; send the file in chunks')
    if offset + len(data) > TRANSFER_MAX_BYTES:
        raise Refused('too_large', f'a file moved with put is at most {TRANSFER_MAX_BYTES:,} bytes')
    if os.path.isdir(target) or os.path.islink(target):
        raise Refused('not_a_file', 'the path is a link or a folder')
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    staged = os.path.join(os.path.dirname(target), f'.upload-{upload}')
    try:
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | (os.O_TRUNC if offset == 0 else 0), 0o600)
    except OSError as error:
        raise Refused('outside_folder' if error.errno == errno.ELOOP else 'unreadable',
                      'the path is a link' if error.errno == errno.ELOOP else 'the file cannot be written') from None
    with os.fdopen(fd, 'wb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Refused('not_a_file', 'the path is not a regular file')
        if offset and info.st_size != offset:
            raise Refused('bad_offset', f'the upload holds {info.st_size} bytes, so the next chunk starts there, not at {offset}')
        handle.seek(offset)
        handle.write(data)
    if final:
        try:
            if os.path.isdir(target) or os.path.islink(target):
                raise Refused('not_a_file', 'the path is a link or a folder')
            os.replace(staged, target)
        except BaseException:
            try:
                os.unlink(staged)    # the upload ended here and failed: nothing of it stays
            except OSError:
                pass
            raise
    return {'path': os.path.relpath(target, folder), 'size': offset + len(data)}


def _stat(folder, skills, args):
    """S2: whether a regular file of the conversation's folder exists, and its size (what `offer_file` checks before it
    offers the file for download)."""
    path = _path(folder, skills, _text(args, 'path'), write=True)
    fd = _open_read(path)
    with os.fdopen(fd, 'rb') as handle:
        size = os.fstat(handle.fileno()).st_size
    return {'path': os.path.relpath(path, folder), 'name': os.path.basename(path), 'size': size,
            'downloadable': size <= TRANSFER_MAX_BYTES}


def _get(folder, skills, args):
    """S2 (files out): one chunk of a regular file of the conversation's folder from `offset`, with the file's size and a
    version (size and modification time) the host compares across chunks."""
    path = _path(folder, skills, _text(args, 'path'), write=True)
    offset = args.get('offset', 0)
    if type(offset) is not int or offset < 0:
        raise Refused('bad_request', 'offset is a whole number from 0')
    fd = _open_read(path)
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if info.st_size > TRANSFER_MAX_BYTES:
            raise Refused('too_large', f'the file is over {TRANSFER_MAX_BYTES:,} bytes; make it smaller (compress or split it)')
        if offset > info.st_size:
            raise Refused('bad_offset', f'the file holds {info.st_size} bytes')
        handle.seek(offset)
        data = handle.read(TRANSFER_CHUNK_BYTES)
    return {'path': os.path.relpath(path, folder), 'name': os.path.basename(path), 'size': info.st_size, 'offset': offset,
            'eof': offset + len(data) >= info.st_size, 'version': [info.st_size, info.st_mtime_ns],
            'data_b64': base64.b64encode(data).decode('ascii')}


def _patch(folder, skills, args):
    target = _path(folder, skills, _text(args, 'path'), write=True)
    old, new = args.get('old_string'), args.get('new_string')
    replace_all = args.get('replace_all', False)
    if not isinstance(old, str) or not old or not isinstance(new, str) or type(replace_all) is not bool:
        raise Refused('bad_request', 'old_string is non-empty text; new_string is text')
    if old == new:
        raise Refused('bad_request', 'new_string must differ from old_string')
    fd = _open_read(target)
    with os.fdopen(fd, 'rb') as handle:
        if os.fstat(handle.fileno()).st_size > WRITE_MAX_BYTES:   # the byte bound, before reading
            raise Refused('too_large', f'the file is over {WRITE_MAX_BYTES:,} bytes; edit it with terminal')
        before = handle.read(WRITE_MAX_BYTES + 1)
    if len(before) > WRITE_MAX_BYTES:
        raise Refused('too_large', f'the file is over {WRITE_MAX_BYTES:,} bytes; edit it with terminal')
    if b'\x00' in before:
        raise Refused('binary_file', f'{args["path"]} is not a text file')
    text = before.decode('utf-8', errors='replace')
    count = text.count(old)
    if count == 0:
        raise Refused('no_match', f'old_string was not found in {args["path"]}. Read the file again with read_file and copy '
                      'old_string exactly from its current text, with the same indentation and line endings. '
                      'Do not send this call unchanged.')
    if count > 1 and not replace_all:
        raise Refused('ambiguous', f'old_string occurs {count} times. Add more surrounding lines to old_string so it '
                      'matches exactly one place, or set replace_all to true to change every one.')
    after = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    data = after.encode('utf-8')
    if len(data) > WRITE_MAX_BYTES:
        raise Refused('too_large', f'the result would be over {WRITE_MAX_BYTES:,} bytes')
    _atomic_write(target, data)
    name = os.path.relpath(target, folder)
    diff = ''.join(difflib.unified_diff(text.splitlines(True), after.splitlines(True), 'a/' + name, 'b/' + name))
    return {'path': name, 'replacements': count if replace_all else 1, 'diff': diff[:MAX_STDOUT_BYTES]}


def _search_files(folder, skills, args):
    pattern = _text(args, 'pattern')
    target = args.get('target', 'content')
    base = _path(folder, skills, args.get('path', '.'))
    glob = args.get('file_glob')
    limit, offset = args.get('limit', SEARCH_LIMIT), args.get('offset', 0)
    if (target not in ('content', 'files') or (glob is not None and (not isinstance(glob, str) or len(glob) > 256))
            or type(limit) is not int or not 1 <= limit <= SEARCH_MAX_LIMIT or type(offset) is not int or offset < 0):
        raise Refused('bad_request', f'target is content or files; limit 1 to {SEARCH_MAX_LIMIT}; offset from 0')
    try:
        regex = re.compile(pattern) if target == 'content' else None
    except re.error as error:
        raise Refused('bad_request', f'the pattern is not a regular expression: {error}') from None
    hits, skipped, stopped = [], [], False
    files = [] if os.path.isdir(base) else [base]
    if not files:
        for here, dirs, names in os.walk(base, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(here, d)))
            files.extend(os.path.join(here, name) for name in sorted(names))
            if len(files) > SEARCH_MAX_FILES:
                break
    if len(files) > SEARCH_MAX_FILES:
        files, stopped = files[:SEARCH_MAX_FILES], True
    for path in files:
        shown = os.path.relpath(path, folder) if path.startswith(folder) else path
        name = os.path.basename(path)
        if target == 'files':
            if fnmatch.fnmatch(name, pattern) and not os.path.islink(path):
                hits.append(shown)
            continue
        if glob is not None and not fnmatch.fnmatch(name, glob):
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_size > SEARCH_MAX_FILE_BYTES:   # the byte bound, before reading
                skipped.append(shown)
                continue
            data = handle.read(SEARCH_MAX_FILE_BYTES + 1)
        if b'\x00' in data[:8192]:
            continue
        for number, line in enumerate(data.decode('utf-8', errors='replace').splitlines(), 1):
            if regex.search(line):
                hits.append(f'{shown}:{number}:{line[:500]}')
    page = hits[offset:offset + limit]
    result = {'matches' if target == 'content' else 'files': page, 'total': len(hits)}
    if offset + limit < len(hits):
        result['next_offset'] = offset + limit
    if stopped:
        result['note'] = f'stopped after {SEARCH_MAX_FILES:,} files; search a narrower path'
    if skipped:
        result['skipped_large_files'] = skipped[:20]
    return result


_FILE_TOOLS = {'read_file': _read_file, 'write_file': _write_file, 'patch': _patch, 'search_files': _search_files,
               'put': _put, 'get': _get, 'stat': _stat}


def file_op(request):
    """The `--file-op` child: one file tool, answered as `{"result": ...}` or `{"error": {"code", "message"}}`."""
    try:
        op, args, folder, skills = request['op'], request['args'], request['folder'], request['skills']
        if op not in _FILE_TOOLS or not isinstance(args, dict):
            raise Refused('bad_request', 'unknown file tool')
        return {'result': _FILE_TOOLS[op](folder, skills, args)}
    except Refused as refused:
        return {'error': {'code': refused.code, 'message': refused.message}}
    except MemoryError:
        return {'error': {'code': 'too_large', 'message': 'the file is too large for this tool; use terminal'}}
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as error:
        return {'error': {'code': 'unreadable', 'message': f'the file tool failed: {type(error).__name__}'}}


def wipe(folder, ipc=False):
    """The `--wipe` child, as the folder's own uid (review round 2, S1, S2). It removes every SysV IPC object this uid
    owns or created (`ipc`), then every file and folder in `folder` without recursion: it holds one directory fd at a
    time (descending with openat, climbing with '..'), so neither depth nor path length matters, and it makes each
    folder writable again before emptying it. Exit 0 only when every IPC object is gone and the folder is empty."""
    ok = (remove_ipc() and remove_mqueues()) if ipc else True
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(folder, flags)
    except FileNotFoundError:
        return ok
    names = []
    try:
        while True:
            os.fchmod(fd, 0o700)
            sub = None
            with os.scandir(fd) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        sub = entry.name
                        break
                    os.unlink(entry.name, dir_fd=fd)
            if sub is not None:
                os.chmod(sub, 0o700, dir_fd=fd)   # a directory (never a link: is_dir did not follow); nothing else runs
                child = os.open(sub, flags, dir_fd=fd)
                os.close(fd)
                fd = child
                names.append(sub)
                continue
            if not names:
                return ok and not os.listdir(fd)
            parent = os.open('..', flags, dir_fd=fd)
            os.close(fd)
            fd = parent
            os.rmdir(names.pop(), dir_fd=fd)
    except OSError as error:
        print(f'wipe failed: {type(error).__name__}', file=sys.stderr)
        return False
    finally:
        os.close(fd)


_IPC_RMID = 0
MQUEUE = '/dev/mqueue'


def remove_mqueues(root=MQUEUE):
    """Unlink every POSIX message queue this uid owns (review round 3, S2: Docker mounts /dev/mqueue even with
    --ipc none; the launcher also sets fs.mqueue.queues_max=0 so none can be created). True when none of this uid's
    is left; a folder that cannot be read counts as a failure, so the uid stays out of the pool."""
    me = os.getuid()
    if not os.path.isdir(root):
        return True   # no mqueue file system in this namespace: no queue can be named, created or opened
    def mine():
        found = []
        for name in os.listdir(root):
            try:
                if os.stat(os.path.join(root, name), follow_symlinks=False).st_uid == me:
                    found.append(name)
            except FileNotFoundError:
                pass
        return found
    try:
        for name in mine():
            try:
                os.unlink(os.path.join(root, name))
            except FileNotFoundError:
                pass
        return not mine()
    except OSError:
        return False


def remove_ipc():
    """Remove every SysV shared memory segment, message queue and semaphore set this uid owns or created, from
    /proc/sysvipc (the owner or creator may IPC_RMID it). True when none is left."""
    libc = ctypes.CDLL(None, use_errno=True)
    me = os.getuid()
    calls = {'shm': lambda ident: libc.shmctl(ident, _IPC_RMID, None),
             'msg': lambda ident: libc.msgctl(ident, _IPC_RMID, None),
             'sem': lambda ident: libc.semctl(ident, 0, _IPC_RMID)}

    def mine(kind):
        try:
            with open(f'/proc/sysvipc/{kind}') as handle:
                header = handle.readline().split()
                rows = [dict(zip(header, line.split())) for line in handle if line.strip()]
        except OSError:
            return []
        return [int(row[{'shm': 'shmid', 'msg': 'msqid', 'sem': 'semid'}[kind]]) for row in rows
                if int(row.get('uid', -1)) == me or int(row.get('cuid', -1)) == me]
    for kind, remove in calls.items():
        for ident in mine(kind):
            remove(ident)
    return not any(mine(kind) for kind in calls)


# --- the script's tool channel ----------------------------------------------------------------------------------------


# Ported from hermes-agent@89a6e05d tools/code_execution_tool.py (the script's tool socket and its 50-call limit), with
# changes: an inherited socketpair, each request relayed to the host's dispatch
class _ToolChannel:
    """Relays the script's tool requests to the host connection, one at a time, at most CODE_MAX_TOOL_CALLS."""

    def __init__(self, sock, relay):
        self.sock, self.relay, self.calls, self.lost = sock, relay, 0, False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        reader = self.sock.makefile('rb')
        try:
            while True:
                line = reader.readline(RPC_REQUEST_BYTES + 1)
                if not line:
                    return
                if len(line) > RPC_REQUEST_BYTES or not line.endswith(b'\n'):
                    self._answer({'error': f'a tool request is limited to {RPC_REQUEST_BYTES:,} bytes'})
                    return
                try:
                    request = json.loads(line)
                    tool, args = request['tool'], request['args']
                    if not isinstance(tool, str) or not isinstance(args, dict) or set(request) != {'tool', 'args'}:
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    self._answer({'error': 'a tool request is {"tool": name, "args": {...}}'})
                    continue
                self.calls += 1
                if self.calls > CODE_MAX_TOOL_CALLS:
                    self._answer({'error': f'the limit of {CODE_MAX_TOOL_CALLS} tool calls per execute_code is reached'})
                    continue
                if self.relay is None:
                    self._answer({'error': 'no tools are reachable from this sandbox'})
                    continue
                answer = self.relay.rpc(self.calls, tool, args)
                if answer is None:
                    self.lost = True
                    return
                self._answer(answer)
        except OSError:
            return

    def _answer(self, value):
        try:
            self.sock.sendall(json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode('ascii') + b'\n')
        except OSError:
            pass

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
        self.thread.join(SWEEP_S)


# --- the host connection ----------------------------------------------------------------------------------------------


class Connection:
    """One host request: newline-delimited JSON frames. During execute_code the server sends `{"rpc": ...}` frames and
    reads `{"rpc_result": ...}` answers; the call ends with `{"result": ...}` or `{"error": {"code", "message"}}`."""

    def __init__(self, sock):
        self.sock = sock
        self.reader = sock.makefile('rb')
        self.write_lock = threading.Lock()
        self.eof = False

    def read(self):
        line = self.reader.readline(MAX_FRAME_BYTES + 1)
        if not line:
            self.eof = True
            return None
        if len(line) > MAX_FRAME_BYTES or not line.endswith(b'\n'):
            raise Refused('bad_request', 'frame too large')
        try:
            return json.loads(line)
        except ValueError:
            raise Refused('bad_request', 'frame is not JSON') from None

    def send(self, value):
        data = json.dumps(value, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii') + b'\n'
        with self.write_lock:
            self.sock.sendall(data)

    def closed(self):
        """Whether the host went away (it cancelled or gave up): a non-blocking peek that reads EOF."""
        if self.eof:
            return True
        try:
            data = self.sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            return False
        except OSError:
            return True
        return data == b''

    def rpc(self, seq, tool, args):
        """Relay one tool request to the host and return its answer, or None when the host is gone."""
        try:
            self.send({'rpc': {'seq': seq, 'tool': tool, 'args': args}})
            frame = self.read()
        except (OSError, Refused):
            return None
        if not isinstance(frame, dict) or not isinstance(frame.get('rpc_result'), dict):
            return None
        answer = frame['rpc_result']
        if answer.get('seq') != seq or not ({'result'} <= set(answer) or {'error'} <= set(answer)):
            return None
        return {'error': str(answer['error'])[:2000]} if 'error' in answer else {'result': answer['result']}


def peer_allowed(sock, trust_local_peers=False):
    """SO_PEERCRED: a client in another container (another PID namespace) is reported with pid 0 and is the host; a
    client inside this sidecar's namespace is sandboxed code, refused unless it is the relay's own user."""
    if trust_local_peers:
        return True
    pid, uid, _gid = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
    return pid == 0 or uid == RELAY_UID


def serve_connection(server, sock):
    conn = Connection(sock)
    try:
        if not peer_allowed(sock, server.trust_local_peers):
            conn.send({'error': {'code': 'peer_refused', 'message': 'this client may not call the sandbox server'}})
            return
        try:
            sock.settimeout(REQUEST_WAIT_S)
            request = conn.read()
            sock.settimeout(None)
            if request is None:
                return
            conn.send({'result': server.handle(request, conn)})
        except Refused as refused:
            conn.send({'error': {'code': refused.code, 'message': refused.message}})
        except Exception as error:  # a named internal error, never a traceback for the model
            print(f'code sandbox: request failed: {type(error).__name__}: {error}', file=sys.stderr)
            conn.send({'error': {'code': 'internal', 'message': f'the sandbox server failed: {type(error).__name__}'}})
    except OSError:
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass


# --- process setup ----------------------------------------------------------------------------------------------------

PR_SET_DUMPABLE, PR_SET_CHILD_SUBREAPER = 4, 36


def protect_self():
    """Not dumpable; SIGINT back to its default (PID 1 then ignores it from inside the namespace); a child subreaper
    when not PID 1, so escaped processes come back here to be killed; core dumps off; files private by default."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), 'prctl(PR_SET_DUMPABLE) failed')
    if os.getpid() != 1 and libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), 'prctl(PR_SET_CHILD_SUBREAPER) failed')
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    import resource
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)


# The capabilities the server needs (review round 2, S3/S4): CHOWN (0) to give a folder to its uid, KILL (5) to end its
# processes, SETGID (6) and SETUID (7) to switch a call to it. FOWNER is not needed: the server only chmods files it owns.
REQUIRED_CAPS = (1 << 0) | (1 << 5) | (1 << 6) | (1 << 7)


def check_confinement(status_path='/proc/self/status'):
    """With a uid pool (root in the container), refuse to serve unless no-new-privileges is set and the bounding set
    is exactly REQUIRED_CAPS: a container started with more (or without no-new-privileges) is not the sandbox."""
    with open(status_path) as handle:
        status = dict(line.rstrip('\n').split(':\t', 1) for line in handle if ':\t' in line)
    if status.get('NoNewPrivs') != '1':
        raise SystemExit('code sandbox: refusing to start without no-new-privileges')
    if int(status.get('CapBnd', '0'), 16) != REQUIRED_CAPS:
        raise SystemExit(f'code sandbox: refusing to start with capabilities {status.get("CapBnd")}; exactly '
                         f'{REQUIRED_CAPS:016x} (CHOWN, KILL, SETGID, SETUID) are allowed')


def check_socket_folder(socket_path):
    """With a uid pool, the socket's folder must be root's and writable by nobody else (review P1/P2: code that could
    write there could delete or replace the socket)."""
    info = os.stat(os.path.dirname(socket_path))
    if info.st_uid != 0 or info.st_mode & 0o022:
        raise SystemExit('code sandbox: the socket folder must be owned by root and not group- or other-writable')


def serve(socket_path, server):
    protect_self()
    if server.switch_users:
        check_confinement()
        check_socket_folder(socket_path)
    try:
        os.unlink(socket_path)
    except FileNotFoundError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(socket_path)
    os.chmod(socket_path, 0o666)  # the agent's host may run as another user; SO_PEERCRED decides who is served
    listener.listen(64)
    threading.Thread(target=server.reaper, daemon=True).start()
    print(f'code sandbox: serving protocol {PROTOCOL} on {socket_path}', file=sys.stderr, flush=True)
    while True:
        sock, _ = listener.accept()
        threading.Thread(target=serve_connection, args=(server, sock), daemon=True).start()


def relay(socket_path):
    """stdin -> the socket, the socket -> stdout, until both ends close (`docker exec -i -u 65533 ... --relay`)."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(socket_path)

    def upstream():
        try:
            while True:
                chunk = os.read(0, 65536)
                if not chunk:
                    break
                sock.sendall(chunk)
        except OSError:
            pass
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    threading.Thread(target=upstream, daemon=True).start()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return
        os.write(1, chunk)


def _pool(value):
    base, _, size = value.partition(':')
    base, size = int(base), int(size)
    if base < 1000 or size < 1 or base + size > RELAY_UID:
        raise ValueError('a uid pool is base:size, above the system users and below the relay user')
    return base, size


def main(argv):
    import argparse
    parser = argparse.ArgumentParser(prog='code-sandbox-server')
    parser.add_argument('--socket')
    parser.add_argument('--work')
    parser.add_argument('--skills')
    parser.add_argument('--lib')
    parser.add_argument('--relay', metavar='SOCKET')
    parser.add_argument('--file-op', action='store_true')
    parser.add_argument('--wipe', metavar='FOLDER')
    parser.add_argument('--wipe-ipc', action='store_true', help='with --wipe, as a pool uid: remove its SysV IPC objects')
    parser.add_argument('--uid-pool', type=_pool, help='base:size, the conversation uids (the container runs as root)')
    parser.add_argument('--trust-local-peers', action='store_true',
                        help='tests only: serve clients in this PID namespace (the host-side tests have no container)')
    parser.add_argument('--idle-reap-s', type=float, default=IDLE_REAP_S)
    parser.add_argument('--max-calls', type=int, default=MAX_CONCURRENT_CALLS)
    options = parser.parse_args(argv)
    if options.file_op:
        print(json.dumps(file_op(json.loads(sys.stdin.buffer.read())), ensure_ascii=True))
        return 0
    if options.wipe:
        return 0 if wipe(options.wipe, ipc=options.wipe_ipc) else 1
    if options.relay:
        relay(options.relay)
        return 0
    if not options.socket or not options.work:
        parser.error('--socket and --work are required')
    if options.uid_pool is not None and os.geteuid() != 0:
        parser.error('--uid-pool needs the server to run as root (with only SETUID, SETGID, KILL and CHOWN)')
    server = Server(work_root=options.work, skills_root=options.skills, lib_dir=options.lib,
                    trust_local_peers=options.trust_local_peers, idle_reap_s=options.idle_reap_s,
                    max_calls=options.max_calls, uid_pool=options.uid_pool)
    serve(options.socket, server)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

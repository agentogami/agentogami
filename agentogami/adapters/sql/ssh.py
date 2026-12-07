"""/04.58, design4.4/12.7: private, single-call trusted SSH forwarding.

No remote command, ambient identities, host configuration, TOFU or diagnostics.
Deployment supplies its approved native client path and SHA256; no PATH lookup.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import asynccontextmanager
import ctypes
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import threading
import time
import sys
import uuid

from agentogami.contracts import Secret
from . import SqlRefused, SqlSshRoute, _SQL_DEADLINE
from .mysql import _addresses

# Reuse agentogami@ef161296 bounded MySQL admission: no shared-executor
# credential work. A slot covers the WHOLE tunnel, including teardown, so each
# invocation always has one of these four workers available for its next step.
_TUNNEL_SLOTS = threading.BoundedSemaphore(4)
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sql-ssh")


def _remaining():
    remaining = _SQL_DEADLINE.get() - time.monotonic()
    if remaining <= 0:
        raise SqlRefused("query_cancelled")
    return remaining


def _spawn_owned(argv, **kwargs):
    if os.name == "nt":
        from .ssh_windows import spawn
        return spawn(argv, **kwargs)
    # Private pool workers remain alive throughout the invocation; Linux's
    # parent-death signal tracks the creating thread, not just its process ID.
    from .ssh_exec import spawn
    return spawn(argv, **kwargs)


def _start_guard(path, guardians):
    env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "PROGRAMDATA") if name in os.environ}
    process = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).with_name("ssh_files.py")), str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=env, close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    guardians.append(process)  # publish before any wait or credential-file write
    while True:
        _remaining()
        if process.poll() is not None:
            raise SqlRefused("database_unavailable")
        if os.name == "nt":
            import msvcrt
            from ctypes import wintypes
            available = wintypes.DWORD()
            peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
            peek.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
            peek.restype = wintypes.BOOL
            if not peek(msvcrt.get_osfhandle(process.stdout.fileno()), None, 0, None, ctypes.byref(available), None):
                raise SqlRefused("database_unavailable")
            ready = available.value > 0
        else:
            import select
            ready = bool(select.select([process.stdout], [], [], 0)[0])
        if ready:
            if process.stdout.read(1) != b"R":
                raise SqlRefused("database_unavailable")
            process.stdout.close()
            return
        time.sleep(min(.001, _remaining()))


def _reap(process):
    """Deadline bounds the wait; forced kernel termination still must be drained."""
    try:
        process.wait(timeout=max(.001, _SQL_DEADLINE.get() - time.monotonic()))
    except subprocess.TimeoutExpired:
        # No further authentication, query or file write is admitted. If the OS
        # delays exit acknowledgement, retain custody rather than abandon it.
        process.kill()
        while process.poll() is None:
            try:
                process.wait(timeout=.05)
            except subprocess.TimeoutExpired:
                pass


async def _joined(function, *args, _cancel_queued=False, _deadline=None):
    """Cancellation cannot abandon an admitted file/spawn/reap worker."""
    stopped = threading.Event()
    def perform():
        if _cancel_queued and stopped.is_set():
            return None  # a queued job never gains file/process authority late
        return function(*args)
    context = copy_context()
    if _deadline is not None:
        context.run(_SQL_DEADLINE.set, _deadline)
    task = asyncio.wrap_future(_POOL.submit(context.run, perform))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            stopped.set()
    if cancelled:
        # Retrieve failure without retaining native diagnostics in a task warning.
        if not task.cancelled():
            task.exception()
        raise asyncio.CancelledError
    return task.result()


def _private_directory(path):
    if os.name != "nt":
        os.chmod(path, 0o700)
        return
    # Seal the EMPTY directory before any key write; chmod alone isn't a DACL.
    system = Path(os.environ["SystemRoot"]) / "System32"
    result = subprocess.run([str(system / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
        capture_output=True, check=True, env={"SystemRoot": str(system.parent)}, timeout=_remaining())
    matches = re.findall(rb"S-1-[0-9-]+", result.stdout)
    if len(matches) != 1:
        raise ValueError("identity unavailable")
    subprocess.run([str(system / "icacls.exe"), str(path), "/inheritance:r", "/grant:r",
        "*" + matches[0].decode("ascii") + ":(OI)(CI)F"], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
        env={"SystemRoot": str(system.parent)}, timeout=_remaining())


def _listener_owned(port, pid):
    """Fail closed unless every loopback listener at the port belongs to this PID."""
    if os.name == "nt":
        # Windows IP Helper's MIB_TCPROW_OWNER_PID, TCP_TABLE_OWNER_PID_LISTENER.
        from ctypes import wintypes
        size = wintypes.DWORD()
        api = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
        api.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                        wintypes.ULONG, ctypes.c_int, wintypes.ULONG)
        api.restype = wintypes.DWORD
        if api(None, ctypes.byref(size), False, socket.AF_INET, 3, 0) != 122:
            return False
        buffer = ctypes.create_string_buffer(size.value)
        if api(buffer, ctypes.byref(size), False, socket.AF_INET, 3, 0):
            return False
        values = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD))
        owners = []
        for i in range(values[0]):
            row = 1 + 6 * i
            if socket.ntohs(values[row + 2] & 65535) == port:
                if values[row + 1] != int.from_bytes(socket.inet_aton("127.0.0.1"), "little"):
                    return False
                owners.append(values[row + 5])
        return bool(owners) and all(owner == pid for owner in owners)
    from .ssh_exec import listener_owned
    return listener_owned(port, pid)


class TrustedSshTunnel:
    def __init__(self, *, executable, sha256, dev=False):
        self.executable = Path(executable)
        if (not self.executable.is_absolute() or not re.fullmatch(r"[0-9a-f]{64}", sha256)
                or type(dev) is not bool):
            raise ValueError("SSH client requires an explicit approved absolute path and SHA256")
        self.sha256, self.dev = sha256, dev

    @asynccontextmanager
    async def open(self, route, database_port, credential):
        if not isinstance(route, SqlSshRoute) or not isinstance(credential, Secret):
            raise SqlRefused("credential_invalid")
        if not _TUNNEL_SLOTS.acquire(blocking=False):
            raise SqlRefused("query_cancelled")
        from .postgres import _PROBE_TIMEOUT_MS
        deadline = _SQL_DEADLINE.get() or (time.monotonic() + _PROBE_TIMEOUT_MS / 1000)
        async def joined(function, *args, **kwargs):
            # AsyncExitStack may exit in a different Task from entry. Capture
            # the absolute deadline, never carry a ContextVar token across yield.
            return await _joined(function, *args, _deadline=deadline, **kwargs)
        child, directory, guardians = [], [], []
        def prepare():
            if hashlib.sha256(self.executable.read_bytes()).hexdigest() != self.sha256:
                raise ValueError("client inventory mismatch")
            raw = json.loads(credential.reveal())
            if (set(raw) != {"user", "private_key"} or type(raw["user"]) is not str
                    or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", raw["user"])
                    or type(raw["private_key"]) is not str or not raw["private_key"]):
                raise ValueError("credential shape")
            _remaining()
            path = Path(tempfile.gettempdir()) / ("agentogami-sql-ssh-" + uuid.uuid4().hex)
            directory.append(path)
            _start_guard(path, guardians)  # recovery owns the directory before a secret exists
            _private_directory(path)
            _remaining()
            identity, known = path / "identity", path / "known_hosts"
            identity.write_text(raw["private_key"].rstrip("\r\n") + "\n", encoding="utf-8", newline="")
            os.chmod(identity, 0o600)
            alias = f"[{route.bastion_host}]:{route.bastion_port}"
            known.write_text(alias + " " + route.host_key + "\n", encoding="ascii", newline="")
            config = path / "config"
            config.write_text("User " + raw["user"] + "\n", encoding="ascii", newline="")
            os.chmod(config, 0o600)
            return config, identity, known, alias
        try:
            config, identity, known, alias = await joined(prepare, _cancel_queued=True)
            target = ipaddress.ip_address(route.target_ip)
            if target.is_loopback and not self.dev:
                raise SqlRefused("database_unavailable")
            try:
                bastion = ipaddress.ip_address(route.bastion_host)
            except ValueError:
                bastion = None
            if self.dev and bastion is not None and bastion.is_loopback:
                addresses = [str(bastion)]
            else:
                addresses = await _addresses(route.bastion_host, route.bastion_port)
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            remote = f"[{target}]" if target.version == 6 else str(target)
            # Ported from openclaw@c074824a2 src/infra/ssh-tunnel.ts:
            # startSshPortForward, with changes: no aliases/config/agent/TOFU,
            # exact numeric remote, pinned client and host key; opaque diagnostics.
            options = ["BatchMode=yes", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
                "ExitOnForwardFailure=yes", "ControlMaster=no", "ControlPath=none",
                "ControlPersist=no", "ForkAfterAuthentication=no", "IdentitiesOnly=yes",
                "IdentityAgent=none", "ForwardAgent=no", "ForwardX11=no", "ProxyCommand=none",
                "ProxyJump=none", "PasswordAuthentication=no", "KbdInteractiveAuthentication=no",
                "PreferredAuthentications=publickey", "PermitLocalCommand=no", "RequestTTY=no",
                "GlobalKnownHostsFile=" + os.devnull, 'UserKnownHostsFile="' + known.as_posix() + '"',
                "HostKeyAlias=" + alias, "HostKeyAlgorithms=ssh-ed25519"]
            argv = [str(self.executable), "-F", str(config), "-N", "-T", "-L",
                f"127.0.0.1:{port}:{remote}:{database_port}", "-p", str(route.bastion_port),
                "-i", str(identity)]
            for option in options:
                argv.extend(("-o", option))
            argv.extend(("--", addresses[0]))
            # Pinned Windows OpenSSH exits255 even for -V without PROGRAMDATA.
            # This public OS directory is not auth/config authority: -F, all
            # identity files, agents and known-host stores stay explicit above.
            env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "PROGRAMDATA") if name in os.environ}
            def spawn():
                _remaining()
                if guardians[0].poll() is not None:
                    raise SqlRefused("database_unavailable")
                child.append(_spawn_owned(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, env=env, close_fds=True,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
            await joined(spawn, _cancel_queued=True)
            while child[0].poll() is None:
                owned = await joined(_listener_owned, port, child[0].pid)
                if owned:
                    if child[0].poll() is not None:
                        break
                    yield "127.0.0.1", port
                    return
                # NET-NEW 10ms readiness poll; the caller's one total deadline
                # bounds this wait and all setup/auth/DB work/teardown custody.
                await asyncio.sleep(.01)
            raise SqlRefused("database_unavailable")
        except asyncio.CancelledError:
            raise
        except SqlRefused:
            raise
        except Exception:
            raise SqlRefused("database_unavailable") from None
        finally:
            def cleanup():
                if child:
                    process = child[0]
                    if process.poll() is None:
                        process.kill()
                    _reap(process)  # signal is not exit; join this exact child
                    if hasattr(process, "close"):
                        process.close()
                for guard in guardians:
                    guard.stdin.close()
                    # Recovery has a separate fixed 5s retry bound; do not kill
                    # it on the SQL deadline and orphan private material.
                    guard.wait(timeout=6)
                    if guard.returncode:
                        raise SqlRefused("database_unavailable")
                for path in directory:
                    if not path.exists():
                        continue
                    for entry in path.iterdir():
                        entry.unlink()
                    path.rmdir()
            try:
                await joined(cleanup)
            finally:
                _TUNNEL_SLOTS.release()

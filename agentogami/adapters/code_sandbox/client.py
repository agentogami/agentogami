"""S1 / the host side of the code sandbox's wire (server.py `Connection`), over a Unix socket or a `docker exec`
relay to that socket.

One request per connection: the host sends `{"v": 1, "op", "conversation", "args"}`; during execute_code the server
sends `{"rpc": {"seq", "tool", "args"}}` frames and this client answers each with `{"rpc_result": {"seq", "result" |
"error"}}`; the call ends with `{"result": ...}` or `{"error": {"code", "message"}}`. The client never half-closes its
side while it waits (the server reads EOF as "the host went away" and ends the call).

Errors are named, never "unknown" (P1-01's lesson; manager item 6):
- `SandboxUnavailable`: no connection could be made; nothing ran.
- `SandboxRefused(code, message)`: the server refused before running anything (`busy`, `bad_request`, `outside_folder`,
  `no_match`, ...).
- `SandboxStopped`: the connection ended before the call's answer (the server or its container stopped mid-call).
"""
from __future__ import annotations

import asyncio
import json

from agentogami.adapters.code_sandbox import server as wire

__all__ = ['DockerRelay', 'SandboxRefused', 'SandboxStopped', 'SandboxUnavailable', 'UnixSocket', 'request']

# NET-NEW: how long opening a connection (or starting the relay) may take before the sandbox counts as unreachable.
CONNECT_S = 10.0
SOCKET_PATH = '/run/agentogami-sandbox/sandbox.sock'
SERVER_PATH = '/opt/agentogami/code_sandbox_server.py'


class SandboxUnavailable(Exception):
    """No connection to the sandbox server could be made; nothing ran."""


class SandboxStopped(Exception):
    """The connection ended before the answer: the server or its container stopped during the call."""


class SandboxRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f'{code}: {message}')
        self.code, self.message = code, message


class UnixSocket:
    """The sidecar's socket on the volume it shares with this host (the doors: Go live, export, appliance)."""

    def __init__(self, path: str = SOCKET_PATH):
        self.path = path

    async def open(self):
        return await asyncio.open_unix_connection(self.path, limit=wire.MAX_FRAME_BYTES + 1)


class _ProcessWriter:
    def __init__(self, process):
        self.process = process

    def write(self, data):
        self.process.stdin.write(data)

    async def drain(self):
        await self.process.stdin.drain()

    def close(self):
        if self.process.returncode is None:
            try:
                self.process.stdin.close()
            except (OSError, RuntimeError):
                pass
            try:
                self.process.kill()
            except ProcessLookupError:
                pass

    async def wait_closed(self):
        try:
            await asyncio.wait_for(self.process.wait(), CONNECT_S)
        except asyncio.TimeoutError:
            pass


class DockerRelay:
    """`docker exec -i -u 65533:65533 <container> python3 -I <server> --relay <socket>`: the brain host's self-test and
    try-out sidecars, which share no volume with the host. The relay's user is the one the server admits from inside
    its own PID namespace (server.RELAY_UID); sandboxed code (65534) cannot become it."""

    def __init__(self, container: str, *, docker: str = 'docker', python: str = 'python3'):
        self.container, self.docker, self.python = container, docker, python

    def argv(self):
        return [self.docker, 'exec', '-i', '-u', f'{wire.RELAY_UID}:{wire.RELAY_UID}', self.container, self.python,
                '-I', SERVER_PATH, '--relay', SOCKET_PATH]

    async def open(self):
        process = await asyncio.create_subprocess_exec(*self.argv(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=wire.MAX_FRAME_BYTES + 1)
        return process.stdout, _ProcessWriter(process)


def _frame(value) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii') + b'\n'


async def request(connector, op: str, conversation: str | None, args: dict, *, timeout: float, rpc=None):
    """Send one request and return the server's `result`. `rpc(seq, tool, args)` answers each tool request of an
    execute_code script with `{"result": value}` or `{"error": text}`."""
    try:
        reader, writer = await asyncio.wait_for(connector.open(), CONNECT_S)
    except (OSError, asyncio.TimeoutError, ValueError) as error:
        raise SandboxUnavailable(type(error).__name__) from None
    try:
        body = {'v': wire.PROTOCOL, 'op': op, 'args': args}
        if conversation is not None:
            body['conversation'] = conversation
        try:
            writer.write(_frame(body))
            await writer.drain()
        except (OSError, RuntimeError):
            raise SandboxUnavailable('the connection closed before the request') from None
        async with asyncio.timeout(timeout):
            while True:
                try:
                    line = await reader.readline()
                except (OSError, ValueError, asyncio.LimitOverrunError):
                    raise SandboxStopped('the connection failed during the call') from None
                if not line:
                    raise SandboxStopped('the sandbox closed the connection before answering')
                try:
                    frame = json.loads(line)
                except ValueError:
                    raise SandboxStopped('the sandbox sent an unreadable answer') from None
                if not isinstance(frame, dict):
                    raise SandboxStopped('the sandbox sent an unreadable answer')
                if 'result' in frame:
                    return frame['result']
                if 'error' in frame:
                    error = frame['error'] if isinstance(frame['error'], dict) else {}
                    raise SandboxRefused(str(error.get('code', 'internal'))[:40], str(error.get('message', ''))[:2000])
                call = frame.get('rpc')
                if not isinstance(call, dict):
                    raise SandboxStopped('the sandbox sent an unknown frame')
                seq = call.get('seq')
                answer = ({'error': 'no tools are reachable from this sandbox'} if rpc is None
                          else await rpc(seq, call.get('tool'), call.get('args')))
                try:
                    writer.write(_frame({'rpc_result': {'seq': seq, **answer}}))
                    await writer.drain()
                except (OSError, RuntimeError):
                    raise SandboxStopped('the connection failed during the call') from None
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, RuntimeError):
            pass

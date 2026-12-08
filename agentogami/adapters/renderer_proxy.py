"""04.85 / I14: fixed SOCKS5 -> private 04.52 CONNECT socket.

Only the pproxy SOCKS wire mechanism is ported. Its generic server/scheduler,
DIRECT fallback, authentication, plugins and UDP transports are absent.
"""
import asyncio
import socket
import time

import h11

from agentogami.adapters.egress_broker import authority
from agentogami.adapters.renderer_policy import endpoint


async def _broker_socket():
    return await asyncio.open_unix_connection("/egress/proxy.sock", limit=16384)


# Ported from python-proxy@2.7.9 pproxy/proto.py:Socks5.accept and
# socks_address_stream (wheel sha256 a073d02616a47c43e1d20a547918c307dbda598c6d53869b165025f3cfe58e80),
# with changes: no auth/UDP, explicit exceptions instead of removable asserts,
# SOCKS success only AFTER the broker accepts the bounded CONNECT handshake.
async def _socks_target(reader, writer):
    if await reader.readexactly(1) != b"\x05":
        raise ValueError("SOCKS5 required")
    methods = await reader.readexactly((await reader.readexactly(1))[0])
    if b"\x00" not in methods:
        raise ValueError("SOCKS credentials are unsupported")
    writer.write(b"\x05\x00")
    await writer.drain()
    if await reader.readexactly(3) != b"\x05\x01\x00":
        raise ValueError("only SOCKS CONNECT is supported")
    kind = (await reader.readexactly(1))[0]
    if kind == 1:
        host = socket.inet_ntoa(await reader.readexactly(4))
    elif kind == 3:
        host = (await reader.readexactly((await reader.readexactly(1))[0])).decode("ascii")
    elif kind == 4:
        host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
    else:
        raise ValueError("unsupported SOCKS address")
    port = int.from_bytes(await reader.readexactly(2), "big")
    target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    authority(target)
    return target


async def _connect(reader, writer, target):
    parser = h11.Connection(h11.CLIENT, max_incomplete_event_size=16384)
    writer.write(parser.send(h11.Request(method=b"CONNECT", target=target.encode("ascii"),
        headers=[(b"Host", target.encode("ascii"))])))
    writer.write(parser.send(h11.EndOfMessage()))
    await writer.drain()
    while True:
        event = parser.next_event()
        if event is h11.NEED_DATA:
            chunk = await reader.read(16384)
            if not chunk:
                raise ValueError("incomplete broker reply")
            parser.receive_data(chunk)
        else:
            break
    # No informational status, redirects, authentication, or direct retry.
    if not isinstance(event, h11.Response) or event.status_code != 200:
        raise ValueError("broker refused CONNECT")
    return parser.trailing_data[0]


class BrokerSocksProxy:
    """One local listener, one fixed upstream; all address decisions stay there.

    NET-NEW hard bounds from the adoption packet: 8MiB combined tunnel traffic,
    32 connections (04.52), five second handshakes and 30 second worker lifetime.
    open_broker is a private trusted transport injection for offline tests.
    """
    def __init__(self, policy, *, open_broker=_broker_socket, byte_limit=8*1024*1024):
        self.policy, self._open_broker = policy, open_broker
        self.byte_limit, self.used = byte_limit, 0
        self._tasks, self._writers = set(), set()
        self._server = None
        self.failed = False
        self._endpoints = set(map(authority, policy.endpoints))

    def approved(self, url):
        """Called only after the trusted host/broker acknowledged this URL."""
        target = authority(endpoint(url))
        if target not in self._endpoints and len(self._endpoints) >= 256:
            raise ValueError("renderer endpoint limit exceeded")
        self._endpoints.add(target)

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=16384)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()
        for writer in tuple(self._writers):
            writer.close()
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _accept(self, reader, writer):
        if self.failed or len(self._tasks) >= 32 or time.time() >= self.policy.expires_at:
            self.failed = True
            writer.close()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _count(self, data):
        self.used += len(data)
        if self.used > self.byte_limit:
            self.failed = True
            raise ValueError("renderer network byte limit exceeded")

    async def _handle(self, reader, writer):
        remote_writer, pumps = None, []
        self._writers.add(writer)
        try:
            async def handshake():
                target = await _socks_target(reader, writer)
                if (time.time() >= self.policy.expires_at or
                        authority(target) not in self._endpoints):
                    raise ValueError("unapproved renderer endpoint")
                remote, upstream = await self._open_broker()
                self._writers.add(upstream)
                try:
                    pending = await _connect(remote, upstream, target)
                    return remote, upstream, pending
                except BaseException:
                    upstream.close()
                    self._writers.discard(upstream)
                    raise
            remote, remote_writer, pending = await asyncio.wait_for(handshake(), 5)
            if time.time() >= self.policy.expires_at:
                raise ValueError("renderer policy expired")
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            if pending:
                self._count(pending)
                writer.write(pending)
            await writer.drain()

            async def copy(source, destination):
                while not self.failed and time.time() < self.policy.expires_at:
                    data = await source.read(16384)
                    if not data:
                        return
                    self._count(data)
                    destination.write(data)
                    await destination.drain()
            pumps = [asyncio.create_task(copy(reader, remote_writer)), asyncio.create_task(copy(remote, writer))]
            done, _ = await asyncio.wait(pumps, timeout=min(30, max(0, self.policy.expires_at-time.time())),
                return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (ValueError, OSError, UnicodeError, h11.ProtocolError, asyncio.TimeoutError, asyncio.IncompleteReadError):
            self.failed = True
            if remote_writer is None:
                writer.write(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
                try:
                    await writer.drain()
                except OSError:
                    pass
        finally:
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            for stream in (remote_writer, writer):
                if stream is not None:
                    stream.close()
                    self._writers.discard(stream)

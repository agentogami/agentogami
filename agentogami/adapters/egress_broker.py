"""04.52 / brain-growth 4.2: trusted, per-execution network policy.

This module also runs inside the dedicated broker image, without importing the
agentogami host. Only host-approved exact authorities cross its private control
channel. Database secrets and database access belong to the separate SQL helper.
"""
from dataclasses import dataclass
import asyncio
import ipaddress
import json
import math
import os
import re
import socket
import sys
import time

import h11


def authority(value):
    """Canonical explicit host:port; no URL, credentials, wildcard or service."""
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("invalid egress authority")
    match = re.fullmatch(r"(\[[0-9a-fA-F:]+\]|[a-zA-Z0-9.-]+):([1-9][0-9]{0,4})", value)
    if match is None or int(match[2]) > 65535:
        raise ValueError("invalid egress authority")
    host = match[1].lower().rstrip(".")
    if host.startswith("["):
        host = str(ipaddress.IPv6Address(host[1:-1]))
    elif (len(host) > 253 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                               for part in host.split("."))):
        raise ValueError("invalid egress hostname")
    return host, int(match[2])


@dataclass(frozen=True)
class Policy:
    endpoints: tuple[str, ...]
    expires_at: float

    def __post_init__(self):
        if not isinstance(self.expires_at, (float, int)) or not math.isfinite(self.expires_at):
            raise ValueError("invalid egress expiry")
        # Materialize immutable values; the caller cannot mutate a granted list.
        object.__setattr__(self, "endpoints", tuple(self.endpoints))
        for endpoint in self.endpoints:
            authority(endpoint)

    def authorize(self, target):
        parsed = authority(target)
        if time.time() >= self.expires_at or parsed not in tuple(map(authority, self.endpoints)):
            raise ValueError("egress authority is not currently approved")
        return parsed


def resolve(host, port):
    # Ported from hermes-agent@0a374d167 tools/url_safety.py:
    # _resolved_http_connect_ips (402-432), with changes: no private exceptions;
    # reject all non-global/transition addresses; retain all-answer validation.
    if host in {"metadata.google.internal", "metadata.goog"}:
        raise ValueError("blocked egress hostname")
    try:
        answers = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except OSError as error:
        raise ValueError("egress DNS failed") from error
    safe = []
    for _, _, _, _, address in answers:
        ip = ipaddress.ip_address(address[0])
        # IPv4 transition forms must never tunnel around private-IP checks.
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or "%" in address[0]
                or isinstance(ip, ipaddress.IPv6Address) and
                (ip.ipv4_mapped is not None or ip.sixtofour is not None or ip.teredo is not None
                 or ip in ipaddress.ip_network("64:ff9b::/96")
                 or ip in ipaddress.ip_network("::ffff:0:0:0/96"))):
            raise ValueError("blocked egress DNS answer")
        if str(ip) not in safe and len(safe) < 8:
            safe.append(str(ip))
    if not safe:
        raise ValueError("egress DNS returned no addresses")
    return tuple(safe)


async def dial(host, port):
    # Hermes connect_tcp: numeric candidates only, with no check/resolve gap.
    # A prebuilt numeric socket also excludes any resolver inside open_connection.
    loop = asyncio.get_running_loop()
    ips = await asyncio.to_thread(resolve, host, port)
    for ip in ips:
        sock = socket.socket(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM)
        sock.setblocking(False)
        try:
            await asyncio.wait_for(loop.sock_connect(sock, (ip, port)), 5)
            return await asyncio.open_connection(sock=sock)
        except OSError:
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise ValueError("approved egress endpoint is unavailable")


async def serve(policy, control, directory):
    """Private stdin lease: EOF/expiry closes listener and every live connection.

    Ported from codex@a956835d linux-sandbox/src/proxy_routing.rs:
    spawn_host_bridge/run_host_bridge, with changes: Docker UDS volume replaces
    inherited namespace listener; a bounded heartbeat replaces Linux parentdeath.
    NET-NEW 1s lease, 32 connections, 16KiB headers and 5s handshake bound the
    trusted broker's exposure and resource use independently of hostile clients.
    """
    tasks = set()
    lease = time.monotonic() + 1
    alive = True

    def current():
        return alive and time.monotonic() < lease and time.time() < policy.expires_at

    async def handle(reader, writer):
        upstream = None
        pumps = []
        try:
            if not current():
                raise ValueError("expired broker")
            parser = h11.Connection(h11.SERVER, max_incomplete_event_size=16384)
            while True:
                event = parser.next_event()
                if event is h11.NEED_DATA:
                    data = await asyncio.wait_for(reader.read(16384), 5)
                    if not data:
                        raise ValueError("incomplete proxy request")
                    parser.receive_data(data)
                else:
                    break
            if not isinstance(event, h11.Request) or event.method != b"CONNECT":
                raise ValueError("only explicit CONNECT is supported")
            # Ported from codex@a956835d network-proxy/src/http_proxy.rs:
            # http_connect_accept: policy precedes connection creation.
            host, port = policy.authorize(event.target.decode("ascii"))
            if any(key in {b"content-length", b"transfer-encoding"} for key, _ in event.headers):
                raise ValueError("CONNECT request cannot carry an HTTP body")
            if not isinstance(parser.next_event(), h11.EndOfMessage):
                raise ValueError("invalid CONNECT framing")
            remote, upstream = await dial(host, port)
            if not current():
                raise ValueError("expired broker")
            policy.authorize(event.target.decode("ascii"))
            writer.write(parser.send(h11.Response(status_code=200, headers=[])))
            await writer.drain()
            pending, _ = parser.trailing_data
            if pending:
                upstream.write(pending)
                await upstream.drain()

            async def copy(source, target):
                while current():
                    chunk = await source.read(16384)
                    if not chunk:
                        return
                    target.write(chunk)
                    await target.drain()

            pumps = [asyncio.create_task(copy(reader, upstream)), asyncio.create_task(copy(remote, writer))]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        except (ValueError, OSError, UnicodeError, h11.ProtocolError, asyncio.TimeoutError):
            if upstream is None:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                try:
                    await writer.drain()
                except OSError:
                    pass
        finally:
            for task in pumps:
                task.cancel()
            if pumps:
                await asyncio.gather(*pumps, return_exceptions=True)
            if upstream is not None:
                upstream.close()
            writer.close()

    def accept(reader, writer):
        if len(tasks) >= 32 or not current():
            writer.close()
            return
        task = asyncio.create_task(handle(reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    os.chmod(directory, 0o755)
    path = directory + "/proxy.sock"
    server = await asyncio.start_unix_server(accept, path=path)
    os.chmod(path, 0o666)
    print("ready", flush=True)
    try:
        while current():
            remaining = min(lease - time.monotonic(), policy.expires_at - time.time())
            if remaining <= 0:
                break
            try:
                message = await asyncio.wait_for(control.readline(), remaining)
            except asyncio.TimeoutError:
                break
            if message != b"live\n":
                break
            lease = time.monotonic() + 1
    finally:
        alive = False
        server.close()
        await server.wait_closed()
        for task in tuple(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def main():
    reader = asyncio.StreamReader(limit=16384)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin.buffer)
    try:
        data = json.loads(await asyncio.wait_for(reader.readline(), 5))
        policy = Policy(tuple(data["endpoints"]), data["expires_at"])
        if time.time() >= policy.expires_at:
            raise ValueError("expired egress policy")
        await serve(policy, reader, "/egress")
    finally:
        transport.close()


if __name__ == "__main__":
    # Dedicated Linux helper process, not the async host.
    asyncio.run(main())

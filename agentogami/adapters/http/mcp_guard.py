"""The guarded HTTP client of a client-added MCP server (item C; design 10.5).

A client connects a remote MCP server by URL, so that URL is untrusted input: it must not reach our own network or a cloud
metadata service. This module gives the MCP SDK an `httpx` client whose every TCP connection is resolved again at connect time
and dialled by a checked numeric address (the pinning of `web._GuardedBackend`, Hermes `tools/url_safety.py`), whose responses
are capped, and which never follows a redirect (a redirected POST could replay a tool call, I7).

Two policies, chosen by the caller and never by the model or the client:
- the default (our platform, Go live): only public addresses;
- `allow_private_network` (a client's own delivered container, by the operator's container flag): private, loopback and
  CGNAT/tailnet addresses too. Link-local, unspecified, multicast, reserved addresses and the cloud metadata addresses stay
  refused in both.

Ported from hermes-agent@89a6e05d tools/url_safety.py:_SSRFGuardedAsyncNetworkBackend / _is_blocked_ip (as web.py ported them),
with changes: a private-network switch that never lifts the metadata and link-local block; and from
tools/mcp_tool_errors.py:_make_mcp_body_cap_transport (L322-400): a finite body is capped in total and a Server-Sent Events
stream per event (the counter resets at an event boundary), so a long-lived stream has no cumulative limit but one event cannot
fill memory. The cap is 10 MiB (OBSERVED, Hermes `_MCP_HTTP_MAX_BODY_BYTES`).
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from urllib.parse import parse_qsl, unquote, urlsplit

import httpcore
import httpx

from .web import WebAddressRefused, WebRequestRefused, checked_url

MAX_BODY_BYTES = 10 * 1024 * 1024    # OBSERVED: hermes-agent tools/mcp_tool_errors.py _MCP_HTTP_MAX_BODY_BYTES
_MAX_CONNECT_IPS = 8                 # OBSERVED: Hermes tools/url_safety.py _MAX_SSRF_CONNECT_IPS (= web.py)
_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_METADATA_HOSTS = frozenset({"metadata", "metadata.google.internal", "metadata.goog"})
# Metadata services that are not link-local: AWS's IPv6 one (a ULA address) and Alibaba's (inside CGNAT).
_METADATA_IPS = frozenset(ipaddress.ip_address(raw) for raw in ("169.254.169.254", "fd00:ec2::254", "100.100.100.200"))
_SECRET_QUERY = frozenset({"access_token", "api_key", "apikey", "auth_token", "authorization", "client_secret", "credential",
                           "credentials", "jwt", "password", "passwd", "secret", "session_id", "signature", "token"})
_SSE_BOUNDARY = re.compile(rb"(?:\r\n|\r(?!\n)|\n){2}")   # OBSERVED: Hermes _SSE_BOUNDARY_RE
_BOUNDARY_CARRY = 3                                       # the longest boundary ("\r\n\r\n") minus one byte


def check_ip(raw: str, allow_private: bool = False) -> str:
    if "%" in raw:
        raise WebAddressRefused("Web address is not public")
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        raise WebAddressRefused("Web address is invalid") from None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _TRANSLATED:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if isinstance(ip, ipaddress.IPv6Address) and ip.sixtofour is not None:
        # A 6to4 address (2002::/16) is judged by the IPv4 address inside it (metadata, 10.x, ...) and by nothing else: whether
        # Python calls 2002::/16 itself "global" changed between releases (it does not on 3.12.14 and 3.13), so the verdict
        # must not read the outer address's `is_global`.
        check_ip(str(ip.sixtofour), allow_private)
        return raw
    if (ip in _METADATA_IPS or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved):
        raise WebAddressRefused("Web address is not public")
    if not allow_private and not ip.is_global:
        raise WebAddressRefused("Web address is not public")
    return raw


def resolved_ips(host: str, port: int, allow_private: bool = False) -> list[str]:
    hostname = host.lower().rstrip(".")
    if not hostname or hostname in _METADATA_HOSTS or "%" in hostname or (hostname == "localhost" and not allow_private):
        raise WebAddressRefused("Web address is not public")
    try:
        answers = socket.getaddrinfo(hostname, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except OSError:
        raise WebAddressRefused("Web address could not be resolved") from None
    safe: list[str] = []
    for answer in answers:
        address = check_ip(answer[4][0], allow_private)      # every answer is checked, even past the dial list
        if address not in safe and len(safe) < _MAX_CONNECT_IPS:
            safe.append(address)
    if not safe:
        raise WebAddressRefused("Web address could not be resolved")
    return safe


def checked_mcp_url(url: str, allow_private: bool = False) -> str:
    """The URL a client may give for an MCP server, or `WebAddressRefused`. A name is not resolved here (connect time does)."""
    if not allow_private:
        return str(checked_url(url))
    try:
        if not isinstance(url, str) or any(ord(char) <= 32 or ord(char) == 127 for char in url) or "\\" in url:
            raise ValueError
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme not in ("http", "https") or not host or parsed.username is not None or parsed.password is not None
                or "%" in parsed.netloc or host.endswith(".") or host in _METADATA_HOSTS):
            raise ValueError
        if any(unquote(name).lower() in _SECRET_QUERY and value for name, value in parse_qsl(parsed.query)):
            raise ValueError
        parsed.port   # noqa: B018  (raises on a malformed port)
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            check_ip(host, True)
        return url
    except ValueError:
        raise WebAddressRefused("Web URL is unsupported, private or contains credentials") from None


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, backend, allow_private: bool):
        self._backend, self._allow_private = backend, allow_private

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        addresses = await asyncio.to_thread(resolved_ips, host, port, self._allow_private)
        last = None
        for address in addresses:
            try:
                return await self._backend.connect_tcp(address, port, timeout=timeout, local_address=local_address,
                                                       socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                last = error
        raise last or WebRequestRefused("Web address could not be connected")

    async def connect_unix_socket(self, path, **kwargs):
        raise WebRequestRefused("Web Unix sockets are unsupported")

    async def sleep(self, seconds):
        await self._backend.sleep(seconds)


class _CappedStream(httpx.AsyncByteStream):
    def __init__(self, stream, limit: int, event_stream: bool):
        self._stream, self._limit, self._events = stream, limit, event_stream

    async def __aiter__(self):
        total, event = 0, bytearray()
        try:
            async for chunk in self._stream:
                if not self._events:
                    total += len(chunk)
                    if total > self._limit:
                        raise WebRequestRefused("Web response exceeds the byte limit")
                else:
                    # only the open (unfinished) event is held; a completed event resets the count
                    start = max(len(event) - _BOUNDARY_CARRY, 0)
                    event += chunk
                    found = _SSE_BOUNDARY.search(event, start)
                    while found is not None:
                        if found.start() > self._limit:
                            raise WebRequestRefused("Web response exceeds the byte limit")
                        del event[:found.end()]
                        found = _SSE_BOUNDARY.search(event)
                    if len(event) > self._limit:
                        raise WebRequestRefused("Web response exceeds the byte limit")
                yield chunk
        finally:
            await self._stream.aclose()

    async def aclose(self):
        await self._stream.aclose()


class _Transport(httpx.AsyncBaseTransport):
    def __init__(self, *, allow_private: bool, limit: int):
        self._limit = limit
        self._pool = httpcore.AsyncConnectionPool(
            network_backend=_GuardedBackend(httpcore.AnyIOBackend(), allow_private), retries=0)

    async def handle_async_request(self, request):
        response = await self._pool.handle_async_request(httpcore.Request(
            request.method, url=httpcore.URL(scheme=request.url.raw_scheme, host=request.url.raw_host,
                                             port=request.url.port, target=request.url.raw_path),
            headers=request.headers.raw, content=request.stream, extensions=request.extensions))
        headers = list(response.headers)
        if any(token.strip().lower() != b"identity" for name, value in headers if name.lower() == b"content-encoding"
               for token in value.split(b",")):
            await response.aclose()                 # an encoded body could be a decompression bomb past the byte cap
            raise WebRequestRefused("Web response encoding is unsupported")
        length = next((value for name, value in headers if name.lower() == b"content-length"), b"")
        kind = next((value for name, value in headers if name.lower() == b"content-type"), b"")
        events = kind.split(b";", 1)[0].strip().lower() == b"text/event-stream"
        if length.isdigit() and not events and int(length) > self._limit:
            await response.aclose()
            raise WebRequestRefused("Web response exceeds the byte limit")
        return httpx.Response(response.status, headers=response.headers,
                              stream=_CappedStream(response.stream, self._limit, events), extensions=response.extensions)

    async def aclose(self):
        await self._pool.aclose()


def mcp_client_factory(*, allow_private_network: bool = False, limit: int | None = None):
    """An `McpHttpClientFactory` (mcp.shared._httpx_utils): headers, timeout and auth come from the SDK; the transport,
    redirects (never followed) and environment (no proxy variables) are ours. `max_redirects=0` is what the SDK's transports read:
    they follow a same-origin 307/308 themselves, whatever `follow_redirects` says (mcp 1.30.0 `stream_within_origin`)."""
    def factory(headers=None, timeout=None, auth=None, **_ignored):
        return httpx.AsyncClient(
            transport=_Transport(allow_private=allow_private_network, limit=MAX_BODY_BYTES if limit is None else limit),
            headers={"Accept-Encoding": "identity", **(headers or {})},
            timeout=timeout if timeout is not None else httpx.Timeout(30.0, read=300.0),
            auth=auth, follow_redirects=False, max_redirects=0, trust_env=False)
    return factory

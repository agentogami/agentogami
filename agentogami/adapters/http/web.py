"""04.49 strict public-web transport (brain-growth4.8; design7.3).

The HTTP connector keeps its reviewed fixed-origin semantics. This separate
transport resolves again at connect time and dials a checked numeric address;
httpcore retains the original origin for Host, TLS SNI and certificate checking.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

import httpcore
import httpx

from .sanitize import sanitize_error


class WebRequestRefused(ValueError):
    """A bounded public-web safety or response refusal; no raw URL/body diagnostic."""


class WebPageMissing(WebRequestRefused):
    """The site answered 404 or 410: the page is not there. That is the answer (W8 review: a paid scrape of it is not)."""


class WebRequestBlocked(WebRequestRefused):
    """The site refused the request itself (HTTP 401, 403, 407, 429 or 451): it is there, but not for this reader."""


class WebResponseNotText(WebRequestRefused):
    """The answer is not text the reader takes (an image, a PDF, an archive)."""


class WebAddressRefused(WebRequestRefused):
    """The address itself is unsafe (not public, malformed, carries a credential or cannot be resolved): the request was
    never sent, and no fallback reader may be handed the address either (W8: web_fetch's WaterCrawl fallback)."""


class WebAddressUnresolved(WebAddressRefused):
    """The address has no DNS answer (a lookup error, or no address at all), as against one that is not public. Typed,
    so a caller tells the two apart by class (the SQL drivers' connection stage), never by the message."""


# Ported from hermes-agent@0a374d167 tools/url_safety.py:_embedded_ipv4,
# _is_blocked_ip, _resolved_http_connect_ips (L250,276,402), with changes:
# no user/private/proxy exemptions, reject scoped addresses and require global IPs.
_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_BLOCKED_HOSTS = frozenset({"metadata", "metadata.google.internal", "metadata.goog", "localhost"})
_MAX_CONNECT_IPS = 8  # Hermes tools/url_safety.py:_MAX_SSRF_CONNECT_IPS
_SECRET_QUERY = frozenset({"access_token", "api_key", "apikey", "auth_token", "authorization", "awsaccesskeyid",
    "client_secret", "credential", "credentials", "jwt", "password", "passwd", "secret", "session_id",
    "signature", "token", "x_amz_security_token", "x_amz_signature", "x-amz-security-token", "x-amz-signature"})


def _checked_ip(raw: str):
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
        elif ip.is_site_local or ip.sixtofour is not None:
            # fec0::/10 (the old private range) reads as global in Python, and 2002::/16 (an IPv4 address inside) did in some
            # releases; neither is an address a public service is reached at
            raise WebAddressRefused("Web address is not public")
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise WebAddressRefused("Web address is not public")
    return raw


def _resolved_http_connect_ips(host: str, port: int) -> list[str]:
    hostname = host.lower().rstrip(".")
    if not hostname or hostname in _BLOCKED_HOSTS or "%" in hostname:
        raise WebAddressRefused("Web address is not public")
    try:
        answers = socket.getaddrinfo(hostname, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except OSError:
        raise WebAddressUnresolved("Web address could not be resolved") from None
    safe = []
    for answer in answers:
        address = _checked_ip(answer[4][0])
        # Validate EVERY answer even after the candidate dial list is full.
        if address not in safe and len(safe) < _MAX_CONNECT_IPS:
            safe.append(address)
    if not safe:
        raise WebAddressUnresolved("Web address could not be resolved")
    return safe


def literal_not_public(host: str) -> bool:
    """Whether `host` is a name the platform never dials (`_BLOCKED_HOSTS`) or an IP literal `_checked_ip` refuses, also in the
    spellings the system's resolver reads as an address (`2130706433`, `0x7f.1`, `0177.0.0.1`, `127.1`). A host name that has to
    be resolved is not judged here: its dial is (`_resolved_http_connect_ips`), since it can resolve anywhere."""
    name = host.lower().rstrip(".")
    if name in _BLOCKED_HOSTS:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        try:
            name = socket.inet_ntoa(socket.inet_aton(name))
        except (OSError, UnicodeError):
            return "%" in name
    try:
        _checked_ip(name)
    except WebAddressRefused:
        return True
    return False


def public_connect_ips(host: str, port: int) -> list[str]:
    """The checked public addresses a host resolves to, for a client that dials them itself (the SMTP adapter).
    Every answer is checked; a private, loopback or unresolvable host raises `WebAddressRefused`."""
    return _resolved_http_connect_ips(host, port)


def checked_url(url: str) -> httpx.URL:
    try:
        if not isinstance(url, str) or any(ord(char) <= 32 or ord(char) == 127 for char in url) or "\\" in url:
            raise ValueError
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or "%" in parsed.netloc or parsed.hostname.endswith(".")
                or parsed.hostname.lower() in _BLOCKED_HOSTS):
            raise ValueError
        if any(unquote(name).lower() in _SECRET_QUERY and value for name, value in parse_qsl(parsed.query)):
            raise ValueError
        target = httpx.URL(url)
        if not target.host or target.port == 0:
            raise ValueError
        if literal_not_public(target.host):
            raise ValueError
        return target
    except (ValueError, httpx.InvalidURL):
        raise WebAddressRefused("Web URL is unsupported, private or contains credentials") from None


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    # Ported from hermes-agent@0a374d167 tools/url_safety.py:
    # _SSRFGuardedAsyncNetworkBackend (L460), with changes: explicit backend
    # injection, strict policy only; public httpcore pool constructor seam.
    def __init__(self, backend):
        self._backend = backend

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        addresses = await asyncio.to_thread(_resolved_http_connect_ips, host, port)
        last = None
        for address in addresses:
            try:
                return await self._backend.connect_tcp(address, port, timeout=timeout,
                    local_address=local_address, socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                last = error
        raise last or WebRequestRefused("Web address could not be connected")

    async def connect_unix_socket(self, path, **kwargs):
        raise WebRequestRefused("Web Unix sockets are unsupported")

    async def sleep(self, seconds):
        await self._backend.sleep(seconds)


class _BoundedStream(httpx.AsyncByteStream):
    def __init__(self, stream, max_bytes, terminal_sse=False):
        self.stream, self.max_bytes = stream, max_bytes
        self.terminal_sse = terminal_sse

    async def __aiter__(self):
        received = 0
        # Linear in the body (review of 0bbf8875): each byte is normalised and searched once, so a hostile event stream in
        # 1-byte chunks costs no more than a short one. `pending` is the open block with \r\n already made \n; a chunk's
        # trailing \r waits for the next chunk.
        pending, carry_cr = bytearray(), False
        try:
            async for chunk in self.stream:
                received += len(chunk)
                if received > self.max_bytes:
                    raise WebRequestRefused("Web response exceeds the byte limit")
                yield chunk
                if self.terminal_sse:
                    data = b"\r" + chunk if carry_cr else chunk
                    carry_cr = data.endswith(b"\r")
                    start = max(len(pending) - 1, 0)
                    pending += (data[:-1] if carry_cr else data).replace(b"\r\n", b"\n")
                    end = pending.find(b"\n\n", start)
                    while end != -1:
                        block = bytes(pending[:end])
                        del pending[:end + 2]
                        if _terminal_state(block) is not None:
                            return  # bounded provider completion, never a POST resend
                        end = pending.find(b"\n\n")
        finally:
            await self.stream.aclose()

    async def aclose(self):
        await self.stream.aclose()


def _terminal_state(block: bytes):
    # reference-installed watercrawl-py0.9.2 api.py:process_eventstream and
    # create_search_request(L65,335): complete only on state/finished or failed.
    try:
        data = b"\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith(b"data:"))
        event = json.loads(data)
        state = event.get("data") if isinstance(event, dict) and event.get("type") == "state" else None
        if isinstance(state, dict) and state.get("status") in ("finished", "failed"):
            return state
    except (ValueError, RecursionError):
        pass
    return None


def terminal_search_state(body: str):
    for block in body.encode("utf-8").replace(b"\r\n", b"\n").split(b"\n\n"):
        state = _terminal_state(block)
        if state is not None:
            return state
    return None


class _WebTransport(httpx.AsyncBaseTransport):
    def __init__(self, *, max_bytes, network_backend):
        self.max_bytes = max_bytes
        # Supported httpcore1.0 pool seam, preserving verified TLS and origin
        # semantics; no mutation of httpx internals, proxy mounts or retry loop.
        self.pool = httpcore.AsyncConnectionPool(network_backend=_GuardedBackend(network_backend), retries=0)

    async def handle_async_request(self, request):
        response = await self.pool.handle_async_request(httpcore.Request(request.method,
            url=httpcore.URL(scheme=request.url.raw_scheme, host=request.url.raw_host,
                             port=request.url.port, target=request.url.raw_path),
            headers=request.headers.raw, content=request.stream, extensions=request.extensions))
        encodings = [value for name, value in response.headers if name.lower() == b"content-encoding"]
        if any(token.strip().lower() != b"identity" for value in encodings for token in value.split(b",")):
            # An encoded-byte cap alone allows decompression bombs in httpx's
            # eager decoder. Inspect every header/token before constructing its
            # response; a leading identity must not hide a later encoding.
            await response.aclose()
            raise WebRequestRefused("Web response encoding is unsupported")
        content_type = next((value for name, value in response.headers if name.lower() == b"content-type"), b"")
        # The response's type decides, not the request's Accept: WaterCrawl sends its event stream to Accept: application/json
        # and answers Accept: text/event-stream with 406 (live, 2026-10-27; watercrawl-py 0.9.2 sends application/json).
        terminal_sse = request.method == "GET" and content_type.split(b";", 1)[0].lower() == b"text/event-stream"
        return httpx.Response(response.status, headers=response.headers,
            stream=_BoundedStream(response.stream, self.max_bytes, terminal_sse), extensions=response.extensions)

    async def aclose(self):
        await self.pool.aclose()


def create_web_client(*, max_response_bytes: int = 1_048_576, network_backend=None) -> httpx.AsyncClient:
    # NET-NEW1MiB: bounded raw HTML/JSON input before decoding, rendering or spill.
    if type(max_response_bytes) is not int or max_response_bytes < 1:
        raise ValueError("web byte limit must be positive")
    return httpx.AsyncClient(transport=_WebTransport(max_bytes=max_response_bytes,
        network_backend=httpcore.AnyIOBackend() if network_backend is None else network_backend),
        trust_env=False, follow_redirects=False)


class _PageText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text, self.titles = [], []
        self._ignored, self._title = 0, False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._ignored += 1
        if tag == "title":
            self._title = True

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self._ignored = max(0, self._ignored-1)
        if tag == "title":
            self._title = False

    def handle_data(self, data):
        if not self._ignored and data.strip():
            self.text.append(data.strip())
            if self._title:
                self.titles.append(data.strip())


class WebFetcher:
    def __init__(self, client, *, timeout_s=30.0, max_redirects=5):
        self.client, self.timeout_s, self.max_redirects = client, timeout_s, max_redirects

    async def fetch(self, url: str) -> dict[str, str]:
        try:
            return await asyncio.wait_for(self._fetch(url), self.timeout_s)
        except WebRequestRefused:
            raise
        except asyncio.TimeoutError:
            raise WebRequestRefused("Web request timed out") from None
        except Exception:
            raise WebRequestRefused("Web request failed") from None

    async def fetch_raw(self, url, *, before_request=None):
        """04.85: bounded discovery input through the same per-hop transport.

        A caller's selection/robots check runs before EVERY request, including
        redirects. Missing resources remain distinguishable from network errors.
        """
        try:
            return await asyncio.wait_for(self._fetch(url, raw=True,
                before_request=before_request), self.timeout_s)
        except WebRequestRefused:
            raise
        except asyncio.TimeoutError:
            raise WebRequestRefused("Web request timed out") from None
        except Exception:
            raise WebRequestRefused("Web request failed") from None

    async def _fetch(self, url, *, raw=False, before_request=None):
        for step in range(self.max_redirects+1):
            target = checked_url(url)
            if before_request is not None:
                before_request(str(target))
            # Preflight refuses mixed/private answers before sending. The backend
            # repeats this at connect and dials only its checked numeric address.
            await asyncio.to_thread(_resolved_http_connect_ips, target.host, target.port or (443 if target.scheme == "https" else 80))
            request = httpx.Request("GET", target, headers={"Accept": "text/html, text/plain, application/json, application/xml, text/xml" if raw else "text/html, text/plain, application/json",
                                                            "Accept-Encoding": "identity",
                                                            **({"User-Agent": "agentogami-crawler"} if raw else {})},
                                    extensions={"timeout": httpx.Timeout(self.timeout_s).as_dict()})
            response = await self.client.send(request, auth=None, follow_redirects=False)
            try:
                if response.status_code in (301, 302, 303, 307, 308):
                    if step == self.max_redirects or not response.headers.get("location"):
                        raise WebRequestRefused("Web redirect limit reached")
                    url = urljoin(str(target), response.headers["location"])
                    continue
                if raw and response.status_code in (404, 410):
                    return {"url": str(target), "status": response.status_code, "content_type": "", "body": b""}
                if response.status_code in (404, 410):
                    raise WebPageMissing(f"Web page not found (HTTP {response.status_code})")
                if response.status_code in (401, 403, 407, 429, 451):
                    raise WebRequestBlocked("Web request was refused by the site")
                if not 200 <= response.status_code < 300:
                    raise WebRequestRefused("Web request failed")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if not (content_type.startswith("text/") or content_type in (
                        "application/json", "application/xhtml+xml", *(('application/xml',) if raw else ()))):
                    raise WebResponseNotText("Web response is not supported text")
                if raw:
                    return {"url": str(target), "status": response.status_code,
                            "content_type": content_type, "body": response.content}
                text, title = response.text, ""
                if content_type in ("text/html", "application/xhtml+xml"):
                    page = _PageText()
                    page.feed(text)
                    text, title = " ".join(page.text), " ".join(page.titles)
                return {"url": str(target), "title": sanitize_error(title), "content": sanitize_error(text)}
            finally:
                await response.aclose()

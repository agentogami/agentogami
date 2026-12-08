"""Offline DNS/socket fixture for the exact shipped 04.49 web descriptor.

Reuse tests/adapters/test_web_fetch.py:Stream/Network and the hosted retrieval
fixture's transport-only substitution; HTTP parsing, guards and tools stay real.
"""
from __future__ import annotations

import json
import socket
import ssl
from contextlib import contextmanager
from unittest.mock import patch

import httpcore

from agentogami.adapters.http.web import create_web_client
from agentogami.contracts import Secret
from agentogami.testing.conformance.composition import PlaceholderSecrets
from agentogami.testing.fakes.capability_conformance import HOSTILE

URL = "https://public.example/page"
TEXT = HOSTILE


class WebSecrets(PlaceholderSecrets):
    async def resolve(self, ref):
        if ref.secret == "WATERCRAWL_BASE_URL":
            return Secret("https://provider.example")
        return await super().resolve(ref)


# Reused from agentogami tests/adapters/test_web_fetch.py:Stream/Network/response.
class _Stream(httpcore.AsyncNetworkStream):
    def __init__(self, response, network):
        self.response, self.network, self.closed = response, network, False

    async def read(self, max_bytes, timeout=None):
        response, self.response = self.response[:max_bytes], self.response[max_bytes:]
        return response

    async def write(self, data, timeout=None):
        self.network.writes.append(data)

    async def aclose(self):
        self.closed = True

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        assert server_hostname in ("public.example", "provider.example")
        assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        return self


def _response(body, headers=b"Content-Type: text/plain\r\n"):
    return (b"HTTP/1.1 200 Offline\r\n" + headers
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)


class WebHTTPFixture(httpcore.AsyncNetworkBackend):
    def __init__(self, census):
        self.census = census
        state = {"type": "state", "data": {"status": "finished", "result": [
            {"url": URL, "title": "Offline public page", "description": TEXT}]}}
        self.responses = [
            _response(TEXT.encode()),
            _response(b'{"uuid":"9b494ef0-a619-4df4-9782-98c8db4a46e5"}', b"Content-Type: application/json\r\n"),
            _response(("data: " + json.dumps(state) + "\n\n").encode(), b"Content-Type: text/event-stream\r\n"),
        ]
        self.clients, self.streams, self.writes, self.calls = [], [], [], []
        self.seen = set()

    def client_factory(self, **kwargs):
        client = create_web_client(network_backend=self, **kwargs)
        self.clients.append(client)
        return client

    async def connect_tcp(self, host, port, **kwargs):
        from agentogami.kernel.dispatch.capability import authorized_action
        assert (host, port) == ("93.184.216.34", 443)
        action = authorized_action()
        assert action is not None, "web transport has no governed action"
        if action.prepared.call_key not in self.seen:
            self.seen.add(action.prepared.call_key)
            self.census.ran(action.prepared.tool, action)
        self.calls.append(action.prepared.tool)
        assert self.responses, "unexpected physical web request"
        stream = _Stream(self.responses.pop(0), self)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(self, path, **kwargs):
        raise AssertionError("web fixture forbids Unix sockets")

    async def sleep(self, seconds):
        raise AssertionError("web fixture forbids hidden reconnect/retry")


@contextmanager
def web_http_fixture(descriptor, census):
    fixture = WebHTTPFixture(census)
    original_dns = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host in ("public.example", "provider.example"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        # Database clients retain their real loopback connection; no public
        # name outside this explicit fixture may reach the system resolver.
        assert host in ("127.0.0.1", "::1", "localhost"), "unexpected fixture DNS destination"
        return original_dns(host, port, *args, **kwargs)

    with patch.object(descriptor, "_client_factory", fixture.client_factory), patch.object(socket, "getaddrinfo", resolve):
        yield fixture
    assert fixture.clients and all(client.is_closed for client in fixture.clients), "web fixture leaked its HTTP client"
    assert all(stream.closed for stream in fixture.streams), "web fixture leaked its socket"

"""T04.49: offline DNS and socket streams through the actual httpcore/httpx path."""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import socket
import ssl
import gzip

import httpcore
import pytest


def web_module():
    assert importlib.util.find_spec("agentogami.adapters.http.web") is not None, "web_fetch needs its connect-time internal-address guard"
    return importlib.import_module("agentogami.adapters.http.web")


class Stream(httpcore.AsyncNetworkStream):
    def __init__(self, response, network):
        self.response = response
        self.network = network
        self.closed = False

    async def read(self, max_bytes, timeout=None):
        response, self.response = self.response[:max_bytes], self.response[max_bytes:]
        return response

    async def write(self, data, timeout=None):
        self.network.writes.append(data)

    async def aclose(self):
        self.closed = True

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.network.tls.append((server_hostname, ssl_context.check_hostname, ssl_context.verify_mode))
        return self


class Network(httpcore.AsyncNetworkBackend):
    def __init__(self, *responses):
        self.responses = list(responses)
        self.connected, self.writes, self.tls, self.streams = [], [], [], []

    async def connect_tcp(self, host, port, **kwargs):
        self.connected.append((host, port))
        assert self.responses, "unexpected physical connection"
        stream = Stream(self.responses.pop(0), self)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(self, path, **kwargs):
        raise AssertionError("Unix sockets must be refused before dialing")

    async def sleep(self, seconds):
        raise AssertionError("the transport must not reconnect/retry invisibly")


def response(body=b"public page", *, status=200, headers=b"Content-Type: text/plain\r\n"):
    return (f"HTTP/1.1 {status} Offline\r\n".encode() + headers
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)


def resolver(monkeypatch, answers):
    calls = []

    def resolve(host, port, *args, **kwargs):
        calls.append(host)
        addresses = answers[min(len(calls)-1, len(answers)-1)]
        return [(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                for address in addresses]
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return calls


@pytest.mark.parametrize("url,answers,redirect", [
    ("http://127.0.0.1/", [["127.0.0.1"]], None),
    ("http://10.0.0.1/", [["10.0.0.1"]], None),
    ("http://169.254.169.254/latest/meta-data", [["169.254.169.254"]], None),
    ("http://[::ffff:127.0.0.1]/", [["::ffff:127.0.0.1"]], None),
    ("http://[::ffff:0:10.0.0.1]/", [["::ffff:0:10.0.0.1"]], None),
    ("https://public.example/", [["93.184.216.34"]], "http://10.0.0.1/private"),
    ("https://rebind.example/", [["93.184.216.34"], ["10.0.0.1"]], None),
    ("https://mixed.example/", [["93.184.216.34", "10.0.0.1"]], None),
])
def test_web_fetch_blocks_private_addresses_and_redirects(monkeypatch, url, answers, redirect):
    module = web_module()
    resolver(monkeypatch, answers)
    network = Network(response(status=302, headers=f"Location: {redirect}\r\n".encode()) if redirect else response())

    async def run():
        async with module.create_web_client(network_backend=network) as client:
            fetcher = module.WebFetcher(client, timeout_s=1)
            with pytest.raises(module.WebRequestRefused):
                await fetcher.fetch(url)
    asyncio.run(run())
    assert network.connected == ([("93.184.216.34", 443)] if redirect else [])
    assert all(stream.closed for stream in network.streams)


def test_web_response_compression_cannot_bypass_input_byte_bound(monkeypatch):
    module = web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    network = Network(response(gzip.compress(b"x" * 10_000),
        headers=b"Content-Type: text/plain\r\nContent-Encoding: gzip\r\n"))

    async def run():
        async with module.create_web_client(max_response_bytes=100, network_backend=network) as client:
            with pytest.raises(module.WebRequestRefused, match="encoding|byte limit"):
                await module.WebFetcher(client, timeout_s=1).fetch("https://public.example/")
    asyncio.run(run())
    assert network.connected == [("93.184.216.34", 443)]
    assert all(stream.closed for stream in network.streams)


@pytest.mark.parametrize("encodings", [
    (b"identity", b"gzip"),
    (b"identity", b"identity, gzip"),
    (b"identity, gzip",),
    (b"identity", b"GZip"),
])
def test_web_checks_every_encoding_header_and_token_before_decoding(monkeypatch, encodings):
    module = web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    body = gzip.compress(b"public words " * 2000)
    assert len(body) < 512
    headers = b"Content-Type: text/plain\r\n" + b"".join(
        b"Content-Encoding: " + value + b"\r\n" for value in encodings)
    network = Network(response(body, headers=headers))

    async def run():
        async with module.create_web_client(max_response_bytes=512, network_backend=network) as client:
            with pytest.raises(module.WebRequestRefused, match="encoding"):
                await module.WebFetcher(client, timeout_s=1).fetch("https://public.example/")
    asyncio.run(run())
    assert network.connected == [("93.184.216.34", 443)]
    assert all(stream.closed for stream in network.streams)


@pytest.mark.parametrize("encoding_headers", [b"", b"Content-Encoding: identity\r\nContent-Encoding: identity, identity\r\n"])
def test_web_fetch_connects_checked_ip_preserving_host_and_verified_tls(monkeypatch, encoding_headers):
    module = web_module()
    dns = resolver(monkeypatch, [["93.184.216.34"]])
    network = Network(response(b"<title>Public</title><p>safe text</p>", headers=b"Content-Type: text/html\r\n" + encoding_headers))

    async def run():
        async with module.create_web_client(network_backend=network) as client:
            fetched = await module.WebFetcher(client, timeout_s=1).fetch("https://public.example/page")
            assert fetched["content"] == "Public safe text"
            assert fetched["title"] == "Public"
            assert fetched["url"] == "https://public.example/page"
    asyncio.run(run())
    assert dns == ["public.example", "public.example"]
    assert network.connected == [("93.184.216.34", 443)]
    assert network.tls == [("public.example", True, ssl.CERT_REQUIRED)]
    wire = b"".join(network.writes)
    assert b"Host: public.example\r\n" in wire
    assert b"Authorization:" not in wire and b"Cookie:" not in wire and b"X-API-Key:" not in wire
    assert all(stream.closed for stream in network.streams)


@pytest.mark.parametrize("target", ["file:///etc/passwd", "https://user:pass@public.example/", "http://metadata.google.internal/",
    "http://100.64.0.1/", "http://224.0.0.1/", "http://[fe80::1]/", "http://[::1]/",
    "http://public%2eexample/", "https://public.example/?token=synthetic-link-key", "https://public.example\\@127.0.0.1/"])
def test_web_url_ambiguity_and_credentials_never_reach_a_socket(monkeypatch, target):
    module = web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    network = Network(response())

    async def run():
        async with module.create_web_client(network_backend=network) as client:
            with pytest.raises(module.WebRequestRefused):
                await module.WebFetcher(client, timeout_s=1).fetch(target)
    asyncio.run(run())
    assert network.connected == []


@pytest.mark.parametrize("case", ["body_limit", "redirect_limit", "dns_after_candidate_cap"])
def test_web_request_bounds_refuse_without_unbounded_io(monkeypatch, case):
    module = web_module()
    answers = [["93.184.216.34"]] if case != "dns_after_candidate_cap" else [[
        *[f"8.8.8.{n}" for n in range(1, 10)], "10.0.0.1"]]
    resolver(monkeypatch, answers)
    network = Network(*([response(status=302, headers=b"Location: /again\r\n")] * 3)
                      if case == "redirect_limit" else [response(b"x" * 200)])

    async def run():
        async with module.create_web_client(max_response_bytes=100, network_backend=network) as client:
            with pytest.raises(module.WebRequestRefused) as refused:
                # This checks the redirect count, using the production total
                # deadline so three OS TLS-context setups can finish. The
                # dedicated inflight test below checks the short time bound.
                fetcher = (module.WebFetcher(client, max_redirects=2) if case == "redirect_limit" else
                           module.WebFetcher(client, timeout_s=1, max_redirects=2))
                await fetcher.fetch("https://public.example/")
            if case == "redirect_limit":
                assert str(refused.value) == "Web redirect limit reached"
    asyncio.run(run())
    assert len(network.connected) == {"body_limit": 1, "redirect_limit": 3, "dns_after_candidate_cap": 0}[case]
    assert all(stream.closed for stream in network.streams)


@pytest.mark.parametrize("cancel", [False, True])
def test_web_inflight_timeout_or_cancel_closes_the_socket(monkeypatch, cancel):
    module = web_module()
    resolver(monkeypatch, [["93.184.216.34"]])

    async def run():
        began = asyncio.Event()
        network = Network()

        class SlowStream(Stream):
            async def read(self, max_bytes, timeout=None):
                began.set()
                await asyncio.Event().wait()

        async def connect(host, port, **kwargs):
            network.connected.append((host, port))
            stream = SlowStream(b"", network)
            network.streams.append(stream)
            return stream
        network.connect_tcp = connect
        async with module.create_web_client(network_backend=network) as client:
            call = asyncio.create_task(module.WebFetcher(client, timeout_s=1).fetch("https://public.example/"))
            if cancel:
                await asyncio.wait_for(began.wait(), 2)
                call.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await call
            else:
                with pytest.raises(module.WebRequestRefused, match="timed out"):
                    await call
        assert network.connected == [("93.184.216.34", 443)]
        assert all(stream.closed for stream in network.streams)
    asyncio.run(run())

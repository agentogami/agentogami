"""04.49 WaterCrawl wire contract, secret isolation and bounded completion."""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import sys
from pathlib import Path
from urllib.parse import quote

import pytest
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters"))
from test_web_fetch import Network, Stream, resolver, response, web_module  # noqa: E402

from agentogami.contracts import Secret, SecretErrorKind, SecretRef, SecretUnavailable


def provider_module():
    assert importlib.util.find_spec("agentogami.capabilities.web") is not None, "04.49 must ship the governed web capability"
    return importlib.import_module("agentogami.capabilities.web.provider")


class Secrets:
    def __init__(self, *, origin="https://provider.example", failed=False, credential="synthetic-watercrawl-key"):
        self.calls = []
        self.origin, self.failed = origin, failed
        self.credential = credential

    async def resolve(self, ref):
        self.calls.append(ref.secret)
        if ref.secret == "WATERCRAWL_BASE_URL":
            if self.failed:
                raise RuntimeError("synthetic-resolver-detail-must-not-leak")
            if self.origin is None:
                raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
            return Secret(self.origin)
        return Secret(self.credential)


class StallingStream(Stream):
    async def read(self, max_bytes, timeout=None):
        if not self.response:
            await asyncio.Event().wait()
        return await super().read(max_bytes, timeout)


class StreamingNetwork(Network):
    async def connect_tcp(self, host, port, **kwargs):
        self.connected.append((host, port))
        assert self.responses, "unexpected replay/request"
        stream = StallingStream(self.responses.pop(0), self)
        self.streams.append(stream)
        return stream


def completed_stream(*, status="finished", results=None):
    state = {"type": "state", "data": {"status": status, "result": results if results is not None else [
        {"url": "https://public.example/page", "title": "Public", "description": "a useful page"}]}}
    body = ("data: " + json.dumps(state) + "\r\n\r\n").encode()
    # No terminating chunk/EOF: the client must stop at the verified terminal
    # state and close its stream, as reference's installed SDK does.
    return (b"HTTP/1.1 200 Offline\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
            + f"{len(body):x}\r\n".encode() + body + b"\r\n")


def test_watercrawl_search_uses_verified_wire_mapping_without_post_replay(monkeypatch):
    provider, web = provider_module(), web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    network = StreamingNetwork(response(json.dumps({"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
        headers=b"Content-Type: application/json\r\n"), completed_stream())
    secrets = Secrets()

    async def run():
        async with web.create_web_client(network_backend=network) as client:
            search = provider.WaterCrawlProvider(client, secret=secrets.resolve, env="test")
            result = await search.search("offline query", 5)
            assert result == {"success": True, "data": {"web": [{"url": "https://public.example/page",
                "title": "Public", "description": "a useful page", "position": 1}]}}
    asyncio.run(run())
    wire = b"".join(network.writes)
    assert wire.count(b"POST /api/v1/core/search/ HTTP/1.1") == 1
    assert b"GET /api/v1/core/search/9b494ef0-a619-4df4-9782-98c8db4a46e5/status/?prefetched=true HTTP/1.1" in wire
    assert b'"query":"offline query","search_options":{},"result_limit":5' in wire
    assert wire.count(b"X-API-Key: synthetic-watercrawl-key") == 2
    # The live service answers Accept: text/event-stream with 406; the stream still stops at its terminal state (above).
    assert wire.count(b"Accept: application/json") == 2 and b"text/event-stream" not in wire
    assert secrets.calls == ["WATERCRAWL_BASE_URL", "WATERCRAWL_API_KEY", "WATERCRAWL_API_KEY"]
    assert all(stream.closed for stream in network.streams)


@pytest.mark.parametrize("echo", [
    "title", "description", "url", "key", "nested_key", "json_text", "post_key", "clean",
    "unicode_json", "double_url", "depth_bound", "node_bound", "character_bound",
    "normalized_url", "normalized_clean", "redacted_text", "redacted_url",
])
def test_watercrawl_decoded_fields_keys_and_urls_keep_per_request_secret_context(monkeypatch, echo):
    provider, web = provider_module(), web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    keys = ['review"quoted\\post-key', 'review"quoted\\get-key']
    if echo in ("normalized_url", "normalized_clean"):
        keys = ["a1b2c3d4e5f60718293a4b5c6d7e8f90", "c1e2d3f4a5b6c7d8e9f0ab12cd34ef56"]
    calls = []

    async def secret(ref):
        calls.append(ref.secret)
        if ref.secret == "WATERCRAWL_BASE_URL":
            return Secret("https://provider.example")
        return Secret(keys[len(calls)-2])

    credential = keys[0 if echo == "post_key" else 1]
    item = {"url": "https://public.example/page", "title": "ordinary", "description": "useful page"}
    if echo in ("title", "description", "post_key"):
        item["title" if echo == "post_key" else echo] = credential
    elif echo == "url":
        item["url"] += "?q=" + quote(credential, safe="")
    elif echo == "key":
        item[credential] = "ignored field"
    elif echo == "nested_key":
        item["ignored"] = [{credential: "nested field"}]
    elif echo == "json_text":
        item["description"] = json.dumps({"nested": credential})
    elif echo == "unicode_json":
        item["description"] = '"' + "".join(f"\\u{ord(char):04x}" for char in credential) + '"'
    elif echo == "double_url":
        item["url"] += "?q=" + quote(quote(credential, safe=""), safe="")
    elif echo == "depth_bound":
        nested = "ordinary"
        for _ in range(33):
            nested = [nested]
        item["ignored"] = nested
    elif echo == "node_bound":
        item["ignored"] = [0] * 10_001
    elif echo == "character_bound":
        item["ignored"] = "ordinary " * 111_112
    elif echo == "normalized_url":
        item["url"] = "https://" + credential.upper() + ".public.example/page"
        assert all(key not in item["url"] for key in keys)
    elif echo == "redacted_text":
        item["title"] = "[redacted]"
    elif echo == "redacted_url":
        item["url"] += "?q=[redacted]"
    network = StreamingNetwork(response(json.dumps({"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
        headers=b"Content-Type: application/json\r\n"), completed_stream(results=[item]))

    async def run():
        async with web.create_web_client(network_backend=network) as client:
            result = await provider.WaterCrawlProvider(client, secret=secret, env="test").search("query")
            sanitized = echo in ("title", "description", "key", "nested_key", "json_text")
            clean = echo in ("clean", "normalized_clean", "redacted_text", "redacted_url")
            assert result["success"] is (clean or sanitized)
            if clean:
                assert result["data"]["web"] == [{**item, "position": 1}]
            if sanitized:
                # Resolved values are removed from the selected decoded state.
                # Assert the exact safe hit, including ordinary data.
                assert result == {"success": True, "data": {"web": [{
                    "url": "https://public.example/page",
                    "title": "[redacted]" if echo == "title" else "ordinary",
                    "description": "[redacted]" if echo == "description" else (
                        '{"nested": "[redacted]"}' if echo == "json_text" else "useful page"),
                    "position": 1}]}}
            for key in keys:
                assert key not in str(result)
                assert quote(key, safe="") not in str(result)
    asyncio.run(run())
    assert calls == ["WATERCRAWL_BASE_URL", "WATERCRAWL_API_KEY", "WATERCRAWL_API_KEY"]
    wire = b"".join(network.writes)
    assert wire.count(b"POST /api/v1/core/search/ HTTP/1.1") == 1
    assert wire.count(b"GET /api/v1/core/search/") == 1
    assert len(network.connected) == 2
    assert all(stream.closed for stream in network.streams)


def test_watercrawl_concurrent_url_inspection_keeps_request_credentials_local():
    provider = provider_module()
    keys = {"first": "a1b2c3d4e5f60718293a4b5c6d7e8f90", "second": "c1e2d3f4a5b6c7d8e9f0ab12cd34ef56"}
    ids = {"first": "9b494ef0-a619-4df4-9782-98c8db4a46e5", "second": "eb731027-e123-4c47-b2af-4c932925b963"}
    secrets = {name: Secrets(credential=key) for name, key in keys.items()}
    reflected_url = "https://public.example/page?q=" + keys["first"]

    async def run():
        both_gets = asyncio.Event()
        gets, requests = [], []
        async def respond(request):
            requests.append(request.method)
            if request.method == "POST":
                name = json.loads(request.content)["query"]
                assert request.headers["X-API-Key"] == keys[name]
                return httpx.Response(200, json={"uuid": ids[name]})
            name = next(name for name, identifier in ids.items() if identifier in request.url.path)
            assert request.headers["X-API-Key"] == keys[name]
            gets.append(name)
            if len(gets) == 2:
                both_gets.set()
            await both_gets.wait()
            # The same literal is a credential only for the first search. The
            # second call must preserve its own ordinary public identifier.
            event = {"type": "state", "data": {"status": "finished", "result": [
                {"url": reflected_url, "title": "ordinary", "description": "useful page"}]}}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  text="data: " + json.dumps(event) + "\n\n")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            first, second = await asyncio.wait_for(asyncio.gather(*[
                provider.WaterCrawlProvider(client, secret=secrets[name].resolve, env="test").search(name)
                for name in ("first", "second")]), 5)
        assert first == {"success": False, "error": "Web search request failed"}
        assert second == {"success": True, "data": {"web": [{
            "url": reflected_url, "title": "ordinary", "description": "useful page", "position": 1}]}}
        assert sorted(gets) == ["first", "second"]
        assert requests.count("POST") == requests.count("GET") == 2
    asyncio.run(run())
    assert all(value.calls == ["WATERCRAWL_BASE_URL", "WATERCRAWL_API_KEY", "WATERCRAWL_API_KEY"]
               for value in secrets.values())


@pytest.mark.parametrize("case", ["failed_status", "failed_control", "empty_array", "first_finished", "finished_status"])
def test_watercrawl_first_terminal_frame_survives_response_redaction(monkeypatch, case):
    provider, web = provider_module(), web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    credential = {"failed_status": "failed", "empty_array": "[]", "finished_status": "finished"}.get(case, "unrelated-current-key")
    canonical = {"url": "https://public.example/canonical", "title": "ordinary", "description": "useful page"}
    first = {"status": "failed", "result": []} if case.startswith("failed_") else {
        "status": "finished", "result": [canonical] if case in ("first_finished", "finished_status") else []}
    later = {"status": "finished", "result": [{"url": "https://public.example/later?q=" + quote(
        credential if case != "failed_control" else "failed", safe=""),
        "title": "later frame", "description": "must not replace the first terminal"}]}
    # Both terminal events arrive in one bounded transport chunk. Credential
    # redaction must not change which original event controls the result.
    body = "".join("data: " + json.dumps({"type": "state", "data": state}) + "\r\n\r\n"
                   for state in (first, later)).encode()
    network = Network(response(json.dumps({"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
        headers=b"Content-Type: application/json\r\n"), response(body, headers=b"Content-Type: text/event-stream\r\n"))
    secrets = Secrets(credential=credential)
    async def run():
        async with web.create_web_client(network_backend=network) as client:
            result = await provider.WaterCrawlProvider(client, secret=secrets.resolve, env="test").search("query")
        if case.startswith("failed_"):
            assert result["success"] is False
            assert "data" not in result
        else:
            assert result == {"success": True, "data": {"web": [
                {**canonical, "position": 1}] if case in ("first_finished", "finished_status") else []}}
    asyncio.run(run())
    assert secrets.calls == ["WATERCRAWL_BASE_URL", "WATERCRAWL_API_KEY", "WATERCRAWL_API_KEY"]
    wire = b"".join(network.writes)
    assert wire.count(b"POST /api/v1/core/search/ HTTP/1.1") == 1
    assert wire.count(b"GET /api/v1/core/search/") == 1
    assert len(network.connected) == 2 and all(stream.closed for stream in network.streams)


@pytest.mark.parametrize("failure", ["redirect", "http_error", "bad_uuid", "failed", "bad_result"])
def test_watercrawl_errors_are_bounded_and_never_replay_the_post(monkeypatch, failure):
    provider, web = provider_module(), web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    created = response(json.dumps({"uuid": "../../private" if failure == "bad_uuid" else "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
                       headers=b"Content-Type: application/json\r\n")
    if failure == "redirect":
        created = response(status=302, headers=b"Location: http://10.0.0.1/?token=synthetic-watercrawl-key\r\n")
    elif failure == "http_error":
        created = response(b'{"error":"synthetic-watercrawl-key"}', status=401)
    network = StreamingNetwork(created, completed_stream(status="failed" if failure == "failed" else "finished",
        results={"bad": "synthetic-watercrawl-key"} if failure == "bad_result" else None))
    secrets = Secrets()

    async def run():
        async with web.create_web_client(network_backend=network) as client:
            result = await provider.WaterCrawlProvider(client, secret=secrets.resolve, env="test", timeout_s=1).search("query")
            assert result["success"] is False
            assert "synthetic-watercrawl-key" not in json.dumps(result)
            assert len(json.dumps(result)) < 1000
    asyncio.run(run())
    assert b"".join(network.writes).count(b"POST /api/v1/core/search/ HTTP/1.1") == 1
    assert len(network.connected) == (2 if failure in ("failed", "bad_result") else 1)
    assert all(stream.closed for stream in network.streams)


@pytest.mark.parametrize("failure", ["missing", "resolver", "auth"])
def test_watercrawl_default_origin_requires_genuinely_unconfigured_reference(monkeypatch, failure):
    provider, web = provider_module(), web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    network = StreamingNetwork(response(json.dumps({"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
        headers=b"Content-Type: application/json\r\n"), completed_stream())
    secrets = Secrets(origin=None, failed=failure == "resolver")

    async def secret(ref):
        if failure == "auth" and ref.secret == "WATERCRAWL_BASE_URL":
            raise SecretUnavailable(ref.secret, SecretErrorKind.AUTH_FAILED)
        return await secrets.resolve(ref)

    async def run():
        async with web.create_web_client(network_backend=network) as client:
            result = await provider.WaterCrawlProvider(client, secret=secret, env="test").search("query")
            assert result["success"] is (failure == "missing")
            assert "synthetic" not in json.dumps(result)
    asyncio.run(run())
    assert len(network.connected) == (2 if failure == "missing" else 0)
    if failure == "missing":
        assert b"Host: app.watercrawl.dev\r\n" in b"".join(network.writes)


def test_watercrawl_auth_and_shared_client_defaults_never_reach_fetch(monkeypatch):
    provider, web = provider_module(), web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    network = Network(response(json.dumps({"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
        headers=b"Content-Type: application/json\r\nSet-Cookie: inherited=synthetic-cookie; Path=/\r\n"),
        completed_stream(results=[{"url": "https://public.example/", "title": "ordinary title words " * 100,
                                   "description": "synthetic-watercrawl-key"}]), response())
    secrets = Secrets()

    async def run():
        async with web.create_web_client(network_backend=network) as client:
            client.headers["Authorization"] = "synthetic-client-default"
            client.auth = httpx.BasicAuth("synthetic-user", "synthetic-password")
            result = await provider.WaterCrawlProvider(client, secret=secrets.resolve, env="test").search("query")
            assert result["success"] and len(result["data"]["web"][0]["title"]) == 300
            assert "synthetic-watercrawl-key" not in json.dumps(result)
            before = list(secrets.calls)
            await web.WebFetcher(client).fetch("https://provider.example/page")
            assert secrets.calls == before
    asyncio.run(run())
    wire = b"".join(network.writes)
    last_request = wire.split(b"GET /page HTTP/1.1")[-1]
    assert b"X-API-Key:" not in last_request and b"Cookie:" not in last_request and b"Authorization:" not in last_request
    assert b"synthetic-client-default" not in wire and b"synthetic-user" not in wire
    assert all(stream.closed for stream in network.streams)


def test_web_deployment_uses_secret_references_and_config_cannot_choose_provider():
    from agentogami.kernel.compose import DeploySpec, load_deploy
    from agentogami.capabilities.web.descriptor import WebConfig
    from pydantic import ValidationError
    path = Path(__file__).resolve().parents[2] / "examples" / "assist_minimal" / "deploy" / "dev.yaml"
    raw = load_deploy(path).model_dump(mode="json")
    raw["capabilities"] = {"web": {}}
    binding = DeploySpec.model_validate(raw).capabilities["web"]
    assert binding.api_key == SecretRef(secret="WATERCRAWL_API_KEY")
    assert binding.base_url == SecretRef(secret="WATERCRAWL_BASE_URL")
    assert (binding.timeout_s, binding.max_response_bytes, binding.max_redirects) == (30.0, 1_048_576, 5)
    for config in ({"base_url": "https://model-selected.invalid"}, {"api_key": "synthetic-literal"}):
        with pytest.raises(ValidationError):
            WebConfig.model_validate(config)
    raw["capabilities"]["web"]["api_key"] = "synthetic-literal"
    with pytest.raises(ValidationError) as refused:
        DeploySpec.model_validate(raw)
    assert "synthetic-literal" not in str(refused.value)


def test_watercrawl_unfinished_completion_is_bounded_and_closed(monkeypatch):
    provider, web = provider_module(), web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    unfinished = b'data: {"type":"state","data":{"status":"processing"}}\n\n' * 100
    stream = (b"HTTP/1.1 200 Offline\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
              + f"{len(unfinished):x}\r\n".encode() + unfinished + b"\r\n")
    network = StreamingNetwork(response(json.dumps({"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
        headers=b"Content-Type: application/json\r\n"), stream)
    secrets = Secrets()
    refused = []

    async def run():
        async with web.create_web_client(network_backend=network, max_response_bytes=200) as client:
            send = client.send

            async def observe_send(*args, **kwargs):
                try:
                    return await send(*args, **kwargs)
                except web.WebRequestRefused as error:
                    refused.append(str(error))
                    raise

            monkeypatch.setattr(client, "send", observe_send)
            # OS TLS-context creation and executor scheduling belong outside a
            # short timing assertion. Keep the production deadline here; the
            # separate stalled-stream test exercises the real short deadline.
            result = await provider.WaterCrawlProvider(client, secret=secrets.resolve, env="test").search("query")
            assert result["success"] is False
    asyncio.run(run())
    assert refused == ["Web response exceeds the byte limit"]
    assert len(network.connected) == 2
    assert b"".join(network.writes).count(b"POST /api/v1/core/search/ HTTP/1.1") == 1
    assert all(stream.closed for stream in network.streams)


def test_watercrawl_unfinished_completion_deadline_cancels_and_closes_stream():
    provider = provider_module()
    requests = []

    class UnfinishedCompletion(httpx.AsyncByteStream):
        stalled = cancelled = closed = False

        async def __aiter__(self):
            yield b'data: {"type":"state","data":{"status":"processing"}}\n\n'
            self.stalled = True
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

        async def aclose(self):
            self.closed = True

    stream = UnfinishedCompletion()

    def respond(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"})
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)

    async def run():
        # Existing MockTransport removes OS TLS/DNS setup from this proof. The
        # provider and connector still await real asyncio deadlines and cleanup.
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            started = asyncio.get_running_loop().time()
            result = await provider.WaterCrawlProvider(client, secret=Secrets().resolve,
                                                       env="test", timeout_s=0.5).search("query")
            elapsed = asyncio.get_running_loop().time() - started
            assert result == {"success": False, "error": "Web search request failed"}
            assert 0.5 <= elapsed < 5  # deadline fires; allow loaded-scheduler jitter

    asyncio.run(run())
    assert [request.method for request in requests] == ["POST", "GET"]
    assert stream.stalled and stream.cancelled and stream.closed


def test_watercrawl_whole_search_deadline_cancels_pending_credential_resolution():
    provider = provider_module()
    calls, requests = [], []

    async def run():
        resolving, cancelled = asyncio.Event(), asyncio.Event()

        async def secret(ref):
            calls.append(ref.secret)
            if ref.secret == "WATERCRAWL_BASE_URL":
                return Secret("https://provider.example")
            # Credential resolution precedes the connector's send timeout.
            # Only the provider's whole-search deadline can stop this await.
            resolving.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        def respond(request):
            requests.append(request)
            raise AssertionError("unresolved credentials must prevent sending")

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            started = asyncio.get_running_loop().time()
            search = provider.WaterCrawlProvider(client, secret=secret, env="test", timeout_s=0.5)
            try:
                result = await asyncio.wait_for(search.search("query"), 5)
            except asyncio.TimeoutError:
                pytest.fail("whole-search deadline did not cancel pending credential resolution")
            elapsed = asyncio.get_running_loop().time() - started
            assert result == {"success": False, "error": "Web search request failed"}
            assert 0.5 <= elapsed < 5
            assert resolving.is_set() and cancelled.is_set()

    asyncio.run(run())
    assert calls == ["WATERCRAWL_BASE_URL", "WATERCRAWL_API_KEY"]
    assert requests == []


def test_web_owned_client_close_finishes_before_repeated_cancellation(tmp_path):
    from agentogami.capabilities.web.descriptor import WebConfig, WebDescriptor
    from agentogami.kernel.compose.capabilities import CapabilityBuildContext
    secrets = Secrets()

    async def run():
        entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        clients = []

        class Client(httpx.AsyncClient):
            async def aclose(self):
                closing.set()
                await release.wait()
                await super().aclose()

        def factory(**kwargs):
            client = Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
            clients.append(client)
            return client
        descriptor = WebDescriptor(client_factory=factory)
        parts = descriptor.build(CapabilityBuildContext(config=WebConfig(), binding={}, env="test", models={},
                                                       secrets=secrets, root=tmp_path))
        [binding] = parts.toolsets

        async def use():
            async with binding.toolset:
                entered.set()
                await asyncio.Event().wait()
        task = asyncio.create_task(use())
        await entered.wait()
        task.cancel()
        await closing.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(clients) == 1 and clients[0].is_closed
        assert binding.toolset._backend._client is None
    asyncio.run(run())


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, body, size):
        self.body, self.size = body, size

    async def __aiter__(self):
        for index in range(0, len(self.body), self.size):
            yield self.body[index:index + self.size]

    async def aclose(self):
        pass


def _read_bounded(body, size):
    web = web_module()

    async def read():
        return b"".join([chunk async for chunk in web._BoundedStream(_Chunks(body, size), len(body), terminal_sse=True)])
    return asyncio.run(read())


def test_an_unterminated_event_stream_in_one_byte_chunks_is_scanned_in_linear_time():
    """Review of 0bbf8875: the terminal-state scan now runs on any GET answered as text/event-stream, including web_fetch on
    a page the model picks. The old scan rebuilt and searched the whole buffer on every chunk: 128 KiB in 1-byte chunks
    took about 13 s of CPU on the shared event loop (64 KiB 3.3 s, 256 KiB 53.7 s). Each byte is now scanned once."""
    import time
    body = b"data: " + b"x" * (128 * 1024)
    started = time.process_time()
    assert _read_bounded(body, 1) == body
    assert time.process_time() - started < 4.0


@pytest.mark.parametrize("size", [1, 2, 3, 7, 4096])
def test_the_stream_stops_at_its_terminal_state_wherever_the_chunks_split_it(size):
    terminal = b'data: {"type": "state", "data": {"status": "running"}}\r\n\r\n' \
               b'data: {"type": "state", "data": {"status": "finished", "result": []}}\r\n\r\n'
    assert _read_bounded(terminal + b'data: {"type": "state", "data": {"status": "failed"}}\r\n\r\nmore', size)[
        :len(terminal)] == terminal
    assert len(_read_bounded(terminal + b"x" * 5000, size)) < len(terminal) + size, "nothing after the terminal state is read"


def test_only_a_get_answered_as_an_event_stream_stops_early(monkeypatch):
    web = web_module()
    resolver(monkeypatch, [["93.184.216.34"]] * 2)
    frame = b'data: {"type": "state", "data": {"status": "finished"}}\n\n'
    open_stream = (b"HTTP/1.1 200 Offline\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
                   + f"{len(frame):x}\r\n".encode() + frame + b"\r\n")  # no last chunk: the server keeps the stream open
    network = StreamingNetwork(open_stream, open_stream)

    async def run():
        async with web.create_web_client(network_backend=network) as client:
            got = await asyncio.wait_for(client.get("https://public.example/events"), 5)
            assert got.content == frame, "a GET ends at its terminal state"
            with pytest.raises(asyncio.TimeoutError):  # a POST's stream is never cut short; it waits for the server
                await asyncio.wait_for(client.post("https://public.example/events", content=b"{}"), 0.5)
    asyncio.run(run())


@pytest.mark.parametrize("data", ["null", "[]", '"text"', "{}"])
def test_a_result_event_without_a_page_object_reads_as_no_page(data):
    """Review of 0bbf8875: a `result` event whose data is not an object raised AttributeError inside scrape_page."""
    assert provider_module().scrape_page('data: {"type": "result", "data": ' + data + '}\n\n') is None

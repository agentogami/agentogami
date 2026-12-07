"""04.85 renderer guards: explicit trusted policies, never page-created grants."""
import importlib
import importlib.util
import asyncio
import socket
import time

import pytest

from agentogami.testing.db import run_async


def renderer_policy():
    assert importlib.util.find_spec("agentogami.adapters.renderer_policy") is not None, (
        "04.85 requires an immutable explicit renderer resource policy")
    return importlib.import_module("agentogami.adapters.renderer_policy")


def test_renderer_explicit_policy_distinguishes_documents_resources_and_credentials():
    api = renderer_policy()
    policy = api.RenderPolicy(
        documents=("https://public.example/chosen",),
        resources=("https://assets.example/app.js", "http://public.example/data"),
        expires_at=time.time() + 30)
    assert policy.authorize("https://public.example/chosen#section", document=True) == "https://public.example/chosen"
    assert policy.authorize("https://assets.example/app.js", document=False) == "https://assets.example/app.js"
    assert policy.endpoints == ("assets.example:443", "public.example:443", "public.example:80")
    for url, document in [
        ("https://public.example/unticked", True),
        ("https://assets.example/app.js", True),
        ("https://assets.example/unlisted.js", False),
        ("https://name:password@public.example/chosen", True),
        ("file:///etc/passwd", False),
        ("http://169.254.169.254/latest", False),
    ]:
        with pytest.raises(ValueError):
            policy.authorize(url, document=document)
    expired = api.RenderPolicy(documents=policy.documents, resources=policy.resources, expires_at=1)
    with pytest.raises(ValueError, match="expired"):
        expired.authorize("https://public.example/chosen", document=True)


@pytest.mark.parametrize("host,port,status", [
    ("public.example", 80, 200), ("public.example", 443, 200),
    ("2606:4700:4700::1111", 443, 200), ("public.example", 443, 403),
    ("public.example", 443, 407), ("public.example", 443, 100),
])
def test_renderer_socks_tunnels_both_schemes_brackets_ipv6_and_refuses_denial(host, port, status):
    assert importlib.util.find_spec("agentogami.adapters.renderer_proxy") is not None, (
        "04.85 requires a bounded SOCKS-to-broker adapter without a direct fallback")
    api = importlib.import_module("agentogami.adapters.renderer_proxy")
    policy_api = renderer_policy()
    bracketed = f"[{host}]" if ":" in host else host
    selected = f"{'http' if port == 80 else 'https'}://{bracketed}/chosen"

    async def scenario():
        connects = []
        async def broker(reader, writer):
            connects.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(f"HTTP/1.1 {status} Test\r\n\r\n".encode())
            await writer.drain()
            if status == 200:
                writer.write(await reader.readexactly(4))
                await writer.drain()
            writer.close()
            await writer.wait_closed()
        upstream = await asyncio.start_server(broker, "127.0.0.1", 0)
        async def open_broker():
            return await asyncio.open_connection("127.0.0.1", upstream.sockets[0].getsockname()[1])
        policy = policy_api.RenderPolicy(documents=(selected,), resources=(), expires_at=time.time()+30)
        proxy = api.BrokerSocksProxy(policy, open_broker=open_broker)
        try:
            async with proxy:
                reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
                writer.write(b"\x05\x01\x00")
                await writer.drain()
                assert await reader.readexactly(2) == b"\x05\x00"
                if ":" in host:
                    address = b"\x04" + socket.inet_pton(socket.AF_INET6, host)
                else:
                    address = b"\x03" + bytes([len(host)]) + host.encode()
                writer.write(b"\x05\x01\x00" + address + port.to_bytes(2, "big"))
                await writer.drain()
                reply = await asyncio.wait_for(reader.readexactly(10), 2)
                assert reply[1] == (0 if status == 200 else 1)
                if status == 200:
                    writer.write(b"data")
                    await writer.drain()
                    assert await asyncio.wait_for(reader.readexactly(4), 2) == b"data"
                else:
                    assert await asyncio.wait_for(reader.read(), 2) == b""
                writer.close()
                await writer.wait_closed()
                assert connects == [f"CONNECT {bracketed}:{port} HTTP/1.1\r\nHost: {bracketed}:{port}\r\n\r\n".encode()]
        finally:
            upstream.close()
            await upstream.wait_closed()
    run_async(scenario())


def test_renderer_worker_rejects_untrusted_configuration_before_browser_start():
    assert importlib.util.find_spec("agentogami.adapters.renderer_worker") is not None, (
        "04.85 requires a fixed bounded one-page worker, not a browser action API")
    api = importlib.import_module("agentogami.adapters.renderer_worker")
    job = {"url": "https://public.example/chosen", "documents": ["https://public.example/chosen"],
        "resources": ["https://assets.example/app.js"], "expires_at": time.time()+30}
    url, policy = api.parse_job(job)
    assert url == job["url"]
    assert policy.resources == ("https://assets.example/app.js",)
    for change in ({"script": "fetch('http://169.254.169.254')"}, {"headers": {"Authorization": "secret"}},
                   {"url": "https://public.example/unticked"}, {"expires_at": 1},
                   {"url": "https://user:pass@public.example/chosen"}):
        with pytest.raises(ValueError):
            api.parse_job({**job, **change})


def test_renderer_guard_bounds_requests_and_refuses_unselected_navigation_and_writes():
    assert importlib.util.find_spec("agentogami.adapters.renderer_worker") is not None, (
        "04.85 needs pre-request browser guards before creating any page")
    api = importlib.import_module("agentogami.adapters.renderer_worker")
    policy = renderer_policy().RenderPolicy(documents=("https://public.example/chosen",),
        resources=("https://assets.example/app.js",), expires_at=time.time()+30)
    guard = api.RenderGuard(policy)
    assert guard.request("https://assets.example/app.js", "GET", False,
        {"authorization": "secret", "Accept": "*/*"}) == {"Accept": "*/*"}
    with pytest.raises(ValueError, match="cookies"):
        guard.request("https://assets.example/app.js", "GET", False, {"Cookie": "fixture=only"})
    for url, method, document in [
        ("https://assets.example/app.js", "GET", True),
        ("https://public.example/unticked", "GET", True),
        ("https://assets.example/app.js", "POST", False),
        ("http://169.254.169.254/", "GET", False),
    ]:
        with pytest.raises(ValueError):
            api.RenderGuard(policy).request(url, method, document, {})
    bounded = api.RenderGuard(policy)
    for _ in range(256):
        bounded.request("https://public.example/chosen", "GET", True, {})
    with pytest.raises(ValueError, match="request limit"):
        bounded.request("https://public.example/chosen", "GET", True, {})


def test_renderer_public_resource_policy_never_expands_selected_documents():
    api = renderer_policy()
    policy = api.RenderPolicy(documents=("https://public.example/chosen",), resources=(),
        expires_at=time.time()+30, public_resources=True)
    assert policy.authorize("https://needed-cdn.example/app.js", document=False) == "https://needed-cdn.example/app.js"
    with pytest.raises(ValueError):
        policy.authorize("https://needed-cdn.example/app.js", document=True)
    with pytest.raises(ValueError):
        policy.authorize("https://user:pass@needed-cdn.example/app.js", document=False)
    assert policy.endpoints == ("public.example:443",), "resource use still needs an exact host acknowledgement"


def test_renderer_broker_control_extends_only_sequenced_exact_endpoints_with_fixed_expiry():
    assert importlib.util.find_spec("agentogami.adapters.renderer_broker") is not None, (
        "D192 needs a private renderer-only control wrapper around unchanged broker serve")
    api = importlib.import_module("agentogami.adapters.renderer_broker")
    from agentogami.adapters.egress_broker import Policy
    expires = time.time()+30
    initial = Policy(("public.example:443",), expires)
    scope = api.EndpointScope(initial)
    scope.extend({"add": "needed-cdn.example:443", "sequence": 1})
    assert scope.authorize("needed-cdn.example:443") == ("needed-cdn.example", 443)
    assert scope.expires_at == expires
    for message in ({"add": "*:443", "sequence": 2}, {"add": "another.example:443", "sequence": 1},
        {"add": "another.example:443", "sequence": 2, "expires_at": expires+100},
        {"add": "user:pass@another.example:443", "sequence": 2}):
        with pytest.raises(ValueError):
            scope.extend(message)
    for i in range(2, 256):
        scope.extend({"add": f"resource{i}.example:443", "sequence": i})
    with pytest.raises(ValueError, match="endpoint limit"):
        scope.extend({"add": "overflow.example:443", "sequence": 256})


def test_renderer_worker_waits_for_current_matching_host_grant():
    from agentogami.adapters import renderer_worker as api
    assert hasattr(api, "HostGrants"), "D192 requires a host ACK before opening each resource origin"
    async def scenario():
        reader = asyncio.StreamReader()
        emitted = []
        grants = api.HostGrants(reader, emit=emitted.append)
        pending = asyncio.create_task(grants.authorize("https://cdn.example/app.js", "GET", False))
        while not emitted:
            await asyncio.sleep(0)
        assert not pending.done()
        assert emitted == [{"authorize": "https://cdn.example/app.js", "method": "GET", "document": False, "sequence": 1}]
        reader.feed_data(b'{"authorized":1}\n')
        await pending
        reader.feed_data(b'{"authorized":1}\n')
        with pytest.raises(ValueError):
            await grants.authorize("https://cdn.example/other.js", "GET", False)
    run_async(scenario())


def test_renderer_host_plan_is_fixed_and_data_mount_cannot_expose_control():
    assert importlib.util.find_spec("agentogami.adapters.renderer") is not None, (
        "04.85 requires a host-authorized fixed worker lifecycle with no EXECUTE grant")
    api = importlib.import_module("agentogami.adapters.renderer")
    name = "agentogami-exec-" + "a"*32
    mount = f"type=volume,src={name}-egress,dst=/egress,readonly"
    args = api.renderer_argv(name=name, image="sha256:"+"b"*64, mount=mount, job_id="c"*32, owner_id="d"*64, generation=7)
    for key, value in {"--network": "none", "--user": "65534:65534", "--cap-drop": "ALL",
        "--security-opt": "no-new-privileges", "--memory": "1073741824", "--pids-limit": "128",
        "--pull": "never", "--mount": mount, "--entrypoint": "python3"}.items():
        assert args[args.index(key)+1] == value
    assert "--read-only" in args
    assert args[-4:] == ["-B", "-u", "-m", "agentogami.adapters.renderer_worker"]
    assert not any("docker.sock" in arg or "type=bind" in arg or arg == "--env" for arg in args)
    with pytest.raises(ValueError):
        api.renderer_argv(name=name, image="latest", mount=mount, job_id="c"*32, owner_id="d"*64, generation=7)
    with pytest.raises(ValueError):
        api.renderer_argv(name=name, image="sha256:"+"b"*64, mount=mount.replace("readonly", "rw"), job_id="c"*32, owner_id="d"*64, generation=7)


def test_renderer_cancellation_still_bypasses_ordinary_exception_handlers():
    from agentogami.adapters.renderer_policy import RenderCancelledUnknown
    cancelled = RenderCancelledUnknown()
    assert isinstance(cancelled, asyncio.CancelledError)
    assert not isinstance(cancelled, Exception), "renderer uncertainty must not convert cancellation into an ordinary error"


def test_renderer_rejects_daemon_without_resource_limits_and_implicit_image_volumes():
    from agentogami.adapters import renderer as api
    assert hasattr(api, "validate_renderer_configuration"), "04.85 must verify the engine can enforce every accepted limit"
    digest = "sha256:"+"b"*64
    engine = dict(os="linux", memory=True, swap=True, cpu_quota=True, cpu_period=True, pids=True)
    metadata = dict(id=digest, os="linux", volumes=None)
    api.validate_renderer_configuration(engine, metadata, digest)
    for key in ("memory", "swap", "cpu_quota", "cpu_period", "pids"):
        with pytest.raises(ValueError):
            api.validate_renderer_configuration({**engine, key: False}, metadata, digest)
    with pytest.raises(ValueError):
        api.validate_renderer_configuration(engine, {**metadata, "volumes": {"/extra": {}}}, digest)
    with pytest.raises(ValueError):
        api.validate_renderer_configuration(engine, {**metadata, "id": "sha256:"+"c"*64}, digest)


def test_renderer_explicit_zero_port_is_not_rewritten_into_an_authorized_default():
    with pytest.raises(ValueError):
        renderer_policy().canonical_resource("http://public.example:0/chosen")


def test_renderer_tunnel_byte_limit_refuses_overflow_instead_of_returning_partial_success():
    from agentogami.adapters.renderer_proxy import BrokerSocksProxy
    async def scenario():
        async def broker(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n"+b"overflow payload")
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(broker, "127.0.0.1", 0)
        async def open_broker():
            return await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        policy = renderer_policy().RenderPolicy(documents=("http://public.example/chosen",), resources=(), expires_at=time.time()+30)
        try:
            async with BrokerSocksProxy(policy, open_broker=open_broker, byte_limit=4) as proxy:
                reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
                writer.write(b"\x05\x01\x00")
                await writer.drain()
                assert await reader.readexactly(2) == b"\x05\x00"
                host = b"public.example"
                writer.write(b"\x05\x01\x00\x03"+bytes([len(host)])+host+b"\x00\x50")
                await writer.drain()
                await reader.readexactly(10)
                assert await asyncio.wait_for(reader.read(), 2) == b""
                assert proxy.failed, "overflow must poison this render, never return truncated success"
                writer.close()
                await writer.wait_closed()
        finally:
            server.close()
            await server.wait_closed()
    run_async(scenario())

"""One port (`hosts/ui_files.py`; Docker feature step 2): the host serves the UI files with the routing and the
headers of the Compose package's nginx (`hosts/package.py:_nginx`), which these tests read and compare."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from fastapi.routing import iter_route_contexts
from agentogami.hosts import package
from agentogami.hosts.settings import HostSettings, SettingsError
from agentogami.hosts.ui_files import APP_PATHS, APP_PREFIXES, INTERNAL_PREFIXES, PAGE_HEADERS, WIDGET_SCRIPT_HEADERS, OnePort


def nginx_headers() -> tuple[dict[str, str], dict[str, str], tuple[str, ...]]:
    """The package nginx's server-wide `add_header` lines, its `/widget.js` location's, and its proxied prefixes."""
    conf = package._nginx()
    server = conf.split("location", 1)[0]
    widget = conf.split("location = /widget.js {", 1)[1].split("}", 1)[0]
    pattern = re.compile(r'add_header\s+(\S+)\s+("([^"]*)"|(\S+))\s+always;')

    def headers(text: str) -> dict[str, str]:
        return {m.group(1): m.group(3) if m.group(3) is not None else m.group(4) for m in pattern.finditer(text)}

    proxied = tuple(sorted(set(re.findall(r"location (/[a-z0-9]+/) \{", conf))))  # each one proxies to the app
    return headers(server), headers(widget), proxied


@pytest.fixture
def ui(tmp_path: Path) -> Path:
    folder = tmp_path / "dist"
    (folder / "assets").mkdir(parents=True)
    (folder / "chat.html").write_text("<!doctype html><title>chat</title>")
    (folder / "index.html").write_text("<!doctype html><title>console</title>")
    (folder / "widget.js").write_text("console.log('widget')")
    (folder / "assets" / "app-1a2b.js").write_text("export const x = 1;")
    (folder / "assets" / "index.html").write_text("assets index")
    (folder / ".env").write_text("KEY=sk-live-canary")
    (tmp_path / "outside.txt").write_text("sk-live-canary")
    (folder / "assets" / "escape.txt").symlink_to(tmp_path / "outside.txt")
    (folder / "assets" / "alias.txt").symlink_to(folder / ".env")  # review M1: a link inside to a dot-file
    return folder


def app_with(folder: Path) -> OnePort:
    inner = FastAPI()

    @inner.get("/api/healthz")
    async def healthz():
        return {"status": "ok"}

    @inner.get("/c/{token}")
    async def helper(token: str):
        return JSONResponse({"token": token}, headers={"Content-Security-Policy": "default-src 'none'"})

    @inner.get("/v1/models")
    async def models():
        return {"data": []}

    @inner.post("/mcp")
    async def mcp():
        return {"mcp": True}

    @inner.get("/widget/v1/config")
    async def config():
        return {"public_key": "k"}

    @inner.get("/api/stream")
    async def stream():
        async def chunks():
            yield b"data: one\n\n"
            await FIRST_SENT.wait()  # the second event is made only once the first has left the layer
            yield b"data: two\n\n"
        return StreamingResponse(chunks(), media_type="text/event-stream")

    return OnePort(inner, folder)


def test_every_answer_carries_the_package_nginx_headers(ui: Path) -> None:
    server, widget, _ = nginx_headers()
    assert server == dict(PAGE_HEADERS) and widget == dict(WIDGET_SCRIPT_HEADERS)
    client = TestClient(app_with(ui))
    for path in ("/", "/chat", "/assets/app-1a2b.js", "/api/healthz", "/v1/models", "/widget/v1/config",
                 "/missing/route", "/api/nothing-here"):
        answer = client.get(path)
        for name, value in server.items():
            assert answer.headers.get_list(name)[-1] == value, (path, name)
        assert "cache-control" not in answer.headers, path
    script = client.get("/widget.js")
    assert script.text == "console.log('widget')"
    assert {name: script.headers[name] for name in widget} == widget
    assert "content-security-policy" not in script.headers and "x-frame-options" not in script.headers


def test_a_page_keeps_its_own_stricter_policy_beside_nginxs(ui: Path) -> None:
    answer = TestClient(app_with(ui)).get("/c/token-1")
    assert answer.headers.get_list("content-security-policy") == ["default-src 'none'", dict(PAGE_HEADERS)[
        "Content-Security-Policy"]]


def test_the_app_owns_exactly_the_packages_proxied_exact_locations_and_nothing_under_them(ui: Path) -> None:
    """phase 2: `location = /mcp` is the app's (a POST, answered by it, with nginx's headers); `/mcp/x` and `/mcp.js` are files' business."""
    conf = package._nginx()
    exact = tuple(sorted(path for path in re.findall(r"location = (/[a-z0-9]+) \{", conf) if path != "/chat"))
    assert exact == tuple(sorted(APP_PATHS)) == ("/mcp",)
    client = TestClient(app_with(ui))
    answer = client.post("/mcp")
    assert answer.status_code == 200 and answer.json() == {"mcp": True} and answer.headers["x-frame-options"] == "DENY"
    for path in ("/mcp/", "/mcp/x", "/mcpx", "/MCP"):
        assert client.post(path).status_code == 405, path      # a file's POST: the layer's own 405, never the app


def test_the_app_owns_exactly_the_packages_proxied_prefixes(ui: Path) -> None:
    _, _, proxied = nginx_headers()
    assert proxied == tuple(sorted(APP_PREFIXES))
    client = TestClient(app_with(ui))
    assert client.get("/api/healthz").json() == {"status": "ok"}
    missing = client.get("/api/nothing-here")
    assert missing.status_code == 404 and missing.json() == {"detail": "Not Found"}  # the app's 404, not the page
    assert client.post("/api/healthz").status_code == 405
    assert client.get("/api").text == "<!doctype html><title>console</title>"  # nginx: `/api` is not `/api/`


def test_files_and_the_page_fallback_follow_try_files(ui: Path) -> None:
    client = TestClient(app_with(ui))
    assert client.get("/chat").text == "<!doctype html><title>chat</title>"
    assert client.get("/").text == "<!doctype html><title>console</title>"
    script = client.get("/assets/app-1a2b.js")
    assert script.text == "export const x = 1;" and script.headers["content-type"].startswith("text/javascript")
    assert client.get("/assets/").text == "assets index"  # `$uri/` with the folder's index
    assert client.get("/agents/42/runs").text == "<!doctype html><title>console</title>"  # a page route
    head = client.head("/chat")
    assert head.status_code == 200 and head.content == b""
    refused = client.post("/chat")
    assert refused.status_code == 405 and refused.headers["allow"] == "GET, HEAD"


@pytest.mark.parametrize("path", ["/.env", "/assets/../.env", "/%2e%2e/outside.txt", "/assets/escape.txt",
                                  "/assets/%2e%2e/%2e%2e/outside.txt", "/assets/alias.txt", "/assets%5c..%5c.env",
                                  "/assets/%00.env", "/" + "a/" * 3000 + "chat.html"])
def test_nothing_outside_the_folder_or_hidden_is_ever_served(ui: Path, path: str) -> None:
    answer = TestClient(app_with(ui)).get(path)
    assert "sk-live-canary" not in answer.text
    assert answer.text in ("<!doctype html><title>console</title>", "Not Found")


def test_without_an_index_page_the_root_goes_to_the_chat_and_the_rest_is_404(ui: Path) -> None:
    (ui / "index.html").unlink()
    client = TestClient(app_with(ui), follow_redirects=False)
    root = client.get("/")
    assert root.status_code == 302 and root.headers["location"] == "/chat"
    assert client.get("/agents/42").status_code == 404


FIRST_SENT = asyncio.Event()


def test_the_run_events_stream_through_the_one_port_unbuffered(ui: Path) -> None:
    # Review M7: no clock. A layer that buffered the body would wait for the end of the stream, which waits for the
    # first event to have been sent: the test would hang, not pass.
    global FIRST_SENT
    app = app_with(ui)
    seen: list[str] = []

    async def scenario() -> None:
        global FIRST_SENT
        FIRST_SENT = asyncio.Event()
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                seen.append(message["body"].decode())
                FIRST_SENT.set()
            if message["type"] == "http.response.start":
                names = [name for name, _ in message["headers"]]
                assert b"content-security-policy" in names

        scope = {"type": "http", "method": "GET", "path": "/api/stream", "raw_path": b"/api/stream",
                 "query_string": b"", "headers": [], "scheme": "http", "server": ("127.0.0.1", 80),
                 "client": ("127.0.0.1", 5000), "root_path": "", "http_version": "1.1", "asgi": {"version": "3.0"}}
        await asyncio.wait_for(app(scope, receive, send), 10)

    asyncio.run(scenario())
    assert seen == ["data: one\n\n", "data: two\n\n"]


def test_the_ui_folder_is_a_setting_that_refuses_a_wrong_folder(tmp_path: Path, ui: Path) -> None:
    base = {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "artifacts")}
    assert HostSettings.from_env(base).ui_dir is None  # behind the package's nginx: nothing served, nothing added
    assert HostSettings.from_env({**base, "AGENTOGAMI_UI_DIR": str(ui)}).ui_dir == ui.absolute()
    with pytest.raises(SettingsError, match="AGENTOGAMI_UI_DIR must name a folder"):
        HostSettings.from_env({**base, "AGENTOGAMI_UI_DIR": str(tmp_path / "missing")})
    (tmp_path / "empty").mkdir()
    with pytest.raises(SettingsError, match="neither chat.html nor index.html"):
        HostSettings.from_env({**base, "AGENTOGAMI_UI_DIR": str(tmp_path / "empty")})


@pytest.mark.postgres
@pytest.mark.parametrize("studio", [False, True], ids=["served-host", "with-studio"])
def test_the_real_hosts_routes_all_sit_under_the_proxied_prefixes(pg_schema, monkeypatch, tmp_path: Path, ui: Path, studio: bool) -> None:
    """The file layer owns every path outside APP_PREFIXES, so a route of the host outside them would be shadowed by a
    page. The real `create_app`, with and without Studio's product layer, mounts none, except the internal routes the agent
    containers call on the app's own port (INTERNAL_PREFIXES, the BYOK egress), which must stay unreachable from outside:
    the one port answers them as files and the package nginx has no location for them. Through it the API still answers
    as JSON with nginx's headers, and the chat page is a file."""
    from dataclasses import replace

    import httpx

    from agentogami.hosts import services
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.testing.reference.harness import ReferenceKernel

    if not studio:
        monkeypatch.setattr(services, "declared", lambda: ())
    # the product layer is a client's service (A1-01): the studio host is given it, as `serve` gives it to the brain
    from agentogami.hosts.product import ProductServices
    products = ProductServices(tmp_path / "workspaces") if studio else None
    original = ReferenceKernel._settings
    monkeypatch.setattr(ReferenceKernel, "_settings", lambda self, store: replace(original(self, store), ui_dir=ui))

    async def check(kernel):
        app = create_app(kernel, await authenticator_for(kernel), products=products)
        paths = sorted({getattr(route, "path", "") for route in iter_route_contexts(app.routes)})
        assert studio == ("/api/workspaces" in paths)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://appliance") as client:
            health, chat = await client.get("/api/healthz"), await client.get("/chat")
            egress = "/internal/byok-egress/ws1/openai/v1/models"
            from_outside = (await client.post(egress, json={}), await client.get(egress))
        return paths, health, chat, from_outside

    paths, health, chat, (posted, got) = ReferenceKernel(pg_schema)._drive(check)
    assert [path for path in paths if not path.startswith(APP_PREFIXES + INTERNAL_PREFIXES) and path not in APP_PATHS] == []
    # the internal routes are the providers block's (Studio's host only), and the one port never hands them to the app
    assert studio == any(path.startswith(INTERNAL_PREFIXES) for path in paths)
    assert posted.status_code == 405 and got.text == "<!doctype html><title>console</title>"
    assert not any(prefix.rstrip("/") in package._nginx() for prefix in INTERNAL_PREFIXES)
    assert health.headers["content-type"] == "application/json"
    assert health.headers["x-frame-options"] == "DENY"
    assert chat.text == "<!doctype html><title>chat</title>"


def test_the_owner_console_is_its_own_page_and_the_root_opens_it(ui: Path) -> None:
    """Docker feature step 6: `console.html` answers `/console` and every route under it (the console's own router); with no
    Studio page in the folder (the appliance's image), `/` opens the console, else the chat page as before."""
    (ui / "console.html").write_text("<!doctype html><title>owner console</title>")
    client = TestClient(app_with(ui), follow_redirects=False)
    for path in ("/console", "/console/", "/console/usage", "/console/conversations/cv_1"):
        assert client.get(path).text == "<!doctype html><title>owner console</title>", path
    assert client.get("/consoles").text == "<!doctype html><title>console</title>"  # another name is not the console
    (ui / "index.html").unlink()
    root = client.get("/")
    assert root.status_code == 302 and root.headers["location"] == "/console"
    (ui / "console.html").unlink()
    assert client.get("/").headers["location"] == "/chat"

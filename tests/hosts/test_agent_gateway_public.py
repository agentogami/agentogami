"""The platform's public door to a live customer agent's own chat page and widget (hosts/agent_gateway.py; gateway isolation,
owner question 4 as amended).

`https://<platform>/agents/<slug>/chat`, its files and `/agents/<slug>/widget/v1/...` reach the agent's own chat-page container exactly
as the agent serves them to its visitors. A visitor is anonymous: no developer key, the agent's own visitor token. The upstream is
`httpx.MockTransport`; the addresses are real rows in Postgres. Attack-asserting: every refusal proves nothing reached any agent."""
from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest
from developer_harness import NOW, PUBLIC, serve_state, write_state
from fastapi import FastAPI
from tests.hosts.test_agent_gateway import CONFIG, UP_A, UP_B, WID_A, WID_B, Gw, _Stream
from tests.kernel.state.conftest import state_db  # noqa: F401 (fixture)

from agentogami.contracts import Scope
from agentogami.hosts.agent_gateway import CHAT_PAGE_CSP, agent_gateway_router
from agentogami.hosts.developer_keys import make_key, slug_for
from agentogami.kernel.policy.developer_keys import ensure_address, retire_workspace, set_public_chat

pytestmark = pytest.mark.postgres
CSP = CHAT_PAGE_CSP
API_CSP = "default-src 'none'; frame-ancestors 'none'; sandbox"
VISITOR = "wst1.eyJ2IjoxfQ.c2ln"
WIDGET_KEY = "gl0123456789abcdef012345"


def customer(wid, *, origins=(PUBLIC, "https://shop.example"), **more):
    """A live customer agent's state as the deployer writes it: with its widget's public key (only a customer agent has one) and the
    websites its widget accepts, the platform's own page among them (golive._ensure), and its read-back receipt of a real provider."""
    return serve_state(wid, origins=origins, **more).model_copy(update={"public_key": WIDGET_KEY, "receipt": {"provider": "openrouter"}})


async def addresses(gw) -> dict[str, str]:
    """Both agents' public addresses (made as the Connect panel or the live view makes them), with their public link turned on by
    their owner (off until that click; `test_team_chat_platform.py` proves the door is shut before it)."""
    for wid in (WID_A, WID_B):
        async with gw.kernel.host.units(Scope.system(gw.client)) as uow:
            found = await ensure_address(uow, client_id=gw.client, workspace_id=wid, make_slug=lambda: slug_for("bakery"))
            await set_public_chat(uow, client_id=gw.client, workspace_id=wid, on=True, by="alice", at=NOW)
        gw.slug[wid] = found.slug
    return gw.slug


def scenario(state_db, tmp_path, body, **options):
    import hashlib
    client = "p" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:10]

    options.setdefault("trusted_proxy", True)   # round 2, finding A: the visitor's door is served only behind the trusted proxy

    async def go(engine):
        gw = Gw(engine, tmp_path, client, **options)
        try:
            await addresses(gw)
            write_state(gw.spool, customer(WID_A, upstream=UP_A))
            write_state(gw.spool, customer(WID_B, upstream=UP_B))
            return await body(gw)
        finally:
            await gw.http.aclose()
            await gw.gateway.close()

    return state_db.run(go)


PLANTED = {"Cookie": "session=stolen", "X-Forwarded-For": "10.0.0.1", "X-Forwarded-Host": "evil.test", "Forwarded": "for=1.2.3.4",
           "X-Real-IP": "1.2.3.4", "CF-Connecting-IP": "1.2.3.4", "X-Agentogami-Key": "0" * 12, "X-Agentogami-Gateway": "forged",
           "X-Agentogami-Visitor": "9.9.9.9", "Proxy-Authorization": "Basic eA==", "Referer": "https://evil.test/x"}


# ---- the page and its files ---------------------------------------------------------------------------------------------


def test_the_chat_page_its_files_and_the_widget_script_come_from_the_right_agent_under_the_platforms_own_headers(state_db, tmp_path):
    async def body(gw):
        def page(request):
            return httpx.Response(200, content=b"<!doctype html>chat", headers={
                "Content-Type": "text/html", "ETag": '"abc"', "Last-Modified": "Wed, 04 Nov 2026 10:00:00 GMT",
                "Set-Cookie": "agent=1", "Server": "nginx", "Content-Security-Policy": "default-src *", "X-Agentogami-Gateway": "x"})
        gw.handler = page
        key, _ = make_key()
        seen = {
            "chat": await gw.http.get(gw.path(rest="chat"), headers={**PLANTED, "Authorization": f"Bearer {key}", "If-None-Match": '"abc"'}),
            "theme": await gw.http.get(gw.path(rest="theme-init.js")),
            "asset": await gw.http.get(gw.path(rest="assets/chat-AYg5nJgd.js") + "?v=1&x=%2e%2e"),
            "font": await gw.http.get(gw.path(rest="assets/vazirmatn-arabic-wght-normal-Cafbb7Zc.woff2")),
            "script": await gw.http.get(gw.path(WID_B, "widget.js")),
        }
        return seen, gw.calls, key

    seen, calls, key = scenario(state_db, tmp_path, body)
    assert [(c.method, str(c.url)) for c in calls] == [
        ("GET", f"{UP_A}/chat"), ("GET", f"{UP_A}/theme-init.js"), ("GET", f"{UP_A}/assets/chat-AYg5nJgd.js"),
        ("GET", f"{UP_A}/assets/vazirmatn-arabic-wght-normal-Cafbb7Zc.woff2"), ("GET", f"{UP_B}/widget.js")]
    sent = {name.lower(): value for name, value in calls[0].headers.items()}
    assert set(sent) <= {"host", "accept", "user-agent", "accept-encoding", "if-none-match", "if-modified-since", "connection"}, set(sent)
    assert sent["if-none-match"] == '"abc"' and key not in repr(calls[0].headers), "no key, cookie, forwarding header or assertion"
    for name in ("chat", "theme", "asset", "font"):
        response = seen[name]
        assert response.status_code == 200 and response.content == b"<!doctype html>chat", name
        assert response.headers["content-security-policy"] == CSP, "the platform's policy, never the agent's"
        assert response.headers["x-frame-options"] == "DENY" and response.headers["x-content-type-options"] == "nosniff"
        assert "set-cookie" not in response.headers and "server" not in response.headers and "x-agentogami-gateway" not in response.headers
    assert seen["chat"].headers["etag"] == '"abc"' and seen["chat"].headers["content-type"] == "text/html; charset=utf-8"
    assert seen["theme"].headers["content-type"].startswith("text/javascript"), "the file's extension decides, never the agent"
    assert seen["asset"].headers["content-type"].startswith("text/javascript") and seen["font"].headers["content-type"] == "font/woff2"
    script = seen["script"].headers
    assert script["cache-control"] == "public, max-age=300" and script["x-content-type-options"] == "nosniff"
    assert script["content-type"].startswith("text/javascript")
    assert "content-security-policy" not in script, "the widget script runs on the client's own site, under its policy"


# ---- the visitor's calls ------------------------------------------------------------------------------------------------


def test_the_widget_calls_reach_the_agent_as_its_own_visitor_calls_with_the_visitors_address_and_no_developer_key(state_db, tmp_path):
    async def body(gw):
        def agent(request):
            if request.method == "OPTIONS":
                return httpx.Response(204, headers={"Access-Control-Allow-Origin": "https://shop.example", "Vary": "Origin",
                                                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                                                    "Access-Control-Allow-Headers": "authorization, content-type, last-event-id",
                                                    "Access-Control-Max-Age": "600", "Set-Cookie": "a=1"})
            return httpx.Response(201 if request.url.path.endswith("/session") else 200, json={"ok": True},
                                  headers={"Access-Control-Allow-Origin": "https://shop.example", "Vary": "Origin", "Set-Cookie": "a=1"})
        gw.handler = agent
        origin = {"Origin": "https://shop.example"}
        visitor = {**origin, "Authorization": f"Bearer {VISITOR}"}
        key, _ = make_key()
        seen = {
            "config": await gw.http.get(gw.path(rest="widget/v1/config"), headers={**PLANTED, **origin}),
            "preflight": await gw.http.options(gw.path(rest="widget/v1/session"), headers={
                **origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}),
            "session": await gw.http.post(gw.path(rest="widget/v1/session"), json={"public_key": "k" * 16}, headers={**PLANTED, **origin}),
            "message": await gw.http.post(gw.path(rest="widget/v1/messages"), json={"input": "hi", "request_key": "r1"},
                                          headers={**visitor, "Cookie": "s=1"}),
            "result": await gw.http.get(gw.path(rest="widget/v1/runs/run_01-AB_x"), headers=visitor),
            "feedback": await gw.http.post(gw.path(rest="widget/v1/feedback"), json={"message_id": "r", "rating": "up"}, headers=visitor),
            "stop": await gw.http.post(gw.path(rest="widget/v1/runs/run_01-AB_x/cancel"), headers=visitor),   # The visitor's Stop
            "contact": await gw.http.post(gw.path(rest="widget/v1/runs/run_01-AB_x/contact"), json={"email": "a@example.com"},
                                          headers=visitor),   # How to reach the visitor of a hand-off
            "checkin": await gw.http.post(gw.path(rest="widget/v1/runs/run_01-AB_x/checkin"), json={"answer": "yes"},
                                          headers=visitor),   # "Did you get your answer?"
            "developer key": await gw.http.get(gw.path(rest="widget/v1/runs/run_1"), headers={**origin, "Authorization": f"Bearer {key}"}),
            "basic": await gw.http.get(gw.path(rest="widget/v1/runs/run_2"), headers={**origin, "Authorization": "Basic eA=="}),
        }
        return seen, gw.calls, key

    seen, calls, key = scenario(state_db, tmp_path, body)
    assert [(c.method, str(c.url)) for c in calls] == [
        ("GET", f"{UP_A}/widget/v1/config"), ("OPTIONS", f"{UP_A}/widget/v1/session"), ("POST", f"{UP_A}/widget/v1/session"),
        ("POST", f"{UP_A}/widget/v1/messages"), ("GET", f"{UP_A}/widget/v1/runs/run_01-AB_x"), ("POST", f"{UP_A}/widget/v1/feedback"),
        ("POST", f"{UP_A}/widget/v1/runs/run_01-AB_x/cancel"), ("POST", f"{UP_A}/widget/v1/runs/run_01-AB_x/contact"),
        ("POST", f"{UP_A}/widget/v1/runs/run_01-AB_x/checkin"),
        ("GET", f"{UP_A}/widget/v1/runs/run_1"), ("GET", f"{UP_A}/widget/v1/runs/run_2")]
    allowed = {"host", "connection", "accept", "accept-encoding", "content-type", "content-length", "user-agent", "origin", "authorization",
               "last-event-id", "access-control-request-method", "access-control-request-headers", "x-agentogami-gateway",
               "x-agentogami-visitor"}
    for index, call in enumerate(calls):
        sent = {name.lower(): value for name, value in call.headers.items()}
        assert set(sent) <= allowed, set(sent) - allowed
        assert sent["origin"] == "https://shop.example", "the browser's Origin is the widget's own check"
        assert sent["x-agentogami-gateway"] == CONFIG.gateway_secret(WID_A), "the agent's own assertion, never the forged one"
        # behind the trusted proxy (the only way this door opens, round 2 A) X-Forwarded-For is what nginx wrote: the real caller;
        # the caller's own X-Agentogami-Visitor (9.9.9.9) is never passed on
        expected = "10.0.0.1" if index in (0, 2) else "203.0.113.5"   # (the config and session calls carried PLANTED's X-Forwarded-For)
        assert sent["x-agentogami-visitor"] == expected, "the address the proxy wrote, never a header the caller sent"
        assert "x-agentogami-key" not in sent and "cookie" not in sent, "a visitor is no developer key"
        assert sent.get("authorization") in (None, f"Bearer {VISITOR}"), "only the agent's own visitor token passes"
    assert "authorization" not in calls[0].headers and calls[3].headers["authorization"] == f"Bearer {VISITOR}"
    assert calls[8].headers["authorization"] == f"Bearer {VISITOR}" and json.loads(calls[8].content) == {"answer": "yes"}   # check-in
    assert "authorization" not in calls[9].headers and "authorization" not in calls[10].headers
    assert all(key not in repr(call.headers) for call in calls)
    assert json.loads(calls[2].content) == {"public_key": "k" * 16} and json.loads(calls[3].content)["input"] == "hi"
    assert calls[1].headers["access-control-request-method"] == "POST"
    preflight = seen["preflight"]
    assert preflight.status_code == 204 and preflight.headers["access-control-allow-origin"] == "https://shop.example"
    assert preflight.headers["access-control-allow-headers"] == "authorization, content-type, last-event-id"
    assert seen["session"].status_code == 201 and seen["session"].headers["access-control-allow-origin"] == "https://shop.example"
    for response in seen.values():
        assert "set-cookie" not in response.headers


def test_the_agents_own_401_reaches_the_visitor_so_the_page_starts_a_new_session(state_db, tmp_path):
    async def body(gw):
        gw.handler = lambda request: httpx.Response(401, json={"detail": "unauthorized"}, headers={"WWW-Authenticate": "Bearer"})
        return await gw.http.get(gw.path(rest="widget/v1/runs/r1"), headers={"Authorization": f"Bearer {VISITOR}"})

    response = scenario(state_db, tmp_path, body)
    assert response.status_code == 401 and response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {"detail": "unauthorized"}


def test_the_answer_of_a_message_streams_as_it_comes(state_db, tmp_path):
    async def body(gw):
        second_may_go = asyncio.Event()

        async def sse():
            yield b"event: delta\ndata: {\"text\": \"Hel\"}\n\n"
            await second_may_go.wait()          # the agent sends more only after the visitor has the first chunk
            yield b"event: delta\ndata: {\"text\": \"lo\"}\n\n"

        gw.handler = lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(sse()))
        app = FastAPI()
        app.include_router(agent_gateway_router(gw.gateway))
        sent, finished, received = [], asyncio.Event(), []

        async def receive():
            await finished.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                finished.set()
            if message["type"] == "http.response.body" and message.get("body") and not received:
                received.append(1)
                second_may_go.set()

        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "GET",
                 "path": gw.path(rest="widget/v1/runs/r1/events"), "raw_path": b"", "query_string": b"", "scheme": "http",
                 "headers": [(b"authorization", f"Bearer {VISITOR}".encode()), (b"last-event-id", b"7")],
                 "client": ("203.0.113.5", 1), "server": ("platform.test", 80)}
        await asyncio.wait_for(app(scope, receive, send), 10)
        return sent, gw.calls, gw.gateway._busy

    sent, calls, busy = scenario(state_db, tmp_path, body)
    chunks = [m["body"] for m in sent if m["type"] == "http.response.body" and m.get("body")]
    assert chunks == [b"event: delta\ndata: {\"text\": \"Hel\"}\n\n", b"event: delta\ndata: {\"text\": \"lo\"}\n\n"]
    headers = {k.decode(): v.decode() for k, v in sent[0]["headers"]}
    assert sent[0]["status"] == 200 and headers["content-type"] == "text/event-stream" and headers["x-accel-buffering"] == "no"
    assert calls[0].headers["last-event-id"] == "7" and str(calls[0].url) == f"{UP_A}/widget/v1/runs/r1/events"
    assert busy == {}, "the agent's slot is given back when the stream ends"


# ---- what is never reachable ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("rest,method", [
    ("console", "GET"), ("console/overview", "GET"), ("console.html", "GET"), ("index.html", "GET"), ("chat.html", "GET"), ("", "GET"),
    ("api/runs/x", "GET"), ("api/admin/people", "GET"), ("api/internal/usage", "GET"), ("api/openapi.json", "GET"), ("api/docs", "GET"),
    ("c/abc", "GET"), ("v1/feedback", "POST"), ("chat/", "GET"), ("chat/x", "GET"), ("chat", "POST"), ("chat", "PUT"), ("chat", "DELETE"),
    ("widget.js", "POST"), ("theme-init.js", "DELETE"), ("assets", "GET"), ("assets/", "GET"), ("assets/a/b.js", "GET"),
    ("assets/%2e%2e", "GET"), ("assets/..%2fconsole.html", "GET"), ("assets/%2e%2e%2fconsole.html", "GET"),
    ("assets/.env", "GET"), ("assets/x.html", "GET"), ("assets/x.map", "GET"), ("assets/x.js", "POST"),
    ("widget/v1", "GET"), ("widget/v1/", "GET"), ("widget/v2/config", "GET"), ("widget/v1/config", "POST"), ("widget/v1/config", "DELETE"),
    ("widget/v1/session", "GET"), ("widget/v1/session", "PUT"), ("widget/v1/messages", "GET"), ("widget/v1/feedback", "GET"),
    ("widget/v1/runs/x", "POST"), ("widget/v1/runs/x/events", "POST"), ("widget/v1/runs/x/cancel", "GET"), ("widget/v1/runs/x/cancel/y", "POST"), ("widget/v1/runs/x/contact", "GET"), ("widget/v1/runs/%2e%2e/contact", "POST"), ("widget/v1/runs/%2e%2e/cancel", "POST"), ("widget/v1/runs/a/b/c", "GET"),
    ("widget/v1/runs/x/checkin", "GET"), ("widget/v1/runs/x/checkin/y", "POST"), ("widget/v1/runs/%2e%2e/checkin", "POST"),
    ("widget/v1/runs/alk_0123456789abcdefghij/checkin", "POST"), ("widget/v1/runs/x/checkins", "POST"),
    ("widget/v1/runs/%2e%2e", "GET"), ("widget/v1/runs/..%2f..%2fapi%2fruns", "GET"), ("widget/v1/runs/" + "a" * 129, "GET"),
    ("widget/v1/../../api/runs/x", "GET"), ("widget/v1/%2e%2e/%2e%2e/api/runs/x", "GET"), ("widget/v1/x", "GET"),
    ("widget.js/x", "GET"), ("mcp/../chat", "POST"), ("WIDGET/v1/config", "GET"), ("Chat", "GET"),
    ("widget/v1/runs/alk_0123456789abcdefghij", "GET"), ("widget/v1/runs/x-ALK_y/events", "GET"), ("assets/x.svg", "GET"),
    ("assets/x.png", "GET"), ("assets/x.woff", "GET"), ("assets/x.ico", "GET"),
])
def test_every_other_path_and_method_of_the_agent_is_the_same_404_and_nothing_is_forwarded(state_db, tmp_path, rest, method):
    async def body(gw):
        response = await gw.http.request(method, gw.path(rest=rest), headers={"Origin": "https://shop.example"})
        return response, gw.calls

    response, calls = scenario(state_db, tmp_path, body)
    assert calls == [], "nothing is forwarded"
    assert response.status_code == 404, (rest, method, response.status_code)
    assert response.headers["x-content-type-options"] == "nosniff" and "default-src 'none'" in response.headers["content-security-policy"]


def test_another_slugs_page_is_that_agents_and_a_slug_cannot_climb_into_another(state_db, tmp_path):
    async def body(gw):
        b = gw.slug[WID_B]
        climbs = [await gw.http.get(f"/agents/{gw.slug[WID_A]}/{escape}{b}/chat") for escape in ("..%2f", "%2e%2e%2f", "..%5c")]
        upper = await gw.http.get(f"/agents/{gw.slug[WID_A].upper()}/chat")
        own = await gw.http.get(f"/agents/{b}/chat")
        return climbs, upper, own, gw.calls

    climbs, upper, own, calls = scenario(state_db, tmp_path, body)
    assert [r.status_code for r in climbs] == [404, 404, 404] and upper.status_code == 404
    assert own.status_code == 200 and [str(c.url) for c in calls] == [f"{UP_B}/chat"]


# ---- the agent's state ----------------------------------------------------------------------------------------------------


def test_an_unknown_retired_internal_or_stopped_agent_is_a_plain_404_or_503_and_nothing_is_forwarded(state_db, tmp_path):
    async def body(gw):
        seen = {"live": await gw.http.get(gw.path(rest="chat"))}
        seen["unknown"] = await gw.http.get("/agents/nothing-here-abc234/chat")
        seen["unknown widget"] = await gw.http.get("/agents/nothing-here-abc234/widget/v1/config")
        write_state(gw.spool, customer(WID_A, upstream=UP_A, kind="stop", status="stopped", serving=False))
        seen["stopped"] = await gw.http.get(gw.path(rest="chat"))
        seen["stopped fa"] = await gw.http.get(gw.path(rest="chat"), headers={"Accept-Language": "fa-IR,fa;q=0.9,en;q=0.5"})
        seen["stopped widget"] = await gw.http.post(gw.path(rest="widget/v1/messages"), json={"input": "hi", "request_key": "r"})
        write_state(gw.spool, customer(WID_A, upstream=UP_A, kind="stop", status="starting", serving=True))
        seen["stopping"] = await gw.http.get(gw.path(rest="chat"))
        write_state(gw.spool, customer(WID_A, upstream=None, status="starting"))
        seen["restarting"] = await gw.http.get(gw.path(rest="chat"))
        seen["restarting fa"] = await gw.http.get(gw.path(rest="chat"), headers={"Accept-Language": "fa"})
        write_state(gw.spool, customer(WID_A, upstream=None))
        seen["served before the gateway"] = await gw.http.get(gw.path(rest="widget.js"))
        write_state(gw.spool, customer(WID_A, upstream=UP_A, gateway_sha256="0" * 64))
        seen["another secret"] = await gw.http.get(gw.path(rest="chat"))
        (gw.spool / "state" / f"{WID_A}.json").unlink()
        seen["no state"] = await gw.http.get(gw.path(rest="chat"))
        write_state(gw.spool, serve_state(WID_A, audience="internal", upstream=UP_A))
        seen["internal"] = await gw.http.get(gw.path(rest="chat"))
        seen["internal widget"] = await gw.http.get(gw.path(rest="widget/v1/config"))
        async with gw.kernel.host.units(Scope.system(gw.client)) as uow:
            await retire_workspace(uow, client_id=gw.client, workspace_id=WID_B, by="u1", now=NOW)
        seen["retired"] = await gw.http.get(gw.path(WID_B, "chat"))
        return seen, len(gw.calls)

    seen, forwarded = scenario(state_db, tmp_path, body)
    assert seen["live"].status_code == 200 and forwarded == 1, "only the live request reached an agent"
    # the chat page of an address a visitor may not use is one and the same 404 page, whatever the reason (the link-off test below)
    for name in ("unknown", "internal", "retired"):
        response = seen[name]
        assert response.status_code == 404 and response.headers["content-type"].startswith("text/html"), name
        assert response.content == seen["unknown"].content and "This chat page is not available." in response.text, name
    for name in ("unknown widget", "internal widget"):
        assert seen[name].status_code == 404 and seen[name].json()["error"]["code"] == "not_found", name
    for name in ("restarting", "served before the gateway", "another secret", "no state"):
        response = seen[name]
        assert response.status_code == 503 and response.headers["retry-after"] == "30", name
        assert response.headers["content-type"].startswith("text/plain"), name
        assert response.text == "This agent is not available right now. Try again in a moment.", name
    assert seen["restarting fa"].text == "این دستیار اکنون در دسترس نیست. چند لحظه دیگر دوباره امتحان کنید."
    # the owner stopped it: waiting will not help, so the visitor is told to contact the business, and no retry is suggested
    for name in ("stopped", "stopping"):
        response = seen[name]
        assert response.status_code == 503 and "retry-after" not in response.headers, name
        assert response.text == "This agent is not available. Please contact the business directly.", name
    assert seen["stopped fa"].text == "این دستیار در دسترس نیست. لطفاً مستقیماً با کسب‌وکار تماس بگیرید."
    stopped = seen["stopped widget"]
    assert stopped.status_code == 503 and "retry-after" not in stopped.headers
    assert stopped.json()["error"]["code"] == "agent_stopped"
    assert stopped.json()["error"]["message"] == "This agent is not available. Please contact the business directly."


def test_the_body_cap_of_the_platform_holds_for_a_visitors_message_and_nothing_is_forwarded(state_db, tmp_path):
    from agentogami.hosts.api import _Guard

    async def body(gw):
        app = FastAPI()
        app.include_router(agent_gateway_router(gw.gateway))
        app.add_middleware(_Guard, max_body_bytes=1000)
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.5", 1)), base_url="http://platform.test")
        try:
            big = await http.post(gw.path(rest="widget/v1/messages"), content=b"x" * 1001,
                                  headers={"Content-Type": "application/json", "Authorization": f"Bearer {VISITOR}"})

            async def chunks():
                for _ in range(11):
                    yield b"y" * 100
            chunked = await http.post(gw.path(rest="widget/v1/messages"), content=chunks(),
                                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {VISITOR}"})
            small = await http.post(gw.path(rest="widget/v1/messages"), json={"input": "hi", "request_key": "r"})
        finally:
            await http.aclose()
        return big, chunked, small, gw.calls, gw.gateway._busy

    big, chunked, small, calls, busy = scenario(state_db, tmp_path, body)
    assert big.status_code == 413 and chunked.status_code == 413 and small.status_code == 200
    assert len(calls) == 1 and busy == {}, "only the small message reached the agent, and every slot was given back"


def test_a_saturated_agent_answers_its_visitors_busy_and_a_paused_owners_agent_starts_no_run(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.agent_gateway as module
    monkeypatch.setattr(module, "UPSTREAM_CONCURRENT", 1)

    async def body(gw):
        release = asyncio.Event()

        async def slow(request):
            if str(request.url).startswith(UP_A):
                await release.wait()
            return httpx.Response(200, json={"ok": True})
        gw.handler = slow
        held = asyncio.create_task(gw.http.get(gw.path(rest="widget/v1/runs/r1"), headers={"Authorization": f"Bearer {VISITOR}"}))
        for _ in range(200):
            if gw.gateway._busy:
                break
            await asyncio.sleep(0.01)
        busy = await gw.http.get(gw.path(rest="chat"))
        other = await gw.http.get(gw.path(WID_B, "chat"))
        release.set()
        await held

        async def why(workspace_id):
            return "agent_paused" if workspace_id == WID_A else None
        gw.gateway._paused = why
        paused = await gw.http.post(gw.path(rest="widget/v1/messages"), json={"input": "hi", "request_key": "r"},
                                    headers={"Authorization": f"Bearer {VISITOR}"})
        page = await gw.http.get(gw.path(rest="chat"))
        config = await gw.http.get(gw.path(rest="widget/v1/config"))
        return busy, other, paused, page, config, [str(c.url) for c in gw.calls], gw.gateway._busy

    busy, other, paused, page, config, urls, left = scenario(state_db, tmp_path, body)
    assert busy.status_code == 429 and busy.headers["retry-after"] == "5" and other.status_code == 200
    assert paused.status_code == 402 and paused.json()["error"]["message"] == "This agent is paused."
    assert page.status_code == 200 and config.status_code == 200, "a paused agent still shows its page; it starts no run"
    assert f"{UP_A}/widget/v1/messages" not in urls and left == {}


def test_a_cookie_the_agent_sets_is_never_sent_back_with_the_next_callers_request(state_db, tmp_path):
    """Found while building the gateway's pool per agent is one `httpx.AsyncClient`, whose cookie jar kept an agent's
    `Set-Cookie` and sent it with every later call to that agent, a developer's or a visitor's. Nothing is kept now."""
    async def body(gw):
        gw.handler = lambda request: httpx.Response(200, json={"ok": True}, headers={"Set-Cookie": "agent_session=first-callers"})
        token, _ = await gw.key()
        await gw.http.get(gw.path(rest="widget/v1/config"))
        await gw.http.get(gw.path(rest="widget/v1/config"))
        await gw.models(token)
        await gw.http.get(gw.path(rest="chat"))
        return gw.calls, gw.gateway.client(UP_A).cookies

    calls, jar = scenario(state_db, tmp_path, body)
    assert len(calls) == 4 and all("cookie" not in call.headers for call in calls)
    assert len(jar) == 0



# ---- the security review of b6f87a9d: each finding, its attack -----------------------------------------------------


def from_address(address: str, **more) -> dict[str, str]:
    """A request as the platform's nginx forwards it: the real caller in X-Forwarded-For (the gateway trusts it only behind it)."""
    return {"X-Forwarded-For": address, **more}


async def until(predicate, what: str) -> None:
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(what)


def test_finding_1_one_address_may_hold_four_answer_streams_and_the_fifth_is_refused(state_db, tmp_path):
    async def body(gw):
        release = asyncio.Event()

        async def agent(request):
            if request.url.path.endswith("/events"):
                await release.wait()
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b": ok\n\n")
        gw.handler = agent
        events = gw.path(rest="widget/v1/runs/r1/events")
        held = [asyncio.create_task(gw.http.get(events, headers=from_address("198.51.100.1"))) for _ in range(4)]
        try:
            await until(lambda: gw.gateway._busy.get(WID_A) == 4, "four streams in flight")
            fifth = await asyncio.wait_for(gw.http.get(events, headers=from_address("198.51.100.1", Origin="https://shop.example")), 5)
            quick = await asyncio.wait_for(gw.http.get(gw.path(rest="widget/v1/runs/r1"), headers=from_address("198.51.100.1")), 5)
            held.append(asyncio.create_task(gw.http.get(events, headers=from_address("198.51.100.2"))))
            await until(lambda: gw.gateway._busy.get(WID_A) == 5, "another visitor's stream goes on")
        finally:
            release.set()
            await asyncio.gather(*held, return_exceptions=True)
        return fifth, quick, len(gw.calls), gw.gateway._busy, gw.gateway._streams

    fifth, quick, forwarded, busy, streams = scenario(state_db, tmp_path, body, trusted_proxy=True)
    assert fifth.status_code == 429 and fifth.json()["error"]["code"] == "too_many_streams" and fifth.headers["retry-after"] == "5"
    assert fifth.headers["access-control-allow-origin"] == "https://shop.example", "finding 7: the widget can read why"
    assert quick.status_code == 200, "a short call of the same visitor is not a stream"
    assert forwarded == 6 and busy == {} and streams == {}


def test_finding_1_visitors_never_take_the_slots_the_agents_developer_keys_keep(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.agent_gateway as module
    monkeypatch.setattr(module, "UPSTREAM_CONCURRENT", 3)
    monkeypatch.setattr(module, "VISITOR_CONCURRENT", 2)

    async def body(gw):
        token, _ = await gw.key()
        release = asyncio.Event()

        async def agent(request):
            if "/widget/" in request.url.path:
                await release.wait()
            return httpx.Response(200, json={"ok": True})
        gw.handler = agent
        held = [asyncio.create_task(gw.http.get(gw.path(rest="widget/v1/runs/r1"), headers=from_address(f"198.51.100.{n}")))
                for n in (1, 2)]
        try:
            await until(lambda: gw.gateway._busy.get(WID_A) == 2, "two visitors in flight")
            page = await asyncio.wait_for(gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.3")), 5)
            call = await asyncio.wait_for(gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address("198.51.100.4")), 5)
            developer = await asyncio.wait_for(gw.models(token), 5)
        finally:
            release.set()
            await asyncio.gather(*held, return_exceptions=True)
        return page, call, developer

    page, call, developer = scenario(state_db, tmp_path, body, trusted_proxy=True)
    assert page.status_code == 429 and page.headers["retry-after"] == "5"
    assert call.status_code == 429 and call.json()["error"]["code"] == "agent_busy"
    assert developer.status_code == 200, "a developer key is still served while visitors are at their share"


def test_finding_2_the_eleventh_unknown_slug_from_one_address_is_refused_with_no_database_read(state_db, tmp_path):
    async def body(gw):
        before = gw.units.opened
        misses = [(await gw.http.get(f"/agents/nothing-{n:02d}-abc234/chat", headers=from_address("198.51.100.9"))).status_code
                  for n in range(10)]
        reads = gw.units.opened - before
        eleventh = await gw.http.get("/agents/nothing-99-abc234/widget/v1/config", headers=from_address("198.51.100.9"))
        real = await gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.9"))
        after = gw.units.opened - before
        neighbour = await gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.10"))
        gw.clock.now += 61
        later = await gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.9"))
        return misses, reads, eleventh, real, after, neighbour, later

    misses, reads, eleventh, real, after, neighbour, later = scenario(state_db, tmp_path, body, trusted_proxy=True)
    assert misses == [404] * 10 and reads == 10
    assert eleventh.status_code == 429 and real.status_code == 429 and after == 10, "no database read once the address is out of tries"
    assert eleventh.headers["retry-after"] and neighbour.status_code == 200 and later.status_code == 200


def test_finding_2_one_address_may_make_a_hundred_and_twenty_visitor_requests_a_minute(state_db, tmp_path):
    async def body(gw):
        served = [(await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address("198.51.100.20"))).status_code
                  for _ in range(120)]
        before = gw.units.opened
        refused = await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address("198.51.100.20"))
        return served, refused, gw.units.opened - before

    served, refused, reads = scenario(state_db, tmp_path, body, trusted_proxy=True)
    assert served == [200] * 120 and refused.status_code == 429 and reads == 0


@pytest.mark.parametrize("content_type", ["text/html", "text/html; charset=utf-8", "text/javascript", "application/javascript",
                                          "image/svg+xml", "application/xml", "text/plain", None, "application/json-patch+json"])
def test_finding_3_an_agent_answer_a_browser_could_run_never_reaches_a_visitor_on_the_platforms_origin(state_db, tmp_path,
                                                                                                        content_type):
    async def body(gw):
        headers = {} if content_type is None else {"content-type": content_type}
        gw.handler = lambda request: httpx.Response(200, content=b"<script>alert(document.cookie)</script>", headers=headers)
        return await gw.http.get(gw.path(rest="widget/v1/runs/r1"), headers={"Authorization": f"Bearer {VISITOR}"})

    response = scenario(state_db, tmp_path, body)
    assert response.status_code == 503 and response.json()["error"]["code"] == "agent_unavailable"
    assert b"<script>" not in response.content


def test_finding_3_every_visitor_answer_carries_a_policy_that_runs_nothing(state_db, tmp_path):
    async def body(gw):
        replies = iter([httpx.Response(200, json={"ok": True}, headers={"Content-Security-Policy": "default-src *"}),
                        httpx.Response(200, headers={"content-type": "text/event-stream; charset=utf-8"}, content=b": ok\n\n"),
                        httpx.Response(422, json={"detail": []}), httpx.Response(204)])
        gw.handler = lambda request: next(replies)
        seen = [await gw.http.get(gw.path(rest="widget/v1/config")), await gw.http.get(gw.path(rest="widget/v1/runs/r1/events")),
                await gw.http.post(gw.path(rest="widget/v1/session"), json={}),
                await gw.http.options(gw.path(rest="widget/v1/session"), headers={"Origin": "https://shop.example",
                                                                                 "Access-Control-Request-Method": "POST"}),
                await gw.http.get("/agents/nothing-here-abc234/widget/v1/config")]
        write_state(gw.spool, customer(WID_A, upstream=UP_A, kind="stop", status="stopped", serving=False))
        seen.append(await gw.http.get(gw.path(rest="widget/v1/config")))
        return seen

    seen = scenario(state_db, tmp_path, body)
    assert [r.status_code for r in seen] == [200, 200, 422, 204, 404, 503]
    for response in seen:
        assert response.headers["content-security-policy"] == API_CSP, response.status_code
        assert response.headers["x-content-type-options"] == "nosniff" and response.headers["x-frame-options"] == "DENY"


def test_a_chat_page_whose_link_is_off_is_a_real_page_that_says_nothing_of_the_agent(state_db, tmp_path):
    """Production free-plan pass: with the public link off the chat page was a bare "Not found". It is now a page in the product's
    look with one sentence, in the visitor's language. It stays the same 404 as an address that names nothing, byte for byte, so the
    page cannot tell a visitor that the agent exists; it runs nothing (no script may load) and a page file's miss stays plain."""
    async def body(gw):
        async with gw.kernel.host.units(Scope.system(gw.client)) as uow:
            await set_public_chat(uow, client_id=gw.client, workspace_id=WID_A, on=False, by="alice", at=NOW)
        return {"off": await gw.http.get(gw.path(rest="chat")),
                "unknown": await gw.http.get("/agents/nothing-here-abc234/chat"),
                "off fa": await gw.http.get(gw.path(rest="chat"), headers={"Accept-Language": "fa-IR,fa;q=0.9"}),
                "unknown fa": await gw.http.get("/agents/nothing-here-abc234/chat", headers={"Accept-Language": "fa"}),
                "file": await gw.http.get(gw.path(rest="theme-init.js")),
                "widget": await gw.http.get(gw.path(rest="widget/v1/config"))}, gw.calls

    seen, calls = scenario(state_db, tmp_path, body)
    assert calls == [], "nothing is forwarded"
    off, unknown = seen["off"], seen["unknown"]
    assert off.status_code == unknown.status_code == 404
    assert off.headers["content-type"].startswith("text/html")
    assert off.content == unknown.content and seen["off fa"].content == seen["unknown fa"].content
    assert "This chat page is not available." in off.text and '<html lang="en"' in off.text
    assert "این صفحهٔ گفتگو در دسترس نیست." in seen["off fa"].text and 'dir="rtl"' in seen["off fa"].text
    for word in (gw_slug := off.request.url.path.split("/")[2], WID_A, "agent"):
        assert word.lower() not in off.text.lower(), word
    csp = off.headers["content-security-policy"]
    assert "script-src" not in csp and "default-src 'none'" in csp and "sandbox" in csp and "frame-ancestors 'none'" in csp
    assert "<script" not in off.text and off.headers["cache-control"] == "no-store"
    assert seen["file"].status_code == 404 and seen["file"].text == "Not found"
    assert seen["widget"].status_code == 404 and seen["widget"].json()["error"]["code"] == "not_found"


def test_finding_3_a_page_file_is_typed_by_its_name_and_an_agents_error_page_is_never_passed_on(state_db, tmp_path):
    async def body(gw):
        gw.handler = lambda request: (httpx.Response(404, content=b"<html><script>x</script></html>", headers={"content-type": "text/html"})
                                      if "missing" in request.url.path else
                                      httpx.Response(200, content=b"body{}", headers={"content-type": "text/html"}))
        return (await gw.http.get(gw.path(rest="assets/chat-1.css")), await gw.http.get(gw.path(rest="assets/missing-1.js")))

    css, missing = scenario(state_db, tmp_path, body)
    assert css.headers["content-type"].startswith("text/css") and css.headers["content-security-policy"] == CSP
    assert missing.status_code == 404 and missing.text == "Not found" and missing.headers["content-type"].startswith("text/plain")


def test_finding_3_the_chat_page_spec_runs_the_page_under_the_policy_the_gateway_sends():
    """The browser test (ui/e2e/public-chat.spec.ts) serves the page with this exact policy and fails on any violation."""
    from pathlib import Path
    spec = (Path(__file__).resolve().parents[2] / "ui" / "e2e" / "public-chat.spec.ts").read_text(encoding="utf-8")
    assert f'"{CHAT_PAGE_CSP}"' in spec


def test_finding_6_an_address_that_is_not_one_is_never_sent_to_the_agent_and_an_untrusting_mount_says_so(state_db, tmp_path, caplog):
    import logging

    from agentogami.hosts.agent_gateway import mount_gateway

    async def body(gw):
        await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address("not-an-address"))
        await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address("198.51.100.30"))
        with caplog.at_level(logging.WARNING, logger="agentogami.hosts.agent_gateway"):
            app = FastAPI()
            mounted = mount_gateway(app, gw.kernel, gw.gateway.golive.__class__(None, None, None, gw.spool), CONFIG)
            await mounted.close()
        return gw.calls

    calls = scenario(state_db, tmp_path, body, trusted_proxy=True)
    assert "x-agentogami-visitor" not in calls[0].headers and calls[1].headers["x-agentogami-visitor"] == "198.51.100.30"
    assert any("AGENTOGAMI_TRUST_PROXY" in record.getMessage() for record in caplog.records)


def test_finding_7_the_gateways_own_refusals_tell_an_allowed_site_why(state_db, tmp_path):
    async def body(gw):
        async def why(workspace_id):
            return "agent_paused"
        gw.gateway._paused = why
        allowed = await gw.http.post(gw.path(rest="widget/v1/messages"), json={}, headers={"Origin": "https://shop.example"})
        foreign = await gw.http.post(gw.path(rest="widget/v1/messages"), json={}, headers={"Origin": "https://evil.example"})
        return allowed, foreign

    allowed, foreign = scenario(state_db, tmp_path, body)
    assert allowed.status_code == foreign.status_code == 402
    assert allowed.headers["access-control-allow-origin"] == "https://shop.example" and "origin" in allowed.headers["vary"].lower()
    assert "access-control-allow-origin" not in foreign.headers


def test_finding_8_a_stand_in_agent_has_no_public_chat_and_one_that_refuses_the_platforms_page_is_unavailable(state_db, tmp_path):
    async def body(gw):
        write_state(gw.spool, customer(WID_A, upstream=UP_A).model_copy(update={"receipt": {"provider": "offline-smoke"}}))
        stand_in = await gw.http.get(gw.path(rest="chat"))
        write_state(gw.spool, customer(WID_A, upstream=UP_A).model_copy(update={"receipt": {"provider": "openrouter"}}))
        real = await gw.http.get(gw.path(rest="chat"))
        write_state(gw.spool, customer(WID_A, upstream=UP_A, origins=("https://shop.example",)))
        before = await gw.http.get(gw.path(rest="widget/v1/config"))
        return stand_in, real, before, len(gw.calls)

    stand_in, real, before, forwarded = scenario(state_db, tmp_path, body)
    assert stand_in.status_code == 404 and real.status_code == 200
    assert before.status_code == 503 and before.json()["error"]["code"] == "agent_unavailable", "served before Stop and Start"
    assert forwarded == 1



# ---- the security review, round 2 (7eb22a07, ec459cfc) --------------------------------------------------------------------


def test_round2_a_without_the_trusted_proxy_the_visitors_door_is_closed_not_shared_by_everyone(state_db, tmp_path):
    async def body(gw):
        before = gw.units.opened
        seen = [await gw.http.get(gw.path(rest="chat")), await gw.http.get(gw.path(rest="widget/v1/config")),
                await gw.http.get("/agents/nothing-here-abc234/chat")]
        return seen, gw.units.opened - before, gw.calls

    seen, reads, calls = scenario(state_db, tmp_path, body, trusted_proxy=False)
    assert [r.status_code for r in seen] == [503, 503, 503] and reads == 0 and calls == []
    assert seen[0].headers["content-type"].startswith("text/plain") and seen[1].json()["error"]["code"] == "agent_unavailable"
    for response in seen:
        assert response.headers["x-content-type-options"] == "nosniff" and "default-src 'none'" in response.headers["content-security-policy"]


def test_round2_b_a_forwarded_header_that_is_no_address_counts_under_the_connection_never_a_fresh_bucket(state_db, tmp_path):
    async def body(gw):
        junk = [(await gw.http.get(f"/agents/nothing-{n:02d}-abc234/chat", headers=from_address(f"junk-{n}"))).status_code
                for n in range(11)]
        return junk, sorted(gw.gateway._misses._hits)

    junk, buckets = scenario(state_db, tmp_path, body)
    assert junk == [404] * 10 + [429], "eleven junk values are one caller: the connection's"
    assert buckets == ["peer:203.0.113.5"]


def test_round2_c_an_ipv6_visitor_is_one_bucket_per_48_and_a_full_table_lets_visitors_through(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.delivery_limits as limits

    async def body(gw):
        many = [(await gw.http.get(f"/agents/nothing-{n:02d}-abc234/chat", headers=from_address(f"2001:db8:1:{n:x}::1"))).status_code
                for n in range(11)]
        monkeypatch.setattr(limits, "MAX_KEYS", 3)
        fresh = [(await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address(f"198.51.100.{n}"))).status_code
                 for n in range(40, 46)]
        return many, fresh, sorted(gw.gateway._visits._hits)

    many, fresh, buckets = scenario(state_db, tmp_path, body)
    assert many == [404] * 11, "round 4: eleven /64s of one /48 are eleven callers (the /48 has its own, wider ceiling)"
    assert fresh == [200] * 6, "a full table refuses no new visitor (the agent's own caps still hold)"
    assert len(buckets) <= 3


@pytest.mark.parametrize("case,expected", [
    ("live, an empty provider", 404), ("live, no provider", 404), ("live, a local provider", 404), ("live, a real provider", 200),
    ("starting, no receipt seen", 503), ("failed, no receipt seen", 503), ("starting, the served version's real receipt seen", 200),
    ("starting, the served version's stand-in receipt seen", 404), ("starting, ANOTHER version's real receipt seen", 503),
    ("failed, the state names a real provider", 200), ("failed, the state names a local provider", 404), ("failed, the state names an empty provider", 404),
])
def test_round2_d_a_stand_in_is_never_published_and_an_unproven_one_is_unavailable(state_db, tmp_path, case, expected):
    from developer_harness import SPEC
    newer = SPEC.model_copy(update={"version": "v2", "spec_hash": "2" * 64})
    other = SPEC.model_copy(update={"version": "v0", "spec_hash": "0" * 64})
    live = customer(WID_A, upstream=UP_A)
    receipt = {"empty provider": {"provider": ""}, "no provider": {}, "local provider": {"provider": "offline-smoke"},
               "real provider": {"provider": "openrouter"}}

    def starting(status):
        return live.model_copy(update={"status": status, "spec_ref": newer, "receipt": None})

    async def body(gw):
        if case.startswith("live"):
            write_state(gw.spool, live.model_copy(update={"receipt": receipt[case.split(", ")[1].removeprefix("an ").removeprefix("a ")]}))
        elif "the state names" in case:       # the platform restarted since: it has seen no receipt
            name = {"real": "openrouter", "local": "offline-smoke", "empty": ""}[case.split()[-2]]
            write_state(gw.spool, starting("failed").model_copy(update={"serving_provider": name}))
        elif "seen" in case and "no receipt" not in case:
            seen = live.model_copy(update={"receipt": {"provider": "offline-smoke" if "stand-in" in case else "openrouter"}})
            if "ANOTHER" in case:
                seen = seen.model_copy(update={"spec_ref": other, "serving": other})
            write_state(gw.spool, seen)
            await gw.http.get(gw.path(rest="theme-init.js"))      # the gateway reads the live state once
            write_state(gw.spool, starting("starting"))
        else:
            write_state(gw.spool, starting(case.split(",")[0]))
        return await gw.http.get(gw.path(rest="chat"))

    assert scenario(state_db, tmp_path, body).status_code == expected, case


@pytest.mark.parametrize("label,expected", [("openrouter", 200), ("offline-smoke", 404)])
def test_an_agent_of_an_earlier_deployer_answers_after_a_restart_although_a_newer_version_failed(state_db, tmp_path, label, expected):
    """The platform restarted, so it remembers no receipt, and the earlier deployer's failed state names no model. This deployer's start
    names it; a stand-in still gets no public page."""
    from developer_harness import SPEC
    from tests.hosts.test_golive_deployer import deployer_of
    newer = SPEC.model_copy(update={"version": "v2", "spec_hash": "2" * 64})

    async def body(gw):
        write_state(gw.spool, customer(WID_A, upstream=UP_A).model_copy(update={"status": "failed", "spec_ref": newer, "receipt": None}))
        before = await gw.http.get(gw.path(rest="chat"))
        deployer = deployer_of(tmp_path, spool=gw.spool, provider_label=label)
        deployer._save_agent(WID_A, {"serving": SPEC.model_dump(mode="json")})
        deployer.tick()
        return before.status_code, (await gw.http.get(gw.path(rest="chat"))).status_code

    assert scenario(state_db, tmp_path, body) == (503, expected)


@pytest.mark.parametrize("moment", ["while the newer version starts", "after the newer version failed"])
def test_the_first_visitor_after_a_restart_is_answered_while_an_agent_of_an_earlier_deployer_moves_to_a_newer_version(state_db, tmp_path, moment):
    """The real deployer writes the states and the real gateway reads them. An earlier deployer put the agent live, so its record names no
    model; the platform restarted and has served nobody since; the first visitor comes during the switch, or after it failed."""
    from test_golive_deployer import SPEC2, WID, enqueue, state
    from test_golive_switch import World, as_earlier, deployer_in
    assert WID == WID_A

    async def body(gw):
        loop, world, seen = asyncio.get_running_loop(), World(), []
        setup = {"provider_label": "openrouter", "ingress_network": "edge"}
        served = {"gateway_sha256": CONFIG.gateway_sha256(WID), "allowed_origins": (PUBLIC,)}
        first = deployer_in(tmp_path, world, **setup)
        enqueue(first, **served)
        await asyncio.to_thread(first.tick)
        assert state(first).status == "live", state(first).reason
        deployer, _, _ = as_earlier(tmp_path, world, ingress_network="edge")
        second = enqueue(deployer, spec=SPEC2, order=2, event="e2", **served)
        world.sick.add(second)

        def visit():
            async def ask():
                return (await gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.77"))).status_code
            seen.append((state(deployer).status, asyncio.run_coroutine_threadsafe(ask(), loop).result(30)))

        docker = deployer.docker

        def during(args, timeout=900):
            if not seen and moment.startswith("while") and "up" in args:
                visit()
            return docker(args, timeout)

        deployer.docker = during
        await asyncio.to_thread(deployer.tick)
        if not seen:
            await asyncio.to_thread(visit)
        return seen, len(gw.calls)

    assert scenario(state_db, tmp_path, body) == ([("starting" if moment.startswith("while") else "failed", 200)], 1)


@pytest.mark.parametrize("folder", ["missing", "unreadable"])
def test_a_dead_agent_of_an_earlier_deployer_is_unavailable_and_no_error_of_the_platform(state_db, tmp_path, folder):
    from developer_harness import SPEC
    from test_golive_deployer import deployer_of

    async def body(gw):
        def gone(request):
            raise httpx.ConnectError("no such container")
        gw.handler = gone
        write_state(gw.spool, customer(WID_A, upstream=UP_A).model_copy(update={"status": "failed", "receipt": None}))
        deployer = deployer_of(tmp_path, spool=gw.spool, provider_label="openrouter")
        if folder == "unreadable":
            (tmp_path / "home" / WID_A).mkdir()
            (tmp_path / "home" / WID_A / "agent.json").write_text("{")
        deployer.tick()
        unnamed = await gw.http.get(gw.path(rest="widget/v1/config"))
        deployer._save_agent(WID_A, {"serving": SPEC.model_dump(mode="json")})     # its record is there, its containers are not
        deployer_of(tmp_path, spool=gw.spool, provider_label="openrouter").tick()
        return unnamed, await gw.http.get(gw.path(rest="widget/v1/config")), len(gw.calls)

    unnamed, named, asked = scenario(state_db, tmp_path, body)
    assert [(r.status_code, r.json()["error"]["code"]) for r in (unnamed, named)] == [(503, "agent_unavailable")] * 2 and asked == 1


def test_round2_f_the_page_and_its_files_are_not_counted_against_a_visitor_and_their_slug_is_read_once_in_a_while(state_db, tmp_path):
    async def body(gw):
        before = gw.units.opened
        pages = [(await gw.http.get(gw.path(rest=rest), headers=from_address("198.51.100.50"))).status_code
                 for rest in ("chat", "theme-init.js", "widget.js", "assets/chat-1.js") * 40]
        reads = gw.units.opened - before
        call = await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address("198.51.100.50"))
        async with gw.kernel.host.units(Scope.system(gw.client)) as uow:
            await retire_workspace(uow, client_id=gw.client, workspace_id=WID_A, by="u1", now=NOW)
        soon = await gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.51"))
        gw.clock.now += 31
        later = await gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.51"))
        return pages, reads, call, soon, later

    pages, reads, call, soon, later = scenario(state_db, tmp_path, body)
    assert pages == [200] * 160 and call.status_code == 200, "an office behind one address loads many pages"
    assert reads == 1, "one database read per slug every 30 s at most"
    assert soon.status_code == 200 and later.status_code == 404, "a retired agent's page goes within 30 s"


def test_round2_streams_and_slots_are_given_back_when_a_visitor_leaves_or_the_call_is_cancelled(state_db, tmp_path):
    async def body(gw):
        forever = asyncio.Event()

        async def sse():
            yield b"event: delta\ndata: {\"text\": \"Hel\"}\n\n"
            await forever.wait()

        gw.handler = lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(sse()))
        app = FastAPI()
        app.include_router(agent_gateway_router(gw.gateway))
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "GET",
                 "path": gw.path(rest="widget/v1/runs/r1/events"), "raw_path": b"", "query_string": b"", "scheme": "http",
                 "headers": [(b"authorization", f"Bearer {VISITOR}".encode())], "client": ("203.0.113.5", 1),
                 "server": ("platform.test", 80)}
        first_chunk = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                first_chunk.set()

        async def leaves():
            await first_chunk.wait()
            return {"type": "http.disconnect"}

        await asyncio.wait_for(app(scope, leaves, send), 10)          # the visitor closes the tab mid-answer
        after_leaving = (dict(gw.gateway._busy), dict(gw.gateway._streams))
        first_chunk.clear()

        async def stays():
            await forever.wait()
            return {"type": "http.disconnect"}

        task = asyncio.create_task(app(scope, stays, send))
        await asyncio.wait_for(first_chunk.wait(), 10)
        during = (dict(gw.gateway._busy), dict(gw.gateway._streams))
        task.cancel()                                                    # the server shuts down mid-answer
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return after_leaving, during, (gw.gateway._busy, gw.gateway._streams)

    after_leaving, during, after_cancel = scenario(state_db, tmp_path, body)
    assert after_leaving == ({}, {})
    assert during == ({WID_A: 1}, {"203.0.113.5": 1})
    assert after_cancel == ({}, {})


# ---- the security review, round 3 (1825d1bf) --------------------------------------------------------------------------------


def test_round3_1_one_address_flooding_the_pages_files_is_limited(state_db, tmp_path):
    async def body(gw):
        served = [(await gw.http.get(gw.path(rest="assets/chat-1.js"), headers=from_address("198.51.100.60"))).status_code
                  for _ in range(600)]
        refused = await gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.60"))
        widget = await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address("198.51.100.60"))
        neighbour = await gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.61"))
        return served, refused, widget, neighbour, len(gw.calls)

    served, refused, widget, neighbour, forwarded = scenario(state_db, tmp_path, body)
    assert served == [200] * 600 and refused.status_code == 429 and refused.headers["retry-after"]
    assert widget.status_code == 200 and neighbour.status_code == 200, "the widget's own limit and other addresses are untouched"
    assert forwarded == 602


def test_round3_1_the_pages_files_never_take_the_widgets_share_of_an_agent(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.agent_gateway as module
    monkeypatch.setattr(module, "PAGE_CONCURRENT", 2)
    monkeypatch.setattr(module, "PAGE_WAIT_S", 0.3)     # proof round 2, bug 1: a third file waits for a slot, then is refused
    monkeypatch.setattr(module, "VISITOR_CONCURRENT", 4)

    async def body(gw):
        release = asyncio.Event()

        async def agent(request):
            if "/assets/" in request.url.path:
                await release.wait()
            return httpx.Response(200, json={"ok": True})
        gw.handler = agent
        held = [asyncio.create_task(gw.http.get(gw.path(rest="assets/chat-1.js"), headers=from_address(f"198.51.100.{n}")))
                for n in (70, 71)]
        try:
            await until(lambda: gw.gateway._busy.get(WID_A) == 2, "two page files in flight")
            third = await asyncio.wait_for(gw.http.get(gw.path(rest="assets/chat-2.js"), headers=from_address("198.51.100.72")), 5)
            widget = [await asyncio.wait_for(gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address(f"198.51.100.{n}")), 5)
                      for n in (73, 74)]
        finally:
            release.set()
            await asyncio.gather(*held, return_exceptions=True)
        return third, widget, gw.gateway._busy, gw.gateway._page_busy

    third, widget, busy, page_busy = scenario(state_db, tmp_path, body)
    assert third.status_code == 429 and third.headers["retry-after"] == "5"
    assert [r.status_code for r in widget] == [200, 200], "the widget's calls still get slots while the pages are at their cap"
    assert busy == {} and page_busy == {}


def test_round3_2_mobile_visitors_of_one_carrier_48_are_not_one_caller_but_one_64_still_is(state_db, tmp_path):
    async def body(gw):
        carrier = [(await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address(f"2001:db8:7:{n:x}::1"))).status_code
                   for n in range(125)]
        device = [(await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address(f"2001:db8:8:1::{n:x}"))).status_code
                  for n in range(121)]
        return carrier, device

    carrier, device = scenario(state_db, tmp_path, body)
    assert carrier == [200] * 125, "125 devices, each its own /64 of one carrier /48"
    assert device == [200] * 120 + [429], "one /64 is still one caller"


def test_round3_2_a_whole_48_has_a_ceiling_ten_times_one_callers(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.agent_gateway as module
    monkeypatch.setattr(module, "VISITS_PER_48", 5)

    async def body(gw):
        return [(await gw.http.get(gw.path(rest="widget/v1/config"), headers=from_address(f"2001:db8:9:{n:x}::1"))).status_code
                for n in range(6)]

    assert scenario(state_db, tmp_path, body) == [200] * 5 + [429]


def test_round3_3_a_full_miss_table_is_pruned_of_quiet_addresses_and_records_the_new_one(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.delivery_limits as limits
    monkeypatch.setattr(limits, "MAX_KEYS", 2)

    async def body(gw):
        for address in ("198.51.100.80", "198.51.100.81"):
            await gw.http.get("/agents/nothing-00-abc234/chat", headers=from_address(address))
        gw.clock.now += 61      # both quiet now: the next new address finds them pruned
        return [(await gw.http.get(f"/agents/nothing-{n:02d}-abc234/chat", headers=from_address("198.51.100.82"))).status_code
                for n in range(11)]

    assert scenario(state_db, tmp_path, body) == [404] * 10 + [429]



# ---- the security review, round 4 (8a70f9d1) --------------------------------------------------------------------------------


def test_round4_1_one_phones_misses_never_lock_out_its_carrier_neighbours_but_a_whole_48_has_a_ceiling(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.agent_gateway as module
    monkeypatch.setattr(module, "MISSES_PER_48", 15)

    async def body(gw):
        phone = [(await gw.http.get(f"/agents/nothing-{n:02d}-abc234/chat", headers=from_address("2001:db8:a:1::1"))).status_code
                 for n in range(11)]
        neighbour_miss = await gw.http.get("/agents/nothing-50-abc234/chat", headers=from_address("2001:db8:a:2::1"))
        neighbour_page = await gw.http.get(gw.path(rest="chat"), headers=from_address("2001:db8:a:2::1"))
        prober = [(await gw.http.get(f"/agents/nothing-{n:02d}-abc234/chat", headers=from_address(f"2001:db8:a:{n + 16:x}::1"))).status_code
                  for n in range(5)]
        return phone, neighbour_miss, neighbour_page, prober

    phone, neighbour_miss, neighbour_page, prober = scenario(state_db, tmp_path, body)
    assert phone == [404] * 10 + [429], "one /64: ten misses a minute"
    assert neighbour_miss.status_code == 404 and neighbour_page.status_code == 200, "another device of the same /48 is not blocked"
    assert prober == [404, 404, 404, 404, 429], "the /48 as a whole: its ceiling (15 here) after 10 + 1 + 4 misses"


def test_round4_2_a_parallel_burst_of_unread_slugs_waits_its_turn_at_the_database(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.agent_gateway as module
    release, reading = asyncio.Event(), []
    real = module.address_by_slug

    async def slow(uow, client_id, slug):
        reading.append(slug)
        await release.wait()
        return await real(uow, client_id, slug)
    monkeypatch.setattr(module, "address_by_slug", slow)

    async def body(gw):
        burst = [asyncio.create_task(gw.http.get(f"/agents/burst-{n:02d}-abc234/chat", headers=from_address(f"2001:db8:b:{n:x}::1")))
                 for n in range(5)]
        try:
            await until(lambda: len(reading) == 2, "two reads in flight")
            await asyncio.sleep(0.2)
            waiting = len(reading)
        finally:
            release.set()
            answers = await asyncio.gather(*burst)
        return waiting, sorted(r.status_code for r in answers), gw.gateway._lookups

    waiting, statuses, lookups = scenario(state_db, tmp_path, body)
    assert waiting == 2, "at most two reads of slugs not yet known, per /48, at once"
    assert statuses == [404, 404, 429, 429, 429] and lookups == {}


def test_round4_2_a_whole_48_has_a_page_ceiling_too(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.agent_gateway as module
    monkeypatch.setattr(module, "PAGES_PER_48", 5)

    async def body(gw):
        return [(await gw.http.get(gw.path(rest="theme-init.js"), headers=from_address(f"2001:db8:c:{n:x}::1"))).status_code
                for n in range(6)]

    assert scenario(state_db, tmp_path, body) == [200] * 5 + [429]


def test_round4_3_one_address_holds_at_most_four_page_requests_at_once(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.agent_gateway as module
    monkeypatch.setattr(module, "PAGE_WAIT_S", 0.3)     # proof round 2, bug 1: a fifth file waits for a slot, then is refused

    async def body(gw):
        release = asyncio.Event()

        async def agent(request):
            await release.wait()
            return httpx.Response(200, content=b"x")
        gw.handler = agent
        held = [asyncio.create_task(gw.http.get(gw.path(rest="assets/chat-1.js"), headers=from_address("198.51.100.90")))
                for _ in range(4)]
        try:
            await until(lambda: gw.gateway._busy.get(WID_A) == 4, "four page files in flight")
            fifth = await asyncio.wait_for(gw.http.get(gw.path(rest="assets/chat-2.js"), headers=from_address("198.51.100.90")), 5)
            forwarded = len(gw.calls)
            held.append(asyncio.create_task(gw.http.get(gw.path(rest="assets/chat-3.js"), headers=from_address("198.51.100.91"))))
            await until(lambda: gw.gateway._busy.get(WID_A) == 5, "another address's page file goes on")
        finally:
            release.set()
            await asyncio.gather(*held, return_exceptions=True)
        return fifth, forwarded, gw.gateway._busy, gw.gateway._page_busy, gw.gateway._page_inflight

    fifth, forwarded, busy, page_busy, page_inflight = scenario(state_db, tmp_path, body)
    assert fifth.status_code == 429 and fifth.headers["retry-after"] == "5"
    assert forwarded == 4, "the fifth waited for a slot without reaching the agent, and none came back in time"
    assert busy == {} and page_busy == {} and page_inflight == {}


# Proof round 2, bug 1 (Stack 1, dev 49e6e01be): what a browser asked for at once on a fresh load of the chat page, all over one
# HTTP/2 connection: the page's script, its stylesheet, its module preloads and the theme script; then the fonts its stylesheet
# names. The build of 2026-11-20 had three preloads, the one of the proof round two; this is the larger, with two fonts on top.
FIRST_LOAD = ("theme-init.js", "assets/chat-CZBFYWE-.js", "assets/theme-VvFX9pJX.js", "assets/StreamingMarkdown-W0YPnDEA.js",
              "assets/message-circle-aD9Jx7NP.js", "assets/chat-Dt9YG4s7.css", "assets/mona-sans-latin-wght-normal-1.woff2",
              "assets/vazirmatn-arabic-wght-normal-Cafbb7Zc.woff2")


def built_first_load() -> tuple[str, ...]:
    """The files the built chat page asks for at once (`ui/dist/chat.html`, when this tree has a build), else FIRST_LOAD."""
    import re
    from pathlib import Path
    page = Path(__file__).resolve().parents[2] / "ui" / "dist" / "chat.html"
    if not page.is_file():
        return FIRST_LOAD
    named = re.findall(r'(?:src|href)="\./([^"]+)"', page.read_text(encoding="utf-8"))
    fonts = sorted(p.name for p in (page.parent / "assets").glob("*.woff2"))[:2]
    return (*named, *(f"assets/{font}" for font in fonts))


def test_bug1_a_fresh_load_of_the_chat_page_gets_every_file_and_a_flood_still_holds_four_slots(state_db, tmp_path):
    files = built_first_load()
    assert len(files) > 4, "the page asks for more files at once than one caller's slots"

    async def body(gw):
        seen = []

        async def agent(request):
            seen.append(gw.gateway._page_inflight.get("198.51.100.120", 0))
            await asyncio.sleep(0.05)       # a file takes a moment, so the browser's requests overlap at the gateway
            return httpx.Response(200, content=b"x")
        gw.handler = agent
        page = await gw.http.get(gw.path(rest="chat"), headers=from_address("198.51.100.120"))
        first = await asyncio.gather(*[gw.http.get(gw.path(rest=rest), headers=from_address("198.51.100.120")) for rest in files])
        most = max(seen)
        # three first-time visitors at once: more files than the agent's PAGE_CONCURRENT
        crowd = await asyncio.gather(*[gw.http.get(gw.path(rest=rest), headers=from_address(f"198.51.100.{n}"))
                                       for n in (121, 122, 123) for rest in files])
        return page, first, most, crowd, gw.gateway._busy, gw.gateway._page_busy, gw.gateway._page_inflight

    page, first, most, crowd, busy, page_busy, page_inflight = scenario(state_db, tmp_path, body)
    assert page.status_code == 200
    assert [r.status_code for r in first] == [200] * len(files), "a first-time visitor's browser gets every file: the page mounts"
    assert most <= 4, "and one caller still holds at most PAGES_IN_FLIGHT of the agent's page slots at once"
    assert [r.status_code for r in crowd] == [200] * (3 * len(files)), "three visitors loading it at once all get the page"
    assert busy == {} and page_busy == {} and page_inflight == {}


def test_round4_2_a_pages_files_asked_at_once_share_one_read_and_none_is_refused(state_db, tmp_path):
    async def body(gw):
        before = gw.units.opened
        answers = await asyncio.gather(*[gw.http.get(gw.path(rest=f"assets/chat-{n}.js"), headers=from_address("198.51.100.95"))
                                         for n in range(4)])
        return [r.status_code for r in answers], gw.units.opened - before

    statuses, reads = scenario(state_db, tmp_path, body)
    assert statuses == [200] * 4 and reads == 1, "the read cap is for different slugs; a page's files wait for its one read"


def test_attack_a_visitor_message_over_the_owners_byok_allowance_is_402_and_forwards_nothing(state_db, tmp_path):
    """Each widget message is a run of its own on the allowance; a refusal is the 402 with its code, forwards nothing and gives the
    slot back. The page and the widget's config start no run and are never asked."""
    async def body(gw):
        asked: list[str] = []

        async def refused(workspace_id, request_key):
            asked.append(workspace_id)
            return "byok_run_limit_reached"
        gw.gateway._byok_refused = refused
        answers = [await gw.http.post(gw.path(rest="widget/v1/messages"), json={"input": "hi", "request_key": "r"},
                                      headers={"Authorization": f"Bearer {VISITOR}", "Origin": "https://shop.example"})
                   for _ in range(4)]
        page = await gw.http.get(gw.path(rest="chat"))
        config = await gw.http.get(gw.path(rest="widget/v1/config"))
        return answers, page, config, asked, [str(c.url) for c in gw.calls], gw.gateway._busy

    answers, page, config, asked, urls, busy = scenario(state_db, tmp_path, body)
    assert {a.status_code for a in answers} == {402} and answers[0].json()["error"]["code"] == "byok_run_limit_reached"
    assert answers[0].headers["access-control-allow-origin"] == "https://shop.example"
    assert page.status_code == 200 and config.status_code == 200 and asked == [WID_A] * 4
    assert f"{UP_A}/widget/v1/messages" not in urls and busy == {}

"""phase 1: the platform's public door to a live agent (hosts/agent_gateway.py; spec decision 2 and "Tests").

The upstream is `httpx.MockTransport`; the keys, addresses and counts are real rows in Postgres behind the real unit of work.
Attack-asserting: every refusal proves that nothing reached the agent, that the one 401 is the same bytes whatever was wrong, and
that no key shows in a log, a response or what the agent is sent."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from developer_harness import NOW, PUBLIC, SECRET, SPEC, kernel_of, serve_state, write_state
from fastapi import FastAPI
from sqlalchemy import text
from fastapi.routing import iter_route_contexts
from tests.kernel.state.conftest import state_db  # noqa: F401 (fixture)

from agentogami.contracts import Scope
from agentogami.hosts.agent_gateway import AgentGateway, agent_gateway_router, mount_gateway
from agentogami.hosts.developer_keys import REQUESTS_PER_MINUTE, GatewayConfig, key_digest, make_key, slug_for
from agentogami.hosts.golive import GoLive
from agentogami.kernel.policy.developer_keys import add_usage, create_key, ensure_address, list_keys, revoke_key

CONFIG = GatewayConfig(secret=SECRET.encode(), public_url=PUBLIC)
WID_A, WID_B = "ws_" + "a" * 12, "ws_" + "b" * 12
UP_A, UP_B = "http://aklive-aaaaaaaaaaaa-ui:8080", "http://aklive-bbbbbbbbbbbb-ui:8080"
pytestmark = pytest.mark.postgres


class Units:
    """The real unit of work, counting how often the gateway opens one (a malformed key must open none)."""

    def __init__(self, inner) -> None:
        self.inner, self.opened = inner, 0

    def __call__(self, scope):
        self.opened += 1
        return self.inner(scope)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Gw:
    """Two live customer agents (A, B), a handler for the agent side, and the app with only the proxy mounted."""

    def __init__(self, engine, tmp_path: Path, client: str, **options) -> None:
        self.engine, self.client, self.spool = engine, client, tmp_path / "spool"
        self.calls: list[httpx.Request] = []
        self.handler = self.ok
        self.clock = Clock()
        self.kernel = kernel_of(engine, client)
        self.units = Units(self.kernel.host.units)
        self.kernel.host.units = self.units
        golive = GoLive(None, None, None, self.spool)
        self.gateway = AgentGateway(self.kernel, golive, CONFIG, transport=httpx.MockTransport(self.upstream), clock=self.clock,
                                    trusted_proxy=options.pop("trusted_proxy", False), flush_s=options.pop("flush_s", 3600.0))
        app = FastAPI()
        app.include_router(agent_gateway_router(self.gateway))
        self.app = app
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.5", 1234)),
                                      base_url="http://platform.test")
        write_state(self.spool, serve_state(WID_A, upstream=UP_A))
        write_state(self.spool, serve_state(WID_B, upstream=UP_B))
        self.slug: dict[str, str] = {}

    async def upstream(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        result = self.handler(request)
        return await result if asyncio.iscoroutine(result) else result

    @staticmethod
    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True}, headers={"X-Agentogami-Run-Id": "run-1", "Set-Cookie": "agent=1", "Server": "nginx"})

    async def key(self, wid=WID_A, name="k") -> tuple[str, str]:
        token, key_id = make_key()
        async with self.kernel.host.units(Scope.system(self.client)) as uow:
            address = await ensure_address(uow, client_id=self.client, workspace_id=wid, make_slug=lambda: slug_for("bakery"))
            await create_key(uow, client_id=self.client, workspace_id=wid, key_id=key_id, name=name, hint=token[-4:],
                             secret_sha256=key_digest(token), created_by="alice", now=NOW, max_live=50)
        self.slug[wid] = address.slug
        return token, key_id

    def path(self, wid=WID_A, rest="v1/models") -> str:
        return f"/agents/{self.slug[wid]}/{rest}"

    async def revoke(self, key_id: str) -> None:
        async with self.kernel.host.units(Scope.system(self.client)) as uow:
            await revoke_key(uow, client_id=self.client, workspace_id=WID_A, key_id=key_id, by="alice", now=NOW)

    async def models(self, token: str, wid=WID_A, **headers) -> httpx.Response:
        return await self.http.get(self.path(wid), headers={"Authorization": f"Bearer {token}", **headers})

    async def chat(self, token: str, wid=WID_A, body=None, **headers) -> httpx.Response:
        return await self.http.post(self.path(wid, "v1/chat/completions"), headers={"Authorization": f"Bearer {token}", **headers},
                                    json=body or {"model": "m", "messages": [{"role": "user", "content": "hi"}]})

    async def rows(self, sql: str):
        async with self.engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(text(sql.replace("{c}", f"'{self.client}'")))).mappings()]


def scenario(state_db, tmp_path, body, **options):
    client = "g" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:10]

    async def go(engine):
        gw = Gw(engine, tmp_path, client, **options)
        try:
            return await body(gw)
        finally:
            await gw.http.aclose()
            await gw.gateway.close()

    return state_db.run(go)


def bytes_of(response: httpx.Response) -> tuple:
    return response.status_code, response.content, tuple(sorted((k, v) for k, v in response.headers.items() if k != "date"))


# ---- the one 401 --------------------------------------------------------------------------------------------------------


def test_a_missing_unknown_revoked_foreign_and_malformed_key_and_an_unknown_slug_are_one_identical_401(state_db, tmp_path):
    async def body(gw):
        good, good_id = await gw.key(WID_A)
        revoked, revoked_id = await gw.key(WID_A, "gone")
        await gw.revoke(revoked_id)
        foreign, _ = await gw.key(WID_B)
        stranger = make_key()[0]
        typo = good[:-1] + ("0" if good[-1] != "0" else "1")
        opened_before = gw.units.opened
        asks = {
            "no header": lambda: gw.http.get(gw.path()),
            "basic": lambda: gw.http.get(gw.path(), headers={"Authorization": f"Basic {good}"}),
            "bare token": lambda: gw.http.get(gw.path(), headers={"Authorization": good}),
            "empty bearer": lambda: gw.http.get(gw.path(), headers={"Authorization": "Bearer "}),
            "unknown key": lambda: gw.models(stranger),
            "revoked key": lambda: gw.models(revoked),
            "another agents key": lambda: gw.models(foreign),
            "unknown slug": lambda: gw.http.get("/agents/nothing-here-abc234/v1/models", headers={"Authorization": f"Bearer {good}"}),
            "bad checksum": lambda: gw.models(typo),
            "not a key": lambda: gw.models("sk-" + "a" * 40),
            "key in query only": lambda: gw.http.get(gw.path() + f"?api_key={good}"),
            "access_token query": lambda: gw.http.get(gw.path() + f"?access_token={good}"),
            "good header plus key in query": lambda: gw.http.get(gw.path() + f"?key={good}", headers={"Authorization": f"Bearer {good}"}),
        }
        cases = {}
        for name, ask in asks.items():
            gw.clock.now += 61      # each case is the first failure of the minute: the address limit is not what is compared
            cases[name] = await ask()
        malformed_reads = gw.units.opened - opened_before
        return cases, gw.calls, malformed_reads

    cases, calls, reads = scenario(state_db, tmp_path, body)
    shapes = {name: bytes_of(response) for name, response in cases.items()}
    assert {shape for shape in shapes.values()} == {shapes["no header"]}, {n: s for n, s in shapes.items() if s != shapes["no header"]}
    status, content, headers = shapes["no header"]
    headers = dict(headers)
    assert status == 401 and headers["www-authenticate"] == "Bearer" and headers["cache-control"] == "no-store"
    assert json.loads(content) == {"error": {"message": "Invalid API key", "type": "authentication_error", "param": None,
                                             "code": "invalid_api_key"}}
    assert calls == [], "nothing reached any agent"
    assert reads == 4, "only a well-formed key whose checksum holds is looked up (unknown, revoked, foreign, unknown slug)"


def test_revocation_is_immediate_the_very_next_request(state_db, tmp_path):
    async def body(gw):
        token, key_id = await gw.key()
        before = await gw.models(token)
        await gw.revoke(key_id)
        after = await gw.models(token)
        return before, after, len(gw.calls)

    before, after, forwarded = scenario(state_db, tmp_path, body)
    assert (before.status_code, after.status_code, forwarded) == (200, 401, 1)


# ---- the agent --------------------------------------------------------------------------------------------------------


def test_an_agent_that_is_not_served_is_503_with_a_retry_and_an_internal_agent_is_403(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        seen = {"live": await gw.models(token)}
        write_state(gw.spool, serve_state(WID_A, upstream=UP_A, kind="stop", status="stopped", serving=False))
        seen["stopped"] = await gw.models(token)
        write_state(gw.spool, serve_state(WID_A, upstream=None))
        seen["old"] = await gw.models(token)
        (gw.spool / "state" / f"{WID_A}.json").unlink()
        seen["no state"] = await gw.models(token)
        write_state(gw.spool, serve_state(WID_A, audience="internal", upstream=None))
        seen["internal"] = await gw.models(token)
        write_state(gw.spool, serve_state(WID_A, audience="internal", upstream=UP_A))
        seen["internal even on the network"] = await gw.models(token)
        (gw.spool / "state" / f"{WID_A}.json").write_text('{"upstream": "http://evil.example:8080"}')
        seen["garbage state"] = await gw.models(token)
        seen["forwarded"] = len(gw.calls)
        return seen

    seen = scenario(state_db, tmp_path, body)
    assert seen["live"].status_code == 200
    for name in ("stopped", "old", "no state", "garbage state"):
        response = seen[name]
        assert response.status_code == 503 and response.headers["retry-after"] == "30", name
        assert response.json()["error"]["code"] == "agent_unavailable" and response.json()["error"]["type"] == "server_error"
    for name in ("internal", "internal even on the network"):
        assert seen[name].status_code == 403 and seen[name].json()["error"]["code"] == "internal_agent", name
    assert seen["forwarded"] == 1, "only the live request reached an agent"


# ---- what reaches the agent ---------------------------------------------------------------------------------------------


def test_only_the_three_calls_are_forwarded_each_to_its_fixed_path_with_the_agents_own_assertion(state_db, tmp_path):
    async def body(gw):
        token, key_id = await gw.key()
        other, other_id = await gw.key(WID_B)
        models = await gw.models(token)
        chat = await gw.chat(token, body={"model": "m", "messages": [{"role": "user", "content": "hello there"}]})
        run = await gw.http.get(gw.path(rest="v1/runs/run_01-AB_x"), headers={"Authorization": f"Bearer {token}"})
        await gw.models(other, WID_B)
        return token, key_id, other_id, models, chat, run, gw.calls

    token, key_id, other_id, models, chat, run, calls = scenario(state_db, tmp_path, body)
    assert [(c.method, str(c.url)) for c in calls] == [
        ("GET", f"{UP_A}/v1/models"), ("POST", f"{UP_A}/v1/chat/completions"), ("GET", f"{UP_A}/api/runs/run_01-AB_x"),
        ("GET", f"{UP_B}/v1/models")]
    secret_a = hmac.new(SECRET.encode(), WID_A.encode(), hashlib.sha256).hexdigest()
    secret_b = hmac.new(SECRET.encode(), WID_B.encode(), hashlib.sha256).hexdigest()
    assert calls[0].headers["x-agentogami-gateway"] == secret_a and calls[0].headers["x-agentogami-key"] == key_id
    assert calls[3].headers["x-agentogami-gateway"] == secret_b != secret_a and calls[3].headers["x-agentogami-key"] == other_id
    assert json.loads(calls[1].content)["messages"][0]["content"] == "hello there"
    assert all(r.status_code == 200 for r in (models, chat, run))
    assert "set-cookie" not in models.headers and "server" not in models.headers and models.headers["x-agentogami-run-id"] == "run-1"
    assert models.headers["x-accel-buffering"] == "no" and models.headers["x-ratelimit-limit"] == "120"


def test_the_agent_is_sent_only_the_listed_headers_and_never_a_cookie_a_forwarding_header_or_the_key(state_db, tmp_path):
    async def body(gw):
        token, key_id = await gw.key()
        planted = {"Cookie": "session=stolen", "X-Forwarded-For": "10.0.0.1", "X-Forwarded-Host": "evil.test",
                   "X-Forwarded-Proto": "https", "Forwarded": "for=1.2.3.4", "X-Real-IP": "1.2.3.4", "CF-Connecting-IP": "1.2.3.4",
                   "CF-Ray": "abc", "CF-IPCountry": "IR", "True-Client-IP": "1.2.3.4", "X-Agentogami-Key": "0" * 12,
                   "X-Agentogami-Gateway": "forged", "X-Agentogami-Anything": "1", "Proxy-Authorization": "Basic eA==",
                   "Origin": "https://evil.test", "Referer": "https://evil.test/x", "Host": "evil.test", "X-Amz-Date": "1",
                   "Idempotency-Key": "idem-1", "X-Agentogami-Session": "sess-1", "X-Agentogami-Voice": "on", "Accept": "application/json",
                   "User-Agent": "dev-script/1.0", "Accept-Encoding": "br"}
        response = await gw.chat(token, **planted)
        return token, key_id, response, gw.calls

    token, key_id, response, calls = scenario(state_db, tmp_path, body)
    [call] = calls
    sent = {name.lower(): value for name, value in call.headers.items()}
    assert set(sent) <= {"connection", "host", "content-type", "accept", "idempotency-key", "x-agentogami-session", "x-agentogami-voice", "user-agent",
                         "accept-encoding", "content-length", "x-agentogami-gateway", "x-agentogami-key"}, set(sent)
    assert sent["x-agentogami-key"] == key_id and sent["x-agentogami-gateway"] != "forged" and len(sent["x-agentogami-gateway"]) == 64
    assert sent["idempotency-key"] == "idem-1" and sent["x-agentogami-session"] == "sess-1" and sent["x-agentogami-voice"] == "on" and sent["user-agent"] == "dev-script/1.0"
    assert sent["accept-encoding"] == "identity" and sent["host"] == "aklive-aaaaaaaaaaaa-ui:8080"
    assert token not in repr(call.headers) and token not in str(call.url) and token.encode() not in call.content
    assert response.status_code == 200


def test_a_query_string_is_never_forwarded(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        await gw.http.get(gw.path() + "?debug=1&x=%2e%2e", headers={"Authorization": f"Bearer {token}"})
        return gw.calls

    [call] = scenario(state_db, tmp_path, body)
    assert str(call.url) == f"{UP_A}/v1/models"


@pytest.mark.parametrize("rest,method", [
    ("v1/../api/admin/people", "GET"), ("v1/models/", "GET"), ("v1/models/extra", "GET"), ("v1//models", "GET"),
    ("v1/chat/completions/", "POST"), ("v1/chat/completions/x", "POST"), ("v1/%2e%2e/api/approvals", "GET"),
    ("v1/runs/..%2f..%2fapi%2fadmin", "GET"), ("v1/runs/a/b", "GET"), ("v1/runs/", "GET"), ("v1/runs/%2e%2e", "GET"),
    ("v1/runs/a b", "GET"), ("v1/embeddings", "POST"), ("v1/feedback", "POST"), ("v1/api/runs/x", "GET"),
    ("v1/runs/x/events", "GET"), ("v1/runs/x/cancel", "POST"), ("v1", "GET"), ("mcp", "PUT"), ("mcp", "PATCH"), ("mcp", "OPTIONS"),
    ("mcp/", "POST"), ("mcp/x", "POST"), ("mcp/../v1/models", "POST"), ("api/admin/people", "GET"),
    ("v1/models", "POST"), ("v1/models", "DELETE"), ("v1/chat/completions", "GET"), ("v1/runs/x", "POST"), ("v1/models", "OPTIONS"),
    ("v1/runs/" + "a" * 129, "GET")])
def test_every_other_path_and_method_is_the_same_404_and_nothing_is_forwarded(state_db, tmp_path, rest, method):
    async def body(gw):
        token, _ = await gw.key()
        response = await gw.http.request(method, gw.path(rest=rest), headers={"Authorization": f"Bearer {token}"})
        nobody = await gw.http.request(method, gw.path(rest=rest))
        return response, nobody, gw.calls

    response, nobody, calls = scenario(state_db, tmp_path, body)
    assert calls == [], "nothing is forwarded"
    assert response.status_code == 404 and bytes_of(response) == bytes_of(nobody), "and the answer needs no key"
    assert response.json()["error"]["code"] == "not_found"


# ---- the limits -----------------------------------------------------------------------------------------------------------


def test_a_key_may_start_thirty_runs_a_minute_with_its_headers_and_another_key_is_not_touched(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        other, _ = await gw.key(WID_B)
        first = [await gw.chat(token) for _ in range(30)]
        refused = await gw.chat(token)
        models_still = await gw.models(token)
        neighbour = await gw.chat(other, WID_B)
        gw.clock.now += 61
        later = await gw.chat(token)
        return first, refused, models_still, neighbour, later, len(gw.calls)

    first, refused, models_still, neighbour, later, forwarded = scenario(state_db, tmp_path, body)
    assert {r.status_code for r in first} == {200} and first[0].headers["x-ratelimit-limit"] == "120"
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "rate_limit_exceeded"
    assert refused.headers["retry-after"] == refused.headers["x-ratelimit-reset"] and 1 <= int(refused.headers["retry-after"]) <= 61
    assert (refused.headers["x-ratelimit-limit"], refused.headers["x-ratelimit-remaining"]) == ("30", "0")
    assert models_still.status_code == 200, "the run limit is about runs: reading the model list is another count"
    assert neighbour.status_code == 200 and later.status_code == 200
    assert forwarded == 30 + 1 + 1 + 1, "the refused call never reached the agent"


def test_a_key_may_make_a_hundred_and_twenty_requests_a_minute(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        results = [await gw.models(token) for _ in range(121)]
        return results, len(gw.calls)

    results, forwarded = scenario(state_db, tmp_path, body)
    assert [r.status_code for r in results] == [200] * 120 + [429] and forwarded == 120
    assert (results[-1].headers["x-ratelimit-limit"], results[-1].headers["x-ratelimit-remaining"]) == ("120", "0")
    assert results[0].headers["x-ratelimit-remaining"] == "119"


def test_a_key_may_have_four_runs_in_flight_and_the_fifth_waits(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        release = asyncio.Event()

        async def slow(request):
            if request.url.path.endswith("/chat/completions"):      # a run takes long; the model list does not
                await release.wait()
            return httpx.Response(200, json={"ok": True})

        gw.handler = slow
        tasks = [asyncio.create_task(gw.chat(token)) for _ in range(4)]
        for _ in range(200):          # until all four are with the agent
            if sum(gw.gateway._inflight.values()) == 4:
                break
            await asyncio.sleep(0.05)
        fifth = await gw.chat(token)
        models = await gw.models(token)    # not a run: not counted against the four
        release.set()
        done = await asyncio.gather(*tasks)
        gw.handler = gw.ok
        after = await gw.chat(token)
        return fifth, models, done, after, gw.gateway._inflight

    fifth, models, done, after, inflight = scenario(state_db, tmp_path, body)
    assert fifth.status_code == 429 and fifth.json()["error"]["code"] == "too_many_concurrent_runs"
    assert (fifth.headers["retry-after"], fifth.headers["x-ratelimit-limit"], fifth.headers["x-ratelimit-remaining"]) == ("5", "4", "0")
    assert models.status_code == 200 and [r.status_code for r in done] == [200] * 4 and after.status_code == 200
    assert inflight == {}, "every slot is given back"


def test_a_run_that_fails_or_is_abandoned_gives_its_slot_back(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()

        def broken(request):
            raise httpx.ConnectError("refused")

        gw.handler = broken
        seen = [(await gw.chat(token)).status_code for _ in range(6)]
        return seen, gw.gateway._inflight

    seen, inflight = scenario(state_db, tmp_path, body)
    assert seen == [503] * 6 and inflight == {}, "six failures in a row never fill four slots"


def test_ten_failed_authentications_a_minute_per_address_turn_the_failures_into_429_but_never_refuse_a_valid_key(state_db, tmp_path):
    """Behind the tunnel callers can share one address: a stranger's bad keys must not lock the others out (review finding 1)."""
    async def body(gw):
        token, _ = await gw.key()
        bad = [(await gw.models(make_key()[0])).status_code for _ in range(11)]
        more_bad = [(await gw.models(make_key()[0])).status_code, (await gw.models("sk-short")).status_code,
                    (await gw.http.get(gw.path())).status_code]
        good_while_blocked = [(await gw.models(token)).status_code for _ in range(3)]
        still_blocked = (await gw.models(make_key()[0]))
        gw.clock.now += 61
        later_bad = (await gw.models(make_key()[0])).status_code
        return bad, more_bad, good_while_blocked, still_blocked, later_bad, len(gw.calls)

    bad, more_bad, good, still_blocked, later_bad, forwarded = scenario(state_db, tmp_path, body)
    assert bad == [401] * 10 + [429] and more_bad == [429] * 3, "past the limit every failure is the 429, whatever kind of failure"
    assert good == [200] * 3 and forwarded == 3, "a key that verifies is served while its address is blocked"
    assert still_blocked.status_code == 429 and still_blocked.headers["x-ratelimit-limit"] == "10" and still_blocked.headers["retry-after"].isdigit()
    assert later_bad == 401, "the window passes and failures are the 401 again"


def test_behind_the_trusted_proxy_each_real_address_has_its_own_failed_authentication_count(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        for _ in range(11):
            await gw.http.get(gw.path(), headers={"Authorization": "Bearer nope", "X-Forwarded-For": "198.51.100.1"})
        blocked_bad = await gw.http.get(gw.path(), headers={"Authorization": f"Bearer {make_key()[0]}", "X-Forwarded-For": "198.51.100.1"})
        other_bad = await gw.http.get(gw.path(), headers={"Authorization": f"Bearer {make_key()[0]}", "X-Forwarded-For": "198.51.100.2"})
        good_a = await gw.http.get(gw.path(), headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": "198.51.100.1"})
        good_b = await gw.http.get(gw.path(), headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": "198.51.100.2"})
        return blocked_bad.status_code, other_bad.status_code, good_a.status_code, good_b.status_code

    assert scenario(state_db, tmp_path, body, trusted_proxy=True) == (429, 401, 200, 200)


# ---- the transport --------------------------------------------------------------------------------------------------------


def test_the_answer_is_streamed_as_it_comes_not_after_it_ends(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        second_chunk_may_go = asyncio.Event()

        async def sse():
            yield b"data: first\n\n"
            await second_chunk_may_go.wait()      # the agent sends the rest only after the caller has the first chunk
            yield b"data: second\n\n"

        gw.handler = lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(sse()))
        received, sent, finished, asked = [], [], asyncio.Event(), []

        async def receive():
            if not asked:
                asked.append(1)
                return {"type": "http.request", "body": json.dumps({"messages": []}).encode(), "more_body": False}
            await finished.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                finished.set()
            if message["type"] == "http.response.body" and message.get("body") and not received:
                received.append(message["body"])
                second_chunk_may_go.set()

        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
                 "path": gw.path(rest="v1/chat/completions"), "raw_path": b"", "query_string": b"", "scheme": "http",
                 "headers": [(b"authorization", f"Bearer {token}".encode()), (b"content-type", b"application/json")],
                 "client": ("203.0.113.5", 1), "server": ("platform.test", 80)}
        await asyncio.wait_for(gw.app(scope, receive, send), 10)
        return sent, gw.gateway._inflight

    sent, inflight = scenario(state_db, tmp_path, body)
    chunks = [m["body"] for m in sent if m["type"] == "http.response.body" and m.get("body")]
    assert chunks == [b"data: first\n\n", b"data: second\n\n"] and sent[0]["status"] == 200 and inflight == {}
    headers = {k.decode(): v.decode() for k, v in sent[0]["headers"]}
    assert headers["content-type"] == "text/event-stream" and headers["x-accel-buffering"] == "no"
    assert "no-cache" in headers["cache-control"]


class _Stream(httpx.AsyncByteStream):
    def __init__(self, generator) -> None:
        self.generator = generator

    async def __aiter__(self):
        async for chunk in self.generator:
            yield chunk


def test_the_upstream_is_dialled_with_no_proxy_no_redirect_and_the_stated_timeouts(state_db, tmp_path):
    async def body(gw):
        client = gw.gateway.client()
        return client.timeout, client.follow_redirects, client._mounts, client.trust_env

    timeout, follow, mounts, trust_env = scenario(state_db, tmp_path, body)
    assert (timeout.connect, timeout.read, timeout.write) == (5.0, 150.0, 30.0)
    assert follow is False and mounts == {} and trust_env is False


@pytest.mark.parametrize("answer,status,code", [
    (httpx.ConnectError("no route"), 503, "agent_unavailable"), (httpx.ConnectTimeout("slow"), 503, "agent_unavailable"),
    (httpx.ReadTimeout("silent"), 504, "timeout"), (httpx.Response(401, json={"detail": "unauthorized"}), 503, "agent_unavailable"),
    (httpx.Response(407), 503, "agent_unavailable"),
    (httpx.Response(302, headers={"Location": "http://evil.example/"}), 503, "agent_unavailable"),
    (httpx.Response(500, json={"error": {"message": "boom"}}), 500, None), (httpx.Response(404, json={"error": {"message": "n"}}), 404, None)])
def test_what_the_agent_does_wrong_is_the_callers_503_or_504_never_its_own_text(state_db, tmp_path, answer, status, code):
    async def body(gw):
        token, _ = await gw.key()

        def reply(request):
            if isinstance(answer, Exception):
                raise answer
            return answer

        gw.handler = reply
        response = await gw.models(token)
        return response, gw.calls

    response, calls = scenario(state_db, tmp_path, body)
    assert response.status_code == status and len(calls) == 1, "a redirect is not followed"
    if code is not None:
        assert response.json()["error"]["code"] == code and "evil" not in response.text and "unauthorized" not in response.text


# ---- the counts and the logs ----------------------------------------------------------------------------------------------


def test_counts_are_flushed_by_policys_writer_and_a_failed_write_keeps_them(state_db, tmp_path):
    async def body(gw):
        token, key_id = await gw.key()
        other, other_id = await gw.key(WID_B)
        for _ in range(3):
            await gw.models(token)
        await gw.models(other, WID_B)
        for _ in range(30):
            await gw.chat(token)
        for _ in range(3):
            await gw.models(token)       # served, then the run limit: models are a different count: 120 requests not reached
        before = await gw.rows("SELECT * FROM developer_key_days WHERE client_id = {c}")
        await gw.gateway.flush()
        first = await gw.rows("SELECT key_id, day, requests, rate_limited FROM developer_key_days WHERE client_id = {c} ORDER BY key_id")
        refused = await gw.chat(token)
        real_units = gw.kernel.host.units
        gw.kernel.host.units = lambda scope: (_ for _ in ()).throw(RuntimeError("database away"))
        await gw.gateway.flush()                 # fails: the counts stay in memory
        gw.kernel.host.units = real_units
        await gw.gateway.flush()
        last = await gw.rows("SELECT key_id, requests, rate_limited FROM developer_key_days WHERE client_id = {c} ORDER BY key_id")
        keys = await gw.rows("SELECT key_id, requests_total, last_used_at FROM developer_keys WHERE client_id = {c} ORDER BY key_id")
        async with gw.kernel.host.units(Scope.system(gw.client)) as uow:
            listed = await list_keys(uow, gw.client, WID_A, since=NOW.date())
        return key_id, other_id, before, first, refused, last, keys, listed

    key_id, other_id, before, first, refused, last, keys, listed = scenario(state_db, tmp_path, body)
    assert before == [], "nothing is written per request"
    by_key = {row["key_id"]: row for row in first}
    assert (by_key[key_id]["requests"], by_key[key_id]["rate_limited"]) == (36, 0) and by_key[other_id]["requests"] == 1
    assert refused.status_code == 429
    now = {row["key_id"]: (row["requests"], row["rate_limited"]) for row in last}
    assert now[key_id] == (36, 1) and now[other_id] == (1, 0), "the refused call was kept through the failed write and counted once"
    totals = {row["key_id"]: row for row in keys}
    assert totals[key_id]["requests_total"] == 36 and totals[key_id]["last_used_at"] is not None
    assert [(k.requests_30d, k.rate_limited_30d) for k in listed if k.key_id == key_id] == [(36, 1)]


def test_the_flusher_runs_by_itself_and_close_writes_the_last_counts(state_db, tmp_path):
    async def body(gw):
        token, key_id = await gw.key()
        await gw.models(token)
        await asyncio.sleep(0.5)          # flush_s is 0.1 here
        automatic = await gw.rows("SELECT requests FROM developer_key_days WHERE client_id = {c}")
        gw.gateway.flush_s = 3600
        await asyncio.sleep(0.2)
        await gw.models(token)
        await gw.gateway.close()
        closed = await gw.rows("SELECT requests FROM developer_key_days WHERE client_id = {c}")
        return automatic, closed

    automatic, closed = scenario(state_db, tmp_path, body, flush_s=0.1)
    assert automatic == [{"requests": 1}] and closed == [{"requests": 2}]


def test_no_key_is_in_a_log_line_or_a_response_whatever_happens(state_db, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    async def body(gw):
        token, key_id = await gw.key()
        revoked, revoked_id = await gw.key(name="gone")
        await gw.revoke(revoked_id)
        outputs = [await gw.models(token), await gw.models(revoked), await gw.chat(token),
                   await gw.http.get(gw.path() + f"?api_key={token}"), await gw.http.get(gw.path(rest=f"v1/runs/{token}"),
                                                                                           headers={"Authorization": f"Bearer {token}"}),
                   await gw.models(token[:-1] + "0")]
        gw.handler = lambda request: (_ for _ in ()).throw(httpx.ConnectError(f"cannot reach {request.url}"))
        outputs.append(await gw.models(token))
        # the blocked branch (review finding 4): eleven bad keys, then more failures that name a key-looking value in the path, the
        # query and the header
        for _ in range(11):
            outputs.append(await gw.models(make_key()[0]))
        outputs.append(await gw.http.get(gw.path(rest=f"v1/runs/{token}"), headers={"Authorization": f"Bearer {make_key()[0]}"}))
        outputs.append(await gw.http.get(gw.path() + f"?api_key={token}"))
        return token, revoked, outputs

    token, revoked, outputs = scenario(state_db, tmp_path, body)
    blocked_lines = [record for record in caplog.records if "too many failed" in record.getMessage()]
    assert blocked_lines and all(record.getMessage() == "agent gateway refused (too many failed authentications)" and not record.args
                                 for record in blocked_lines), "the blocked branch logs one fixed line: no path, no key"
    # (the test's own client logs what it sends, key and all: that is the caller's side, not the platform's)
    ours = "\n".join(record.getMessage() for record in caplog.records if "platform.test" not in record.getMessage())
    shown = ours + "".join(r.text + str(dict(r.headers)) for r in outputs)
    assert token not in shown and revoked not in shown and "alk_" not in shown
    assert any("aklive" in record.getMessage() for record in caplog.records), "the upstream's own address is what the gateway's client logs"


def test_the_proxy_mounts_only_where_this_server_serves_agents_and_has_its_settings(state_db, tmp_path):
    from types import SimpleNamespace

    app = FastAPI()
    served = SimpleNamespace(configured=True)
    assert mount_gateway(app, None, SimpleNamespace(configured=False), CONFIG) is None
    assert mount_gateway(app, None, served, None) is None
    assert [getattr(route, "path", "") for route in iter_route_contexts(app.routes) if str(getattr(route, "path", "")).startswith("/agents")] == []
    kernel = SimpleNamespace(host=SimpleNamespace(settings=SimpleNamespace(client_id="c1")))
    gateway = mount_gateway(app, kernel, served, CONFIG)
    assert gateway is not None and app.state.agent_gateway is gateway
    assert "/agents/{slug}/v1/models" in {getattr(route, "path", "") for route in iter_route_contexts(app.routes)}


def test_a_burst_of_runs_cannot_all_pass_the_in_flight_check_together(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        release = asyncio.Event()

        async def slow(request):
            if request.url.path.endswith("/chat/completions"):
                await release.wait()
            return httpx.Response(200, json={"ok": True})

        gw.handler = slow
        tasks = [asyncio.create_task(gw.chat(token)) for _ in range(10)]
        for _ in range(400):                      # until the six that are told to wait have been answered
            if sum(task.done() for task in tasks) >= 6:
                break
            await asyncio.sleep(0.05)
        refused = [task.result().status_code for task in tasks if task.done()]
        in_flight = len(gw.calls)
        release.set()
        done = await asyncio.gather(*tasks)
        return refused, in_flight, sorted(r.status_code for r in done), gw.gateway._inflight

    refused, in_flight, final, inflight = scenario(state_db, tmp_path, body)
    assert refused == [429] * 6 and in_flight == 4, "ten at once: four go through, six are told to wait"
    assert final == [200] * 4 + [429] * 6 and inflight == {}


def test_a_retired_workspaces_keys_get_the_one_401_its_slug_is_never_reused_and_no_new_key_is_made(state_db, tmp_path):
    """Root decision on the handoff's open question 2: retiring or deleting the workspace revokes its keys and retires its address."""
    from agentogami.kernel.policy.developer_keys import address_of, retire_workspace

    async def body(gw):
        token, key_id = await gw.key()
        other, _ = await gw.key(WID_B)
        before = await gw.models(token)
        nobody = await gw.http.get(gw.path())
        async with gw.kernel.host.units(Scope.system(gw.client)) as uow:
            done = await retire_workspace(uow, client_id=gw.client, workspace_id=WID_A, by="u1", now=NOW)
        after = await gw.models(token)
        neighbour = await gw.models(other, WID_B)
        async with gw.kernel.host.units(Scope.system(gw.client)) as uow:
            again = await retire_workspace(uow, client_id=gw.client, workspace_id=WID_A, by="u2", now=NOW.replace(hour=15))
            address = await address_of(uow, gw.client, WID_A)
        rows = await gw.rows("SELECT key_id, revoked_by FROM developer_keys WHERE client_id = {c} AND workspace_id = '" + WID_A + "'")
        async with gw.kernel.host.units(Scope.system(gw.client)) as uow:
            minted = iter([address.slug, address.slug, "fresh-aaaaab"])
            fresh = await ensure_address(uow, client_id=gw.client, workspace_id="ws_" + "c" * 12,
                                         make_slug=lambda: next(minted))
        refused = None
        try:
            async with gw.kernel.host.units(Scope.system(gw.client)) as uow:
                await create_key(uow, client_id=gw.client, workspace_id=WID_A, key_id="f" * 12, name="late", hint="abcd",
                                 secret_sha256="e" * 64, created_by="u1", now=NOW, max_live=50)
        except LookupError as error:
            refused = error
        return before, nobody, done, after, neighbour, again, address, rows, fresh, refused, len(gw.calls), key_id

    before, nobody, done, after, neighbour, again, address, rows, fresh, refused, forwarded, key_id = scenario(state_db, tmp_path, body)
    assert before.status_code == 200 and neighbour.status_code == 200
    assert done == {"addresses": 1, "keys": 1} and again == {"addresses": 0, "keys": 0}, "idempotent"
    assert after.status_code == 401 and bytes_of(after)[:2] == bytes_of(nobody)[:2], "the identical 401"
    assert address.retired_at == NOW and rows == [{"key_id": key_id, "revoked_by": "u1"}], "the first retirement's time and person stay"
    assert fresh.slug == "fresh-aaaaab", "a retired slug is never given to another workspace"
    assert refused is not None, "a retired address takes no new key"
    assert forwarded == 2, "the retired workspace's key never reached an agent after the retirement"


def test_a_call_refused_for_the_four_at_once_rule_burns_none_of_the_runs_of_the_minute(state_db, tmp_path):
    """Review finding 3: the in-flight check comes before the run counter."""
    async def body(gw):
        token, key_id = await gw.key()
        gw.gateway._inflight[key_id] = 4                      # four runs are with the agent
        refused = [await gw.chat(token) for _ in range(40)]   # a client that retries
        left = gw.gateway._runs.remaining(key_id)
        gw.gateway._inflight.pop(key_id)
        served = [(await gw.chat(token)).status_code for _ in range(30)]
        over = await gw.chat(token)
        return refused, left, served, over

    refused, left, served, over = scenario(state_db, tmp_path, body)
    assert {r.json()["error"]["code"] for r in refused} == {"too_many_concurrent_runs"}
    assert left == 30, "forty refusals used none of the thirty runs"
    assert served == [200] * 30 and over.status_code == 429 and over.json()["error"]["code"] == "rate_limit_exceeded"


def test_last_used_moves_only_when_a_request_is_served(state_db, tmp_path):
    """Review finding 9: a refusal is not a use."""
    from datetime import timedelta

    async def body(gw):
        token, key_id = await gw.key()
        quiet, quiet_id = await gw.key(name="never served")
        for _ in range(REQUESTS_PER_MINUTE):                  # the quiet key's minute is used up before it is ever served
            gw.gateway._requests.allow(quiet_id)
        await gw.models(token)
        await gw.gateway.flush()
        gw.kernel.clock = lambda: NOW + timedelta(hours=2)
        for _ in range(30):
            await gw.chat(token)
        served_later = await gw.rows("SELECT last_used_at FROM developer_keys WHERE client_id = {c} AND key_id = '%s'" % key_id)
        await gw.gateway.flush()
        refused = await gw.chat(token)
        refused_quiet = await gw.models(quiet)
        gw.kernel.clock = lambda: NOW + timedelta(hours=5)
        await gw.gateway.flush()
        rows = {r["key_id"]: r for r in await gw.rows("SELECT key_id, last_used_at, requests_total FROM developer_keys WHERE client_id = {c}")}
        days = await gw.rows("SELECT key_id, requests, rate_limited FROM developer_key_days WHERE client_id = {c} ORDER BY key_id, day")
        return key_id, quiet_id, rows, refused, refused_quiet, served_later, days

    key_id, quiet_id, rows, refused, refused_quiet, served_later, days = scenario(state_db, tmp_path, body)
    assert refused.status_code == 429 and refused_quiet.status_code == 429
    assert rows[key_id]["last_used_at"] == NOW + timedelta(hours=2), "the last SERVED request, not the refusal at hour five"
    assert rows[quiet_id]["last_used_at"] is None and rows[quiet_id]["requests_total"] == 0, "a key that was only ever refused was never used"
    assert any(r["key_id"] == quiet_id and r["rate_limited"] == 1 for r in days), "(the refusal is still counted)"


def test_an_agent_started_with_another_gateway_secret_than_the_platforms_is_unavailable_and_nothing_is_forwarded(state_db, tmp_path):
    """Review finding 6: after a rotation the agent's recorded digest differs; the agent would refuse the assertion."""
    async def body(gw):
        token, _ = await gw.key()
        live = await gw.models(token)
        other = GatewayConfig(secret=b"a-rotated-platform-secret-0123456789abcdef0123", public_url=PUBLIC)
        write_state(gw.spool, serve_state(WID_A, upstream=UP_A, gateway_sha256=other.gateway_sha256(WID_A)))
        rotated = await gw.models(token)
        write_state(gw.spool, serve_state(WID_A, upstream=UP_A, gateway_sha256=None))
        unknown = await gw.models(token)
        return live, rotated, unknown, len(gw.calls)

    live, rotated, unknown, forwarded = scenario(state_db, tmp_path, body)
    assert live.status_code == 200
    for refused in (rotated, unknown):
        assert refused.status_code == 503 and refused.json()["error"]["code"] == "agent_unavailable" and refused.headers["retry-after"] == "30"
    assert forwarded == 1


# ---- MCP (phase 2): POST /agents/<slug>/mcp -------------------------------------------------------------------------------


MCP_BODY = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ask", "arguments": {"message": "hi"}}}
MCP_LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
CHALLENGE = 'Bearer realm="agentogami", error="invalid_token"'
NO_TOKEN_CHALLENGE = 'Bearer realm="agentogami"'


async def mcp(gw, token: str | None, body=MCP_BODY, wid=WID_A, raw: bytes | None = None, **headers) -> httpx.Response:
    sent = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", **headers}
    if token is not None:
        sent["Authorization"] = f"Bearer {token}"
    if raw is not None:
        return await gw.http.post(gw.path(wid, "mcp"), headers=sent, content=raw)
    return await gw.http.post(gw.path(wid, "mcp"), headers=sent, json=body)


def serving_mcp(gw, wid=WID_A, up=UP_A, **more) -> None:
    write_state(gw.spool, serve_state(wid, upstream=up, mcp=True, **more))


def test_mcp_is_forwarded_as_a_post_with_the_protocol_header_and_the_gateway_headers_only(state_db, tmp_path):
    async def body(gw):
        token, key_id = await gw.key()
        serving_mcp(gw)

        def stream(request):
            return httpx.Response(200, content=b'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{}}\n\n',
                                  headers={"Content-Type": "text/event-stream", "Mcp-Session-Id": "should-not-pass", "Set-Cookie": "a=1"})

        gw.handler = stream
        response = await mcp(gw, token, Cookie="session=owner", **{"Mcp-Protocol-Version": "2025-11-25", "Mcp-Session-Id": "abc",
                                                                  "X-Forwarded-For": "1.2.3.4", "User-Agent": "claude-code/9", "Origin": "https://app.example.test"})
        return response, gw.calls, key_id, token

    response, [call], key_id, token = scenario(state_db, tmp_path, body)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no" and "no-transform" in response.headers["cache-control"]
    assert "mcp-session-id" not in response.headers and "set-cookie" not in response.headers
    assert (call.method, str(call.url)) == ("POST", f"{UP_A}/mcp") and json.loads(call.content) == MCP_BODY
    sent = {k.lower(): v for k, v in call.headers.items()}
    assert sent["mcp-protocol-version"] == "2025-11-25" and sent["accept"] == "application/json, text/event-stream"
    assert sent["x-agentogami-key"] == key_id and sent["x-agentogami-gateway"] == CONFIG.gateway_secret(WID_A)
    for dropped in ("cookie", "authorization", "x-forwarded-for", "origin", "mcp-session-id"):
        assert dropped not in sent, dropped
    assert token not in repr(call.headers) and token.encode() not in call.content


def test_the_protocol_header_is_passed_to_mcp_and_to_nothing_else(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)
        await gw.models(token, **{"Mcp-Protocol-Version": "2025-11-25"})
        return gw.calls

    [call] = scenario(state_db, tmp_path, body)
    assert "mcp-protocol-version" not in {k.lower() for k in call.headers}


@pytest.mark.parametrize("origin", ["https://evil.example.net", "null", "http://app.example.test.evil.net", "https://app.example.test@evil.net",
                                    "file://", "javascript:alert(1)", "http://platform.test.evil.net", "https://app.example.test/path"])
def test_a_foreign_origin_is_403_before_the_key_is_read_and_nothing_is_forwarded(state_db, tmp_path, origin):
    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)
        opened = gw.units.opened
        good = await mcp(gw, token, Origin=origin)
        bad = await mcp(gw, make_key()[0], Origin=origin)
        none = await mcp(gw, None, Origin=origin)
        return good, bad, none, gw.calls, gw.units.opened - opened

    good, bad, none, calls, reads = scenario(state_db, tmp_path, body)
    assert calls == [] and reads == 0, "no key was looked up and nothing reached the agent"
    assert bytes_of(good) == bytes_of(bad) == bytes_of(none)
    assert good.status_code == 403 and good.json()["error"]["code"] == "forbidden_origin"
    assert "www-authenticate" not in good.headers


def test_the_platforms_own_origin_and_the_same_host_and_no_origin_are_served(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)
        return [(await mcp(gw, token, Origin=origin)).status_code
                for origin in ("https://app.example.test", "http://platform.test", "https://platform.test:8443")] + [(await mcp(gw, token)).status_code]

    assert scenario(state_db, tmp_path, body) == [200, 200, 200, 200]


def test_every_wrong_key_on_mcp_is_the_same_401_with_the_challenge_and_no_database_read_for_a_malformed_one(state_db, tmp_path):
    async def body(gw):
        good, _ = await gw.key(WID_A)
        revoked, revoked_id = await gw.key(WID_A, "gone")
        await gw.revoke(revoked_id)
        foreign, _ = await gw.key(WID_B)
        serving_mcp(gw)
        serving_mcp(gw, WID_B, UP_B)
        typo = good[:-1] + ("0" if good[-1] != "0" else "1")
        opened = gw.units.opened
        cases = {}
        for name, ask in {
            "no header": lambda: mcp(gw, None), "unknown": lambda: mcp(gw, make_key()[0]), "revoked": lambda: mcp(gw, revoked),
            "foreign agent": lambda: mcp(gw, foreign), "unknown slug": lambda: gw.http.post(
                "/agents/nothing-here-abc234/mcp", headers={"Authorization": f"Bearer {good}", "Content-Type": "application/json"}, json=MCP_BODY),
            "bad checksum": lambda: mcp(gw, typo), "not a key": lambda: mcp(gw, "sk-" + "a" * 40),
            "key in query": lambda: gw.http.post(gw.path(rest="mcp") + f"?api_key={good}", headers={"Authorization": f"Bearer {good}"}, json=MCP_BODY),
            "cookie only": lambda: mcp(gw, None, Cookie="session=abc"),
        }.items():
            gw.clock.now += 61
            cases[name] = await ask()
        return cases, gw.calls, gw.units.opened - opened

    cases, calls, reads = scenario(state_db, tmp_path, body)
    no_token = {"no header", "cookie only"}     # no bearer token came: the realm alone (RFC 6750); every other case sent one that does not hold
    bodies = {name: (response.status_code, response.content) for name, response in cases.items()}
    assert set(bodies.values()) == {bodies["no header"]}, "the body never says which"
    for name, response in cases.items():
        assert response.headers["www-authenticate"] == (NO_TOKEN_CHALLENGE if name in no_token else CHALLENGE), name
        assert response.headers["cache-control"] == "no-store", name
    status, content = bodies["no header"]
    assert status == 401 and json.loads(content)["error"]["code"] == "invalid_api_key"
    assert calls == [] and reads == 4, "only unknown, revoked, foreign and unknown-slug keys were looked up"


def test_mcp_revocation_is_immediate_the_very_next_request(state_db, tmp_path):
    async def body(gw):
        token, key_id = await gw.key()
        serving_mcp(gw)
        before = await mcp(gw, token, MCP_LIST)
        await gw.revoke(key_id)
        return before, await mcp(gw, token, MCP_LIST), len(gw.calls)

    before, after, forwarded = scenario(state_db, tmp_path, body)
    assert (before.status_code, after.status_code, forwarded) == (200, 401, 1)
    assert after.headers["www-authenticate"] == CHALLENGE


def test_get_and_delete_on_mcp_are_405_and_forward_nothing_and_need_no_key(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)
        out = {}
        for method in ("GET", "DELETE"):
            out[method] = await gw.http.request(method, gw.path(rest="mcp"), headers={"Authorization": f"Bearer {token}"})
            out[method + " bare"] = await gw.http.request(method, gw.path(rest="mcp"))
        return out, gw.calls, gw.units.opened

    out, calls, _ = scenario(state_db, tmp_path, body)
    assert calls == []
    for method in ("GET", "DELETE"):
        assert out[method].status_code == 405 and out[method].headers["allow"] == "POST"
        assert bytes_of(out[method]) == bytes_of(out[method + " bare"])


def test_an_agent_served_without_mcp_is_404_on_mcp_and_a_stopped_or_internal_one_is_what_v1_says(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        out = {"no mcp": await mcp(gw, token)}                         # the state `serve_state` writes by default: served before phase 2
        write_state(gw.spool, serve_state(WID_A, upstream=UP_A, mcp=True, kind="stop", status="stopped", serving=False))
        out["stopped"] = await mcp(gw, token)
        write_state(gw.spool, serve_state(WID_A, upstream=UP_A, mcp=True, audience="internal"))
        out["internal"] = await mcp(gw, token)
        serving_mcp(gw, gateway_sha256=None)
        out["old secret"] = await mcp(gw, token)
        return out, gw.calls

    out, calls = scenario(state_db, tmp_path, body)
    assert calls == []
    assert out["no mcp"].status_code == 404 and out["no mcp"].json()["error"]["code"] == "not_found"
    assert out["stopped"].status_code == 503 and out["stopped"].headers["retry-after"] == "30"
    assert out["internal"].status_code == 403 and out["internal"].json()["error"]["code"] == "internal_agent"
    assert out["old secret"].status_code == 503


def test_only_a_tools_call_of_ask_is_a_run_thirty_a_minute_and_four_in_flight(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)
        lists = [await mcp(gw, token, MCP_LIST) for _ in range(40)]
        get_runs = [await mcp(gw, token, {**MCP_BODY, "params": {"name": "get_run", "arguments": {"run_id": "x"}}}) for _ in range(30)]
        asks = [await mcp(gw, token) for _ in range(30)]
        refused = await mcp(gw, token)
        listing_still = await mcp(gw, token, MCP_LIST)
        return lists, get_runs, asks, refused, listing_still

    lists, get_runs, asks, refused, listing_still = scenario(state_db, tmp_path, body)
    assert {r.status_code for r in lists + get_runs} == {200}, "initialize, tools/list and get_run are plain requests"
    assert {r.status_code for r in asks} == {200}
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "rate_limit_exceeded"
    assert (refused.headers["x-ratelimit-limit"], refused.headers["x-ratelimit-remaining"]) == ("30", "0")
    assert listing_still.status_code == 200, "the run limit is about runs: a list is only the 120-a-minute count (102 so far)"


def test_a_batch_that_holds_an_ask_is_a_run_and_a_body_that_is_not_json_is_a_plain_request(state_db, tmp_path):
    from agentogami.hosts.agent_gateway import starts_a_run

    ask = MCP_BODY
    assert starts_a_run(json.dumps([MCP_LIST, ask]).encode()) and starts_a_run(json.dumps(ask).encode())
    for other in (b"", b"{", b"null", b"[]", b"[1,2]", json.dumps(MCP_LIST).encode(), json.dumps({**ask, "params": {"name": "get_run"}}).encode(),
                  json.dumps({**ask, "params": "ask"}).encode(), json.dumps({**ask, "method": "tools/list"}).encode(),
                  json.dumps({**ask, "params": {"name": "ASK"}}).encode(), json.dumps({"method": "tools/call", "params": {"name": ["ask"]}}).encode()):
        assert not starts_a_run(other), other

    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)
        release = asyncio.Event()

        async def slow(request):
            if b"tools/call" in request.content:
                await release.wait()
            return httpx.Response(200, json={"ok": True})

        gw.handler = slow
        tasks = [asyncio.create_task(mcp(gw, token, [MCP_LIST, ask])) for _ in range(4)]      # a batch with an ask: four runs in flight
        for _ in range(200):
            if sum(gw.gateway._inflight.values()) == 4:
                break
            await asyncio.sleep(0.05)
        fifth = await mcp(gw, token)
        listing = await mcp(gw, token, MCP_LIST)
        junk = await mcp(gw, token, raw=b"{not json")
        release.set()
        done = await asyncio.gather(*tasks)
        return fifth, listing, junk, done, gw.gateway._inflight

    fifth, listing, junk, done, inflight = scenario(state_db, tmp_path, body)
    assert fifth.status_code == 429 and fifth.json()["error"]["code"] == "too_many_concurrent_runs"
    assert listing.status_code == 200 and junk.status_code == 200, "neither is a run: both go to the agent, which refuses the junk"
    assert [r.status_code for r in done] == [200] * 4 and inflight == {}


def test_a_failed_ask_or_an_abandoned_one_gives_its_slot_back(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)

        def broken(request):
            raise httpx.ConnectError("refused")

        gw.handler = broken
        return [(await mcp(gw, token)).status_code for _ in range(6)], gw.gateway._inflight

    seen, inflight = scenario(state_db, tmp_path, body)
    assert seen == [503] * 6 and inflight == {}


def test_no_key_is_in_a_log_line_when_mcp_refuses(state_db, tmp_path, caplog):
    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)
        with caplog.at_level(logging.DEBUG):
            await mcp(gw, token, Origin="https://evil.example.net")
            await mcp(gw, make_key()[0])
            await mcp(gw, token)
        return token

    token = scenario(state_db, tmp_path, body)
    assert token not in caplog.text and "evil.example.net" not in caplog.text


# ---- review fixes: long polls, the agent's own cap, deep JSON ----------------------------------------------------------------------


def get_run_body(wait, run_id="run_1") -> dict:
    return {**MCP_BODY, "params": {"name": "get_run", "arguments": {"run_id": run_id, **({} if wait is None else {"wait_s": wait})}}}


async def hold(gw, handler_calls: list):
    """An agent that holds every `tools/call` open until released; returns the event."""
    release = asyncio.Event()

    async def slow(request):
        handler_calls.append(request)
        message = json.loads(request.content)
        params = message.get("params") or {}
        if params.get("name") == "ask" or (params.get("arguments") or {}).get("wait_s") == 60:     # the calls that wait
            await release.wait()
        return httpx.Response(200, json={"ok": True})

    gw.handler = slow
    return release


async def until_held(gw, count: int) -> None:
    for _ in range(200):
        if sum(gw.gateway._inflight.values()) == count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the held calls never reached the agent")


def test_a_get_run_that_waits_holds_a_slot_like_an_ask_and_the_fifth_is_429_but_costs_no_run(state_db, tmp_path):
    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)
        calls: list = []
        release = await hold(gw, calls)
        tasks = [asyncio.create_task(mcp(gw, token, get_run_body(60))) for _ in range(4)]
        await until_held(gw, 4)
        fifth_wait = await mcp(gw, token, get_run_body(60))
        fifth_ask = await mcp(gw, token)
        instant = await mcp(gw, token, get_run_body(0))           # no wait: a plain request
        absent = await mcp(gw, token, get_run_body(None))
        listing = await mcp(gw, token, MCP_LIST)
        release.set()
        done = await asyncio.gather(*tasks)
        gw.handler = gw.ok
        many = [(await mcp(gw, token, get_run_body(60))).status_code for _ in range(40)]     # 40 waits: none of them is a run
        return fifth_wait, fifth_ask, instant, absent, listing, done, many, gw.gateway._inflight

    fifth_wait, fifth_ask, instant, absent, listing, done, many, inflight = scenario(state_db, tmp_path, body)
    for refused in (fifth_wait, fifth_ask):
        assert refused.status_code == 429 and refused.json()["error"]["code"] == "too_many_concurrent_runs"
        assert (refused.headers["x-ratelimit-limit"], refused.headers["retry-after"]) == ("4", "5")
    assert instant.status_code == absent.status_code == listing.status_code == 200, "wait_s 0 or none, and a list, hold nothing"
    assert [r.status_code for r in done] == [200] * 4 and many == [200] * 40, "a wait costs no run of the thirty a minute"
    assert inflight == {}


@pytest.mark.parametrize("arguments,long", [({"wait_s": 1}, True), ({"wait_s": 60}, True), ({"wait_s": 0}, False), ({}, False),
                                            ({"wait_s": None}, False), ({"wait_s": "9"}, True), ({"wait_s": 1.5}, True)])
def test_which_get_run_calls_hold_a_connection(arguments, long):
    from agentogami.hosts.agent_gateway import mcp_calls
    body = json.dumps({**MCP_BODY, "params": {"name": "get_run", "arguments": {"run_id": "x", **arguments}}}).encode()
    assert mcp_calls(body) == (False, long)
    assert mcp_calls(json.dumps([MCP_LIST, MCP_BODY]).encode()) == (True, True)
    assert mcp_calls(b"{nope") == (False, False) and mcp_calls(b"[]") == (False, False)


def test_one_saturated_agent_is_answered_busy_by_us_and_another_agent_is_still_served(state_db, tmp_path, monkeypatch):
    import agentogami.hosts.agent_gateway as module
    monkeypatch.setattr(module, "UPSTREAM_CONCURRENT", 6)

    async def body(gw):
        token_a1, _ = await gw.key(WID_A, "one")
        token_a2, _ = await gw.key(WID_A, "two")
        token_b, _ = await gw.key(WID_B)
        serving_mcp(gw)
        serving_mcp(gw, WID_B, UP_B)
        calls: list = []
        release = await hold(gw, calls)
        held = [asyncio.create_task(mcp(gw, token_a1, get_run_body(60))) for _ in range(4)]
        held += [asyncio.create_task(mcp(gw, token_a2, get_run_body(60))) for _ in range(2)]
        await until_held(gw, 6)
        remaining_before = gw.gateway._requests.remaining(next(iter(gw.gateway._inflight)))
        busy_long = await mcp(gw, token_a2, get_run_body(60))
        busy_short = await mcp(gw, token_a2, MCP_LIST)
        busy_v1 = await gw.models(token_a2)
        other = await mcp(gw, token_b, MCP_LIST, wid=WID_B)
        other_ask = await mcp(gw, token_b, get_run_body(0), wid=WID_B)
        remaining_after = gw.gateway._requests.remaining(next(iter(gw.gateway._inflight)))
        clients = (gw.gateway.client(UP_A), gw.gateway.client(UP_B))
        assert set(gw.gateway._clients) == {UP_A, UP_B}, "each agent's calls went through the pool of its own"
        release.set()
        await asyncio.gather(*held)
        gw.handler = gw.ok
        after = await mcp(gw, token_a2, MCP_LIST)
        return busy_long, busy_short, busy_v1, other, other_ask, after, remaining_before, remaining_after, clients, gw.gateway._busy

    busy_long, busy_short, busy_v1, other, other_ask, after, before, after_count, clients, busy = scenario(state_db, tmp_path, body)
    for refused in (busy_long, busy_short, busy_v1):
        assert refused.status_code == 429 and refused.json()["error"]["code"] == "agent_busy" and refused.headers["retry-after"] == "5"
    assert other.status_code == 200 and other_ask.status_code == 200, "another agent is served while the first is saturated"
    assert after.status_code == 200, "and the first one again when its calls end"
    assert before == after_count, "an agent_busy refusal costs the key nothing"
    assert clients[0] is not clients[1], "a pool per agent: one agent's open sockets are not another's"
    assert busy == {}


def test_an_agents_pool_is_smaller_than_nothing_it_can_exhaust_and_larger_than_its_cap():
    import agentogami.hosts.agent_gateway as module
    assert module.UPSTREAM_CONCURRENT < module.UPSTREAM_CONNECTIONS, "the cap answers before the pool can run dry (a pool wait is a 503)"


def test_a_body_nested_too_deeply_to_read_is_a_400_not_a_500_and_nothing_is_forwarded(state_db, tmp_path):
    from agentogami.hosts.agent_gateway import mcp_calls, starts_a_run
    deep = b"[" * 200_000 + b"]" * 200_000
    assert mcp_calls(deep) is None and starts_a_run(deep) is False

    async def body(gw):
        token, _ = await gw.key()
        serving_mcp(gw)
        reply = await mcp(gw, token, raw=deep)
        fine = await mcp(gw, token, MCP_LIST)
        return reply, fine, gw.calls, gw.gateway._inflight, gw.gateway._busy

    reply, fine, calls, inflight, busy = scenario(state_db, tmp_path, body)
    assert reply.status_code == 400 and reply.json()["error"]["code"] == "invalid_json"
    assert fine.status_code == 200 and len(calls) == 1 and inflight == {} and busy == {}


def test_attack_a_run_over_the_owners_byok_allowance_is_402_forwards_nothing_and_gives_its_slots_back(state_db, tmp_path):
    """The hosted-run allowance on the owner's own key (`byok_runtime.ByokRunGate`) is asked once the call holds its slots; a refusal
    forwards nothing, gives both slots back, and its replay key is bound to the developer key (another key's same header is another
    run). A plain request (the model list) is never asked."""
    async def body(gw):
        token, key_id = await gw.key()
        asked: list[tuple[str, str | None]] = []

        async def refused(workspace_id, request_key):
            asked.append((workspace_id, request_key))
            return "byok_run_limit_reached"
        gw.gateway._byok_refused = refused
        answers = [await gw.chat(token, **{"Idempotency-Key": "same"}) for _ in range(6)]
        other, _ = await gw.key(name="other")
        await gw.chat(other, **{"Idempotency-Key": "same"})
        await gw.chat(token)
        listed = await gw.models(token)
        return answers, asked, gw.calls, gw.gateway._busy, gw.gateway._inflight, listed

    answers, asked, calls, busy, inflight, listed = scenario(state_db, tmp_path, body)
    assert {a.status_code for a in answers} == {402} and answers[0].json()["error"]["code"] == "byok_run_limit_reached"
    assert len(answers) == 6 and busy == {} and inflight == {}, "six refusals never fill the four slots"
    assert [c.url.path for c in calls] == ["/v1/models"], "no run is forwarded"
    keys = [k for _, k in asked]
    assert len(set(keys[:6])) == 1 and keys[6] != keys[0] and keys[7] is None and listed.status_code == 200
    assert "same" not in repr(keys) and {w for w, _ in asked} == {WID_A}

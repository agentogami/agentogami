"""The served agent's usage report, `GET /api/internal/usage`
(hosts/usage_report.py), on the real served host and Postgres.

These tests ARE the platform: they present the agent's gateway secret as the pull does. Attack-asserting: the route answers only that
secret; a missing, wrong or another agent's secret, the digest the agent holds, a staff token, a developer key, a session cookie and a
developer key's assertion header without the secret all get the plain 404 of a path that does not exist (byte for byte) and nothing
is read; without the gateway (no digest, an internal agent without the team chat) the route is not there at all; a team agent's
team chat opens it to the platform's secret only; the platform's public proxy never forwards it. The cursor only moves forward, is the same after a restart, and never jumps over a settlement still committing (the lag)."""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from delivery_harness import serving_delivery, working
from fastapi import FastAPI
from sqlalchemy import text
from test_api import ALICE, api_db, fetch, no_network, on_the_host  # noqa: F401 (fixtures)
from test_developer_gateway import BODY, DIGEST, GSECRET, asserted, serve
from fastapi.routing import iter_route_contexts
from tests.kernel.state.conftest import state_db  # noqa: F401 (fixture)

from agentogami.hosts import usage_report
from agentogami.hosts.developer_gateway import DeveloperGateway
from agentogami.hosts.usage_report import MAX_LIMIT, ROUTE, decode_cursor, encode_cursor, usage_report_router
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import Text

pytestmark = pytest.mark.postgres

PLATFORM = {"X-Agentogami-Gateway": GSECRET}
OTHER_SECRET = hashlib.sha256(b"another workspace").hexdigest()   # another agent's gateway secret: a valid shape, not this agent's


def bytes_of(response: httpx.Response) -> tuple:
    return response.status_code, response.content, tuple(sorted((k, v) for k, v in response.headers.items() if k != "date"))


# ---- on the real served agent ----------------------------------------------------------------------------------------------


def test_the_platform_reads_what_the_agent_settled_with_its_buckets_and_cost_and_the_cursor_moves_on(api_db, tmp_path, monkeypatch):
    monkeypatch.setattr(usage_report, "SETTLE_LAG_S", 0.0)   # the real host's wall clock: the settlement is milliseconds old
    root, settings = serve(api_db, tmp_path, monkeypatch)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("answer one")]) as api:
            async with working(api.kernel):
                chat = await api.client.post("/v1/chat/completions", headers=asserted(), json=BODY)
            first = await api.client.get(ROUTE, headers=PLATFORM)
            again = await api.client.get(ROUTE, params={"after": first.json()["next_cursor"]}, headers=PLATFORM)
            cid = api.kernel.host.settings.client_id
            settled = await fetch(api.host, "SELECT attempt_id, actual, model FROM reservations WHERE client_id = :c AND status = 'settled' "
                                  "AND actual > 0", c=cid)
            return chat, first, again, settled

    chat, first, again, settled = on_the_host(root, scenario())
    assert chat.status_code == 200 and settled, "the chat settled a priced attempt in the agent's own database"
    body = first.json()
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    assert [a["attempt_id"] for a in body["attempts"]] == [row["attempt_id"] for row in settled]
    one = body["attempts"][0]
    assert set(one) == {"attempt_id", "model", "role", "purpose", "tokens", "cost_micro", "currency", "settled_at"}, "no run, no text, no person"
    assert one["cost_micro"] == settled[0]["actual"] and one["currency"] == "USD" and one["model"] == settled[0]["model"]
    assert set(one["tokens"]) == {"input", "output", "cache_read", "cache_write"} and one["tokens"]["output"] >= 0
    assert decode_cursor(body["next_cursor"])[1] == one["attempt_id"]
    assert again.json() == {"attempts": [], "next_cursor": body["next_cursor"]}, "after the cursor: nothing again, the cursor stays"


@pytest.mark.parametrize("headers", [
    {},                                                        # no secret
    {"X-Agentogami-Gateway": "wrong"},                          # a forged secret
    {"X-Agentogami-Gateway": ""},
    {"X-Agentogami-Gateway": DIGEST},                           # the digest the agent holds is not the secret
    {"X-Agentogami-Gateway": OTHER_SECRET},                     # another agent's secret
    {"X-Agentogami-Key": "0123456789ab"},                       # a developer key's id without the secret
    ALICE,                                                     # a staff token of the deployment
    {"Authorization": "Bearer alk_" + "A" * 46},               # a developer key
    {"Cookie": "__Host-agentogami_session=abc; agentogami_owner=abc"},   # a session cookie
])
def test_anyone_but_the_platform_gets_the_404_of_a_path_that_does_not_exist_and_nothing_is_read(api_db, tmp_path, monkeypatch, headers):
    root, settings = serve(api_db, tmp_path, monkeypatch)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            refused = await api.client.get(ROUTE, headers=headers)
            refused_with_cursor = await api.client.get(ROUTE, params={"after": "v1.x", "limit": "1"}, headers=headers)
            nothing = await api.client.get("/api/internal/nothing-here", headers=headers)
            return refused, refused_with_cursor, nothing

    refused, refused_with_cursor, nothing = on_the_host(root, scenario())
    assert refused.status_code == 404 and bytes_of(refused) == bytes_of(nothing) == bytes_of(refused_with_cursor)
    assert b"attempt" not in refused.content


def test_without_the_gateway_digest_the_route_does_not_exist_even_with_the_right_secret(api_db, tmp_path, monkeypatch):
    root, settings = serve(api_db, tmp_path, monkeypatch, digest=None)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            return await api.client.get(ROUTE, headers=PLATFORM), await api.client.get("/api/internal/nothing-here")

    present, absent = on_the_host(root, scenario())
    assert present.status_code == 404 and bytes_of(present) == bytes_of(absent)


def test_an_internal_agent_has_no_usage_route_d154(api_db, tmp_path, monkeypatch):
    root, settings = serve(api_db, tmp_path, monkeypatch, audience="internal", widget=False)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            return await api.client.get(ROUTE, headers=PLATFORM), api.kernel.developer_gateway

    response, gateway = on_the_host(root, scenario())
    assert gateway is None and response.status_code == 404


def test_a_team_agent_reports_its_team_chat_turns_to_the_platforms_secret_only(api_db, tmp_path, monkeypatch):
    """A team (internal) agent runs on the platform's model keys like a customer agent, so the platform reads its usage too: the
    team chat's own gate (the same digest) opens the route, and nothing but the platform's secret does."""
    from delivery_harness import PUBLIC_KEY
    from test_team_chat_agent import DIGEST as TEAM_DIGEST, GATEWAY_SECRET as TEAM_SECRET, platform, team_client
    from wiring_harness import settings_for
    monkeypatch.setattr(usage_report, "SETTLE_LAG_S", 0.0)
    monkeypatch.setenv("AGENTOGAMI_DEVELOPER_GATEWAY_SHA256", TEAM_DIGEST)
    root = team_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("hello team")]) as api:
            cid = api.kernel.host.settings.client_id
            async with working(api.kernel):
                session = await api.client.post("/widget/v1/session", headers=platform(), json={"public_key": PUBLIC_KEY})
                token = session.json()["token"]
                sent = await api.client.post("/widget/v1/messages", headers=platform(token=token),
                                             json={"input": "hi team", "request_key": "k-1"})
                settled = []
                for _ in range(200):     # the turn runs in the background: wait for its priced attempt to settle
                    settled = await fetch(api.host, "SELECT attempt_id FROM reservations WHERE client_id = :c AND status = 'settled' "
                                          "AND actual > 0", c=cid)
                    if settled:
                        break
                    await asyncio.sleep(0.05)
            report = await api.client.get(ROUTE, headers={"X-Agentogami-Gateway": TEAM_SECRET})
            refused = {name: await api.client.get(ROUTE, headers=headers) for name, headers in {
                "none": {}, "digest": {"X-Agentogami-Gateway": TEAM_DIGEST}, "other": {"X-Agentogami-Gateway": OTHER_SECRET},
                "member_only": {"X-Agentogami-Member": platform()["X-Agentogami-Member"]},
                "visitor_token": {"Authorization": f"Bearer {token}"}}.items()}
            nothing = await api.client.get("/api/internal/nothing-here")
            return sent, settled, report, refused, nothing

    sent, settled, report, refused, nothing = on_the_host(root, scenario())
    assert sent.status_code == 202 and settled, "the team chat turn settled a priced attempt in the agent's own database"
    assert report.status_code == 200, "a team agent's usage report is open to the platform"
    assert [a["attempt_id"] for a in report.json()["attempts"]] == [row["attempt_id"] for row in settled]
    for name, response in refused.items():
        assert bytes_of(response) == bytes_of(nothing), name


def test_the_route_is_not_in_the_agents_public_api_schema(api_db, tmp_path, monkeypatch):
    root, settings = serve(api_db, tmp_path, monkeypatch)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            return [route.path for route in iter_route_contexts(api.app.routes)], api.app.openapi()

    paths, schema = on_the_host(root, scenario())
    assert ROUTE in paths and ROUTE not in schema.get("paths", {})


# ---- the cursor, over seeded settlements -------------------------------------------------------------------------------------

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
CLIENT = "agent-usage"
USAGE = {"input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 1000, "cache_write_tokens": 100}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


async def settle(engine, attempt_id: str, ts: datetime, *, actual: int = 4321, purpose: str = "main", usage=USAGE, client=CLIENT,
                 status: str = "settled") -> None:
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO reservations (client_id, tenant_id, attempt_id, run_id, root_run_id, segment_id, generation, purpose, role, model, "
            "currency, bound, held, actual, scopes, status) VALUES (:c, 'visitor', :a, :r, :r, 'seg', 1, :p, 'main', 'claude-opus-4-6', "
            "'USD', 1000000, 0, :x, CAST('[]' AS jsonb), :s)"),
            {"c": client, "a": attempt_id, "r": "run-" + attempt_id, "p": purpose, "x": actual if status == "settled" else None,
             "s": status})
        if status == "settled":
            await conn.execute(text(
                "INSERT INTO outbox_events (client_id, tenant_id, event_id, schema_version, seq, ts, type, session_id, run_id, root_run_id, "
                "attempt_id, payload) VALUES (:c, 'visitor', :e, 1, 1, :ts, 'attempt.settled', 's', :r, :r, :a, CAST(:p AS jsonb))"),
                {"c": client, "e": "ev-" + attempt_id, "ts": ts, "r": "run-" + attempt_id, "a": attempt_id,
                 "p": json.dumps({"bound": 1000000, "actual": actual, "currency": "USD", **({} if usage is None else {"usage": usage})})})


def report_app(engine, clock: Clock, client: str = CLIENT, opened: list | None = None) -> httpx.AsyncClient:
    gateway = DeveloperGateway(DIGEST, client_id=client, widget=SimpleNamespace(account="t1"), policy=None)
    units = SqlUnitOfWorkFactory(engine)

    def counted(scope):
        if opened is not None:
            opened.append(scope)
        return units(scope)

    kernel = SimpleNamespace(host=SimpleNamespace(units=counted, settings=SimpleNamespace(client_id=client)))
    app = FastAPI()
    app.include_router(usage_report_router(kernel, gateway, now=clock))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent.test")


async def read_all(http: httpx.AsyncClient, cursor: str | None = None, limit: int = MAX_LIMIT) -> tuple[list[str], str | None]:
    seen = []
    while True:
        page = (await http.get(ROUTE, params={"limit": str(limit), **({} if cursor is None else {"after": cursor})}, headers=PLATFORM)).json()
        seen += [a["attempt_id"] for a in page["attempts"]]
        cursor = page["next_cursor"]
        if len(page["attempts"]) < limit:
            return seen, cursor


def test_the_cursor_is_monotonic_stable_across_a_restart_and_leaves_out_unsettled_free_child_and_foreign_rows(state_db):
    async def go(engine):
        clock = Clock()
        base = NOW - timedelta(minutes=10)
        for index in range(7):    # two share one ts: the attempt id breaks the tie
            await settle(engine, f"a{index}", base + timedelta(seconds=index if index != 4 else 3))
        await settle(engine, "free", base, actual=0)
        await settle(engine, "kid", base, purpose="child")
        await settle(engine, "held", base, status="held")
        await settle(engine, "theirs", base, client="someone-else")
        await settle(engine, "tool", base + timedelta(seconds=20), usage=None)
        async with report_app(engine, clock) as http:
            first, cursor = await read_all(http, limit=3)
            paged = (await http.get(ROUTE, params={"limit": "3"}, headers=PLATFORM)).json()
        assert first == ["a0", "a1", "a2", "a3", "a4", "a5", "a6", "tool"]
        assert [a["tokens"] for a in paged["attempts"]][0] == {"input": 1200, "output": 300, "cache_read": 1000, "cache_write": 100}
        async with report_app(engine, clock) as http:   # a restart of the agent: the same cursor, the same answers
            again, same = await read_all(http, limit=3)
            tail, after = await read_all(http, cursor)
            mid, _ = await read_all(http, paged["next_cursor"])
            tool = (await http.get(ROUTE, params={"after": encode_cursor(base + timedelta(seconds=19), "zzz")}, headers=PLATFORM)).json()
        assert again == first and same == cursor and tail == [] and after == cursor
        assert mid == first[3:], "a page's cursor goes on from the page's last attempt, never back"
        assert tool["attempts"][0]["tokens"] is None, "a priced tool has no token buckets"
        await settle(engine, "late", NOW - timedelta(minutes=5))
        async with report_app(engine, clock) as http:
            more, newer = await read_all(http, cursor)
        assert more == ["late"] and decode_cursor(newer) > decode_cursor(cursor), "a newer settlement moves the cursor forward"

    state_db.run(go)


def test_a_settlement_younger_than_the_lag_waits_so_one_still_committing_is_never_jumped_over(state_db):
    async def go(engine):
        clock = Clock()
        await settle(engine, "old", NOW - timedelta(seconds=60), client="lag-client")
        await settle(engine, "young", NOW - timedelta(seconds=5), client="lag-client")
        async with report_app(engine, clock, "lag-client") as http:
            seen, cursor = await read_all(http)
            assert seen == ["old"], f"settled under {usage_report.SETTLE_LAG_S} s ago: not yet"
            clock.now = NOW + timedelta(seconds=usage_report.SETTLE_LAG_S)
            later, _ = await read_all(http, cursor)
        assert later == ["young"]

    state_db.run(go)


def test_a_refused_caller_opens_no_unit_of_work_and_learns_nothing(state_db):
    async def go(engine):
        await settle(engine, "secret-1", NOW - timedelta(minutes=5), client="refusal-client")
        opened: list = []
        async with report_app(engine, Clock(), "refusal-client", opened) as http:
            refused = [await http.get(ROUTE, headers=headers) for headers in
                       ({}, {"X-Agentogami-Gateway": DIGEST}, {"X-Agentogami-Gateway": OTHER_SECRET}, {"x-agentogami-gateway": GSECRET + " "})]
            assert opened == [], "nothing was read for a refused caller"
            allowed = await http.get(ROUTE, headers=PLATFORM)
        assert all(r.status_code == 404 and r.json() == {"detail": "Not Found"} for r in refused)
        assert allowed.status_code == 200 and len(opened) == 1 and allowed.json()["attempts"][0]["attempt_id"] == "secret-1"

    state_db.run(go)


@pytest.mark.parametrize("params", [{"after": "garbage"}, {"after": "v1.!!!"}, {"after": "v1." + "A" * 600}, {"limit": "0"},
                                    {"limit": str(MAX_LIMIT + 1)}, {"limit": "ten"}, {"after": encode_cursor(NOW, "x")[:-3] + "%%%"}])
def test_a_bad_cursor_or_limit_from_the_platform_is_400_with_a_fixed_sentence(state_db, params):
    async def go(engine):
        async with report_app(engine, Clock()) as http:
            return await http.get(ROUTE, params=params, headers=PLATFORM)

    response = state_db.run(go)
    assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_request"
    assert "garbage" not in response.text and "AAAA" not in response.text, "the caller's value is not echoed"


def test_the_public_proxy_never_forwards_the_usage_route(state_db, tmp_path):
    from test_agent_gateway import scenario as gateway_scenario

    async def body(gw):
        token, _ = await gw.key()
        answers = [await gw.http.get(f"/agents/{gw.slug['ws_' + 'a' * 12]}/{rest}", headers={"Authorization": f"Bearer {token}"})
                   for rest in ("api/internal/usage", "v1/../api/internal/usage", "v1/api/internal/usage", "mcp/../api/internal/usage",
                                "v1/runs/..%2Fapi%2Finternal%2Fusage")]
        return answers, gw.calls

    answers, calls = gateway_scenario(state_db, tmp_path, body)
    assert all(answer.status_code == 404 for answer in answers) and calls == [], "nothing reached the agent"

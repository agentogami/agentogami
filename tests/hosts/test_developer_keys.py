"""phase 1: developer keys of a live agent, the Connect panel's server side (hosts/developer_keys.py; spec
docs/refactor/specs/developer-platform-mcp.md, "API contract between the server and Studio builders").

Contract-first: the JSON the Studio screen codes against is asserted exactly. Attack-asserting: each refusal has a case, and the
rows are read back to prove nothing else was written. The key is never in a row, a list, a log line or a second response."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from developer_harness import (NOW, PUBLIC, SECRET, SPEC, Authn, Authority, bearer, kernel_of, person, serve_state, write_state)
from fastapi import FastAPI
from sqlalchemy import text
from tests.kernel.state.conftest import state_db  # noqa: F401 (fixture)

from agentogami.hosts.developer_keys import (GATEWAY_SECRET_VAR, KEY_PREFIX, LIMITS, MAX_KEYS, PUBLIC_URL_VAR, GatewayConfig,
                                           GatewayRefused, checksum_ok, developer_keys_router, key_digest, make_key, slug_for)
from agentogami.hosts.golive import GoLive
from agentogami.hosts.product import ProductServices
from agentogami.kernel.policy.developer_keys import create_key

CONFIG = GatewayConfig(secret=SECRET.encode(), public_url=PUBLIC)


# ---- the key, the settings, the slug ------------------------------------------------------------------------------------


def test_a_key_is_alk_forty_base62_characters_and_a_checksum_that_a_typo_breaks():
    token, key_id = make_key()
    assert re.fullmatch(r"alk_[0-9A-Za-z]{46}", token) and re.fullmatch(r"[0-9a-f]{12}", key_id)
    assert checksum_ok(token) and key_digest(token) == hashlib.sha256(token.encode()).hexdigest()
    other = make_key()[0]
    assert token != other and make_key()[1] != key_id, "random every time"
    for index in range(len(KEY_PREFIX), len(token)):       # any one wrong character fails the checksum or the shape
        swapped = "0" if token[index] != "0" else "1"
        assert not checksum_ok(token[:index] + swapped + token[index + 1:]), index
    for broken in ("", "alk_", token[:-1], token + "0", "ak_" + token[4:], token.replace("alk_", "ALK_"), token + "\n",
                   token[:10] + "-" + token[11:], " " + token):
        assert not checksum_ok(broken), broken


def test_the_settings_need_both_values_and_refuse_a_weak_secret_without_printing_it():
    env = {GATEWAY_SECRET_VAR: SECRET, PUBLIC_URL_VAR: PUBLIC + "/"}
    config = GatewayConfig.from_environment(env)
    assert config is not None and config.public_url == PUBLIC and config.base_url("bakery-abc234") == PUBLIC + "/agents/bakery-abc234/v1"
    assert GatewayConfig.from_environment({}) is None
    assert GatewayConfig.from_environment({GATEWAY_SECRET_VAR: SECRET}) is None
    assert GatewayConfig.from_environment({PUBLIC_URL_VAR: PUBLIC}) is None
    for weak in ("short", "changeme", "x" * 40, "sk-" + "x" * 40, "your_api_key_here"):
        with pytest.raises(GatewayRefused) as refused:
            GatewayConfig.from_environment({GATEWAY_SECRET_VAR: weak, PUBLIC_URL_VAR: PUBLIC})
        assert weak not in str(refused.value) and GATEWAY_SECRET_VAR in str(refused.value)
    for bad in ("app.example.test", "ftp://app.example.test", "https://app.example.test/path", "https://u:p@app.example.test",
                "https://app.example.test?x=1"):
        with pytest.raises(GatewayRefused):
            GatewayConfig.from_environment({GATEWAY_SECRET_VAR: SECRET, PUBLIC_URL_VAR: bad})
    assert SECRET not in repr(config)


def test_each_agent_has_its_own_gateway_secret_and_only_its_sha256_leaves():
    a, b = "ws_" + "a" * 12, "ws_" + "b" * 12
    assert CONFIG.gateway_secret(a) != CONFIG.gateway_secret(b) and CONFIG.gateway_secret(a) == CONFIG.gateway_secret(a)
    assert CONFIG.gateway_sha256(a) == hashlib.sha256(CONFIG.gateway_secret(a).encode()).hexdigest()
    assert CONFIG.gateway_secret(a) not in CONFIG.gateway_sha256(a) and SECRET not in CONFIG.gateway_secret(a)
    other = GatewayConfig(secret=(SECRET + "x").encode(), public_url=PUBLIC)
    assert other.gateway_secret(a) != CONFIG.gateway_secret(a), "another platform secret, another agent secret"


@pytest.mark.parametrize("name,base", [("Bakery Assistant", "bakery-assistant"), ("ws_0123456789ab", "agent"), ("", "agent"),
                                       ("Nan-e Khoneh!!", "nan-e-khoneh"), ("conversation", "agent"), ("نان", "agent"),
                                       ("x" * 100, "x" * 40)])
def test_a_slug_is_the_shown_name_in_words_and_six_random_characters(name, base):
    slug = slug_for(name)
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]*-[a-z2-7]{6}", slug) and slug.rsplit("-", 1)[0] == base and len(slug) <= 47
    assert slug != slug_for(name), "random each time"


# ---- the routes ----------------------------------------------------------------------------------------------------------


class Harness:
    """Alice and Bob each own a workspace; the app is only the Connect routes, over the real unit of work and Postgres."""

    def __init__(self, engine, tmp_path: Path, client: str, *, config=CONFIG, root=True, authority_knows_alice=True):
        self.engine, self.spool = engine, tmp_path / "spool"
        self.client = client
        self.alice, self.bob = person("alice", client), person("bob", client)
        self.products = ProductServices(tmp_path / "workspaces")
        self.wid, self.bwid = self.products.create(self.alice), self.products.create(self.bob)
        known = (self.alice, self.bob) if authority_knows_alice else (self.bob,)
        self.golive = GoLive(None, self.products, Authority(*known), self.spool if root else None, gateway=config)
        self.kernel = kernel_of(engine, client)
        app = FastAPI()
        app.include_router(developer_keys_router(self.kernel, self.products, Authn(alice=self.alice, bob=self.bob), self.golive, config))
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://platform.test")

    def live(self, wid=None, **more):
        write_state(self.spool, serve_state(wid or self.wid, **more))

    async def get(self, path, who="alice", **kw):
        return await self.http.get(f"/api/workspaces/{self.wid}{path}", headers=bearer(who) if who else {}, **kw)

    async def post(self, path, body, who="alice"):
        return await self.http.post(f"/api/workspaces/{self.wid}{path}", json=body, headers=bearer(who) if who else {})

    async def delete(self, key_id, who="alice", wid=None):
        return await self.http.delete(f"/api/workspaces/{wid or self.wid}/developer-keys/{key_id}", headers=bearer(who) if who else {})

    async def rows(self, sql):
        """`sql` over this test's client only (the module's schema is shared by its tests): `{c}` is its client id."""
        async with self.engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(text(sql.replace("{c}", f"'{self.client}'")))).mappings()]


def scenario(state_db, tmp_path, body, **options):
    client = "c" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:10]

    async def go(engine):
        harness = Harness(engine, tmp_path, client, **options)
        try:
            return await body(harness)
        finally:
            await harness.http.aclose()

    return state_db.run(go)


@pytest.mark.postgres
def test_every_route_is_for_the_signed_in_human_owner_of_the_workspace_and_nobody_else(state_db, tmp_path):
    async def body(h):
        h.live()
        seen = {}
        for name, call in (("connect", lambda who: h.get("/connect", who)), ("list", lambda who: h.get("/developer-keys", who)),
                           ("create", lambda who: h.post("/developer-keys", {"name": "x"}, who)),
                           ("revoke", lambda who: h.delete("0" * 12, who))):
            seen[name] = [(await call(None)).status_code, (await call("bob")).status_code]
        seen["rows"] = await h.rows("SELECT 1 FROM developer_keys WHERE client_id = {c} UNION ALL SELECT 1 FROM agent_addresses WHERE client_id = {c}")
        return seen

    seen = scenario(state_db, tmp_path, body)
    assert all(codes == [401, 404] for codes in (seen[n] for n in ("connect", "list", "create", "revoke"))), seen
    assert seen["rows"] == [], "another person's request wrote nothing (not even an address)"


@pytest.mark.postgres
def test_a_person_the_authority_no_longer_knows_as_a_human_is_refused_403(state_db, tmp_path):
    async def body(h):
        h.live()
        return [(await h.get("/connect")).status_code, (await h.post("/developer-keys", {"name": "x"})).status_code,
                (await h.delete("0" * 12)).status_code, await h.rows("SELECT 1 FROM agent_addresses WHERE client_id = {c}")]

    assert scenario(state_db, tmp_path, body, authority_knows_alice=False) == [403, 403, 403, []]


@pytest.mark.postgres
def test_connect_has_the_exact_shape_and_every_state(state_db, tmp_path):
    async def body(h):
        seen = {"never": (await h.get("/connect")).json()}
        h.live(kind="stop", status="stopped", serving=False)
        seen["stopped"] = (await h.get("/connect")).json()
        h.live(audience="internal", upstream=None)
        seen["internal"] = (await h.get("/connect")).json()
        h.live(upstream=None)
        seen["old"] = (await h.get("/connect")).json()
        seen["old_rows"] = await h.rows("SELECT 1 FROM agent_addresses WHERE client_id = {c}")
        h.live()
        first = await h.get("/connect")
        seen["ready"], seen["ready_headers"] = first.json(), dict(first.headers)
        seen["again"] = (await h.get("/connect")).json()
        seen["rows"] = await h.rows("SELECT workspace_id, slug, tenant_id FROM agent_addresses WHERE client_id = {c}")
        return seen

    seen = scenario(state_db, tmp_path, body)
    limits = {"runs_per_minute": 30, "requests_per_minute": 120, "concurrent_runs": 4, "max_keys": 50}
    assert LIMITS == limits
    assert seen["never"] == {"state": "not_live", "agent": None, "base_url": None, "mcp_url": None, "limits": limits}
    assert seen["stopped"]["state"] == "not_live" and seen["stopped"]["base_url"] is None
    assert seen["internal"]["state"] == "internal_agent" and seen["internal"]["base_url"] is None
    assert seen["old"] == {"state": "restart_needed", "agent": {"name": "bakery-assistant", "model": "bakery-assistant", "slug": None},
                           "base_url": None, "mcp_url": None, "limits": limits}
    assert seen["old_rows"] == [], "an agent that cannot take keys gets no address"
    ready = seen["ready"]
    slug = ready["agent"]["slug"]
    assert re.fullmatch(r"bakery-assistant-[a-z2-7]{6}", slug)
    assert ready == {"state": "ready", "agent": {"name": "bakery-assistant", "model": "bakery-assistant", "slug": slug},
                     "base_url": f"{PUBLIC}/agents/{slug}/v1", "mcp_url": None, "limits": limits}
    assert seen["again"] == ready, "the address never changes"
    assert seen["ready_headers"]["cache-control"] == "no-store"
    assert seen["rows"] == [{"workspace_id": seen["rows"][0]["workspace_id"], "slug": slug, "tenant_id": "*"}] and len(seen["rows"]) == 1


@pytest.mark.postgres
def test_connect_gives_the_mcp_address_only_when_the_served_version_answers_mcp(state_db, tmp_path):
    async def body(h):
        h.live(mcp=True)
        served = (await h.get("/connect")).json()
        h.live(mcp=False)                          # served by an earlier deployer: no MCP until a Stop and a Start
        old = (await h.get("/connect")).json()
        h.live(mcp=True, upstream=None)
        restart = (await h.get("/connect")).json()
        h.live(mcp=True, audience="internal")
        internal = (await h.get("/connect")).json()
        return served, old, restart, internal

    served, old, restart, internal = scenario(state_db, tmp_path, body)
    slug = served["agent"]["slug"]
    assert served["mcp_url"] == f"{PUBLIC}/agents/{slug}/mcp" and served["base_url"] == f"{PUBLIC}/agents/{slug}/v1"
    assert (old["state"], old["mcp_url"], old["base_url"]) == ("ready", None, f"{PUBLIC}/agents/{slug}/v1")
    assert (restart["state"], restart["mcp_url"]) == ("restart_needed", None)
    assert (internal["state"], internal["mcp_url"]) == ("internal_agent", None)


@pytest.mark.postgres
def test_connect_says_off_when_the_server_serves_no_agents_or_has_no_developer_platform(state_db, tmp_path):
    async def no_root(h):
        return (await h.get("/connect")).json()["state"], (await h.post("/developer-keys", {"name": "x"})).json()["detail"]["code"]

    async def no_config(h):
        h.live()
        return (await h.get("/connect")).json(), (await h.post("/developer-keys", {"name": "x"})).json()["detail"]["code"], \
            await h.rows("SELECT 1 FROM agent_addresses WHERE client_id = {c}")

    assert scenario(state_db, tmp_path / "a", no_root, root=False) == ("off", "off")
    connect, code, rows = scenario(state_db, tmp_path / "b", no_config, config=None)
    assert (connect["state"], connect["agent"], connect["base_url"], code, rows) == ("off", None, None, "off", [])


@pytest.mark.postgres
def test_a_key_is_made_shown_once_listed_and_never_stored_or_logged(state_db, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    async def body(h):
        h.live()
        made = await h.post("/developer-keys", {"name": "  my script  "})
        seen = {"made": made, "made_headers": dict(made.headers)}
        seen["list"] = await h.get("/developer-keys")
        seen["connect"] = await h.get("/connect")
        seen["rows"] = await h.rows("SELECT * FROM developer_keys WHERE client_id = {c}")
        seen["everything"] = await h.rows(
            "SELECT row_to_json(a)::text AS t FROM agent_addresses a WHERE client_id = {c} UNION ALL "
            "SELECT row_to_json(k)::text FROM developer_keys k WHERE client_id = {c} UNION ALL "
            "SELECT row_to_json(d)::text FROM developer_key_days d WHERE client_id = {c}")
        return seen

    seen = scenario(state_db, tmp_path, body)
    made = seen["made"]
    assert made.status_code == 201 and seen["made_headers"]["cache-control"] == "no-store"
    token = made.json()["secret"]
    assert checksum_ok(token) and set(made.json()) == {"key", "secret"}
    key = made.json()["key"]
    assert set(key) == {"id", "name", "hint", "prefix", "created_at", "last_used_at", "requests_total", "requests_30d",
                        "rate_limited_30d", "revoked_at"}
    assert re.fullmatch(r"[0-9a-f]{12}", key["id"]) and (key["name"], key["hint"], key["prefix"]) == ("my script", token[-4:], "alk_")
    assert (key["last_used_at"], key["requests_total"], key["requests_30d"], key["rate_limited_30d"], key["revoked_at"]) == (
        None, 0, 0, 0, None) and key["created_at"] == NOW.isoformat()
    assert seen["list"].json() == {"keys": [key]} and token not in seen["list"].text and token not in seen["connect"].text
    [row] = seen["rows"]
    assert row["secret_sha256"] == hashlib.sha256(token.encode()).hexdigest() and row["tenant_id"] == "*"
    assert all(token not in value for line in seen["everything"] for value in line.values()), "the key is in no row"
    assert all("alk_" not in line["t"] for line in seen["everything"])
    assert token not in caplog.text and "alk_" not in caplog.text, "nor in a log line"


@pytest.mark.postgres
def test_a_key_is_refused_unless_the_agent_is_live_and_a_customer_agent(state_db, tmp_path):
    async def body(h):
        seen = {}
        seen["never"] = await h.post("/developer-keys", {"name": "k"})
        h.live(audience="internal", upstream=None)
        seen["internal"] = await h.post("/developer-keys", {"name": "k"})
        h.live(upstream=None)
        seen["old"] = await h.post("/developer-keys", {"name": "k"})
        h.live(kind="stop", status="stopped", serving=False)
        seen["stopped"] = await h.post("/developer-keys", {"name": "k"})
        seen["rows"] = await h.rows("SELECT 1 FROM developer_keys WHERE client_id = {c} UNION ALL SELECT 1 FROM agent_addresses WHERE client_id = {c}")
        return seen

    seen = scenario(state_db, tmp_path, body)
    codes = {name: (seen[name].status_code, seen[name].json()["detail"]["code"]) for name in ("never", "internal", "old", "stopped")}
    assert codes == {"never": (409, "not_live"), "internal": (409, "internal_agent"), "old": (409, "not_live"),
                     "stopped": (409, "not_live")}
    assert all(set(seen[n].json()["detail"]) == {"code", "message"} and seen[n].json()["detail"]["message"] for n in codes)
    assert seen["rows"] == [], "no key and no address for an agent that cannot have one"


@pytest.mark.postgres
@pytest.mark.parametrize("payload", [{}, {"name": ""}, {"name": "   "}, {"name": "x" * 61}, {"name": 7}, {"name": None},
                                     {"name": "tab\there"}, {"name": "ok", "secret": "alk_planted"}, {"name": ["a"]}])
def test_a_bad_name_or_an_extra_field_is_422_and_writes_nothing(state_db, tmp_path, payload):
    async def body(h):
        h.live()
        return (await h.post("/developer-keys", payload)).status_code, await h.rows("SELECT 1 FROM developer_keys WHERE client_id = {c}")

    assert scenario(state_db, tmp_path, body) == (422, [])


@pytest.mark.postgres
def test_a_name_of_sixty_characters_is_the_longest(state_db, tmp_path):
    async def body(h):
        h.live()
        return (await h.post("/developer-keys", {"name": "n" * 60})).status_code

    assert scenario(state_db, tmp_path, body) == 201


@pytest.mark.postgres
def test_revoking_is_idempotent_leaves_a_listed_row_and_makes_room(state_db, tmp_path):
    async def body(h):
        h.live()
        key = (await h.post("/developer-keys", {"name": "one"})).json()["key"]
        other = (await h.post("/developer-keys", {"name": "two"})).json()["key"]
        first = await h.delete(key["id"])
        h.kernel.clock = lambda: NOW.replace(hour=15)     # an hour later
        second = await h.delete(key["id"])
        listed = (await h.get("/developer-keys")).json()["keys"]
        return key, other, first, second, listed

    key, other, first, second, listed = scenario(state_db, tmp_path, body)
    assert (first.status_code, first.content, second.status_code) == (204, b"", 204)
    by_id = {item["id"]: item for item in listed}
    assert by_id[key["id"]]["revoked_at"] == NOW.isoformat(), "a second revocation keeps the first one's time"
    assert by_id[other["id"]]["revoked_at"] is None
    assert [item["name"] for item in listed] == ["two", "one"] or [item["name"] for item in listed] == ["one", "two"]


@pytest.mark.postgres
@pytest.mark.parametrize("key_id", ["0" * 12, "nope", "ABCDEF012345", "0" * 13, "../etc", "%2e%2e"])
def test_revoking_what_is_not_this_workspaces_key_is_404(state_db, tmp_path, key_id):
    async def body(h):
        h.live()
        h.live(h.bwid)
        mine = (await h.post("/developer-keys", {"name": "mine"})).json()["key"]
        await h.http.post(f"/api/workspaces/{h.bwid}/developer-keys", json={"name": "bobs"}, headers=bearer("bob"))
        [bobs] = [r["key_id"] for r in await h.rows(f"SELECT key_id FROM developer_keys WHERE client_id = {{c}} AND workspace_id = '{h.bwid}'")]
        return (await h.delete(key_id)).status_code, (await h.delete(bobs)).status_code, \
            (await h.delete(mine["id"], who="bob", wid=h.bwid)).status_code, \
            await h.rows("SELECT key_id, revoked_at FROM developer_keys WHERE client_id = {c}")

    gone, foreign, crossed, rows = scenario(state_db, tmp_path, body)
    assert (gone, foreign, crossed) == (404, 404, 404) and all(row["revoked_at"] is None for row in rows) and len(rows) == 2


@pytest.mark.postgres
def test_keys_belong_to_their_workspace_and_the_list_is_the_owners_alone(state_db, tmp_path):
    async def body(h):
        h.live()
        h.live(h.bwid)
        await h.post("/developer-keys", {"name": "alice-key"})
        await h.http.post(f"/api/workspaces/{h.bwid}/developer-keys", json={"name": "bob-key"}, headers=bearer("bob"))
        alice = (await h.get("/developer-keys")).json()["keys"]
        bob = (await h.http.get(f"/api/workspaces/{h.bwid}/developer-keys", headers=bearer("bob"))).json()["keys"]
        stolen = await h.http.get(f"/api/workspaces/{h.bwid}/developer-keys", headers=bearer("alice"))
        return alice, bob, stolen.status_code

    alice, bob, stolen = scenario(state_db, tmp_path, body)
    assert [k["name"] for k in alice] == ["alice-key"] and [k["name"] for k in bob] == ["bob-key"] and stolen == 404


@pytest.mark.postgres
def test_the_fifty_first_live_key_is_refused_and_a_revocation_makes_room(state_db, tmp_path):
    from agentogami.contracts import Scope   # the bulk insert goes through policy's writer, as the route does

    async def many(h):
        h.live()
        await h.get("/connect")
        async with h.kernel.host.units(Scope.system(h.alice.client_id)) as uow:
            for index in range(MAX_KEYS):
                await create_key(uow, client_id=h.alice.client_id, workspace_id=h.wid, key_id=f"{index:012x}", name=f"k{index}",
                                 hint="abcd", secret_sha256=hashlib.sha256(f"{h.client}{index}".encode()).hexdigest(), created_by="alice", now=NOW, max_live=MAX_KEYS)
        refused = await h.post("/developer-keys", {"name": "one too many"})
        await h.delete(f"{7:012x}")
        accepted = await h.post("/developer-keys", {"name": "now fits"})
        return refused, accepted, await h.rows("SELECT count(*) AS n FROM developer_keys WHERE client_id = {c} AND revoked_at IS NULL")

    refused, accepted, live = scenario(state_db, tmp_path, many)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "key_limit" and "50" in refused.json()["detail"]["message"]
    assert accepted.status_code == 201 and live == [{"n": 50}]


@pytest.mark.postgres
def test_two_creations_at_the_limit_cannot_both_pass_it(state_db, tmp_path):
    from agentogami.contracts import Scope

    async def race(h):
        h.live()
        await h.get("/connect")
        async with h.kernel.host.units(Scope.system(h.alice.client_id)) as uow:
            for index in range(MAX_KEYS - 1):
                await create_key(uow, client_id=h.alice.client_id, workspace_id=h.wid, key_id=f"{index:012x}", name=f"k{index}",
                                 hint="abcd", secret_sha256=hashlib.sha256(f"{h.client}{index}".encode()).hexdigest(), created_by="alice", now=NOW, max_live=MAX_KEYS)
        results = await asyncio.gather(*(h.post("/developer-keys", {"name": f"racer{n}"}) for n in range(6)))
        return sorted(r.status_code for r in results), await h.rows("SELECT count(*) AS n FROM developer_keys WHERE client_id = {c} AND revoked_at IS NULL")

    codes, live = scenario(state_db, tmp_path, race)
    assert codes == [201, 409, 409, 409, 409, 409] and live == [{"n": 50}]


@pytest.mark.postgres
def test_the_list_counts_thirty_days_and_nothing_older(state_db, tmp_path):
    from datetime import timedelta

    from agentogami.contracts import Scope
    from agentogami.kernel.policy.developer_keys import add_usage

    async def body(h):
        h.live()
        key = (await h.post("/developer-keys", {"name": "counted"})).json()["key"]
        today = NOW.date()
        async with h.kernel.host.units(Scope.system(h.alice.client_id)) as uow:
            await add_usage(uow, client_id=h.alice.client_id, used={key["id"]: NOW}, counts={
                (key["id"], today): (5, 2), (key["id"], today - timedelta(days=29)): (3, 1), (key["id"], today - timedelta(days=30)): (100, 100)})
        return (await h.get("/developer-keys")).json()["keys"][0]

    shown = scenario(state_db, tmp_path, body)
    assert (shown["requests_30d"], shown["rate_limited_30d"], shown["requests_total"]) == (8, 3, 108)
    assert shown["last_used_at"] == NOW.isoformat()


@pytest.mark.postgres
def test_the_go_live_view_shows_a_client_the_public_api_address_only_for_a_served_customer_agent_that_has_one(state_db, tmp_path):
    async def body(h):
        live = serve_state(h.wid)
        golive = GoLive(h.kernel, h.products, Authority(h.alice), h.spool, gateway=CONFIG)
        none_yet = await golive._public_api_url(h.alice, h.wid, live)
        h.live()
        await h.get("/connect")                       # the address is made when a ready agent is first looked at
        slug = (await h.rows("SELECT slug FROM agent_addresses WHERE client_id = {c}"))[0]["slug"]
        shown = await golive._public_api_url(h.alice, h.wid, live)
        old = await golive._public_api_url(h.alice, h.wid, serve_state(h.wid, upstream=None))
        internal = await golive._public_api_url(h.alice, h.wid, serve_state(h.wid, audience="internal"))
        stopped = await golive._public_api_url(h.alice, h.wid, serve_state(h.wid, kind="stop", status="stopped", serving=False))
        elsewhere = await golive._public_api_url(h.bob, h.bwid, serve_state(h.bwid))
        plain = await GoLive(h.kernel, h.products, Authority(h.alice), h.spool)._public_api_url(h.alice, h.wid, live)
        return slug, none_yet, shown, old, internal, stopped, elsewhere, plain

    slug, none_yet, shown, old, internal, stopped, elsewhere, plain = scenario(state_db, tmp_path, body)
    assert none_yet is None and shown == f"{PUBLIC}/agents/{slug}/v1"
    assert (old, internal, stopped, elsewhere, plain) == (None, None, None, None, None)


@pytest.mark.postgres
def test_a_rotated_gateway_secret_shows_every_live_agent_as_restart_needed_and_makes_no_key_and_no_public_address(state_db, tmp_path):
    """Review finding 6: the deployer records the digest an agent started with; the platform compares it with its current secret's."""
    async def body(h):
        h.live()
        before = (await h.get("/connect")).json()
        slug = before["agent"]["slug"]
        rotated = GatewayConfig(secret=b"a-rotated-platform-secret-0123456789abcdef0123", public_url=PUBLIC)
        h.live(gateway_sha256=rotated.gateway_sha256(h.wid))          # the agent runs with the OLD secret's digest... of a platform that rotated
        after = (await h.get("/connect")).json()
        refused = await h.post("/developer-keys", {"name": "k"})
        h.live(gateway_sha256=None)                                    # a state that records none at all
        unknown = (await h.get("/connect")).json()["state"]
        golive = GoLive(h.kernel, h.products, Authority(h.alice), h.spool, gateway=CONFIG)
        public = await golive._public_api_url(h.alice, h.wid, serve_state(h.wid, gateway_sha256=rotated.gateway_sha256(h.wid)))
        return before, slug, after, refused, unknown, public, await h.rows("SELECT 1 FROM developer_keys WHERE client_id = {c}")

    before, slug, after, refused, unknown, public, keys = scenario(state_db, tmp_path, body)
    assert before["state"] == "ready" and after["state"] == "restart_needed" and unknown == "restart_needed"
    assert after["base_url"] is None and after["agent"]["name"] == "bakery-assistant"
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "not_live" and keys == []
    assert public is None, "a client is not shown an address that would answer 503"


@pytest.mark.postgres
def test_retiring_a_workspace_locks_its_key_rows_in_key_id_order_before_the_bulk_update(state_db, tmp_path):
    """Review finding 7: the same row order as a revocation and the usage flush (state/lock_order.py)."""
    from sqlalchemy import event

    from agentogami.contracts import Scope
    from agentogami.kernel.policy.developer_keys import retire_workspace

    async def body(h):
        h.live()
        await h.get("/connect")
        for name in ("one", "two", "three"):
            await h.post("/developer-keys", {"name": name})
        statements: list[str] = []
        event.listen(h.engine.sync_engine, "before_cursor_execute", lambda conn, cur, statement, *rest: statements.append(statement))
        async with h.kernel.host.units(Scope.system(h.alice.client_id)) as uow:
            done = await retire_workspace(uow, client_id=h.alice.client_id, workspace_id=h.wid, by="u1", now=NOW)
        return done, [" ".join(s.split()) for s in statements]

    done, statements = scenario(state_db, tmp_path, body)
    assert done == {"addresses": 1, "keys": 3}
    touched = [s for s in statements if "agent_addresses" in s or "developer_keys" in s]
    kinds = [("address" if "agent_addresses" in s else "lock" if s.startswith("SELECT") else "update") for s in touched]
    assert kinds == ["address", "lock", "update"], touched
    lock = touched[1]
    assert "ORDER BY developer_keys.key_id" in lock and lock.rstrip().endswith("FOR UPDATE"), lock

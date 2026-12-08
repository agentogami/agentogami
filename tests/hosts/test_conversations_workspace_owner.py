"""The workspace's own human owner reads and acts on their own agent's conversations, staff or not.

A customer who signed up or was invited holds `identity.google.invite_grant`, whose `client_staff` is false (#112), so the
staff-only rule these routes were written with gave every real customer 403 on their own agent's Conversations tab, numbers, weekly
card, Home digest and live Inbox. Here such a person signs in through the real Google routes (open sign-up, the production grant
shape), owns a workspace with a Try & runs chat and a live agent (a stub served agent behind a real deployer on the spool), and:

- `test_a_customer_owner_reads_and_acts_on_their_own_agents_conversations`: lists them (both sources, with the tag filter), opens a
  test and a live one, reads the numbers, raises an answer with the right answer, imports a raised-answers file, flags a Try & runs
  answer, reads Home's digest, the live Inbox, the notices setting and the workspace's feedback switch, and decides a live card.
- `test_nobody_but_the_owner_reaches_them`: the attack. Another account's person and the client's own staff of another account
  (404, byte for byte an unknown workspace's answer), a team member of the owner's own account (404), a service principal
  that owns a workspace (403), a widget visitor's token and a planted token (401): none of them reads or writes anything, none of
  their requests reaches the served agent, the digest and the live Inbox never list the owner's agent for them, and the
  account-wide feedback switch stays the client staff's.
"""
from __future__ import annotations

import copy
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from test_api import api_db, bearer, no_network, on_the_host, token_entry, token_values, token_variable  # noqa: F401
from test_google_signin import CODE, FakeGoogle
from test_home_digest import numbers_for
from test_raised_file_import import FILE
from test_studio_conversations import SESSION, STAFF, DeployerThread, served_pages, studio_client
from tests.hosts.test_golive_reads import Served, deployer_for, go_live
from wiring_harness import edit_yaml, key_secrets, settings_for

from agentogami.adapters.secrets import variable_for
from agentogami.capabilities.quality.tables import feedback
from agentogami.contracts import Principal, PrincipalKind, SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.identity_registry import invite_account
from agentogami.hosts.product import ProductServices
from agentogami.hosts.studio_conversations import period_days
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.workspace_registration import register_fixture_workspace

postgres = pytest.mark.postgres
ORIGIN = "http://127.0.0.1:8080"
SAFE = {"Origin": ORIGIN}
GOOGLE_ID = "owner-conversations.apps.googleusercontent.com"
# identity.google.invite_grant in the production shape: never client staff; the scope is this example client's ceiling
GRANT = {"scopes": ["text.read"], "roles": [], "client_staff": False}
NEWCOMER, STRANGER = "newcomer@example.com", "stranger@example.com"
TEAM_TOKEN = "akt-team-5e4d3c2b1a0f9e8d7c6b5a4f3e2d1c0b"
SERVICE_TOKEN = "akt-svc-7c6b5a4f3e2d1c0b5e4d3c2b1a0f9e8d"
# what a widget visitor of the served agent holds (`delivery_widget`): it is no Studio credential
WIDGET_TOKEN = "akw-visitor-00112233445566778899aabbccddeeff00112233"
DIGEST = "d" * 64


def owner_client(tmp_path):
    root, extra = studio_client(tmp_path)

    def edit(deploy):
        deploy["identity"]["google"] = {"client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
                                        "public_origin": ORIGIN, "allow": [], "invite_grant": copy.deepcopy(GRANT)}
        deploy["identity"]["tokens"].extend([
            # A person of the owner's own account (the same client and tenant), not its owner, never staff
            token_entry("team", invite_account(NEWCOMER), "member1"),
            # a service principal (a model's or a tool's run, an integration) of that account; staff, so only its kind refuses it
            {**token_entry("svc", invite_account(NEWCOMER), "svc1"), "client_staff": True, "kind": "service"}])
    edit_yaml(root / "deploy" / "dev.yaml", edit)
    return root, {**extra, token_variable("team"): TEAM_TOKEN, token_variable("svc"): SERVICE_TOKEN,
                  variable_for(SecretRef(secret="google_client_id")): GOOGLE_ID,
                  variable_for(SecretRef(secret="google_client_secret")): "GOCSPX-planted-google-secret-0042"}


@asynccontextmanager
async def owner_studio(settings, root, replies, extra):
    """The Studio host (as `test_studio_conversations.studio`) with Google sign-in answered by a fake Google."""
    products = ProductServices(root / "workspaces")
    google = FakeGoogle()
    async with httpx.AsyncClient(transport=CensusTransport("anthropic", replies)) as http, \
            bootstrap(settings, secrets=key_secrets(**token_values(), **extra)) as host:
        async with open_kernel(host, load_client(root, "dev"), http_client=http, products=products) as kernel:
            authenticator = await authenticator_for(kernel)
            authenticator.google.transport = httpx.MockTransport(google.handler)
            app = create_app(kernel, authenticator, products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers=SAFE) as client:
                yield SimpleNamespace(host=host, kernel=kernel, products=products, client=client, app=app, google=google)


async def signed_in(s, email: str) -> httpx.AsyncClient:
    """A browser signed in with Google through the host's own `/start` and `/callback` (open sign-up: the invite grant)."""
    browser = httpx.AsyncClient(transport=httpx.ASGITransport(app=s.app), base_url=ORIGIN, headers=SAFE)
    started = await browser.get("/api/auth/google/start", params={"return_to": "/"})
    query = {k: v[0] for k, v in parse_qs(urlparse(started.headers["location"]).query).items()}
    now = time.time()
    s.google.claims = {"iss": "https://accounts.google.com", "aud": GOOGLE_ID, "exp": now + 300, "iat": now - 5, "nonce": query["nonce"],
                       "sub": "sub-" + email, "email": email, "email_verified": True, "name": "Some Person"}
    done = await browser.get("/api/auth/google/callback", params={"code": CODE, "state": query["state"]})
    assert done.status_code == 302 and done.headers["location"] == "/", done.headers.get("location")
    return browser


async def customer(s, email: str) -> Principal:
    account = invite_account(email)
    current = await s.kernel.composer._authority.current(s.host.settings.client_id, account, account)
    assert current is not None and current.client_staff is False, "an invited or signed-up person is never client staff"
    return current.principal


async def try_and_runs_turn(s, principal: Principal, wid: str, text: str) -> str:
    """One finished Try & runs turn (`agent:<ws>`) of the owner's workspace."""
    workspace = WorkspaceAttribution(workspace_id=wid, client_id=principal.client_id, tenant_id=principal.tenant_id,
                                     subject_id=principal.subject_id, kind="user")
    await register_fixture_workspace(s.host.units, principal, wid, workspace=workspace)
    run_id = await s.kernel._spec_routes.default._start_authenticated(principal, f"agent:{wid}", text, uuid4().hex,
                                                                      _workspace=workspace, mode="chat")
    [lease] = await s.kernel.runtime.claim("owner-conversations-worker", 1)
    assert lease.run_id == run_id
    await s.kernel.runtime.execute(lease)
    return run_id


def served_agent(served: Served, first, last) -> None:
    """The stub served agent: its list, one conversation, its numbers, its staff desk (one card) and the decision route."""
    listing, detail = served_pages(datetime.now(timezone.utc))
    numbers = numbers_for(first, last, conversations=4, answered=4, people=3, solved=3, unhappy=1, replies=4)
    desk = {"approvals": [], "missed": []}

    def reply(url: str):
        path = urlparse(url).path
        if path == "/api/staff-desk":
            return 200, desk
        if path == "/api/conversations/numbers":
            return 200, numbers
        if path == "/api/conversations":
            return 200, listing
        if path == f"/api/conversations/{SESSION}":
            return 200, detail
        if path.startswith("/api/approvals/"):
            return 200, {"status": "approved"}
        return 404, None
    served.reply = reply


@asynccontextmanager
async def live(tmp_path, s, wid, served):
    deployer, _, _ = deployer_for(tmp_path, served)
    go_live(deployer, wid, client=s.host.settings.client_id)
    deployer.heartbeat()
    worker = DeployerThread(deployer)
    worker.start()
    try:
        yield
    finally:
        worker.stop.set()
        worker.join()


async def feedback_rows(s) -> list[dict]:
    async with s.host.engine.connect() as conn:
        return [dict(r) for r in (await conn.execute(select(feedback).where(
            feedback.c.client_id == s.host.settings.client_id).order_by(feedback.c.created_at))).mappings().all()]


@postgres
def test_a_customer_owner_reads_and_acts_on_their_own_agents_conversations(api_db, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOGAMI_GOOGLE_OPEN_SIGNUP", "1")
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    root, extra = owner_client(tmp_path)
    served = Served()

    async def scenario() -> dict:
        async with owner_studio(settings_for(api_db, tmp_path, root), root, [Text("We open at nine."), Text("Closed on Sunday."), Text("Spare.")], extra) as s:
            browser = await signed_in(s, NEWCOMER)
            owner = await customer(s, NEWCOMER)
            made = await browser.post("/api/workspaces", json={})
            assert made.status_code == 201, made.text
            wid = made.json()["workspace_id"]
            run_id = await try_and_runs_turn(s, owner, wid, "When do you open?")
            second = await try_and_runs_turn(s, owner, wid, "And on Sunday?")
            first, last = period_days("this_week", s.kernel.clock().astimezone(timezone.utc).date())
            served_agent(served, first, last)
            base = f"/api/workspaces/{wid}/conversations"
            seen = {"wid": wid, "run_id": run_id, "second": second, "owner": owner}
            async with live(tmp_path, s, wid, served):
                seen["list"] = await browser.get(base)
                seen["tagged"] = await browser.get(f"{base}?tag=hours")
                seen["test_detail"] = await browser.get(f"{base}/test/agent:{wid}")
                seen["calls"] = await browser.get(f"{base}/test/agent:{wid}/turns/{run_id}/calls")
                seen["live_detail"] = await browser.get(f"{base}/live/{SESSION}")
                seen["numbers"] = await browser.get(f"{base}/numbers?period=this_week")
                seen["raise"] = await browser.post(f"{base}/test/agent:{wid}/import",
                                                   json={"run_id": run_id, "proper_answer": "We open at nine, Monday to Saturday."})
                seen["raise_live"] = await browser.post(f"{base}/live/{SESSION}/import", json={"run_id": "run-live-1"})
                seen["file"] = await browser.post(f"{base}/raised-file", json={"content": FILE})
                seen["flag"] = await browser.post("/api/feedback/flag", json={"message_id": second, "proper_answer": "Closed on Sundays."})
                seen["digest"] = await browser.get("/api/home/digest?period=this_week")
                seen["live_inbox"] = await browser.get("/api/live-inbox")
                seen["decide"] = await browser.post(f"/api/workspaces/{wid}/live-approvals/apr_1",
                                                    json={"decision": "approve", "revision": 0, "digest": DIGEST})
                seen["notices"] = await browser.get(f"/api/workspaces/{wid}/live-notices")
                seen["switch"] = await browser.get(f"/api/feedback/settings?workspace_id={wid}")
                seen["review"] = await browser.get(f"/api/feedback/review?workspace_id={wid}")
            seen["rows"] = await feedback_rows(s)
            await browser.aclose()
            return seen

    seen = on_the_host(root, scenario())
    wid, owner = seen["wid"], seen["owner"]
    for name in ("list", "tagged", "test_detail", "calls", "live_detail", "numbers", "digest", "live_inbox", "decide", "notices",
                 "switch", "review"):
        assert seen[name].status_code == 200, (name, seen[name].status_code, seen[name].text)
    for name in ("raise", "raise_live", "file", "flag"):
        assert seen[name].status_code == 201, (name, seen[name].status_code, seen[name].text)
    listed = seen["list"].json()
    assert {row["source"] for row in listed["items"]} == {"test", "live"}, "the owner's Try & runs chat and the live agent's"
    assert listed["live"]["state"] == "ok" and listed["test"]["state"] == "ok"
    assert seen["live_detail"].json()["conversation"]["session_id"] == SESSION
    assert seen["numbers"].json()["numbers"]["conversations"] == 4
    [agent] = seen["digest"].json()["agents"]
    assert (agent["workspace_id"], agent["state"], agent["numbers"]["conversations"]) == (wid, "measured", 4)
    inbox = seen["live_inbox"].json()
    assert inbox["staff"] is True and [one["workspace_id"] for one in inbox["agents"]] == [wid]
    assert seen["decide"].json()["outcome"] == "decided"
    # the items are the owner's, of their workspace; "staff" as a giver is the client's own act, the owner's here
    by_run = {row["run_id"]: row for row in seen["rows"]}
    raised = by_run[seen["run_id"]]
    assert (raised["rating"], raised["giver_kind"], raised["subject_id"], raised["workspace_id"]) == ("flag", "staff", owner.subject_id, wid)
    assert raised["origin"]["raised"] is True
    assert by_run["live:run-live-1"]["subject_id"] == owner.subject_id
    assert (by_run[seen["second"]]["rating"], by_run[seen["second"]]["workspace_id"]) == ("flag", wid)
    assert {"file:run_a", "file:run_b", "file:run_c"} <= set(by_run)
    assert all(row["tenant_id"] == owner.tenant_id for row in seen["rows"])


@postgres
def test_nobody_but_the_owner_reaches_them(api_db, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOGAMI_GOOGLE_OPEN_SIGNUP", "1")
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    root, extra = owner_client(tmp_path)
    served = Served()

    async def scenario() -> dict:
        async with owner_studio(settings_for(api_db, tmp_path, root), root, [Text("We open at nine."), Text("Spare.")], extra) as s:
            browser = await signed_in(s, NEWCOMER)
            owner = await customer(s, NEWCOMER)
            wid = (await browser.post("/api/workspaces", json={})).json()["workspace_id"]
            run_id = await try_and_runs_turn(s, owner, wid, "When do you open?")
            stranger = await signed_in(s, STRANGER)
            # a service principal that owns a workspace of its own: ownership alone never opens these routes to it
            service = Principal(client_id=owner.client_id, tenant_id=owner.tenant_id, subject_id="svc1", kind=PrincipalKind.SERVICE,
                                scopes=frozenset({"text.read"}))
            service_wid = s.products.create(service)
            first, last = period_days("this_week", s.kernel.clock().astimezone(timezone.utc).date())
            served_agent(served, first, last)
            unknown = "ws_000000000000"
            seen: dict = {"wid": wid}
            callers = {"stranger": (stranger, {}), "other_staff": (s.client, STAFF), "team": (s.client, bearer(TEAM_TOKEN)),
                       "widget": (s.client, bearer(WIDGET_TOKEN)), "planted": (s.client, bearer("akt-planted-1d3c5b7a9e8f6d4c2b0a1e3c5d7f9b8a"))}

            def routes(ws: str) -> list[tuple[str, str, dict | None]]:
                base = f"/api/workspaces/{ws}/conversations"
                return [("GET", base, None), ("GET", f"{base}/numbers", None), ("GET", f"{base}/test/agent:{ws}", None),
                        ("GET", f"{base}/live/{SESSION}", None), ("GET", f"{base}/test/agent:{ws}/turns/{run_id}/calls", None),
                        ("POST", f"{base}/test/agent:{ws}/import", {"run_id": run_id, "proper_answer": "Planted."}),
                        ("POST", f"{base}/live/{SESSION}/import", {}), ("POST", f"{base}/raised-file", {"content": FILE}),
                        ("POST", f"/api/workspaces/{ws}/live-approvals/apr_1", {"decision": "approve", "revision": 0, "digest": DIGEST}),
                        ("GET", f"/api/workspaces/{ws}/live-notices", None), ("GET", f"/api/feedback/settings?workspace_id={ws}", None),
                        ("GET", f"/api/feedback/review?workspace_id={ws}", None)]

            async def call(client, headers, method, path, body):
                return await (client.get(path, headers=headers) if method == "GET" else client.post(path, headers=headers, json=body))

            async with live(tmp_path, s, wid, served):
                for name, (client, headers) in callers.items():
                    seen[name] = [await call(client, headers, *route) for route in routes(wid)]
                    seen[name + "_digest"] = await client.get("/api/home/digest", headers=headers)
                    seen[name + "_inbox"] = await client.get("/api/live-inbox", headers=headers)
                    seen[name + "_flag"] = await client.post("/api/feedback/flag", headers=headers, json={"message_id": run_id})
                seen["unknown"] = [await call(stranger, {}, *route) for route in routes(unknown)]
                seen["service"] = [await call(s.client, bearer(SERVICE_TOKEN), *route) for route in routes(service_wid)]
                seen["service_digest"] = await s.client.get("/api/home/digest", headers=bearer(SERVICE_TOKEN))
                seen["service_inbox"] = await s.client.get("/api/live-inbox", headers=bearer(SERVICE_TOKEN))
                seen["owner_account_switch"] = await browser.get("/api/feedback/settings")
                seen["owner_account_switch_put"] = await browser.put("/api/feedback/settings", json={"scope": "deployment", "enabled": False})
                seen["served_calls"] = list(served.calls)
            seen["rows"] = await feedback_rows(s)
            for each in (browser, stranger):
                await each.aclose()
            return seen

    seen = on_the_host(root, scenario())
    wid = seen["wid"]
    for name in ("stranger", "other_staff", "team"):
        for index, (refused, unknown) in enumerate(zip(seen[name], seen["unknown"])):
            assert refused.status_code == 404, (name, index, refused.status_code, refused.text)
            assert refused.content == unknown.content, (name, index, "a foreign workspace answers as an unknown one")
        digest, inbox = seen[name + "_digest"], seen[name + "_inbox"]
        assert digest.status_code == 200 and wid not in digest.text, (name, "the digest never lists another person's agent")
        assert inbox.status_code == 200 and wid not in inbox.text, (name, "nor does the live Inbox")
        assert seen[name + "_flag"].status_code in (403, 404), (name, "another person's answer is never flagged")
    for name in ("widget", "planted"):
        assert all(refused.status_code == 401 for refused in seen[name]), name
        assert seen[name + "_digest"].status_code == seen[name + "_inbox"].status_code == seen[name + "_flag"].status_code == 401
    assert [refused.status_code for refused in seen["service"]] == [403] * len(seen["service"]), \
        "a service principal is refused even on a workspace it owns"
    assert seen["service_digest"].status_code == 403 and seen["service_inbox"].json() == {
        "agents": [], "count": 0, "staff": False, "left_out": 0}
    assert seen["owner_account_switch"].status_code == seen["owner_account_switch_put"].status_code == 403, \
        "the account-wide feedback switch stays the client staff's"
    assert seen["served_calls"] == [], "no refused request reached the served agent"
    assert seen["rows"] == [], "a refused import, file or flag wrote nothing"

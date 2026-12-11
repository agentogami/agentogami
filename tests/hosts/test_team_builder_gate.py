"""Team builders: the deny-by-default gate (`hosts/team_roles.py`, `Authenticator.authenticate`) on the real host and Postgres.

A builder signs in with their own Google session and acts as the account (the owner's principal), so the gate is what keeps the
owner's things the owner's. Tested by its attacks:
- the sweep: every route of `create_app` is classified (builder, owner-only or no session), and a builder's and a member's request on
  EVERY route is let through or refused exactly as the classification says (the member sweep the code cites did not exist before);
- a builder on each owner-only route (export, the download that runs an agent elsewhere, developer keys, the account's provider keys
  and defaults, deletion, copies and offers, policy, the admin area) is 403 `owner_only`, nothing is written, and the refusal is in
  the log with the person's id, never the email;
- a host plugin's route is owner-only for builders unless the plugin opts it in;
- the shared token of a self-hosted install is the owner on every route, also with builders in the account; the owner's own session
  is never refused;
- a builder sees and continues the owner's workspaces; their writes are logged with the person id and the route template.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from developer_harness import PUBLIC, SECRET
from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_admin_people import BOSS, ORIGIN, people_client, run, served
from test_api import ALICE, OPS, api_db, no_network  # noqa: F401 (fixtures)

from agentogami.contracts import Scope
from agentogami.hosts import services, team_roles
from agentogami.hosts.auth import MemberRefused, OwnerOnly
from agentogami.hosts.identity_registry import TEAM_INVITES_VAR, invite_account, person_id
from agentogami.kernel.policy import account_members, google_invites

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
PAT, MIA, ZED = "pat@example.com", "mia@example.com", "zed@example.com"   # the owner, a builder, a member
SAFE = {"Origin": ORIGIN}
PLUGIN = "team_gate_plugin_probe"


@pytest.fixture
def everything_on(monkeypatch, tmp_path_factory):
    """Team invites, copies, Go live with the developer platform's gateway: the most routes `create_app` mounts."""
    spool = tmp_path_factory.mktemp("spool")
    for name, value in {TEAM_INVITES_VAR: "1", "AGENTOGAMI_AGENT_COPY": "1", "AGENTOGAMI_GOLIVE_DIR": str(spool),
                        "AGENTOGAMI_SECRET_DEVELOPER_GATEWAY": SECRET, "AGENTOGAMI_PUBLIC_URL": PUBLIC}.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def plugin(monkeypatch):
    """An installed host plugin with two routes behind the person's sign-in: one opted in for builders, one not."""
    from agentogami.hosts.api import bearer

    module = ModuleType(PLUGIN)

    def mount(app, *, kernel, authenticator, billing=None):
        router = APIRouter()
        signed_in = Depends(bearer(authenticator))

        @router.post("/api/plugin-probe/keys")
        async def make_key(principal=signed_in) -> dict:
            module.written.append(principal.tenant_id)
            return {"made": True}

        @router.get("/api/plugin-probe/balance")
        async def balance(principal=signed_in) -> dict:
            return {"balance": 1}

        app.include_router(router)
        team_roles.allow_builders(app, "GET", "/api/plugin-probe/balance")

    module.mount, module.written = mount, []
    monkeypatch.setitem(sys.modules, PLUGIN, module)
    monkeypatch.setattr(services, "_entries", lambda: (services.ServiceEntry("host:probe", f"{PLUGIN}:mount"),))
    return module


async def seed(api, *, owners=(PAT,), builders=(MIA,), members=(ZED,), account=None) -> None:
    """Panel people `owners` (each their own account) and, in the first owner's account (or `account`), the accepted rows."""
    team = account or invite_account(owners[0])
    async with api.host.engine.begin() as conn:
        await conn.execute(text("DELETE FROM account_members"))
    async with api.host.units(Scope.system("t1")) as uow:
        for email in owners:
            await google_invites.add_invite(uow, client_id="t1", email=email, account=invite_account(email), admin=False,
                                            invited_by="boss", invited_at=NOW)
        for email, role in [*((e, "builder") for e in builders), *((e, "member") for e in members)]:
            await account_members.invite(uow, client_id="t1", account=team, email=email, member=invite_account(email),
                                         invited_by=team, now=NOW, role=role)
    for email in (*builders, *members):
        async with api.host.units(Scope.system("t1")) as uow:
            assert await account_members.accept(uow, client_id="t1", account=team, email=email, now=NOW + timedelta(minutes=1))


@asynccontextmanager
async def team_host(api_db, tmp, root, **seeded):
    async with served(api_db, tmp, root) as api:
        await seed(api, **seeded)
    async with served(api_db, tmp, root, clean=False) as api:   # the start-up read holds the rows
        yield api


# --- the template the gate reads --------------------------------------------------------------------------------------------


def test_the_gate_reads_the_template_the_sweep_enumerates_also_through_nested_prefixes() -> None:
    seen: list = []

    async def probe(request: __import__("fastapi").Request):
        seen.append(team_roles.route_of(request))

    inner = APIRouter(prefix="/inner")
    inner.add_api_route("/x/{a}", lambda a: {}, dependencies=[Depends(probe)])
    outer = APIRouter(prefix="/api")
    outer.add_api_route("/y/{rest:path}", lambda rest: {}, methods=["POST"], dependencies=[Depends(probe)])
    outer.include_router(inner, prefix="/nest")
    app = FastAPI()
    app.include_router(outer)
    app.add_api_route("/top/{c}", lambda c: {}, dependencies=[Depends(probe)])
    client = TestClient(app)
    assert client.get("/api/nest/inner/x/1").status_code == client.post("/api/y/a/b").status_code == client.get("/top/2").status_code == 200
    enumerated = {(method, route.path) for route in iter_route_contexts(app.routes) for method in (route.methods or ())}
    assert seen == [("GET", "/api/nest/inner/x/{a}"), ("POST", "/api/y/{rest:path}"), ("GET", "/top/{c}")]
    assert set(seen) <= enumerated
    assert team_roles.route_of(SimpleNamespace(headers={})) is None, "no scope: unreadable, so a builder is refused"


# --- the sweep --------------------------------------------------------------------------------------------------------------


def routes_of(app) -> set[tuple[str, str]]:
    found = set()
    for route in iter_route_contexts(app.routes):
        path = getattr(route, "path", None)
        if not isinstance(path, str):
            continue
        for method in (getattr(route, "methods", None) or {"*"}):
            if method not in ("HEAD", "OPTIONS"):
                found.add((method, path))
    return found


def fill(path: str) -> str:
    def value(match):
        name = match["name"].split(":")[0]
        if name == "path" or name == "subpath" or name == "rest":
            return "a.txt"
        if name in ("person", "account_ref"):
            return "0" * 16
        return "x1"
    return re.sub(r"\{(?P<name>[^}]+)\}", value, path).replace("/v{version}", "/v1")


class Recorder:
    """Every outcome of `authenticate`, by the route the request matched."""

    def __init__(self, authenticator) -> None:
        self.calls: dict[tuple[str, str] | None, list[str]] = {}
        real = authenticator.authenticate

        def recorded(request, **kw):
            where = team_roles.route_of(request)
            try:
                found = real(request, **kw)
            except Exception as error:
                self.calls.setdefault(where, []).append(type(error).__name__)
                raise
            self.calls.setdefault(where, []).append("ok")
            return found

        authenticator.authenticate = recorded


async def sweep(browser: httpx.AsyncClient, routes) -> None:
    last = {("POST", "/api/account/team/leave"), ("POST", "/api/auth/logout")}   # they end the session: not swept
    for method, path in sorted(routes - last):
        if method == "*":
            continue
        body = {"json": {}} if method in ("POST", "PUT", "PATCH") else {}
        try:
            await asyncio.wait_for(browser.request(method, fill(path), headers=SAFE, **body), timeout=10)
        except asyncio.TimeoutError:
            pass   # a stream that answered: what matters is what authenticate decided, recorded before


def test_every_route_is_classified_once_and_each_role_is_let_through_exactly_where_the_classification_says(
        api_db, tmp_path_factory, everything_on, plugin) -> None:
    tmp = tmp_path_factory.mktemp("sweep")
    root = people_client(tmp)

    async def scenario():
        async with team_host(api_db, tmp, root) as api:
            from agentogami.hosts.api import create_app
            from agentogami.hosts.sandbox_files import sandbox_files_router
            # the routers this harness does not mount: knowledge (a client with it), a door's sandbox files
            with_knowledge = create_app(api.kernel, api.authenticator, knowledge=SimpleNamespace(store=None))
            sandbox = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
            sandbox.include_router(sandbox_files_router(api.kernel, api.authenticator, SimpleNamespace()))
            routes = routes_of(api.app) | routes_of(with_knowledge) | routes_of(sandbox)
            recorder = Recorder(api.authenticator)
            builder, member, owner = await api.browser(MIA), await api.browser(ZED), await api.browser(PAT)
            seen = {}
            for name, browser in (("builder", builder), ("member", member), ("owner", owner)):
                recorder.calls.clear()
                await sweep(browser, routes_of(api.app))
                seen[name] = dict(recorder.calls)
            return routes, seen

    routes, seen = run(root, scenario())
    plugin_routes = {("POST", "/api/plugin-probe/keys"), ("GET", "/api/plugin-probe/balance")}
    sets = {"builder": team_roles.BUILDER_ROUTES, "owner-only": team_roles.OWNER_ONLY_ROUTES, "no session": team_roles.NO_SESSION_ROUTES}
    unclassified = sorted(route for route in routes - plugin_routes if not any(route in s for s in sets.values()))
    assert unclassified == [], f"classify these in hosts/team_roles.py: {unclassified}"
    for a, b in (("builder", "owner-only"), ("builder", "no session"), ("owner-only", "no session")):
        assert not sets[a] & sets[b], (a, b, sorted(sets[a] & sets[b]))
    assert team_roles.MEMBER_ROUTES <= team_roles.BUILDER_ROUTES
    assert team_roles.BUILDER_ROUTES - {("PATCH", "/api/account/team/{person}")} <= routes, \
        f"listed but not served: {sorted(team_roles.BUILDER_ROUTES - routes)}"
    assert len(routes) >= 240 and plugin_routes <= routes

    allowed = {"builder": team_roles.BUILDER_ROUTES | {("GET", "/api/plugin-probe/balance")}, "member": team_roles.MEMBER_ROUTES}
    refusal = {"builder": OwnerOnly.__name__, "member": MemberRefused.__name__}
    for role in ("builder", "member"):
        wrong_refusals = sorted(str(route) for route, outcomes in seen[role].items()
                                if route in allowed[role] and refusal[role] in outcomes)
        let_through = sorted(str(route) for route, outcomes in seen[role].items() if route not in allowed[role] and "ok" in outcomes)
        assert wrong_refusals == [], (role, "refused on its own routes", wrong_refusals)
        assert let_through == [], (role, "let through elsewhere", let_through)
        assert len(seen[role]) >= 150, (role, len(seen[role]))   # the sweep reached the gate on most routes
    assert sum("ok" in outcomes for outcomes in seen["builder"].values()) >= 100, "a builder builds on most routes"
    assert not any(name in outcomes for outcomes in seen["owner"].values() for name in refusal.values()), "the owner is never refused"


# --- the attacks on owner-only routes -----------------------------------------------------------------------------------------


async def written(api) -> list:
    """Every row an owner-only route may write: nothing written means this is unchanged."""
    out = []
    async with api.host.engine.connect() as conn:
        for table in ("developer_keys", "tenant_provider_credentials", "workspace_model_defaults", "account_members",
                      "google_invites"):
            exists = (await conn.execute(text("SELECT to_regclass(:t)"), {"t": table})).scalar_one()
            out.append((table, None if exists is None else [tuple(r) for r in await conn.execute(text(f"SELECT * FROM {table}"))]))
    return out


def owner_only(response: httpx.Response) -> bool:
    """The builder's 403: the code Studio words, and a sentence that names the next step (ask the account's owner)."""
    return (response.status_code == 403 and response.json().get("code") == "owner_only"
            and response.json().get("detail") == "Only the account's owner can do this. Ask the account's owner to do it for you.")


def test_a_builder_builds_with_the_owner_and_is_refused_and_recorded_on_every_owner_only_route(
        api_db, tmp_path_factory, everything_on, plugin, caplog) -> None:
    tmp = tmp_path_factory.mktemp("attacks")
    root = people_client(tmp)

    async def scenario():
        async with team_host(api_db, tmp, root) as api:
            pat, mia = await api.browser(PAT), await api.browser(MIA)
            ws = (await pat.post("/api/workspaces", headers=SAFE, json={})).json()["workspace_id"]
            # the working path: the builder sees the owner's workspace and works in it; the owner sees the builder's
            listed = (await mia.get("/api/workspaces")).json()
            mine = (await mia.post("/api/workspaces", headers=SAFE, json={})).json()["workspace_id"]
            assert (await mia.get(f"/api/workspaces/{ws}/status")).status_code == 200
            owners_view = {w["workspace_id"] for w in (await pat.get("/api/workspaces")).json()["workspaces"]}
            before = await written(api)
            folder = sorted(p.relative_to(tmp) for p in tmp.rglob("*") if "spool" not in p.parts)
            attacks = [("POST", f"/api/workspaces/{ws}/export", {}), ("GET", f"/api/workspaces/{ws}/designer/download", None),
                       ("POST", f"/api/workspaces/{ws}/designer/download/build", {}),
                       ("GET", f"/api/workspaces/{ws}/designer/download/file", None),
                       ("POST", f"/api/workspaces/{ws}/developer-keys", {"name": "k"}),
                       ("DELETE", f"/api/workspaces/{ws}/developer-keys/abcdefabcdef", None),
                       ("PUT", "/api/providers/openai/key", {"api_key": "sk-planted-builder-key-0000000000"}),
                       ("DELETE", "/api/providers/openai/key", None), ("PUT", "/api/providers/defaults", {"billing_mode": "byok"}),
                       ("POST", "/api/providers/test", {"provider_id": "ollama", "base_url": "http://10.0.0.9:11434"}),
                       ("POST", "/api/providers/ollama/discover", {"base_url": "http://10.0.0.9:11434"}),
                       ("GET", f"/api/workspaces/{ws}/deletion", None), ("DELETE", f"/api/workspaces/{ws}", None),
                       ("POST", f"/api/workspaces/{ws}/copies", {}), ("POST", f"/api/workspaces/{ws}/copies/preview", {}),
                       ("GET", "/api/copy-offers", None), ("POST", "/api/copy-offers/x1/accept", {}),
                       ("POST", "/api/policy/revisions", {}), ("GET", "/api/admin/people", None),
                       ("GET", "/api/admin/system", None), ("POST", "/api/plugin-probe/keys", {})]
            answers = {(m, p): await mia.request(m, p, headers=SAFE, **({} if b is None else {"json": b})) for m, p, b in attacks}
            refused = {key: owner_only(answer) for key, answer in answers.items()}
            after = await written(api)
            still = {w["workspace_id"] for w in (await pat.get("/api/workspaces")).json()["workspaces"]}
            folder_after = sorted(p.relative_to(tmp) for p in tmp.rglob("*") if "spool" not in p.parts)
            owner_deletion = await pat.get(f"/api/workspaces/{ws}/deletion")
            balance = await mia.get("/api/plugin-probe/balance")
            return (listed, ws, mine, owners_view, refused, before == after, folder == folder_after, still, owner_deletion,
                    balance, plugin.written)

    with caplog.at_level(logging.INFO):
        (listed, ws, mine, owners_view, refused, unchanged, same_files, still, owner_deletion, balance,
         plugin_written) = run(root, scenario())
    assert ws in {w["workspace_id"] for w in listed["workspaces"]}, "a builder sees the owner's workspaces"
    assert mine in owners_view, "and what a builder makes is the account's"
    assert [key for key, ok in refused.items() if not ok] == [], "every owner-only route refuses a builder 403 owner_only"
    assert unchanged and same_files and ws in still, "nothing was written, nothing deleted"
    assert owner_deletion.status_code == 200, "the owner's own session is not refused"
    assert balance.status_code == 200 and plugin_written == [], "a plugin route opted in is a builder's; one not opted in writes nothing"
    lines = [r.getMessage() for r in caplog.records]
    refusals = [line for line in lines if line.startswith("team: owner-only route refused")]
    assert len(refusals) >= len(refused) and all(f"person={person_id(MIA)}" in line for line in refusals)
    assert any("DELETE /api/workspaces/{ws_id}" in line for line in refusals), "the route template, not the path, is logged"
    assert not any(MIA in line or PAT in line for line in lines), "no email in any log line"
    writes = [line for line in lines if line.startswith("team: request")]
    assert any(f"person={person_id(MIA)} role=builder POST /api/workspaces" in line for line in writes), writes
    assert any(f"person={person_id(PAT)} role=owner POST /api/workspaces" in line for line in writes), \
        "the owner's writes in a team account are logged too"


def test_the_shared_token_is_the_owner_everywhere_and_a_self_hosted_owner_on_the_deployments_account_has_builders(
        api_db, tmp_path_factory, monkeypatch) -> None:
    """Self-host: the owner signs in with Google as the shared token's own account and grant (the deployment's client id, `t1` here),
    so the agents built with the token stay theirs, and invites builders. The token stays the owner on owner-only routes."""
    monkeypatch.setenv(TEAM_INVITES_VAR, "1")
    tmp = tmp_path_factory.mktemp("selfhost")
    owner = {"email": "al@example.com", "account": "t1", "user": "u1", "scopes": ["text.read"]}   # alice's token, same grant

    def edit(deploy):
        deploy["identity"]["google"]["allow"] = [BOSS, owner]

    root = people_client(tmp, extra=edit)

    async def scenario():
        async with team_host(api_db, tmp, root, owners=(), builders=(MIA,), members=(), account="t1") as api:
            ws = (await api.client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            mia = await api.browser(MIA)
            seen = {w["workspace_id"] for w in (await mia.get("/api/workspaces")).json()["workspaces"]}
            token = await api.client.get(f"/api/workspaces/{ws}/deletion", headers=ALICE)
            builder = await mia.get(f"/api/workspaces/{ws}/deletion")
            session = (await mia.get("/api/auth/session")).json()
            return ws, seen, token, builder, session

    ws, seen, token, builder, session = run(root, scenario())
    assert ws in seen, "the builder works on what the token built"
    assert token.status_code == 200, "the token is the owner on an owner-only route, builders or not"
    assert owner_only(builder)
    assert (session["role"], session["team_owner_email"]) == ("builder", "al@example.com")


# --- billing: the balance is a builder's read, every other billing route the owner's ----------------------------------------

BILLING_PROBES = (("GET", "/status"), ("POST", "/checkout"), ("POST", "/portal"), ("GET", "/affiliate"), ("POST", "/change-plan"))


def billing_router(authenticator) -> APIRouter:
    """Billing routes behind the person's session, as either billing mounts them (none opts anything in for builders)."""
    from agentogami.hosts.api import bearer

    router = APIRouter(prefix="/api/billing")
    signed_in = Depends(bearer(authenticator))
    for method, path in BILLING_PROBES:
        router.add_api_route(path, lambda principal=signed_in: {"ok": True}, methods=[method])
    return router


@pytest.mark.parametrize("source", ["built-in", "plugin"])
def test_a_builder_reads_the_balance_of_either_billing_and_is_refused_every_other_billing_route(
        api_db, tmp_path_factory, monkeypatch, everything_on, source) -> None:
    """The billing routes come from the engine's own module or from a host plugin that brings billing (`hosts/services.py`); neither
    lists them for builders. `create_app` opens the balance read (`team_roles.BILLING_BUILDER_ROUTES`) whenever the host has billing,
    so a builder reads it either way; checkout, the portal, plan changes and the affiliate routes are 403 `owner_only` and logged."""
    from agentogami.hosts import billing as billing_host
    from agentogami.hosts.api import create_app

    if source == "built-in":
        monkeypatch.setattr(billing_host, "billing_routers", lambda billing, authenticator, **_: [(billing_router(authenticator), [])])
        monkeypatch.setattr(billing_host, "billing_error_handlers", lambda: {})
    else:
        module = ModuleType(PLUGIN)
        module.billing_for = lambda kernel: None
        module.mount = lambda app, *, kernel, authenticator, billing=None: app.include_router(billing_router(authenticator))
        monkeypatch.setitem(sys.modules, PLUGIN, module)
        monkeypatch.setattr(services, "_entries", lambda: (services.ServiceEntry("host:billing", f"{PLUGIN}:mount"),))
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with team_host(api_db, tmp, root) as api:
            billing = SimpleNamespace(service=None, welcome=None, kernel=api.kernel, client_id="t1")
            app = create_app(api.kernel, api.authenticator, billing=billing)
            builder = await api.browser(MIA)
            owner = await api.browser(PAT)
            seen = {}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
                for who, browser in (("builder", builder), ("owner", owner)):
                    client.cookies = browser.cookies
                    for method, path in BILLING_PROBES:
                        answer = await client.request(method, "/api/billing" + path, headers=SAFE)
                        seen[(who, method, path)] = (answer.status_code, answer.json().get("code"))
            return seen

    with caplog_records() as records:
        seen = run(root, scenario())
    assert seen[("builder", "GET", "/status")] == (200, None), "the balance, whichever billing mounted it"
    for method, path in BILLING_PROBES[1:]:
        assert seen[("builder", method, path)] == (403, "owner_only"), (method, path)
        assert seen[("owner", method, path)] == (200, None), (method, path)
    assert sum("owner-only route refused" in line and "/api/billing/" in line for line in records) == len(BILLING_PROBES) - 1


@contextmanager
def caplog_records():
    """The `agentogami.hosts.auth` log lines while the block runs (a fixture-free caplog: the scenario runs in its own loop)."""
    lines: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    handler, log = Keep(level=logging.INFO), logging.getLogger("agentogami.hosts.auth")
    log.addHandler(handler)
    old = log.level
    log.setLevel(logging.INFO)
    try:
        yield lines
    finally:
        log.removeHandler(handler)
        log.setLevel(old)


def fake_billing_library(monkeypatch, accounts: dict[str, str | None], seen: list) -> None:
    """The billing library's modules as far as `hosts/billing.billing_routers` imports them, with a recording status call: like the
    library, `GET /status` stores the email it is handed on the account when it differs (`accounts`), and records what it got."""
    from dataclasses import dataclass

    from fastapi import Depends as Dep

    @dataclass(frozen=True)
    class AccountRef:
        account_id: str
        email: str | None = None

    def billing_router(service, get_account, *, prefix, include_webhook=True):
        router = APIRouter(prefix=prefix)

        @router.get("/status")
        async def status(account=Dep(get_account)) -> dict:
            seen.append(account)
            if account.email is not None and accounts.get(account.account_id) != account.email:
                accounts[account.account_id] = account.email
            return {"account": account.account_id}

        return router

    def growth_router(service, get_account, require_admin, *, prefix, get_optional_account=None):
        return APIRouter(prefix=prefix)

    class BillingError(Exception):
        http_status = 400

    modules = {"billingkit": ModuleType("billingkit"), "billingkit.contrib": ModuleType("billingkit.contrib"),
               "billingkit.contrib.fastapi": ModuleType("billingkit.contrib.fastapi"), "billingkit.errors": ModuleType("billingkit.errors")}
    modules["billingkit.contrib"].AccountRef = AccountRef
    modules["billingkit.contrib.fastapi"].billing_router = billing_router
    modules["billingkit.contrib.fastapi"].growth_router = growth_router
    modules["billingkit.errors"].BillingError = BillingError
    modules["billingkit.errors"].WebhookSignatureError = type("WebhookSignatureError", (Exception,), {})
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)


def test_a_builders_balance_read_hands_billing_the_owners_email_never_the_builders(
        api_db, tmp_path_factory, monkeypatch, everything_on) -> None:
    """Review finding 1: the built-in billing's account dependency put the session's email on the account, and a builder's session
    holds the builder's own address, so one balance read made the builder the account's billing contact. Through the real
    `billing_routers` `current_account` (`billing_port.billing_email`), the library gets the owner's email for a builder too, and the
    stored account email stays the owner's."""
    from agentogami.hosts.api import create_app

    accounts: dict[str, str | None] = {}
    seen: list = []
    fake_billing_library(monkeypatch, accounts, seen)
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def welcome(tenant_id: str) -> bool:
        return True

    async def scenario():
        async with team_host(api_db, tmp, root) as api:
            billing = SimpleNamespace(service=None, welcome=welcome, kernel=api.kernel, client_id="t1",
                                      click_limiter=None)
            app = create_app(api.kernel, api.authenticator, billing=billing)
            answers = []
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
                for email in (PAT, MIA, MIA):
                    client.cookies = (await api.browser(email)).cookies
                    answers.append((await client.get("/api/billing/status")).status_code)
            return answers

    answers = run(root, scenario())
    account = "acct:" + invite_account(PAT)
    assert answers == [200, 200, 200]
    assert [ref.email for ref in seen] == [PAT, PAT, PAT], "the builder's reads carry the owner's email"
    assert [ref.account_id for ref in seen] == [account] * 3
    assert accounts == {account: PAT}, "the account's billing email is still the owner's"


def test_billing_email_is_none_unless_the_gate_named_the_person() -> None:
    from agentogami.hosts.auth import SessionPerson
    from agentogami.hosts.billing_port import billing_email

    def request(person=None):
        return SimpleNamespace(state=SimpleNamespace(**({} if person is None else {"team_person": person})))

    session = SimpleNamespace(email=MIA)
    owners = lambda *emails: SimpleNamespace(owners_of=lambda account: [SimpleNamespace(email=e) for e in emails])
    auth = lambda registry, signed=True: SimpleNamespace(google=SimpleNamespace(session_of=lambda r: session if signed else None),
                                                        registry=registry)
    builder = SessionPerson(MIA, "builder", "u-x")
    assert billing_email(request(builder), auth(owners(PAT))) == PAT
    assert billing_email(request(builder), auth(owners())) is None, "no owner: no email"
    assert billing_email(request(builder), auth(owners(PAT, ZED))) is None, "two owners: not certain"
    assert billing_email(request(builder), auth(None)) is None
    assert billing_email(request(SessionPerson(MIA, "member", "u-x")), auth(owners(PAT))) == PAT
    assert billing_email(request(), auth(owners(PAT))) is None, "a session the gate named no person for"
    assert billing_email(request(SessionPerson(MIA, "owner", "u-x")), auth(owners(PAT))) == MIA
    assert billing_email(request(SessionPerson(PAT, "owner", "u-x")), auth(owners(PAT))) is None, "a session of someone else"
    assert billing_email(request(builder), auth(owners(PAT), signed=False)) is None, "a token: no email"


# --- team management is the owner's at the gate ------------------------------------------------------------------------------


def test_a_builder_cannot_invite_remove_or_promote_and_the_gate_refuses_and_records_each(
        api_db, tmp_path_factory, everything_on) -> None:
    """Review finding 2: inviting, removing and changing a role were on the builder list, refused only by the handler. They are
    owner-only at the gate now: 403 owner_only, nothing written, the refusal logged."""
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with team_host(api_db, tmp, root) as api:
            builder = await api.browser(MIA)
            before = await written(api)
            answers = [await builder.post("/api/account/team/invites", headers=SAFE,
                                          json={"email": "new@example.com", "request_id": "r1", "role": "builder"}),
                       await builder.delete(f"/api/account/team/{person_id(ZED)}", headers=SAFE),
                       await builder.patch(f"/api/account/team/{person_id(ZED)}", headers=SAFE, json={"role": "builder", "request_id": "r2"}),
                       await builder.patch(f"/api/account/team/{person_id(MIA)}", headers=SAFE, json={"role": "member", "request_id": "r3"})]
            left = (await builder.get("/api/account/team")).status_code
            return answers, before, await written(api), left

    with caplog_records() as records:
        answers, before, after, left = run(root, scenario())
    assert all(owner_only(answer) for answer in answers), [(a.status_code, a.text) for a in answers]
    assert after == before, "nothing written"
    assert left == 200, "the builder still reads the team"
    refused = [line for line in records if "owner-only route refused" in line and "/api/account/team" in line]
    assert len(refused) == 4 and all(f"person={person_id(MIA)}" in line for line in refused), refused


# --- a role is required -------------------------------------------------------------------------------------------------------


def test_a_google_entry_without_a_role_is_refused_not_taken_for_the_owner() -> None:
    """Review finding 3: `_Allowed.role` defaulted to "owner" and the authenticator read a missing role as "owner"."""
    from agentogami.contracts import Principal
    from agentogami.hosts.auth import Authenticator, Unauthorized
    from agentogami.hosts.google_signin import _Allowed

    owner = Principal(client_id="t1", tenant_id="acct1", subject_id="u1", kind="user", scopes=())
    with pytest.raises(TypeError):
        _Allowed(owner, SimpleNamespace())   # no role: cannot be built

    def authenticator(allowed):
        google = SimpleNamespace(who=lambda request, admin=False: (owner, allowed, PAT), session_of=lambda request: None)
        return Authenticator([], google=google)

    request = SimpleNamespace(headers={}, query_params={}, cookies={}, state=SimpleNamespace(), method="GET", scope={})
    for allowed in (SimpleNamespace(principal=owner, identity=None, operator=None),          # no role at all
                    SimpleNamespace(principal=owner, identity=None, operator=None, role=None),
                    SimpleNamespace(principal=owner, identity=None, operator=None, role="admin")):
        with pytest.raises(Unauthorized):
            authenticator(allowed).authenticate(request)
    assert authenticator(SimpleNamespace(principal=owner, identity=None, operator=None, role="owner")).authenticate(request) == owner


def test_a_registry_member_without_a_role_cannot_be_built() -> None:
    """Review follow-up: `Member.role` defaulted to "owner", so a constructor that forgot the role made an owner."""
    from agentogami.contracts import Principal
    from agentogami.hosts.google_signin import _Allowed
    from agentogami.hosts.identity_registry import Member

    owner = Principal(client_id="t1", tenant_id="acct1", subject_id="u1", kind="user", scopes=())
    allowed = _Allowed(owner, SimpleNamespace(), None, role="owner")
    with pytest.raises(TypeError):
        Member("p1", "pat@example.com", "acct1", "u1", False, "deployment", None, None, allowed)   # no role: cannot be built
    assert Member("p1", "pat@example.com", "acct1", "u1", False, "deployment", None, None, allowed, role="owner").role == "owner"


# --- mounted sub-applications --------------------------------------------------------------------------------------------------


def test_a_route_of_a_mounted_sub_app_never_passes_for_a_listed_builder_route() -> None:
    """Review finding 4: inside `app.mount("/plugin", sub)` the inner template lacks the prefix, so an inner `GET /api/workspaces`
    read as the builder route. A request served by a mounted app is unreadable for the gate, so a builder is refused."""
    seen: list = []

    async def probe(request: __import__("fastapi").Request):
        seen.append((team_roles.route_of(request), team_roles.builder_may(request)))

    top, sub = FastAPI(openapi_url=None, docs_url=None, redoc_url=None), FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    top.add_api_route("/api/workspaces", lambda: {}, dependencies=[Depends(probe)])
    sub.add_api_route("/api/workspaces", lambda: {}, dependencies=[Depends(probe)])
    top.mount("/plugin", sub)
    client = TestClient(top)
    assert client.get("/api/workspaces").status_code == client.get("/plugin/api/workspaces").status_code == 200
    assert seen == [(("GET", "/api/workspaces"), True), (None, False)]


def test_the_self_host_stack_forwards_the_team_switches_off_by_default() -> None:
    """The recipe in docs/SELF-HOSTING.md "Team sign-in" sets them in `.env`: the compose file must pass them to the host, empty
    (off) unless set."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    for name in ("AGENTOGAMI_TEAM_INVITES", "AGENTOGAMI_TRUST_PROXY"):
        assert f"{name}: ${{{name}:-}}" in compose, name
        assert f"\n{name}=\n" in (root / ".env.example").read_text(encoding="utf-8"), name
    assert "### Team sign-in: builders and members" in (root / "docs" / "SELF-HOSTING.md").read_text(encoding="utf-8")

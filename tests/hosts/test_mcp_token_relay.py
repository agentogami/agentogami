"""A connection made by sign-in works on a live agent, and the live agent never holds the grant.

The live agent's host asks the platform for the access token of ONE signed-in MCP server (`hosts/mcp_token_relay.py`); the
platform checks the ask against its own copy of the version that workspace serves and the workspace's owner, takes the token
from the owner's grant through the grant's one refresh at a time, seals it to the deployer, and the deployer hands it to the
agent, which keeps it in memory (`hosts/mcp_token_platform.py`, `Deployer._token_live`). Offline: the sign-in server and the MCP
server are `httpx.MockTransport` fakes (tests/hosts/mcp_oauth_fakes.py); the deployer is the real one.

Each attack is refused and recorded: the platform's log names the workspace, the module and the reason (never a token), the
agent's call fails before anything is sent to the server, and nothing reaches the sign-in server."""
import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

from agentogami import client_mcp
from agentogami.adapters.mcp import MCPTransportError, _ResolvedBearer
from agentogami.contracts import SecretRef
from agentogami.hosts import client_mcp as host_mcp
from agentogami.hosts import golive_deployer, golive_reads, mcp_oauth as oauth
from agentogami.hosts.golive_seal import TOKEN_KIND, TOKEN_REF, open_sealed, token_binding
from agentogami.hosts.golive_spool import ReadRequest, read_request_id, utc_now
from agentogami.hosts.mcp_token_platform import LEASE_S, NOT_NAMED, OTHER_OWNER, PlatformTokens
from agentogami.hosts.mcp_token_relay import NO_ANSWER, TokenAnswer, TokenAsk, TokenAsks, TokenRelay, digest_of
from tests.hosts.mcp_oauth_fakes import MCP, REDIRECT, Authenticator, Clock, Service, World
from tests.hosts.test_golive_reads import CLIENT, TOKEN, deployer_for, go_live
from tests.hosts.test_studio_conversations import DeployerThread

REF = "mcp_crm_oauth"
ALICE_OWNER = {"client_id": CLIENT, "tenant_id": "t1", "subject_id": "alice"}
BOB_OWNER = {"client_id": CLIENT, "tenant_id": "t1", "subject_id": "bob"}
CRM = client_mcp.declaration_of(name="crm", url=MCP, owner=ALICE_OWNER, auth_kind="oauth")
CRM2 = client_mcp.declaration_of(name="crm2", url=MCP, owner=ALICE_OWNER, auth_kind="oauth")
BOBS = client_mcp.declaration_of(name="crm", url=MCP, owner=BOB_OWNER, auth_kind="oauth")
M_CRM, M_CRM2, M_BOBS = (client_mcp.module_name(item) for item in (CRM, CRM2, BOBS))
W_ALICE, W_ALICE2, W_BOB, W_CAROL = ("ws_" + digit * 12 for digit in "1234")
PORT = 18470


def run(coro):
    return asyncio.run(coro)


class Platform:
    """The platform's side over memory: the sign-in world, the owner's grant custody and the four workspaces' serving versions
    (alice's two agents name her server; bob's version and carol's (another tenant) name alice's module too, as a forged spec
    would)."""

    def __init__(self, root, *, lifetime=3600):
        self.world, self.clock, self.service, self.people = World(lifetime=lifetime), Clock(), Service(), Authenticator()
        self.specs = {W_ALICE: {M_CRM: CRM}, W_ALICE2: {M_CRM: CRM}, W_BOB: {M_CRM: CRM, M_BOBS: BOBS}, W_CAROL: {M_CRM: CRM}}
        self.owners = {W_ALICE: (CLIENT, "t1", "alice"), W_ALICE2: (CLIENT, "t1", "alice"), W_BOB: (CLIENT, "t1", "bob"),
                       W_CAROL: (CLIENT, "t2", "carol")}

        async def modules_of(state):
            return self.specs.get(state.workspace_id, {})
        root = Path(root or ".")      # a test that serves through a deployer sets its spool here (`live_side`)
        self.tokens = PlatformTokens(root=root, reader=golive_reads.LiveReader(root), client_id=CLIENT, modules_of=modules_of,
                                     custody_of=self.custody, owner_of=self.owners.get, clock=self.clock)

    def custody(self, declaration):
        custody = host_mcp.custody_for(self.service, self.people, declaration).for_declaration(
            declaration, allow_private=False, client_factory=self.world.client)
        custody._clock = self.clock
        return custody

    async def sign_in(self, subject="alice"):
        from urllib.parse import parse_qs, urlsplit
        async with self.world.client() as client:
            address, pending, _ = await oauth.begin(url=MCP, scope=None, redirect_uri=REDIRECT, client=client)
        code = self.world.new_code(parse_qs(urlsplit(address).query)["code_challenge"][0])
        async with self.world.client() as client:
            ready = await oauth.finish(pending=pending, code=code, issuer_param=None, client=client, now=self.clock())
        vault = self.service.vault(self.people_of(subject), REF)
        vault.text, vault.revision = json.dumps(ready), 1

    @staticmethod
    def people_of(subject):
        from tests.hosts.mcp_oauth_fakes import PEOPLE
        return PEOPLE[subject]

    def refreshes(self):
        return len([form for form in self.world.token_forms if form["grant_type"] == "refresh_token"])

    def grant(self):
        return oauth.parse(self.service.vaults[("alice", REF)].text)


def opened(deployer, wid, rid, key, done):
    return open_sealed(done.sealed.encode("ascii"), deployer._credential_key, request_id=rid, workspace_id=wid,
                       export_sha256=token_binding(key), expected={TOKEN_REF: TOKEN_KIND})[TOKEN_REF]


def ask(module, rejected=None):
    return TokenAsk(key=read_request_id()[3:], module=module, rejected=rejected)


class InLoopAgent:
    """The served agent's two relay routes as the deployer's `http` seam, over a real `TokenRelay` in this thread's loop."""

    def __init__(self, relay):
        self.relay, self.calls, self.bodies = relay, [], []

    def __call__(self, method, url, headers=None, body=None, timeout=10, **_):
        self.calls.append((method, url))
        if (headers or {}).get("Authorization") != "Bearer " + TOKEN:
            return 403, None
        if method == "GET" and url == f"http://127.0.0.1:{PORT}/api/mcp-token/asks":
            return 200, TokenAsks(asks=self.relay.asks()).model_dump(mode="json")
        if method == "POST" and url.startswith(f"http://127.0.0.1:{PORT}/api/mcp-token/asks/"):
            self.bodies.append(body)
            answer = TokenAnswer.model_validate(body)
            key = url.rsplit("/", 1)[1]
            return (200, {"key": key, "outcome": answer.outcome}) if self.relay.answer(key, answer) else (404, None)
        return 404, None


class Bridge:
    """The platform and the deployer answering the live agent's asks in this loop: the platform's real `decide`, the deployer's
    real `_token_live` (it opens the seal and posts to the agent). `asked` keeps each ask the platform saw."""

    def __init__(self, platform, deployer, relay, wid=W_ALICE):
        self.platform, self.deployer, self.relay, self.wid = platform, deployer, relay, wid
        self.asked: list[TokenAsk] = []
        self.on = True

    async def run(self, stop):
        while not stop.is_set():
            for item in (self.relay.asks() if self.on else ()):
                self.asked.append(item)
                rid = read_request_id()
                _, done = await self.platform.tokens.decide(self.wid, self.platform.specs[self.wid], item, rid)
                request = ReadRequest(request_id=rid, client_id=CLIENT, workspace_id=self.wid, op="token_done",
                                      requested_at=utc_now(), token_key=item.key, token=done)
                self.deployer._token_live(request, PORT, TOKEN)
            await asyncio.sleep(0.005)


def live_side(platform, tmp_path, *, wait_s=2.0):
    """The served agent's custody of alice's server with a relay, the deployer that serves it and the bridge."""
    relay = TokenRelay(wait_s=wait_s, clock=platform.clock)
    deployer, _, lines = deployer_for(tmp_path, InLoopAgent(relay))
    go_live(deployer, W_ALICE, client=CLIENT, port=PORT)
    deployer.heartbeat()
    platform.tokens.root = deployer.config.spool
    custody = host_mcp._Custody(None, platform.people, (CLIENT, "t1", "alice"), declaration=CRM, relay=relay)
    return relay, deployer, lines, custody, Bridge(platform, deployer, relay)


class McpServer:
    """The client's MCP server: a call with a token the sign-in server issued and did not take back succeeds, else 401."""

    def __init__(self, world, during=None):
        self.world, self.seen, self.during = world, [], during

    async def handle(self, request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        self.seen.append(token)
        if self.during is not None:
            during, self.during = self.during, None
            during()
        return httpx.Response(200, json={"ok": True}) if token in self.world.access_ok else httpx.Response(401)


def tool_client(custody, server):
    """The MCP adapter's own auth over the live custody: the token is resolved for each request, a 401 is told back once."""
    auth = _ResolvedBearer(custody, SecretRef(secret=REF), lambda value: None, on_unauthorized=custody.rejected)
    return httpx.AsyncClient(transport=httpx.MockTransport(server.handle), auth=auth)


# ---- 1. an ask for a server the approved version does not name ------------------------------------------------------------------

def test_an_agent_that_asks_for_a_server_its_serving_version_does_not_name_gets_nothing_and_it_is_recorded(tmp_path, caplog):
    deployer, _, _ = deployer_for(tmp_path)
    deployer.heartbeat()
    platform = Platform(deployer.config.spool)
    run(platform.sign_in())
    caplog.set_level(logging.INFO)
    before = len(platform.world.token_forms)
    for module in (M_CRM2, M_BOBS, "agentogami_mcp_" + "0" * 64):     # her other server, bob's, a module nobody staged
        outcome, done = run(platform.tokens.decide(W_ALICE, platform.specs[W_ALICE], ask(module), read_request_id()))
        assert (outcome, done.outcome, done.sealed, done.message) == ("not_named", "refused", None, NOT_NAMED)
        assert f"the ask for {module} was refused (not_named)" in caplog.text
    assert len(platform.world.token_forms) == before, "nothing reached the sign-in server"
    with pytest.raises(ValueError):
        TokenAsk(key="0" * 32, module="agentogami_conn_" + "0" * 64)      # an ask names a signed-in server's module, nothing else
    with pytest.raises(ValueError):
        TokenAsks.model_validate({"asks": [{"key": "0" * 32, "module": M_CRM, "workspace": W_BOB}]})


# ---- 2. an agent of another workspace or tenant ----------------------------------------------------------------------------------

def test_an_agent_of_another_workspace_or_tenant_never_gets_the_owners_token_and_it_is_recorded(tmp_path, caplog):
    deployer, _, _ = deployer_for(tmp_path)
    deployer.heartbeat()
    platform = Platform(deployer.config.spool)
    run(platform.sign_in())
    caplog.set_level(logging.INFO)
    access = platform.grant()["access"]
    for wid in (W_BOB, W_CAROL):        # their serving versions list alice's module (a forged spec): the owner decides
        outcome, done = run(platform.tokens.decide(wid, platform.specs[wid], ask(M_CRM), read_request_id()))
        assert (outcome, done.outcome, done.sealed, done.message) == ("other_owner", "refused", None, OTHER_OWNER)
        assert f"mcp sign-in relay for {wid}: the ask for {M_CRM} was refused (other_owner)" in caplog.text
    # bob's own server with his own (missing) sign-in: "sign in again", never alice's grant
    outcome, done = run(platform.tokens.decide(W_BOB, platform.specs[W_BOB], ask(M_BOBS), read_request_id()))
    assert (outcome, done.outcome, done.message) == ("sign_in", "refused", oauth.SIGN_IN_AGAIN)
    assert platform.refreshes() == 0 and access not in caplog.text
    # the deployer itself never asks another client's agent: a token read for a workspace live for another client is refused
    go_live(deployer, W_CAROL, client="another-client", port=PORT)
    request = ReadRequest(request_id=read_request_id(), client_id=CLIENT, workspace_id=W_CAROL, op="token_asks",
                          requested_at=utc_now())
    assert deployer._read_live(request) == {"outcome": "refused", "reason": "other_client"}


# ---- 3. two live agents and the platform refresh in the same second ---------------------------------------------------------------

def test_two_live_agents_and_the_platform_needing_a_refresh_at_once_use_the_refresh_token_once(tmp_path):
    deployer, _, _ = deployer_for(tmp_path)
    deployer.heartbeat()
    platform = Platform(deployer.config.spool)
    run(platform.sign_in())
    platform.clock.now += 3600                 # expired: every one of them needs a refresh now
    platform.world.refresh_delay = 0.05
    one, two = ask(M_CRM), ask(M_CRM)
    rids = read_request_id(), read_request_id()

    async def race():
        return await asyncio.gather(
            platform.tokens.decide(W_ALICE, platform.specs[W_ALICE], one, rids[0]),
            platform.tokens.decide(W_ALICE2, platform.specs[W_ALICE2], two, rids[1]),
            platform.custody(CRM).resolve(SecretRef(secret=REF)))         # the platform's own run with the same server
    first, second, own = run(race())
    tokens = {opened(deployer, W_ALICE, rids[0], one.key, first[1]), opened(deployer, W_ALICE2, rids[1], two.key, second[1]),
              own.reveal()}
    assert len(tokens) == 1 and platform.refreshes() == 1, "the rotating refresh token was sent once"
    assert first[1].expires_in == second[1].expires_in == min(LEASE_S, int(3600 - oauth.SKEW_S))
    # a seal opens only for its own request, workspace and ask: a copy replayed into another one does not
    from agentogami.hosts.golive_seal import SealRefused
    with pytest.raises(SealRefused):
        opened(deployer, W_ALICE2, rids[0], one.key, first[1])
    with pytest.raises(SealRefused):
        opened(deployer, W_ALICE, rids[0], two.key, first[1])


# ---- 4. the grant is removed while a call is in flight ----------------------------------------------------------------------------

def test_a_grant_removed_while_a_call_is_in_flight_fails_the_next_call_closed_and_no_write_is_sent_again(tmp_path, caplog):
    platform = Platform(None)
    run(platform.sign_in())
    relay, deployer, lines, custody, bridge = live_side(platform, tmp_path)
    caplog.set_level(logging.INFO)

    def remove():                     # while the call is at the server: the grant is gone, and the vendor takes the token back
        platform.service.vaults.pop(("alice", REF))
        platform.world.access_ok.clear()
    server = McpServer(platform.world)

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(bridge.run(stop))
        try:
            async with tool_client(custody, server) as client:
                assert (await client.post(MCP, json={"call": "write"})).status_code == 200
                server.during = remove
                in_flight = await client.post(MCP, json={"call": "write"})
                with pytest.raises(MCPTransportError) as closed:
                    await client.post(MCP, json={"call": "write"})
            return in_flight, closed.value
        finally:
            stop.set()
            await task
    in_flight, closed = run(scenario())
    assert in_flight.status_code == 401, "the call in flight fails"
    assert len(server.seen) == 2, "it was sent once, never again; the next call failed before anything was sent"
    assert str(closed) == oauth.SIGN_IN_AGAIN
    assert [item.rejected for item in bridge.asked] == [None, digest_of(server.seen[0])], "the refused token was named, once"
    assert f"the ask for {M_CRM} was refused (sign_in)" in caplog.text


def test_a_grant_that_ends_stops_every_live_agent_at_its_next_ask_and_a_platform_that_does_not_answer_sends_nothing(tmp_path):
    platform = Platform(None)
    run(platform.sign_in())
    relay, deployer, lines, custody, bridge = live_side(platform, tmp_path, wait_s=0.2)
    server = McpServer(platform.world)

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(bridge.run(stop))
        try:
            async with tool_client(custody, server) as client:
                assert (await client.post(MCP, json={"call": "read"})).status_code == 200
                platform.service.vaults.pop(("alice", REF))              # removed; the vendor still honours the token
                assert (await client.post(MCP, json={"call": "read"})).status_code == 200, "a token already held is used"
                platform.clock.now += LEASE_S                             # its life ends: the next call asks, and is refused
                with pytest.raises(MCPTransportError) as ended:
                    await client.post(MCP, json={"call": "write"})
                bridge.on = False                                         # the platform cannot be reached
                with pytest.raises(MCPTransportError) as silent:
                    await client.post(MCP, json={"call": "write"})
            return ended.value, silent.value
        finally:
            stop.set()
            await task
    ended, silent = run(scenario())
    assert str(ended) == oauth.SIGN_IN_AGAIN and str(silent) == NO_ANSWER
    assert len(server.seen) == 2, "neither write was sent: a write without a token never leaves the agent"
    assert relay.asks() == (), "an ask nobody answered is withdrawn"


# ---- 5 and 6. the happy path, and no token anywhere but the agent's memory ----------------------------------------------------------

def test_a_live_tool_call_gets_a_token_reuses_it_asks_again_when_it_expires_and_renews_once_after_a_401(tmp_path):
    platform = Platform(None)
    run(platform.sign_in())
    relay, deployer, lines, custody, bridge = live_side(platform, tmp_path)
    server = McpServer(platform.world)

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(bridge.run(stop))
        try:
            async with tool_client(custody, server) as client:
                statuses = [(await client.post(MCP, json={"n": n})).status_code for n in range(2)]
                asks_after_two = len(bridge.asked)
                platform.clock.now += LEASE_S                 # expired on the agent's side: asked again, once
                statuses.append((await client.post(MCP, json={"n": 2})).status_code)
                asks_after_expiry = len(bridge.asked)
                platform.world.access_ok.discard(server.seen[-1])   # the server stops accepting it (older than a minute)
                statuses.append((await client.post(MCP, json={"n": 3})).status_code)
                statuses.append((await client.post(MCP, json={"n": 4})).status_code)
            return statuses, asks_after_two, asks_after_expiry
        finally:
            stop.set()
            await task
    statuses, asks_after_two, asks_after_expiry = run(scenario())
    assert statuses == [200, 200, 200, 401, 200]
    assert asks_after_two == 1, "the second call reused the token kept in memory"
    assert asks_after_expiry == 2 and len(bridge.asked) == 3
    assert server.seen[0] == server.seen[1] == server.seen[2] != server.seen[4], "the refused token was renewed"
    assert bridge.asked[2].rejected == digest_of(server.seen[3]) and platform.refreshes() == 1
    assert len(server.seen) == 5, "the refused call was not sent again"


def test_the_token_travels_through_the_spool_sealed_and_is_in_no_file_log_or_answer_in_clear(tmp_path, monkeypatch, caplog):
    """The real spool: the platform's `PlatformTokens` pass through `LiveReader`, a real `Deployer.serve_reads` in its own thread,
    the served agent's routes over a real `TokenRelay`. Every file the platform and the deployer write, every log line and every
    answer is searched for the token."""
    caplog.set_level(logging.DEBUG)
    written: list[str] = []
    for module in (golive_reads, golive_deployer):
        real = module.atomic_write

        def recording(path, data, *args, _real=real, **kwargs):
            written.append(data.decode("utf-8", "replace") if isinstance(data, bytes) else data)
            return _real(path, data, *args, **kwargs)
        monkeypatch.setattr(module, "atomic_write", recording)
    platform = Platform(None)
    run(platform.sign_in())
    loop_holder = {}
    relay = TokenRelay(wait_s=10.0, clock=platform.clock)

    class ThreadedAgent(InLoopAgent):         # the deployer's thread reaches the relay in the test's loop
        def __call__(self, *args, **kwargs):
            async def call():
                return InLoopAgent.__call__(self, *args, **kwargs)
            return asyncio.run_coroutine_threadsafe(call(), loop_holder["loop"]).result(5)
    agent = ThreadedAgent(relay)
    deployer, _, lines = deployer_for(tmp_path, agent)
    go_live(deployer, W_ALICE, client=CLIENT, port=PORT)
    deployer.heartbeat()
    platform.tokens.root, platform.tokens.reader = deployer.config.spool, golive_reads.LiveReader(deployer.config.spool)
    custody = host_mcp._Custody(None, platform.people, (CLIENT, "t1", "alice"), declaration=CRM, relay=relay)
    worker = DeployerThread(deployer)

    async def scenario():
        loop_holder["loop"] = asyncio.get_running_loop()
        worker.start()
        call = asyncio.create_task(custody.resolve(SecretRef(secret=REF)))
        while not call.done():
            await platform.tokens.pass_once()
            await asyncio.sleep(0.01)
        return await call
    try:
        token = run(scenario()).reveal()
    finally:
        worker.stop.set()
        worker.join()
    assert token == platform.grant()["access"]
    assert [body["outcome"] for body in agent.bodies] == ["token"] and agent.bodies[0]["token"] == token, \
        "the agent got it, over its own loopback"
    spool = [text for text in written if "token_done" in text]
    assert spool and all("sealed" in text for text in spool), "the answer went through the spool sealed"
    grant = platform.grant()
    for secret in (token, grant["refresh"]):
        assert not any(secret in text for text in written), "no spool file, request or result holds it in clear"
        assert secret not in caplog.text and not any(secret in line for line in lines), "no log line holds it"
    leftovers = [path for folder in ("requests", "state") for path in (deployer.config.spool / folder).rglob("*")
                 if path.is_file() and token in path.read_text(errors="ignore")]
    assert leftovers == []


def test_only_the_deployments_staff_token_reads_the_asks_or_answers_them_and_no_answer_echoes_the_token():
    from fastapi import FastAPI
    from types import SimpleNamespace
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts.auth import Unauthorized
    from agentogami.hosts.mcp_token_relay import mcp_token_router

    people = {"staff": Principal(client_id=CLIENT, tenant_id="t1", subject_id="staff", kind=PrincipalKind.USER, scopes=()),
              "member": Principal(client_id=CLIENT, tenant_id="t1", subject_id="member", kind=PrincipalKind.USER, scopes=())}

    class Auth:
        def authenticate(self, request, **_):
            person = people.get(request.headers.get("authorization", "").removeprefix("Bearer "))
            if person is None:
                raise Unauthorized("no")
            return person

    async def is_staff(principal):
        return principal.subject_id == "staff"
    relay = TokenRelay(wait_s=5.0)
    app = FastAPI()
    app.include_router(mcp_token_router(Auth(), SimpleNamespace(is_staff=is_staff), relay))

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
            waiting = asyncio.create_task(relay.token(M_CRM))
            await asyncio.sleep(0.01)
            refused = [(await client.get("/api/mcp-token/asks", headers={"Authorization": f"Bearer {who}"})).status_code
                       for who in ("member", "wst1.visitor-session", "nobody")]
            listed = (await client.get("/api/mcp-token/asks", headers={"Authorization": "Bearer staff"})).json()
            key = listed["asks"][0]["key"]
            body = {"outcome": "token", "token": "synthetic-live-access-0001", "expires_in": 60}
            member = await client.post(f"/api/mcp-token/asks/{key}", headers={"Authorization": "Bearer member"}, json=body)
            answered = await client.post(f"/api/mcp-token/asks/{key}", headers={"Authorization": "Bearer staff"}, json=body)
            again = await client.post(f"/api/mcp-token/asks/{key}", headers={"Authorization": "Bearer staff"}, json=body)
            return refused, listed, member.status_code, answered, again.status_code, (await waiting).reveal()
    refused, listed, member, answered, again, token = run(scenario())
    assert refused == [403, 403, 401] and member == 403
    assert listed == {"asks": [{"key": listed["asks"][0]["key"], "module": M_CRM, "rejected": None}]}
    assert answered.status_code == 200 and "synthetic-live-access" not in answered.text
    assert again == 404 and token == "synthetic-live-access-0001"


# ---- 7. Go live ------------------------------------------------------------------------------------------------------------------

def _relayed_zip(relay_text='{"relay": "platform"}'):
    import io
    import zipfile
    from tests.hosts.test_client_mcp_golive import mcp_zip
    module, source, data = mcp_zip(auth_kind="oauth")
    if relay_text is None:
        return module, data
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source_zip, zipfile.ZipFile(buffer, "w") as archive:
        for info in source_zip.infolist():
            archive.writestr(info.filename, source_zip.read(info))
        archive.writestr("deploy/dev.mcp.yaml", relay_text)
    return module, buffer.getvalue()


def test_go_live_takes_a_sign_in_the_platform_relays_and_refuses_one_it_cannot_in_a_sentence_a_person_can_act_on(tmp_path):
    from agentogami.hosts.golive_credentials import CredentialRefused, Need, needs_of_zip
    from tests.hosts.test_client_mcp_golive import CLIENTNET
    from tests.hosts.test_golive_credentials import Vault, deployer_with, serve, state
    module, data = _relayed_zip()
    assert needs_of_zip(data) == (Need("mcp_crm_oauth", "mcp_oauth", "mcp", "mcp.example-client.test", test=False, relayed=True,
                                       owner=("c1", "acme", "owner")),)
    for text in (None, '{"relay": "platform", "token": "x"}', "relay: elsewhere"):     # no relay, or one this platform did not write
        _, other = _relayed_zip(text)
        with pytest.raises(CredentialRefused, match=r"MCP server crm is signed in to with OAuth.*press Go live again.*with a key"):
            needs_of_zip(other)
    # the deployer serves it with nothing sealed and nothing stored in the agent's vault; its host is still on the reach list
    vault = Vault(None)
    deployer = deployer_with(tmp_path, vault=vault, reach=CLIENTNET)
    serve(deployer, data, seal=False)
    deployer.tick()
    assert state(deployer).status == "live", state(deployer).reason
    assert vault.rows == {} and not any(method == "PUT" for method, _ in vault.calls)
    far = tmp_path / "far"
    far.mkdir()
    elsewhere = deployer_with(far, reach=[{"host": "other.example", "network": "clientnet"}])
    serve(elsewhere, data, seal=False)
    elsewhere.tick()
    assert state(elsewhere).status == "failed" and "mcp.example-client.test" in state(elsewhere).reason


def test_go_live_sends_a_sign_in_only_while_the_owner_is_signed_in_and_seals_nothing_of_it():
    from types import SimpleNamespace
    from agentogami.contracts import PrincipalKind
    from agentogami.hosts.golive_credentials import CredentialRefused, Need, seal_credentials
    need = Need("mcp_crm_oauth", "mcp_oauth", "mcp", "mcp.example", test=False, relayed=True, owner=("c1", "t1", "alice"))
    actor = SimpleNamespace(kind=PrincipalKind.USER, client_id="c1", tenant_id="t1", subject_id="alice")
    ready = {"v": 1, "status": "ready", "url": MCP, "scope": None, "issuer": "https://auth.example", "resource": MCP,
             "token_endpoint": "https://auth.example/token", "client": {"id": "c", "secret": None, "method": "none"},
             "access": "synthetic-access-golive", "refresh": "synthetic-refresh-golive"}
    ready["bind"] = oauth.bind_of(ready)

    def credentials(text):
        async def grant_get(who, ref):
            return (1, text) if text is not None else (None, None)
        return SimpleNamespace(grant_get=grant_get)

    class Sealer:
        def __init__(self):
            self.added = []

        def add(self, *args):
            self.added.append(args)
    sealer = Sealer()
    run(seal_credentials(credentials(json.dumps(ready)), actor, [need], sealer))
    assert sealer.added == [], "nothing of a grant is sealed or sent"
    ended = {key: value for key, value in ready.items() if key not in ("access", "refresh")} | {"status": "needs_sign_in"}
    for text in (None, json.dumps(ended)):
        with pytest.raises(CredentialRefused, match="is not signed in: click Sign in on its card, then press Go live"):
            run(seal_credentials(credentials(text), actor, [need], Sealer()))
    bob = SimpleNamespace(kind=PrincipalKind.USER, client_id="c1", tenant_id="t1", subject_id="bob")
    with pytest.raises(CredentialRefused, match="approved for another person"):
        run(seal_credentials(credentials(json.dumps(ready)), bob, [need], Sealer()))


def test_the_served_host_takes_its_tokens_from_the_platform_only_when_its_export_says_so(tmp_path):
    from types import SimpleNamespace
    from agentogami.hosts.client_mcp import load_token_relay
    from agentogami.hosts.settings import SettingsError
    client = SimpleNamespace(root=tmp_path, env="prod")
    assert load_token_relay(client) is False                  # a download or an appliance signs in on its own host
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "prod.mcp.yaml").write_text("relay: platform\n")
    assert load_token_relay(client) is True
    (tmp_path / "deploy" / "prod.mcp.yaml").write_text("relay: https://elsewhere.example\n")
    with pytest.raises(SettingsError):
        load_token_relay(client)
    # a platform host never relays, whatever it is given
    assert host_mcp.for_host(None, None, platform=True, token_relay=TokenRelay())._token_relay is None


# ---- review follow-ups ----------------------------------------------------------------------------------------------------------

KEYED = client_mcp.declaration_of(name="keyed", url=MCP, owner=ALICE_OWNER)       # a bearer key server: never relayed
M_KEYED = client_mcp.module_name(KEYED)


class Snapshots:
    """The composer's `_snapshot` over a few versions by hash; `fail` raises that many times first (a database blip)."""

    def __init__(self, versions, fail=0):
        self.versions, self.fail, self.asked = versions, fail, []

    async def _snapshot(self, ref):
        from types import SimpleNamespace
        self.asked.append(ref.spec_hash)
        if self.fail:
            self.fail -= 1
            raise ConnectionError("the database went away for a moment")
        return SimpleNamespace(tools=SimpleNamespace(modules=self.versions[ref.spec_hash]))


def real_platform(tmp_path, composer):
    """The real `platform_tokens_for` over a client root that holds the staged modules."""
    from agentogami.hosts.mcp_token_platform import platform_tokens_for
    root = tmp_path / "client"
    root.mkdir()
    for declaration in (CRM, CRM2, KEYED):
        host_mcp._write(root, declaration)
    return platform_tokens_for(products=None, composer=composer, credentials=None, authority=None, client_id=CLIENT,
                               client_root=root, environ={"AGENTOGAMI_GOLIVE_DIR": str(tmp_path / "spool")})


def serve_state(serving=None, asked="1"):
    from agentogami.contracts import SpecRef
    from agentogami.hosts.golive_spool import ServeState

    def ref(digit):
        return SpecRef(client_id=CLIENT, name=W_ALICE, version="v" + digit, spec_hash=digit * 64)
    return ServeState(workspace_id=W_ALICE, request_id="gl-" + "0" * 32, kind="serve", status="live", updated_at=utc_now(),
                      spec_ref=ref(asked), serving=None if serving is None else ref(serving))


def test_a_version_that_could_not_be_read_once_is_read_again_at_the_next_pass(tmp_path):
    composer = Snapshots({"1" * 64: [M_CRM]}, fail=1)
    tokens = real_platform(tmp_path, composer)
    assert run(tokens.modules_of(serve_state())) == {}, "a pass that cannot read the version gives no token"
    assert run(tokens.modules_of(serve_state())) == {M_CRM: CRM}, "the next pass reads it again"
    run(tokens.modules_of(serve_state()))
    assert composer.asked == ["1" * 64] * 2, "a version read once is kept"


def test_the_version_the_deployment_serves_decides_and_only_signed_in_servers_count(tmp_path):
    # the newest request names her server, but the deployment still serves an older version that does not
    composer = Snapshots({"1" * 64: [M_CRM, M_KEYED], "2" * 64: [M_CRM2]})
    tokens = real_platform(tmp_path, composer)
    assert run(tokens.modules_of(serve_state(serving="2", asked="1"))) == {M_CRM2: CRM2}
    assert run(tokens.modules_of(serve_state())) == {M_CRM: CRM}, "a key server is never given a token by the platform"


def test_no_new_record_shows_a_token_or_a_sealed_value_in_its_repr():
    from agentogami.hosts.golive_spool import TokenDone
    secret = "synthetic-live-access-repr-0001"
    answer = TokenAnswer(outcome="token", token=secret, expires_in=60)
    done = TokenDone(outcome="token", sealed="SEALED" + secret, expires_in=60)
    request = ReadRequest(request_id=read_request_id(), client_id=CLIENT, workspace_id=W_ALICE, op="token_done",
                          requested_at=utc_now(), token_key="0" * 32, token=done)
    for record in (answer, done, request):
        assert secret not in repr(record) and secret not in str(record), type(record).__name__


def test_a_token_that_another_process_renewed_meanwhile_is_given_only_the_renewal_margin(tmp_path):
    deployer, _, _ = deployer_for(tmp_path)
    deployer.heartbeat()
    platform = Platform(deployer.config.spool)
    run(platform.sign_in())
    real_get, calls = platform.service.grant_get, []

    async def renewed_meanwhile(actor, ref):
        revision, text = await real_get(actor, ref)
        calls.append(ref)
        if len(calls) == 2:      # after our token was read, another process renewed the grant
            grant = json.loads(text)
            text = json.dumps({**grant, "access": "access-renewed-elsewhere", "expires_at": platform.clock() + 3600})
        return revision, text
    platform.service.grant_get = renewed_meanwhile
    outcome, done = run(platform.tokens.decide(W_ALICE, platform.specs[W_ALICE], ask(M_CRM), read_request_id()))
    assert outcome == "token" and done.expires_in == min(LEASE_S, int(oauth.SKEW_S))


def test_an_ask_after_a_401_that_gets_no_answer_still_asks_for_the_renewal_next_time():
    from agentogami.contracts import Secret
    relay = TokenRelay(wait_s=0.05)

    async def scenario():
        relay._leases[M_CRM] = (Secret("access-refused"), float("inf"))
        relay.rejected(M_CRM, Secret("access-refused"))
        with pytest.raises(Exception):
            await relay.token(M_CRM)                    # nobody answered
        cancelled = asyncio.create_task(relay.token(M_CRM))
        await asyncio.sleep(0.01)
        assert relay.asks()[0].rejected == digest_of("access-refused")
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled                             # the call was abandoned before an answer
        waiting = asyncio.create_task(relay.token(M_CRM))
        await asyncio.sleep(0.01)
        named = relay.asks()[0].rejected
        relay.answer(relay.asks()[0].key, TokenAnswer(outcome="refused", message="no"))
        with pytest.raises(Exception):
            await waiting
        return named
    assert run(scenario()) == digest_of("access-refused")
    assert relay._rejected == {}, "an ask the platform answered took the renewal with it"


def _token_request(deployer, *, value="synthetic-live-access-seal", wid=W_ALICE, key="a" * 32, sealed_rid=None,
                   sealed_wid=None, sealed_key=None):
    from agentogami.hosts.golive_seal import Sealer, deployer_key
    from agentogami.hosts.golive_spool import TokenDone
    rid = read_request_id()
    sealer = Sealer(deployer_key(deployer.config.spool / "state"), request_id=sealed_rid or rid, workspace_id=sealed_wid or wid,
                    export_sha256=token_binding(sealed_key or key))
    sealer.add(TOKEN_REF, TOKEN_KIND, value)
    done = TokenDone(outcome="token", sealed=sealer.dump().decode("ascii"), expires_in=60)
    return ReadRequest(request_id=rid, client_id=CLIENT, workspace_id=wid, op="token_done", requested_at=utc_now(),
                       token_key=key, token=done)


class Recorder(InLoopAgent):
    def __init__(self):
        super().__init__(TokenRelay())

    def __call__(self, method, url, headers=None, body=None, timeout=10, **_):
        self.calls.append((method, url))
        self.bodies.append(body)
        return 404, None


@pytest.mark.parametrize("bound", [{"sealed_rid": "cv-" + "f" * 32}, {"sealed_wid": W_BOB}, {"sealed_key": "b" * 32}])
def test_the_deployer_refuses_a_seal_made_for_another_request_workspace_or_ask_and_posts_nothing(tmp_path, bound):
    agent = Recorder()
    deployer, _, lines = deployer_for(tmp_path, agent)
    go_live(deployer, W_ALICE, client=CLIENT, port=PORT)
    deployer.heartbeat()
    assert deployer._read_live(_token_request(deployer, **bound)) == {"outcome": "refused", "reason": "bad_request"}
    assert agent.calls == [] and any("does not open" in line for line in lines)
    assert not any("synthetic-live-access-seal" in line for line in lines)
    assert deployer._read_live(_token_request(deployer))["outcome"] == "ok" and agent.calls, "its own seal does open"


def test_the_route_refuses_a_malformed_answer_without_echoing_the_token_it_carried():
    from fastapi import FastAPI
    from types import SimpleNamespace
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts.mcp_token_relay import mcp_token_router
    staff = Principal(client_id=CLIENT, tenant_id="t1", subject_id="staff", kind=PrincipalKind.USER, scopes=())

    class Auth:
        def authenticate(self, request, **_):
            return staff

    async def is_staff(principal):
        return True
    app = FastAPI()
    app.include_router(mcp_token_router(Auth(), SimpleNamespace(is_staff=is_staff), TokenRelay()))
    secret = "synthetic-live-access-malformed-0001"

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as client:
            return [await client.post("/api/mcp-token/asks/" + "0" * 32, headers={"Authorization": "Bearer staff"}, json=body)
                    for body in ({"outcome": "token", "token": secret, "expires_in": 0},
                                 {"outcome": "refused", "token": secret}, {"outcome": "token", "token": secret, "extra": 1},
                                 {"outcome": "token", "token": [secret], "expires_in": 60})]
    for reply in run(scenario()):
        assert reply.status_code == 422 and secret not in reply.text


def test_a_full_size_token_passes_the_spool_and_an_oversized_answer_is_refused(tmp_path):
    from agentogami.hosts.golive_spool import TOKEN_SEALED_CHARS, TokenDone, atomic_write
    agent = InLoopAgent(TokenRelay())
    deployer, _, _ = deployer_for(tmp_path, agent)
    go_live(deployer, W_ALICE, client=CLIENT, port=PORT)
    deployer.heartbeat()

    def answer(document):
        rid = document["request_id"]
        path = deployer.requests / f"{rid}.json"
        atomic_write(path, json.dumps(document))
        deployer._answer_read(path)
        return json.loads((deployer.state_dir / f"{rid}.json").read_text())
    full = "t" * (8 * 1024)
    request = _token_request(deployer, value=full)
    assert len(json.dumps(request.dump())) > 8 * 1024
    result = answer(request.dump())
    assert result["outcome"] == "ok" and agent.bodies[-1]["token"] == full, "an 8 KiB token reaches the agent"
    with pytest.raises(ValueError):
        TokenDone(outcome="token", sealed="x" * (TOKEN_SEALED_CHARS + 1), expires_in=60)
    oversized = _token_request(deployer).dump()
    oversized["token"]["sealed"] = "x" * (TOKEN_SEALED_CHARS + 1)
    posted = len(agent.calls)
    assert answer(oversized) == {"schema": 1, "request_id": oversized["request_id"], "outcome": "refused", "http_status": None,
                                 "reason": "bad_request", "body": None}
    assert len(agent.calls) == posted, "nothing was posted for it"

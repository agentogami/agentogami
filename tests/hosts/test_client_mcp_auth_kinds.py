"""Item C2: a connected MCP server reached with a key in a custom header, or with a sign-in's token, through the host's own
binder (`ClientMcp.bind`) against a real local MCP server. The token is read at each request, renewed before it expires, never
shown, and a revoked sign-in is a plain "sign in again", not a crash."""
import asyncio
import json

from agentogami import client_mcp
from agentogami.adapters import mcp as adapter
from agentogami.adapters.mcp.review import propose_pins
from agentogami.hosts import client_mcp as host
from agentogami.hosts import mcp_oauth as oauth
from agentogami.kernel.compose.mcp import McpBindingSpec
from agentogami.contracts import SecretRef
from tests.adapters.mcp_client_fixtures import Fake, serve
from tests.hosts.mcp_oauth_fakes import ALICE, Authenticator, Clock, Service, World

OWNER = {"client_id": "c1", "tenant_id": "t1", "subject_id": "alice"}


def _grant(url, *, access="access-11", refresh="refresh-0", expires_at=None, issued_at=None, clock=1_000_000.0):
    grant = {"v": 1, "status": "ready", "url": url, "scope": None, "issuer": "https://auth.example", "resource": url,
             "token_endpoint": "https://auth.example/token", "redirect_uri": "https://s/cb",
             "client": {"id": "client-1", "secret": None, "method": "none"}, "access": access, "refresh": refresh,
             "issued_at": clock - 10_000 if issued_at is None else issued_at, "expires_at": clock + 3600 if expires_at is None else expires_at}
    grant["bind"] = oauth.fingerprint(url, None, "https://auth.example", url)
    return json.dumps(grant)


def _rig(url, *, world=None, grant=None, **kwargs):
    world = world or World(start=10)
    world.refresh_tokens["refresh-0"] = 1
    service, clock = Service(), Clock()
    declaration = client_mcp.declaration_of(name="crm", url=url, owner=OWNER, auth_kind="oauth")
    if grant is not None:
        vault = service.vault(ALICE, "mcp_crm_oauth")
        vault.text, vault.revision = grant, 1
    binder = host.ClientMcp(service, authority=Authenticator(), allow_private_network=True, oauth_client_factory=world.client,
                            clock=clock, **kwargs)
    return world, service, clock, declaration, binder.bind(declaration)


async def _list(bound, url, declaration):
    binding = McpBindingSpec(url=url, auth=SecretRef(secret=client_mcp.ref_of(declaration)))
    return await propose_pins(binding, server_id="crm", allow={}, secrets=bound.secrets, guard=bound.guard)


def test_a_server_that_wants_the_key_in_a_custom_header_gets_it_there_and_only_there():
    async def run():
        fake = Fake()
        fake.header, fake.prefix = "x-api-key", ""

        async with serve(fake) as (url, fake):
            declaration = client_mcp.declaration_of(name="crm", url=url, owner=OWNER, auth_kind="header", header="X-Api-Key")
            bound = host.ClientMcp(Service(), authority=Authenticator(), allow_private_network=True).bind(declaration)

            async def resolve(ref):             # the owner's stored `http` key (its release is proved in test_client_mcp_dispatch)
                from agentogami.contracts import Secret
                return Secret(fake.key)
            bound.secrets.resolve = resolve
            result = await _list(bound, url, declaration)
            return result, fake, bound
    result, fake, bound = asyncio.run(run())
    assert result["status"] == "reviewed" and fake.rejected == []
    assert bound.guard.header == "X-Api-Key" and bound.guard.on_unauthorized is None
    assert fake.headers_seen and all("authorization" not in seen and seen.get("x-api-key") for seen in fake.headers_seen)


def test_a_signed_in_server_is_reached_with_the_access_token_as_a_bearer_and_the_refresh_token_never_leaves_custody():
    async def run():
        fake = Fake()
        fake.key = "access-11"
        async with serve(fake) as (url, fake):
            world, service, clock, declaration, bound = _rig(url, grant=None)
            vault = service.vault(ALICE, "mcp_crm_oauth")
            vault.text, vault.revision = _grant(url), 1
            result = await _list(bound, url, declaration)
            return result, fake, world
    result, fake, world = asyncio.run(run())
    assert result["status"] == "reviewed" and fake.rejected == []
    assert set(fake.auth_headers) == {"Bearer access-11"}
    assert all("refresh-0" not in json.dumps(seen) for seen in fake.headers_seen)
    assert world.token_forms == []                     # still fresh: nothing was refreshed


def test_a_token_near_expiry_is_renewed_before_the_request_and_the_rotated_refresh_token_is_kept():
    async def run():
        fake = Fake()
        fake.key = "access-11"                              # what the authorization server will issue (World start=10)
        async with serve(fake) as (url, fake):
            world, service, clock, declaration, bound = _rig(url)
            vault = service.vault(ALICE, "mcp_crm_oauth")
            vault.text, vault.revision = _grant(url, access="access-old", expires_at=clock() + 30), 1     # inside the 120 s skew
            result = await _list(bound, url, declaration)
            return result, fake, world, vault
    result, fake, world, vault = asyncio.run(run())
    assert result["status"] == "reviewed" and fake.rejected == []
    assert "Bearer access-old" not in fake.auth_headers                   # the old token was never sent
    assert [f["grant_type"] for f in world.token_forms] == ["refresh_token"] and oauth.parse(vault.text)["refresh"] == "refresh-11"


def test_a_taken_back_sign_in_says_sign_in_again_in_plain_words_and_stops_sending_anything():
    async def run():
        fake = Fake()
        async with serve(fake) as (url, fake):
            world, service, clock, declaration, bound = _rig(url)
            world.refresh_failure = "dead"
            vault = service.vault(ALICE, "mcp_crm_oauth")
            vault.text, vault.revision = _grant(url, access="access-old", expires_at=clock() - 5), 1
            result = await _list(bound, url, declaration)
            return result, fake, vault
    result, fake, vault = asyncio.run(run())
    assert result["status"] == "unverified" and "sign in again" in str(result["diagnostic"])
    assert fake.auth_headers == [] or all(h != "Bearer access-old" for h in fake.auth_headers)
    assert "access-old" not in vault.text and "refresh-0" not in vault.text


def test_a_token_the_server_refuses_right_after_it_was_issued_ends_the_sign_in():
    async def run():
        fake = Fake()
        fake.key = "something-else"                        # the server accepts no token we hold
        async with serve(fake) as (url, fake):
            world, service, clock, declaration, bound = _rig(url)
            vault = service.vault(ALICE, "mcp_crm_oauth")
            vault.text, vault.revision = _grant(url, issued_at=clock() - 5), 1
            first = await _list(bound, url, declaration)
            second = await _list(bound, url, declaration)
            return first, second
    first, second = asyncio.run(run())
    assert first["status"] == "unverified" and second["status"] == "unverified" and "sign in again" in str(second["diagnostic"])
    assert "access-11" not in str((first, second)) and "refresh-0" not in str((first, second))     # no diagnostic quotes a token


def test_a_person_without_access_gets_no_token_even_with_a_stored_grant():
    async def run():
        fake = Fake()
        async with serve(fake) as (url, fake):
            world, service, clock, declaration, bound = _rig(url)
            service.vault(ALICE, "mcp_crm_oauth").text = _grant(url)
            bound.secrets._authority.removed.add("alice")
            return await _list(bound, url, declaration), fake
    result, fake = asyncio.run(run())
    assert result["status"] == "unverified" and fake.auth_headers == []


def test_discover_works_with_a_signed_in_server_and_never_shows_a_token():
    async def run():
        fake = Fake()
        fake.key = "access-11"
        async with serve(fake) as (url, fake):
            world, service, clock, declaration, bound = _rig(url)
            service.vault(ALICE, "mcp_crm_oauth").text = _grant(url)
            service.vault(ALICE, "mcp_crm_oauth").revision = 1
            import tempfile
            from pathlib import Path
            with tempfile.TemporaryDirectory() as tmp:
                held = host._write(Path(tmp), declaration)
                answer = await host.discover(Path(tmp), type("P", (), OWNER)(), "crm", module=held, secrets=bound.secrets, guard=bound.guard)
            return answer
    answer = asyncio.run(run())
    assert answer["ok"] is True and "access-11" not in json.dumps(answer) and "refresh-0" not in json.dumps(answer)

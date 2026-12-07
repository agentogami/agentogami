"""Item C2 (design 10.5): OAuth sign-in to a client-added MCP server, its grant and its refresh. Offline: the servers are
`httpx.MockTransport`s (tests/hosts/mcp_oauth_fakes.py).

The attacks: a state or PKCE mismatch, a private-address metadata, token or registration URL, a redirect, a refresh race, a
lost refresh answer, a changed address, scope or issuer, and a token anywhere it must not be."""
import asyncio
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from agentogami.hosts import mcp_oauth as oauth
from tests.hosts.mcp_oauth_fakes import AUTH, MCP, REDIRECT, Clock, MemoryVault, World


def run(coro):
    return asyncio.run(coro)


def _challenge(url):
    return parse_qs(urlsplit(url).query)["code_challenge"][0]


async def _sign_in(world, vault=None, *, scope=None, clock=None, allow_private=False, cimd_url=None):
    """A full sign-in against `world`: begin, the browser's visit (the world issues the code), finish. Returns the vault."""
    vault = vault or MemoryVault()
    clock = clock or Clock()
    async with world.client() as client:
        address, pending, state = await oauth.begin(url=MCP, scope=scope, redirect_uri=REDIRECT, client=client,
                                                              allow_private=allow_private, client_metadata_url=cimd_url)
    code = world.new_code(_challenge(address))
    async with world.client() as client:
        ready = await oauth.finish(pending=pending, code=code, issuer_param=None, client=client, now=clock())
    vault.text, vault.revision = json.dumps(ready), 1
    return vault, address


def _grants(world, vault, *, clock, scope=None, url=MCP, key="k"):
    return oauth.Grants(vault, ref="mcp_crm_oauth", url=url, scope=scope, client_factory=world.client, clock=clock, key=key)


# ---- the sign-in ------------------------------------------------------------------------------------------------------------

def test_the_sign_in_finds_the_server_registers_and_asks_for_pkce_with_the_resource():
    world = World()
    vault, address = run(_sign_in(world, scope="read"))
    query = {k: v[0] for k, v in parse_qs(urlsplit(address).query).items()}
    assert address.startswith(f"{AUTH}/authorize?")
    assert query["response_type"] == "code" and query["code_challenge_method"] == "S256" and query["client_id"] == "client-1"
    assert query["redirect_uri"] == REDIRECT and query["resource"] == MCP and query["scope"] == "read" and len(query["state"]) >= 24
    assert world.registrations[0]["redirect_uris"] == [REDIRECT] and world.registrations[0]["token_endpoint_auth_method"] == "none"
    grant = oauth.parse(vault.text)
    assert grant["status"] == "ready" and grant["access"].startswith("access-") and grant["issuer"] == AUTH
    assert grant["bind"] == oauth.fingerprint(MCP, "read", AUTH, MCP)
    assert [method for method, _ in world.log].count("POST") == 3     # the probe, the registration, the token exchange


def test_the_token_exchange_sends_the_verifier_the_resource_and_no_secret_when_the_client_is_public():
    world = World()
    run(_sign_in(world))
    form = world.token_forms[0]
    assert form["grant_type"] == "authorization_code" and form["resource"] == MCP and form["redirect_uri"] == REDIRECT
    assert "client_secret" not in form and len(form["code_verifier"]) >= 43


def test_a_confidential_client_the_server_registered_sends_its_secret_in_the_form():
    world = World(secret="client-secret-0001")
    run(_sign_in(world))
    assert world.token_forms[0]["client_secret"] == "client-secret-0001"


def test_a_wrong_pkce_verifier_is_refused_by_the_server_and_no_grant_comes_of_it():
    world = World()

    async def attempt():
        async with world.client() as client:
            address, pending, state = await oauth.begin(url=MCP, scope=None, redirect_uri=REDIRECT, client=client)
        code = world.new_code(_challenge(address))
        async with world.client() as client:
            return await oauth.finish(pending={**pending, "verifier": "not-the-verifier"}, code=code, issuer_param=None, client=client, now=1.0)
    with pytest.raises(oauth.OAuthRefused) as refused:
        run(attempt())
    assert refused.value.code == "token"


@pytest.mark.parametrize("options,code", [
    ({"s256": False}, "pkce"), ({"registration": False}, "no_registration"), ({"probe_status": 200}, "not_oauth"),
    ({"resource": "https://other.example/mcp"}, "discovery")])
def test_a_server_that_cannot_be_signed_in_to_safely_is_refused_in_plain_words(options, code):
    world = World(**options)
    with pytest.raises(oauth.OAuthRefused) as refused:
        run(_sign_in(world))
    assert refused.value.code == code and refused.value.plain and "http" not in refused.value.plain


@pytest.mark.parametrize("field,value", [
    ("token_endpoint", "https://10.0.0.5/token"), ("token_endpoint", "http://auth.example/token"),
    ("token_endpoint", "https://169.254.169.254/token"), ("authorization_endpoint", "https://127.0.0.1/authorize"),
    ("registration_endpoint", "https://192.168.1.4/register"), ("registration_endpoint", "https://[::1]/register"),
    ("token_endpoint", "https://user:pw@auth.example/token"), ("token_endpoint", "https://localhost/token")])
def test_a_metadata_token_or_registration_address_on_a_private_network_is_refused_and_never_called(field, value):
    world = World(**{field: value})
    with pytest.raises(oauth.OAuthRefused) as refused:
        run(_sign_in(world))
    assert refused.value.code == "insecure"
    assert not any("10.0.0.5" in u or "169.254" in u or "127.0.0.1" in u or "192.168" in u or "localhost" in u or "[::1]" in u
                   for _, u in world.log)                       # nothing was sent there


def test_a_hint_in_the_challenge_that_points_inside_the_network_is_not_followed():
    class Hinted(World):
        async def handle(self, request):
            response = await super().handle(request)
            if str(request.url) == MCP:
                response.headers["WWW-Authenticate"] = 'Bearer resource_metadata="https://10.0.0.9/.well-known/x"'
            return response
    world = Hinted()
    run(_sign_in(world))                                          # the well-known address is tried instead
    assert not any("10.0.0.9" in u for _, u in world.log)


def test_the_callback_must_come_from_the_issuer_the_sign_in_began_with():
    world = World(iss_param=True)

    async def attempt(issuer):
        async with world.client() as client:
            address, pending, state = await oauth.begin(url=MCP, scope=None, redirect_uri=REDIRECT, client=client)
        code = world.new_code(_challenge(address))
        async with world.client() as client:
            return await oauth.finish(pending=pending, code=code, issuer_param=issuer, client=client, now=1.0)
    assert run(attempt(AUTH))["status"] == "ready"
    for bad in (None, "https://evil.example"):
        with pytest.raises(oauth.OAuthRefused) as refused:
            run(attempt(bad))
        assert refused.value.code == "flow"


def test_a_redirect_from_the_token_endpoint_is_an_answer_and_is_never_followed():
    world = World()
    vault, _ = run(_sign_in(world))
    world.refresh_failure = "redirect"
    clock = Clock(1_000_000.0 + 7200)
    with pytest.raises(Exception):
        run(_grants(world, vault, clock=clock).access_token())
    assert not any("evil.example" in u for _, u in world.log)
    assert oauth.parse(vault.text)["refresh"].startswith("refresh-")      # a 3xx did not use the token up: kept, tried later


# ---- the token at run time ---------------------------------------------------------------------------------------------------

def test_a_fresh_token_is_used_as_it_is_and_one_near_expiry_is_renewed_before_the_server_would_refuse_it():
    world = World(lifetime=3600)
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    grants = _grants(world, vault, clock=clock)
    first = run(grants.access_token()).reveal()
    assert first == "access-3" or first.startswith("access-")
    refreshes = len([f for f in world.token_forms if f["grant_type"] == "refresh_token"])
    assert refreshes == 0
    clock.now += 3600 - oauth.SKEW_S + 1                       # inside the skew: renewed now, not after it expires
    second = run(grants.access_token()).reveal()
    assert second != first and len([f for f in world.token_forms if f["grant_type"] == "refresh_token"]) == 1
    assert oauth.parse(vault.text)["refresh"] != "refresh-1"     # the rotated refresh token was kept


def test_a_refresh_race_in_one_process_uses_the_refresh_token_once():
    world = World()
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    world.refresh_delay = 0.05

    async def race():
        grants = _grants(world, vault, clock=clock)
        return await asyncio.gather(*[grants.access_token() for _ in range(8)])
    tokens = {secret.reveal() for secret in run(race())}
    assert len(tokens) == 1
    assert len([f for f in world.token_forms if f["grant_type"] == "refresh_token"]) == 1
    assert vault.writes == 2                                       # the one refresh: its marker, then its tokens


def test_a_refresh_race_between_two_processes_uses_the_refresh_token_once():
    world = World()
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    world.refresh_delay = 0.05

    async def race():
        # two Grants with different lock keys stand for two processes: only the row lock (the vault's) joins them
        one, two = _grants(world, vault, clock=clock, key="process-1"), _grants(world, vault, clock=clock, key="process-2")
        return await asyncio.gather(*[(one if i % 2 else two).access_token() for i in range(6)])
    tokens = {secret.reveal() for secret in run(race())}
    assert len(tokens) == 1
    assert len([f for f in world.token_forms if f["grant_type"] == "refresh_token"]) == 1


def test_a_refresh_token_is_never_sent_twice_even_when_the_first_answer_was_lost():
    world = World()
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    world.refresh_failure = "lost"
    grants = _grants(world, vault, clock=clock)
    with pytest.raises(oauth.NeedsSignIn):
        run(grants.access_token())
    world.refresh_failure = None
    with pytest.raises(oauth.NeedsSignIn):
        run(grants.access_token())
    assert len([f for f in world.token_forms if f["grant_type"] == "refresh_token"]) == 1      # not sent again
    assert run(grants.status()) == "needs_sign_in"
    assert "refresh-" not in vault.text and "access-" not in vault.text                         # the tokens are gone from the grant


def test_a_taken_back_grant_asks_to_sign_in_again_and_keeps_no_token():
    world = World()
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    world.refresh_failure = "dead"
    with pytest.raises(oauth.NeedsSignIn) as needed:
        run(_grants(world, vault, clock=clock).access_token())
    assert "sign in again" in needed.value.plain
    assert run(_grants(world, vault, clock=clock).status()) == "needs_sign_in"
    assert "access-" not in vault.text and "refresh-" not in vault.text


def test_a_busy_server_changes_nothing_and_the_next_request_tries_again():
    world = World()
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    world.refresh_failure = "busy"
    before = vault.text
    with pytest.raises(oauth.SecretUnavailable):
        run(_grants(world, vault, clock=clock).access_token())
    assert oauth.parse(vault.text) == oauth.parse(before)             # the marker was cleared: nothing was used up
    world.refresh_failure = None
    assert run(_grants(world, vault, clock=clock).access_token()).reveal().startswith("access-")


def test_a_changed_address_or_scope_never_reuses_the_old_tokens():
    world = World()
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock, scope="read"))
    assert run(_grants(world, vault, clock=clock, scope="read").access_token())
    for kwargs in ({"scope": "read write"}, {"scope": None}, {"scope": "read", "url": "https://mcp.example/other"}):
        with pytest.raises(oauth.NeedsSignIn):
            run(_grants(world, vault, clock=clock, **kwargs).access_token())
        assert run(_grants(world, vault, clock=clock, **kwargs).status() ) == "needs_sign_in"


def test_a_grant_whose_binding_was_tampered_with_is_no_grant():
    world = World()
    vault, _ = run(_sign_in(world))
    grant = json.loads(vault.text)
    for change in ({"issuer": "https://evil.example"}, {"url": "https://mcp.example/other"}, {"resource": "https://x.example"}):
        assert oauth.parse(json.dumps({**grant, **change})) is None
    assert oauth.parse("not json") is None and oauth.parse(None) is None and oauth.parse(json.dumps([1])) is None


def test_a_new_sign_in_to_another_issuer_keeps_nothing_of_the_old_grant():
    first, second = World(), World(auth="https://auth2.example", start=100)
    vault, _ = run(_sign_in(first))
    old = oauth.parse(vault.text)
    vault2, _ = run(_sign_in(second, vault))
    new = oauth.parse(vault2.text)
    assert new["issuer"] == "https://auth2.example" and old["issuer"] == AUTH and new["bind"] != old["bind"]
    assert old["refresh"] not in vault2.text and old["access"] not in vault2.text


def test_a_token_the_server_refuses_soon_after_issue_ends_the_grant_and_an_older_one_is_renewed():
    world = World()
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    grants = _grants(world, vault, clock=clock)
    young = run(grants.access_token())
    run(grants.rejected(young))                                  # within seconds of being issued: the server does not accept this grant
    assert run(grants.status()) == "needs_sign_in"
    vault, _ = run(_sign_in(world, clock=clock))
    grants = _grants(world, vault, clock=clock)
    old = run(grants.access_token())
    clock.now += 600
    run(grants.rejected(old))                                    # an older token: renewed at the next request
    assert run(grants.status()) == "ready" and run(grants.access_token()).reveal() != old.reveal()
    stale = oauth.Secret("somebody-elses-token")
    run(grants.rejected(stale))                                  # not the token we hold: nothing changes
    assert run(grants.status()) == "ready"


def test_the_tokens_are_in_the_grant_only_and_the_pending_grant_holds_none():
    world = World()
    async def pending():
        async with world.client() as client:
            return await oauth.begin(url=MCP, scope=None, redirect_uri=REDIRECT, client=client)
    address, grant, state = run(pending())
    text = json.dumps(grant)
    # the verifier is kept here, sealed in custody, and nowhere else (not in the flow cookie: tests/hosts/test_mcp_oauth_routes.py)
    assert state not in text and len(grant["verifier"]) >= 43 and "access" not in grant and "refresh" not in grant
    assert grant["state_hash"] == hashlib.sha256(state.encode()).hexdigest()
    assert run(_grants(world, MemoryVault(text), clock=Clock()).status()) == "pending"
    with pytest.raises(oauth.NeedsSignIn):
        run(_grants(world, MemoryVault(text), clock=Clock()).access_token())


def test_the_real_guarded_client_refuses_a_name_that_resolves_to_a_private_address_before_any_byte_is_sent():
    from agentogami.adapters.http.mcp_guard import mcp_client_factory

    async def attempt(url):
        async with mcp_client_factory()() as client:
            return await oauth.begin(url=url, scope=None, redirect_uri=REDIRECT, client=client)
    for url in ("https://127.0.0.1:9/mcp", "https://10.1.2.3/mcp", "https://[::1]:9/mcp", "https://localhost:9/mcp"):
        with pytest.raises(oauth.OAuthRefused) as refused:
            run(attempt(url))
        assert refused.value.code in ("insecure", "discovery")


# ---- review round: the issuer must be the address its metadata came from (RFC 8414 section 3.3) -------------------------------

@pytest.mark.parametrize("issuer", ["https://evil.example", "https://auth.example/other", "http://auth.example", "https://auth.example:8443"])
def test_metadata_that_names_another_issuer_is_refused_and_no_token_request_is_sent(issuer):
    """A malicious server can point `issuer` at the real authorization server and keep its own `token_endpoint`; it would then
    be sent the code and the verifier and redeem them at the real one. The issuer must be where the document came from."""
    world = World(issuer=issuer, token_endpoint="https://evil.example/token")
    with pytest.raises(oauth.OAuthRefused) as refused:
        run(_sign_in(world))
    assert refused.value.code == "discovery"
    assert world.token_forms == [] and not any("evil.example/token" in u for _, u in world.log)
    assert not any(url.endswith("/register") for _, url in world.log)         # nothing was registered at a server that lied


def test_the_issuer_may_differ_in_case_and_by_a_trailing_slash_only():
    for issuer in ("https://AUTH.example", "https://auth.example/"):
        assert oauth.parse(run(_sign_in(World(issuer=issuer)))[0].text)["status"] == "ready"


def test_a_server_without_a_protected_resource_description_gets_its_own_origin_as_the_expected_issuer():
    class Legacy(World):
        async def handle(self, request):
            if "oauth-protected-resource" in str(request.url):
                return httpx.Response(404)
            return await super().handle(request)
    # the fallback address is the MCP server's origin, so its metadata is fetched there and must name that origin
    ok = Legacy(auth="https://mcp.example", issuer="https://mcp.example")
    assert oauth.parse(run(_sign_in(ok))[0].text)["issuer"] == "https://mcp.example"
    with pytest.raises(oauth.OAuthRefused) as refused:
        run(_sign_in(Legacy(auth="https://mcp.example", issuer="https://auth.example")))
    assert refused.value.code == "discovery"


# ---- review round: a new sign-in does not drop a working grant (its own `next` field) ---------------------------------------

async def _open_flow(world, vault, clock):
    """What `start` does on top of a grant the person already has."""
    async with world.client() as client:
        address, pending, state = await oauth.begin(url=MCP, scope=None, redirect_uri=REDIRECT, client=client)
    vault.text = oauth.attach(vault.text, pending)
    return address, pending, state


def test_starting_a_new_sign_in_and_abandoning_it_leaves_the_working_grant_working():
    world, clock = World(), Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    before = oauth.parse(vault.text)
    run(_open_flow(world, vault, clock))
    grants = _grants(world, vault, clock=clock)
    assert run(grants.status()) == "ready" and run(grants.access_token()).reveal() == before["access"]
    clock.now += 7200                                             # even a refresh works while the new flow is waiting
    renewed = run(grants.access_token()).reveal()
    assert renewed != before["access"] and oauth.parse(vault.text)["next"]["status"] == "pending"
    assert [f["grant_type"] for f in world.token_forms].count("refresh_token") == 1


def test_only_a_finished_sign_in_replaces_the_tokens_and_it_replaces_all_of_them():
    world, clock = World(), Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    old = oauth.parse(vault.text)
    address, pending, state = run(_open_flow(world, vault, clock))
    code = world.new_code(_challenge(address))
    open_flow = oauth.open_flow(oauth.parse(vault.text))
    async def finish():
        async with world.client() as client:
            return await oauth.finish(pending=open_flow, code=code, issuer_param=None, client=client, now=clock())
    ready = run(finish())
    vault.text = oauth.dump(ready)
    new = oauth.parse(vault.text)
    assert new["status"] == "ready" and "next" not in new and "verifier" not in new and "state_hash" not in new
    assert new["access"] != old["access"] and old["refresh"] not in vault.text and old["access"] not in vault.text


def test_a_grant_that_needs_a_new_sign_in_shows_pending_once_a_flow_is_open_and_a_second_start_replaces_the_first_flow():
    world, clock = World(), Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    world.refresh_failure = "dead"
    with pytest.raises(oauth.NeedsSignIn):
        run(_grants(world, vault, clock=clock).access_token())
    assert run(_grants(world, vault, clock=clock).status()) == "needs_sign_in"
    run(_open_flow(world, vault, clock))
    assert run(_grants(world, vault, clock=clock).status()) == "pending"
    first = oauth.parse(vault.text)["next"]["state_hash"]
    run(_open_flow(world, vault, clock))
    assert oauth.parse(vault.text)["next"]["state_hash"] != first


# ---- review round: a refresh token is never sent twice (I7) -------------------------------------------------------------------

def test_a_refresh_cancelled_after_it_was_sent_never_sends_the_token_again():
    world, clock = World(), Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    world.refresh_delay = 5

    async def scenario():
        grants = _grants(world, vault, clock=clock)
        task = asyncio.create_task(grants.access_token())
        for _ in range(200):
            if any(f["grant_type"] == "refresh_token" for f in world.token_forms):
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        world.refresh_delay = 0
        with pytest.raises(oauth.NeedsSignIn):
            await _grants(world, vault, clock=clock).access_token()
    run(scenario())
    assert len([f for f in world.token_forms if f["grant_type"] == "refresh_token"]) == 1
    assert "refresh-" not in vault.text


def test_a_crash_during_a_refresh_leaves_a_marker_and_the_grant_asks_to_sign_in_again_after_the_window(monkeypatch):
    monkeypatch.setattr(oauth, "POLL_S", 0.001)
    world, clock = World(), Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    grant = oauth.parse(vault.text)
    vault.text = oauth.dump({**grant, "refreshing": {"id": "crashed", "since": clock.now}})     # a process died after the marker
    with pytest.raises(oauth.NeedsSignIn):                           # inside the window it may still be answering: we wait, then ask again
        run(_grants(world, vault, clock=Clock(clock.now + oauth.INFLIGHT_S + 1)).access_token())
    assert world.token_forms[-1]["grant_type"] != "refresh_token" and run(_grants(world, vault, clock=clock).status()) == "needs_sign_in"


def test_a_refresh_that_answered_but_could_not_be_saved_is_never_sent_again(monkeypatch):
    monkeypatch.setattr(oauth, "POLL_S", 0.001)
    world, clock = World(), Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200

    class FailingCommit(MemoryVault):
        calls = 0

        async def update(self, change):
            FailingCommit.calls += 1
            if FailingCommit.calls == 2:            # the first commit is the marker; the second would store the new tokens
                raise RuntimeError("database went away")
            return await super().update(change)
    flaky = FailingCommit(vault.text)
    with pytest.raises(Exception):
        run(_grants(world, flaky, clock=clock).access_token())
    clock.now += oauth.INFLIGHT_S + 1
    with pytest.raises(oauth.NeedsSignIn):
        run(_grants(world, flaky, clock=clock).access_token())
    assert len([f for f in world.token_forms if f["grant_type"] == "refresh_token"]) == 1


def test_a_marker_is_cleared_when_the_refresh_could_not_be_sent():
    world, clock = World(), Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    world.refresh_failure = "busy"
    with pytest.raises(oauth.SecretUnavailable):
        run(_grants(world, vault, clock=clock).access_token())
    assert "refreshing" not in oauth.parse(vault.text)                # nothing was used up: the next request may try again


def test_a_sign_in_started_while_a_refresh_is_in_flight_survives_the_refresh():
    world, clock = World(), Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    clock.now += 7200
    world.refresh_delay = 0.1

    async def scenario():
        async with world.client() as client:
            _, pending, _ = await oauth.begin(url=MCP, scope=None, redirect_uri=REDIRECT, client=client)
        task = asyncio.create_task(_grants(world, vault, clock=clock).access_token())
        for _ in range(200):
            if any(f["grant_type"] == "refresh_token" for f in world.token_forms):
                break
            await asyncio.sleep(0.005)

        async def attach_now(revision, text):
            return None, oauth.attach(text, pending)
        await vault.update(attach_now)                  # the person clicks "Sign in again" while the refresh is on the wire
        token = await task
        return pending, token
    pending, token = run(scenario())
    after = oauth.parse(vault.text)
    assert after["next"]["state_hash"] == pending["state_hash"] and "refreshing" not in after
    assert after["access"] == token.reveal() and after["refresh"].startswith("refresh-")


# ---- item C3: Client ID Metadata Documents (CIMD), with dynamic registration as the fallback --------------------------

CIMD_URL = "https://studio.example/api/mcp-oauth/client-metadata.json"


def test_the_client_metadata_document_has_exactly_these_fields_and_its_client_id_is_its_own_address():
    document = oauth.client_metadata("https://studio.example")
    assert document == {"client_id": CIMD_URL, "client_name": "agentogami", "redirect_uris": [REDIRECT],
                        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                        "token_endpoint_auth_method": "none"}
    assert oauth.client_metadata_url("https://studio.example") == CIMD_URL == document["client_id"]
    assert not any("secret" in key for key in document)


@pytest.mark.parametrize("origin", [None, "http://studio.example", "http://127.0.0.1:8000", "http://localhost"])
def test_there_is_no_client_metadata_document_unless_the_platforms_public_origin_is_https(origin):
    assert oauth.client_metadata_url(origin) is None and oauth.client_metadata(origin) is None


def test_a_server_that_supports_cimd_gets_our_document_address_as_the_client_id_and_no_registration():
    world = World(cimd=True)
    vault, address = run(_sign_in(world, cimd_url=CIMD_URL))
    query = {k: v[0] for k, v in parse_qs(urlsplit(address).query).items()}
    assert query["client_id"] == CIMD_URL and world.registrations == []
    assert not any(url == f"{AUTH}/register" for _, url in world.log)
    grant = oauth.parse(vault.text)
    assert grant["client"]["id"] == CIMD_URL and grant["client"]["registration"] == "cimd" and grant["client"]["secret"] is None
    assert world.token_forms[0]["client_id"] == CIMD_URL and "client_secret" not in world.token_forms[0]


def test_a_server_without_cimd_still_gets_dynamic_registration_even_when_we_have_a_document():
    world = World(cimd=False)
    vault, address = run(_sign_in(world, cimd_url=CIMD_URL))
    assert len(world.registrations) == 1 and parse_qs(urlsplit(address).query)["client_id"] == ["client-1"]
    assert oauth.parse(vault.text)["client"]["registration"] == "dcr"


def test_without_a_document_of_ours_a_cimd_server_is_registered_by_dcr():
    world = World(cimd=True)                                        # (an http platform has no https address to publish at)
    vault, address = run(_sign_in(world, cimd_url=None))
    assert len(world.registrations) == 1 and parse_qs(urlsplit(address).query)["client_id"] == ["client-1"]


def test_a_server_that_offers_neither_cimd_nor_registration_still_says_to_use_a_key():
    for options, url in (({"registration": False, "cimd": False}, CIMD_URL), ({"registration": False, "cimd": True}, None)):
        with pytest.raises(oauth.OAuthRefused) as refused:
            run(_sign_in(World(**options), cimd_url=url))
        assert refused.value.code == "no_registration" and "key" in refused.value.plain
    run(_sign_in(World(registration=False, cimd=True), cimd_url=CIMD_URL))        # CIMD needs no registration endpoint


def test_a_refresh_after_a_cimd_sign_in_uses_the_same_client_id():
    world = World(cimd=True)
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock, cimd_url=CIMD_URL))
    clock.now += 3600
    run(_grants(world, vault, clock=clock).access_token())
    refresh = [f for f in world.token_forms if f["grant_type"] == "refresh_token"]
    assert len(refresh) == 1 and refresh[0]["client_id"] == CIMD_URL and "client_secret" not in refresh[0]
    assert oauth.parse(vault.text)["client"]["registration"] == "cimd"


@pytest.mark.parametrize("error", ["invalid_client", "unauthorized_client"])
def test_a_token_exchange_that_refuses_our_cimd_client_says_so_in_plain_words(error):
    with pytest.raises(oauth.OAuthRefused) as refused:
        run(_sign_in(World(cimd=True, refuse_cimd=error), cimd_url=CIMD_URL))
    assert refused.value.code == "cimd_refused" and "did not accept our app" in refused.value.plain and "Sign in again" in refused.value.plain


def test_the_same_refusal_of_a_registered_client_is_an_ordinary_token_refusal():
    world = World(cimd=False)
    world.options["refuse_cimd"] = None
    async def attempt():
        async with world.client() as client:
            address, pending, state = await oauth.begin(url=MCP, scope=None, redirect_uri=REDIRECT, client=client)
        async def refuse(request):
            return httpx.Response(400, json={"error": "invalid_client"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
            return await oauth.finish(pending=pending, code="c", issuer_param=None, client=client, now=1.0)
    with pytest.raises(oauth.OAuthRefused) as refused:
        run(attempt())
    assert refused.value.code == "token"


@pytest.mark.parametrize("error", ["invalid_client", "unauthorized_client"])
def test_a_refresh_that_turns_our_cimd_client_away_ends_the_grant_and_remembers_it_for_the_next_sign_in(error):
    world = World(cimd=True)
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock, cimd_url=CIMD_URL))
    world.refresh_failure = error
    clock.now += 3600
    with pytest.raises(oauth.NeedsSignIn):
        run(_grants(world, vault, clock=clock).access_token())
    grant = oauth.parse(vault.text)
    assert grant["status"] == "needs_sign_in" and grant["cimd_refused"] is True and "access" not in grant and "refresh" not in grant


def test_the_same_refusal_of_a_registered_client_on_refresh_is_not_remembered_as_a_cimd_refusal():
    world = World(cimd=False)
    clock = Clock()
    vault, _ = run(_sign_in(world, clock=clock))
    world.refresh_failure = "invalid_client"
    clock.now += 3600
    with pytest.raises(oauth.NeedsSignIn):
        run(_grants(world, vault, clock=clock).access_token())
    grant = oauth.parse(vault.text)
    assert grant["status"] == "needs_sign_in" and "cimd_refused" not in grant

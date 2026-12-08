"""Item C2 (design 8.1): a sign-in grant lives in the client's credential custody and nowhere else.

Real Postgres. The grant is sealed like any credential (kind `mcp_oauth`), the credential routes cannot write or read it, no
connector's key helper releases it, only its owner opens it, and two updates of it run one after the other under the row lock."""
import asyncio
import json

import pytest
from sqlalchemy import select

from test_api import ALICE, api_db, no_network, on_the_host   # noqa: F401  (fixtures)
from test_sealed_credentials import credential_api, credential_root
from agentogami.contracts import GuardViolation, NotFound, SecretRef, SecretUnavailable
from agentogami.hosts import mcp_oauth as oauth
from agentogami.hosts.credential_schema import sealed
from agentogami.hosts.http_recipes import secret_of

pytestmark = pytest.mark.postgres
REF = "mcp_crm_oauth"
TOKEN = "synthetic-access-token-c2-not-live"


def _grant(extra=0):
    grant = {"v": 1, "status": "ready", "url": "https://mcp.example/mcp", "scope": None, "issuer": "https://auth.example",
             "resource": "https://mcp.example/mcp", "token_endpoint": "https://auth.example/token", "redirect_uri": "https://s/cb",
             "client": {"id": "c", "secret": None, "method": "none"}, "access": TOKEN, "refresh": "synthetic-refresh-c2", "n": extra}
    grant["bind"] = oauth.fingerprint(grant["url"], None, grant["issuer"], grant["resource"])
    return json.dumps(grant)


def test_a_grant_is_sealed_owned_unreadable_by_routes_and_serialised_by_the_row_lock(api_db, tmp_path):
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            alice = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert await service.grant_get(alice, REF) == (None, None)

            async def create(revision, text):
                assert (revision, text) == (None, None)
                return "created", _grant()
            assert await service.grant_update(alice, REF, create) == "created"
            revision, text = await service.grant_get(alice, REF)
            assert revision == 0 and json.loads(text)["access"] == TOKEN

            async with host.engine.connect() as connection:
                row = (await connection.execute(select(sealed).where(sealed.c.ref == REF))).mappings().one()
            assert row["kind"] == "mcp_oauth" and TOKEN.encode() not in bytes(row["ciphertext"]) and row["destination"] is None

            # the routes never write or show it
            put = await client.put(f"/api/credentials/{REF}", headers=ALICE, json={"value": _grant(), "kind": "mcp_oauth", "expected_revision": 1})
            assert put.status_code == 422
            listing = await client.get("/api/credentials", headers=ALICE)
            assert listing.status_code == 200 and TOKEN not in listing.text and "synthetic-refresh" not in listing.text
            assert [c["kind"] for c in listing.json()["credentials"] if c["ref"] == REF] == ["mcp_oauth"]

            # no connector's key helper releases it
            with pytest.raises(SecretUnavailable):
                await secret_of(service, alice)(SecretRef(secret=REF))

            # only its owner opens it
            bob = (await service._authority.current(host.settings.client_id, "t1", "u2")).principal
            with pytest.raises(NotFound):
                await service.grant_get(bob, REF)
            with pytest.raises(NotFound):
                await service.grant_update(bob, REF, create)

            # two updates at once run one after the other: each sees the other's write
            seen = []

            async def bump(revision, text):
                count = json.loads(text)["n"]
                seen.append(count)
                await asyncio.sleep(0.05)
                grant = json.loads(text)
                grant["n"] = count + 1
                return count, json.dumps(grant)
            await asyncio.gather(*[service.grant_update(alice, REF, bump) for _ in range(3)])
            assert sorted(seen) == [0, 1, 2] and json.loads((await service.grant_get(alice, REF))[1])["n"] == 3

            # an update that raises writes nothing and leaves the grant as it was
            async def fail(revision, text):
                raise oauth.NeedsSignIn(REF)
            before = await service.grant_get(alice, REF)
            with pytest.raises(oauth.NeedsSignIn):
                await service.grant_update(alice, REF, fail)
            assert await service.grant_get(alice, REF) == before

            # the sign-in routes are mounted on the host: the person's own, authenticated, and the callback open to the browser
            assert (await client.get("/api/mcp-oauth/crm", headers=ALICE)).status_code == 404        # no such server (not a 401, not a 500)
            assert (await client.get("/api/mcp-oauth/crm")).status_code == 401
            assert (await client.post("/api/mcp-oauth/crm/start", headers=ALICE)).status_code in (403, 404)
            assert (await client.get("/api/mcp-oauth/callback")).headers["location"].startswith("/?mcp_signin=flow")

            # a stored value of another kind is not a grant
            await service.put(alice, "plain_key", type("B", (), {"value": "v", "kind": "http", "expected_revision": None, "destination": None})())
            with pytest.raises(NotFound):
                await service.grant_get(alice, "plain_key")
    on_the_host(root, scenario())


def test_a_signed_in_server_counts_as_a_connection_whose_test_passed_only_while_its_grant_is_usable(api_db, tmp_path):
    """The build card and the designer's facts ask each recorded connection need for a stored credential of its kind with a passed
    test. A sign-in is shown to them as an `http` credential that passed exactly while its grant is ready for the server's address
    and scope, and never as anything else; and its text is not in what they read."""
    from agentogami import client_mcp
    from agentogami.hosts import client_mcp as host
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host_, model):
            service = app.state.credentials
            alice = (await service._authority.current(host_.settings.client_id, "t1", "u1")).principal
            owner = {"client_id": alice.client_id, "tenant_id": alice.tenant_id, "subject_id": alice.subject_id}
            declaration = client_mcp.declaration_of(name="crm", url="https://mcp.example/mcp", owner=owner, auth_kind="oauth")
            host._write(root, declaration)

            async def store(text):
                async def put(revision, current):
                    return None, text
                await service.grant_update(alice, REF, put)
            assert await service.current_tests(alice, [REF]) == []                        # nothing stored yet
            await store(_grant())
            [card] = await service.current_tests(alice, [REF])
            assert card["kind"] == "http" and card["current_success"] is True and card["destination"] is None
            assert TOKEN not in json.dumps(card, default=str)
            await store(json.dumps({**json.loads(_grant()), "status": "needs_sign_in"}))   # taken back
            [card] = await service.current_tests(alice, [REF])
            assert card["current_success"] is False and card["last_test"] == "needs_sign_in"
            await store(_grant())
            host._write(root, client_mcp.declaration_of(name="crm", url="https://mcp.example/mcp", owner=owner, auth_kind="oauth", scope="read"))
            [card] = await service.current_tests(alice, [REF])                             # the newest declaration asks for another scope
            assert card["current_success"] is False
    on_the_host(root, scenario())


def test_no_route_and_no_helper_link_can_write_over_a_sign_in_grant_or_take_its_reference(api_db, tmp_path):
    """A client's `PUT` (or a helper's link) of kind `http` over `mcp_<name>_oauth` would replace the grant with a value of the
    client's choosing, or make a key of the reference a sign-in uses. Both are refused, and the grant is untouched."""
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            alice = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal

            async def create(revision, text):
                return None, _grant()
            await service.grant_update(alice, REF, create)
            before = await service.grant_get(alice, REF)
            body = {"value": "an-http-key", "kind": "http", "expected_revision": before[0]}
            assert (await client.put(f"/api/credentials/{REF}", headers=ALICE, json=body)).status_code == 422
            assert (await client.put("/api/credentials/mcp_other_oauth", headers=ALICE, json={**body, "expected_revision": None})).status_code == 422
            assert await service.grant_get(alice, REF) == before and await service.grant_get(alice, "mcp_other_oauth") == (None, None)
            assert (await client.post(f"/api/credentials/{REF}/invite", headers=ALICE,
                                      json={"kind": "http", "service": "CRM", "label": "for Sam"})).status_code == 422
            assert (await client.post("/api/credentials/mcp_new_oauth/invite", headers=ALICE,
                                      json={"kind": "http", "service": "CRM", "label": "for Sam"})).status_code == 422
            # a helper's link made before this rule: its save is refused before the link is spent
            spent = []

            class Entry:
                by = "helper:link"

                async def consume(self, uow, now):
                    spent.append(now)
            put = type("B", (), {"value": "helper-value", "kind": "http", "expected_revision": before[0], "destination": None})()
            with pytest.raises(GuardViolation):
                await service.put(alice, REF, put, entry=Entry())
            assert spent == [] and await service.grant_get(alice, REF) == before
            # an ordinary key is still stored and invited as before
            assert (await client.put("/api/credentials/crm_key", headers=ALICE, json={**body, "expected_revision": None})).status_code == 204
            assert (await client.post("/api/credentials/crm_key/invite", headers=ALICE,
                                      json={"kind": "http", "service": "CRM", "label": "for Sam"})).status_code == 201
    on_the_host(root, scenario())

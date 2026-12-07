"""T05.56a-c: the "send to my developer" link. Real Postgres, the real credential store, the real routes.

a. The link works once.   b. It expires and it can be withdrawn.   c. It reaches only the write-only card.
"""
import asyncio
import logging
import re
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, update

from test_api import ALICE, BOB, CAROL, OPS, api_db, on_the_host  # noqa: F401 (fixtures)
from test_sealed_credentials import KEY, VALUE, credential_api, credential_root

from agentogami.contracts import SecretRef
from agentogami.hosts import credential_invites as inv
from agentogami.hosts.credential_schema import invites, sealed
from agentogami.hosts.credential_steps import EGRESS_VAR
from agentogami.testing.db import run_async  # noqa: F401

pytestmark = pytest.mark.postgres
OTHER = "other-secret-value-not-for-helpers"


def invite_root(tmp_path):
    from wiring_harness import edit_yaml
    root = credential_root(tmp_path)

    def more(deploy):
        for token in deploy["identity"]["tokens"]:
            if token["user"] == "u2":
                token["scopes"].append("credentials.write")
    edit_yaml(root / "deploy/dev.yaml", more)
    return root


async def make(client, ref="shop-key", who=ALICE, **body):
    body = {"kind": "http", "service": "WooCommerce store", "label": "for Sam", **body}
    return await client.post(f"/api/credentials/{ref}/invite", headers=who, json=body)


def token_of(response):
    return response.json()["path"].split("/c/", 1)[1]


def page_text(response):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", response.text))


async def save(client, token, value=VALUE, **extra):
    return await client.post(f"/c/{token}", data={"value": value, **extra})


async def cards(client, who=ALICE):
    return {row["ref"]: row for row in (await client.get("/api/credentials", headers=who)).json()["credentials"]}


async def age(host, invite_id, **values):
    async with host.engine.begin() as connection:
        await connection.execute(update(invites).where(invites.c.invite_id == invite_id).values(**values))


async def revision_of(host, ref):
    async with host.engine.connect() as connection:  # the schema is shared by the tests of this module: this client's rows only
        return (await connection.execute(select(sealed.c.revision).where(sealed.c.client_id == host.settings.client_id,
                                                                         sealed.c.ref == ref))).scalar_one_or_none()


# ---- T05.56a: the link works once ----------------------------------------------------------------------------------------


def test_t0556a_the_link_works_once_and_records_who_entered_it(api_db, tmp_path, caplog):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            caplog.set_level(logging.DEBUG)
            made = await make(client)
            assert made.status_code == 201, made.text
            assert made.headers["cache-control"] == "no-store"
            token = token_of(made)
            invite_id = made.json()["invite_id"]
            # Opening the card needs no account, and opening it (even twice, as a chat app's link preview does) spends nothing.
            for _ in range(2):
                opened = await client.get(f"/c/{token}")
                assert opened.status_code == 200 and "Connect WooCommerce store" in opened.text
            assert await revision_of(host, "shop-key") is None
            saved = await save(client, token)
            assert saved.status_code == 200 and "Saved" in saved.text
            assert VALUE not in saved.text, "the page never shows the value back"
            # The credential is the client's, and records who entered it and when.
            card = (await cards(client))["shop-key"]
            assert card["entered_by"] == "helper:" + invite_id and card["entered_at"] is not None
            actor = (await app.state.credentials._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await app.state.credentials._resolver(actor, "shop-key").resolve(SecretRef(secret="shop-key"))).reveal() == VALUE
            assert (await cards(client, BOB)).get("shop-key") is None, "another person of the account does not own it"
            # The second use is refused, and changes nothing.
            again = await save(client, token, value="a-second-value-0556")
            assert again.status_code == 410
            assert await revision_of(host, "shop-key") == 0
            assert (await client.get(f"/c/{token}")).status_code == 410
            states = {row["invite_id"]: row["state"] for row in (await client.get("/api/credentials/shop-key/invites", headers=ALICE)).json()["invites"]}
            assert states == {invite_id: "used"}
            assert VALUE not in caplog.text and "a-second-value-0556" not in caplog.text
            assert token not in (await client.get("/api/credentials/shop-key/invites", headers=ALICE)).text, "a token is shown once"
    on_the_host(root, scenario())


def test_t0556a_two_helpers_racing_save_exactly_one_value(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            token = token_of(await make(client))
            results = await asyncio.gather(*(save(client, token, value=f"racing-value-{n}-0556") for n in range(6)))
            assert sorted(r.status_code for r in results).count(200) == 1, [r.status_code for r in results]
            assert all(r.status_code in {200, 409, 410} for r in results)
            assert await revision_of(host, "shop-key") == 0
    on_the_host(root, scenario())


def test_t0556a_a_database_link_stores_the_user_and_password_the_sql_helper_reads(api_db, tmp_path):
    root = invite_root(tmp_path)
    destination = {"host": "db.example.com", "port": 5432, "database": "shop", "schema": "public", "driver": "postgresql"}

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            made = await make(client, ref="shop-db", kind="postgresql", service="Shop database", destination=destination)
            assert made.status_code == 201, made.text
            token = token_of(made)
            page = (await client.get(f"/c/{token}")).text
            for shown in ("db.example.com", "5432", "shop", "CREATE ROLE agentogami_ro", "GRANT SELECT ON ALL TABLES IN SCHEMA public"):
                assert shown in page
            assert (await client.post(f"/c/{token}", data={"user": "ro_user"})).status_code == 422  # a missing field is not saved
            assert await revision_of(host, "shop-db") is None, "a form that is not complete spends nothing"
            assert (await client.post(f"/c/{token}", data={"user": "ro_user", "password": "p@ss/word 0556"})).status_code == 200
            actor = (await app.state.credentials._authority.current(host.settings.client_id, "t1", "u1")).principal
            stored = (await app.state.credentials._resolver(actor, "shop-db").resolve(SecretRef(secret="shop-db"))).reveal()
            assert __import__("json").loads(stored) == {"user": "ro_user", "password": "p@ss/word 0556"}
            card = (await cards(client))["shop-db"]
            assert card["destination"]["host"] == "db.example.com" and card["kind"] == "postgresql"
    on_the_host(root, scenario())


# ---- T05.56b: the link expires and can be withdrawn ----------------------------------------------------------------------


def test_t0556b_the_link_expires_after_24_hours(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            made = await make(client)
            token, invite_id = token_of(made), made.json()["invite_id"]
            row = (await client.get("/api/credentials/shop-key/invites", headers=ALICE)).json()["invites"][0]
            from datetime import datetime
            span = datetime.fromisoformat(row["expires_at"]) - datetime.fromisoformat(row["created_at"])
            assert span == inv.LIFETIME == timedelta(hours=24)
            await age(host, invite_id, created_at=datetime.fromisoformat(row["created_at"]) - timedelta(hours=25),
                      expires_at=datetime.fromisoformat(row["created_at"]) - timedelta(hours=1))
            expired = await client.get(f"/c/{token}")
            assert expired.status_code == 410 and "expired" in page_text(expired)
            assert (await save(client, token)).status_code == 410
            assert await revision_of(host, "shop-key") is None, "an expired link writes nothing"
            assert (await client.get("/api/credentials/shop-key/invites", headers=ALICE)).json()["invites"][0]["state"] == "expired"
    on_the_host(root, scenario())


def test_t0556b_the_client_can_withdraw_an_unused_link_and_only_the_client(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            made = await make(client)
            token, invite_id = token_of(made), made.json()["invite_id"]
            assert (await client.delete(f"/api/credentials/invites/{invite_id}", headers=BOB)).status_code == 404, "not Bob's link"
            assert (await client.delete(f"/api/credentials/invites/{invite_id}")).status_code == 401
            assert (await client.get(f"/c/{token}")).status_code == 200
            assert (await client.delete(f"/api/credentials/invites/{invite_id}", headers=ALICE)).status_code == 204
            gone = await client.get(f"/c/{token}")
            assert gone.status_code == 410 and "withdrawn" in page_text(gone)
            assert (await save(client, token)).status_code == 410
            assert await revision_of(host, "shop-key") is None
            assert (await client.delete(f"/api/credentials/invites/{invite_id}", headers=ALICE)).status_code == 404, "already withdrawn"
            # A used link cannot be withdrawn (there is nothing left to withdraw).
            second = await make(client)
            assert (await save(client, token_of(second))).status_code == 200
            assert (await client.delete(f"/api/credentials/invites/{second.json()['invite_id']}", headers=ALICE)).status_code == 404
    on_the_host(root, scenario())


def test_t0556b_a_link_dies_with_its_makers_access(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credential_invites
            config = app.state.credentials._config
            key = inv.signing_key(KEY)
            now = host_now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
            ghost = "0123456789abcdef0123456789abcdef"
            async with host.engine.begin() as connection:
                from sqlalchemy import insert
                await connection.execute(insert(invites).values(client_id=host.settings.client_id, tenant_id="t1", invite_id=ghost,
                    ref="shop-key", owner_subject_id="nobody-here", kind="http", need={"service": "Shop"}, key_id=config.active_key_id,
                    created_at=now, expires_at=now + timedelta(hours=24)))
            token = inv.mint(key, {"v": 1, "c": host.settings.client_id, "t": "t1", "i": ghost, "k": config.active_key_id,
                                   "exp": int((now + timedelta(hours=24)).timestamp())})
            gone = await client.get(f"/c/{token}")
            assert gone.status_code == 410 and "withdrawn" in page_text(gone), "an owner who no longer exists leaves no live link"
            assert (await save(client, token)).status_code == 410
            assert await revision_of(host, "shop-key") is None
    on_the_host(root, scenario())


# ---- T05.56c: the link reaches only the write-only card --------------------------------------------------------------------


def test_t0556c_the_page_shows_no_secret_no_other_credential_and_no_other_page(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            assert (await client.put("/api/credentials/other-secret", headers=ALICE,
                json={"value": OTHER, "kind": "http", "expected_revision": None})).status_code == 204
            made = await make(client)
            token = token_of(made)
            opened = await client.get(f"/c/{token}")
            for text in (opened.text, (await save(client, token)).text, (await client.get(f"/c/{token}")).text):
                text = text.replace(token, "TOKEN")  # the link's own address is the one thing it may repeat
                for forbidden in (OTHER, KEY, VALUE, "other-secret", "u1", "u2", "t1", "credentials/sealing", host.settings.client_id):
                    assert forbidden not in text, forbidden
            # Strict document headers: nothing loads, no framing, nothing cached, no referrer.
            for name, wanted in {"cache-control": "no-store", "referrer-policy": "no-referrer", "x-frame-options": "DENY"}.items():
                assert opened.headers[name] == wanted
            csp = opened.headers["content-security-policy"]
            assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "form-action 'self'" in csp
            for loads in ("<script", "<link", "<img", "<iframe", "src=", "href=", "url(", "@import"):
                assert loads not in opened.text.lower(), loads
            # The token is not a bearer token, and /c/ holds only the card, the save and the test.
            for path in ("/api/credentials", "/api/credential-steps?kind=http"):
                assert (await client.get(path, headers={"Authorization": f"Bearer {token}"})).status_code == 401
            for path in (f"/c/{token}/x", f"/c/{token}/../api/credentials", "/c/", "/c"):
                assert (await client.get(path)).status_code in {404, 405}, path
            assert (await client.put(f"/c/{token}", content=b"{}")).status_code == 405
            assert (await client.delete(f"/c/{token}")).status_code == 405
    on_the_host(root, scenario())


def test_t0556c_the_helper_cannot_choose_the_ref_the_kind_or_the_destination(api_db, tmp_path):
    root = invite_root(tmp_path)
    destination = {"host": "db.example.com", "port": 5432, "database": "shop", "schema": "public", "driver": "postgresql"}

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            token = token_of(await make(client, ref="shop-db", kind="postgresql", service="Shop database", destination=destination))
            sent = await client.post(f"/c/{token}", data={"user": "ro_user", "password": "pw-0556-xyz", "ref": "other-secret", "kind": "http",
                "destination": "{\"host\": \"evil.example.com\"}", "host": "evil.example.com", "expected_revision": "7"})
            assert sent.status_code == 200
            cards_now = await cards(client)
            assert set(cards_now) == {"shop-db"}, "only the link's own ref was written"
            assert cards_now["shop-db"]["kind"] == "postgresql" and cards_now["shop-db"]["destination"]["host"] == "db.example.com"
            # Neither the page nor a JSON post can name another ref or a value of another shape.
            fresh = token_of(await make(client, ref="shop-db2", kind="postgresql", service="Shop database", destination=destination))
            assert (await client.post(f"/c/{fresh}", json={"user": "a", "password": "b"})).status_code == 422
            assert await revision_of(host, "shop-db2") is None
    on_the_host(root, scenario())


def test_t0556c_the_connection_test_is_only_for_the_value_this_link_saved(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            assert (await client.put("/api/credentials/other-secret", headers=ALICE,
                json={"value": OTHER, "kind": "http", "expected_revision": None})).status_code == 204
            borrowed = token_of(await make(client, ref="other-secret"))
            assert (await client.post(f"/c/{borrowed}/test")).status_code == 409, "a value Alice entered is not this link's to probe"
            token = token_of(await make(client))
            assert (await client.post(f"/c/{token}/test")).status_code == 409, "nothing saved yet"
            assert (await save(client, token)).status_code == 200
            tested = await client.post(f"/c/{token}/test")
            assert tested.status_code == 200 and "probe_unsupported" in tested.text, "an HTTP credential has no probe here: said honestly"
            assert VALUE not in tested.text
            # After use, the page still offers the test and nothing else.
            reopened = await client.get(f"/c/{token}")
            assert reopened.status_code == 410 and f"/c/{token}/test" in reopened.text and 'type="password"' not in reopened.text
            assert (await client.post(f"/c/{token}/test", content=b"x=1")).status_code == 422
    on_the_host(root, scenario())


def test_t0556c_forged_and_broken_tokens_are_one_404(api_db, tmp_path, monkeypatch):
    from agentogami.hosts.credential_invite_routes import HELPER_LIMITS
    for name in ("bad", "save", "open"):
        monkeypatch.setitem(HELPER_LIMITS, name, 1000)  # this test sends many; the limits have their own test
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            made = await make(client)
            token = token_of(made)
            claims = inv.peek(token)
            config = app.state.credentials._config
            wrong = inv.mint(inv.signing_key("some-other-key-0556-0000000000000"), claims)
            foreign = inv.mint(inv.signing_key(KEY), {**claims, "c": "another-client"})
            unknown = inv.mint(inv.signing_key(KEY), {**claims, "i": "f" * 32})
            retargeted = inv.mint(inv.signing_key(KEY), {**claims, "k": "v9"})
            head, payload, signature = token.split(".")
            flipped = ".".join((head, payload, signature[:-2] + ("AA" if signature[-2:] != "AA" else "BB")))
            tampered = ".".join((head, payload[:-2] + "AA", signature))
            bad = [wrong, foreign, unknown, retargeted, flipped, tampered, "cit1.", "cit1.x.y", "cit2." + token[5:], "x" * 3000, "wst1." + token[5:]]
            bodies = set()
            for item in bad:
                for response in (await client.get(f"/c/{item}"), await client.post(f"/c/{item}", data={"value": VALUE})):
                    assert response.status_code == 404, (item[:30], response.status_code)
                    bodies.add(response.text)
            assert len(bodies) == 1, "every invalid token gets the same answer"
            assert await revision_of(host, "shop-key") is None
            assert (await client.get(f"/c/{token}")).status_code == 200, "the real link is untouched"
            assert config.active_key_id == "v1"
    on_the_host(root, scenario())


def test_t0556c_guessing_is_rate_limited_per_address(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            codes = [(await client.get(f"/c/cit1.guess{n}.guess")).status_code for n in range(inv_limit() + 3)]
            assert codes[: inv_limit()] == [404] * inv_limit() and codes[-1] == 429
            limited = await client.get("/c/cit1.guess.guess")
            assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1
    on_the_host(root, scenario())


def inv_limit():
    from agentogami.hosts.credential_invite_routes import HELPER_LIMITS
    return HELPER_LIMITS["bad"]


# ---- the client's side ------------------------------------------------------------------------------------------------------


def test_t0556_making_a_link_needs_the_clients_credential_authority(api_db, tmp_path):
    root = invite_root(tmp_path)
    destination = {"host": "db.example.com", "port": 5432, "database": "shop", "schema": "public", "driver": "postgresql"}

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            assert (await client.post("/api/credentials/shop-key/invite", json={"kind": "http", "service": "S"})).status_code == 401
            assert (await make(client, who=OPS)).status_code == 404, "no credentials.write, no link"
            assert (await client.put("/api/credentials/bobs-key", headers=BOB,
                json={"value": VALUE, "kind": "http", "expected_revision": None})).status_code == 204
            assert (await make(client, ref="bobs-key", who=ALICE)).status_code == 404, "a ref another person owns"
            # The description is the same strict shape as the card itself.
            for bad in ({"kind": "postgresql"}, {"kind": "http", "destination": destination}, {"kind": "ftp"}, {"service": ""},
                        {"language": "de"}, {"label": "x" * 81}, {"extra": 1}, {"kind": "postgresql", "destination": {**destination, "driver": "mysql"}}):
                response = await make(client, **bad)
                assert response.status_code == 422, (bad, response.status_code)
            assert (await client.post("/api/credentials/shop-key/invite", headers=ALICE, content=b"not json")).status_code in {415, 422}
            # At most ten open links per person.
            assert inv.MAX_LIVE_PER_OWNER == 10
            for _ in range(10):
                assert (await make(client)).status_code == 201
            assert (await make(client)).status_code == 429
    on_the_host(root, scenario())


def test_t0556_the_guided_steps_serve_the_card_and_the_helper_alike(api_db, tmp_path, monkeypatch):
    root = invite_root(tmp_path)
    monkeypatch.setenv(EGRESS_VAR, "203.0.113.7")

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            assert (await client.get("/api/credential-steps?kind=mysql")).status_code == 401
            mysql = (await client.get("/api/credential-steps?kind=mysql&database=shop", headers=ALICE)).json()
            text = " ".join(step["text"] + step.get("statement", "") for step in mysql["steps"])
            assert mysql["guide"] == "mysql" and mysql["egress_ip"] == "203.0.113.7"
            assert "GRANT SELECT ON `shop`.*" in text and "'agentogami_ro'@'203.0.113.7'" in text and "cPanel" in text
            woo = (await client.get("/api/credential-steps?kind=http&service=WooCommerce%20store", headers=ALICE)).json()
            assert woo["guide"] == "woocommerce" and "REST API" in " ".join(step["text"] for step in woo["steps"])
            hostile = (await client.get("/api/credential-steps", headers=ALICE, params={"kind": "postgresql", "database": "x'; DROP TABLE y; --"})).json()
            assert "DROP" not in " ".join(step.get("statement", "") for step in hostile["steps"]), "a name that is not an identifier is never pasted"
            assert (await client.get("/api/credential-steps?kind=ftp", headers=ALICE)).status_code == 422
            made = await make(client, ref="shop-db", kind="mysql", service="Shop database",
                destination={"host": "db.example.com", "port": 3306, "database": "shop", "schema": "shop", "driver": "mysql"})
            helper_page = (await client.get(f"/c/{token_of(made)}")).text
            assert "203.0.113.7" in helper_page and "GRANT SELECT ON `shop`.*" in helper_page
    on_the_host(root, scenario())


def test_t0556_the_helper_page_reads_right_to_left_in_persian(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            token = token_of(await make(client, language="fa", service="فروشگاه من"))
            opened = await client.get(f"/c/{token}")
            assert 'lang="fa" dir="rtl"' in opened.text and "اتصال فروشگاه من" in opened.text
            assert 'name="value"' in opened.text, "the form is the same form"
            english = await client.get(f"/c/{token_of(await make(client))}")
            assert 'lang="en" dir="ltr"' in english.text
    on_the_host(root, scenario())


# ---- the spend is part of the save --------------------------------------------------------------------------------------------


def test_t0556a_a_page_that_went_stale_cannot_spend_a_link_that_is_no_longer_live(api_db, tmp_path):
    """The page was loaded while the link was live; before the save it was used, withdrawn or ran out. The spend is a guarded
    UPDATE in the saving transaction, so the stale view cannot write."""
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credential_invites
            for how, reason in (("revoke", "revoked"), ("expire", "expired"), ("use", "used")):
                ref = "stale-" + how
                made = await make(client, ref=ref)
                token, invite_id = token_of(made), made.json()["invite_id"]
                view = await service.view(token)
                assert view is not None and view.state == "live"
                if how == "revoke":
                    assert (await client.delete(f"/api/credentials/invites/{invite_id}", headers=ALICE)).status_code == 204
                elif how == "expire":
                    from datetime import datetime
                    row = (await client.get(f"/api/credentials/{ref}/invites", headers=ALICE)).json()["invites"][0]
                    created = datetime.fromisoformat(row["created_at"])
                    await age(host, invite_id, created_at=created - timedelta(hours=25), expires_at=created - timedelta(hours=1))
                else:
                    assert (await save(client, token)).status_code == 200
                with pytest.raises(inv.InviteRefused) as refused:
                    await service.submit(view, {"value": "stale-value-0556"})
                assert refused.value.reason == reason, (how, refused.value.reason)
                if how != "use":
                    assert await revision_of(host, ref) is None, "a stale page writes nothing"
                else:
                    actor = (await app.state.credentials._authority.current(host.settings.client_id, "t1", "u1")).principal
                    assert (await app.state.credentials._resolver(actor, ref).resolve(SecretRef(secret=ref))).reveal() == VALUE
    on_the_host(root, scenario())


def test_t0556a_a_save_that_fails_spends_nothing(api_db, tmp_path, monkeypatch):
    """The link is spent in the transaction that stores the value: if the store cannot seal (no key), the link is still good."""
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            token = token_of(await make(client))
            real = host.secrets.resolve
            calls = []

            async def key_gone_when_sealing(ref):
                calls.append(ref.secret)
                if len(calls) == 2:  # the first read checks the link's signature; the second is the store sealing the value
                    from agentogami.contracts import SecretErrorKind, SecretUnavailable
                    raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
                return await real(ref)
            monkeypatch.setattr(host.secrets, "resolve", key_gone_when_sealing, raising=False)
            failed = await save(client, token)
            assert failed.status_code == 503 and "secure store is not available" in failed.text, failed.status_code
            assert len(calls) == 2
            monkeypatch.setattr(host.secrets, "resolve", real, raising=False)
            assert await revision_of(host, "shop-key") is None
            again = await save(client, token)
            assert again.status_code == 200, "the link was not burnt by the failed save"
            assert await revision_of(host, "shop-key") == 0
    on_the_host(root, scenario())


def test_t0556c_the_clients_words_are_escaped_on_the_helper_page(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            made = await make(client, service='<script>alert("x")</script> & Co', label='<img src=x onerror=alert(1)>')
            page = (await client.get("/c/" + token_of(made))).text
            assert "<script>alert" not in page and "<img src=x" not in page
            assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; Co" in page and "&lt;img src=x onerror=alert(1)&gt;" in page
    on_the_host(root, scenario())


def test_t0556_a_database_form_needs_a_real_user_and_password(api_db, tmp_path):
    root = invite_root(tmp_path)
    destination = {"host": "db.example.com", "port": 5432, "database": "shop", "schema": "public", "driver": "postgresql"}

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            token = token_of(await make(client, ref="shop-db", kind="postgresql", service="Shop database", destination=destination))
            for form in ({"user": "   ", "password": "pw-0556"}, {"user": "ro", "password": "   "}, {"user": "", "password": ""},
                         {"user": "ro", "password": "x" * 8193}):
                assert (await client.post(f"/c/{token}", data=form)).status_code == 422, form.keys()
            assert await revision_of(host, "shop-db") is None, "no unusable form spends the link or stores a value"
            assert (await client.post(f"/c/{token}", data={"user": "ro", "password": "pw-0556"})).status_code == 200
    on_the_host(root, scenario())


def test_t0556_a_ssh_route_may_not_name_the_credential_it_protects(api_db, tmp_path):
    import base64
    root = invite_root(tmp_path)
    key = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + b"x" * 32).decode()
    route = {"credential_version": "0", "bastion_host": "bastion.example.com", "bastion_port": 22, "host_key": key, "target_ip": "10.1.2.3"}
    base = {"host": "db.example.com", "port": 5432, "database": "shop", "schema": "public", "driver": "postgresql"}

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            own = {**base, "ssh": {**route, "credential": "shop-db"}}
            assert (await make(client, ref="shop-db", kind="postgresql", service="S", destination=own)).status_code == 422
            other = {**base, "ssh": {**route, "credential": "bastion-key"}}
            assert (await make(client, ref="shop-db", kind="postgresql", service="S", destination=other)).status_code == 201
    on_the_host(root, scenario())


def test_t0556c_signatures_are_compared_in_constant_time(api_db, tmp_path, monkeypatch):
    root = invite_root(tmp_path)
    seen = []
    real = inv.hmac.compare_digest
    monkeypatch.setattr(inv.hmac, "compare_digest", lambda a, b: seen.append(1) or real(a, b))

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            token = token_of(await make(client))
            seen.clear()  # the bearer check of `make` also compares digests; only the link's own check counts
            assert (await client.get(f"/c/{token}")).status_code == 200
            assert seen, "the signature is checked with hmac.compare_digest"
    on_the_host(root, scenario())


def test_t0556c_a_link_is_bound_to_the_sealing_key_it_was_made_under(api_db, tmp_path):
    """Two sealing keys are configured (rotation). A token signed under the other key, or naming it, is not this link."""
    from wiring_harness import edit_yaml
    from agentogami.adapters.secrets import variable_for
    root = invite_root(tmp_path)
    second = SecretRef(secret="credentials/sealing/v2")
    other_key = "synthetic-second-sealing-key-0556-not-live"

    def rotate(deploy):
        deploy["credentials"]["keys"]["v2"] = {"secret": second.secret}
    edit_yaml(root / "deploy/dev.yaml", rotate)

    async def scenario():
        async with credential_api(api_db, tmp_path, root, key_values={variable_for(second): other_key}) as (client, app, host, model):
            made = await make(client)
            token = token_of(made)
            claims = inv.peek(token)
            assert claims["k"] == "v1" and (await client.get(f"/c/{token}")).status_code == 200
            as_v2 = inv.mint(inv.signing_key(other_key), {**claims, "k": "v2"})
            under_v2_named_v1 = inv.mint(inv.signing_key(other_key), claims)
            for forged in (as_v2, under_v2_named_v1):
                assert (await client.get(f"/c/{forged}")).status_code == 404
                assert (await save(client, forged)).status_code == 404
            assert await revision_of(host, "shop-key") is None
    on_the_host(root, scenario())


# ---- security review S2, S3 -----------------------------------------------------------------------------------------------------


def test_t0556_s2_an_unexpected_error_never_logs_the_links_address(api_db, tmp_path, caplog, monkeypatch):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            token = token_of(await make(client))

            async def broken(_token):
                raise RuntimeError("boom")
            monkeypatch.setattr(app.state.credential_invites, "view", broken)
            caplog.set_level(logging.DEBUG)
            for response in (await client.get(f"/c/{token}"), await client.post(f"/c/{token}", data={"value": VALUE}),
                             await client.post(f"/c/{token}/test")):
                assert response.status_code == 500 and response.json() == {"detail": "internal error"}
            # The host's own log lines (the test client's httpx logger prints its own URL, which is not the host).
            host_records = [record for record in caplog.records if record.name.startswith("agentogami")]
            logged = "\n".join(record.getMessage() + (record.exc_text or "") for record in host_records)
            assert "unexpected error in GET /c/<redacted>" in logged and "POST /c/<redacted>" in logged
            assert token not in logged and VALUE not in logged and "cit1." not in logged
            other = await client.get("/api/credentials/does/not/exist")  # other paths are still logged as they are
            assert other.status_code == 404
    on_the_host(root, scenario())


def test_t0556_s3_a_used_link_stops_testing_when_it_expires(api_db, tmp_path):
    root = invite_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            from datetime import datetime
            made = await make(client)
            token, invite_id = token_of(made), made.json()["invite_id"]
            assert (await save(client, token)).status_code == 200
            assert (await client.post(f"/c/{token}/test")).status_code == 200, "a used link tests while it has not expired"
            row = (await client.get("/api/credentials/shop-key/invites", headers=ALICE)).json()["invites"][0]
            created = datetime.fromisoformat(row["created_at"])
            await age(host, invite_id, created_at=created - timedelta(hours=25), expires_at=created - timedelta(hours=1))
            late = await client.post(f"/c/{token}/test")
            assert late.status_code == 410 and "expired" in page_text(late)
            stale = await app.state.credential_invites.view(token)
            with pytest.raises(inv.InviteRefused) as refused:
                await app.state.credential_invites.test(stale)
            assert refused.value.reason in {"expired", "used"}
    on_the_host(root, scenario())

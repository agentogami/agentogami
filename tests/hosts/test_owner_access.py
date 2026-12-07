"""Owner access for the agent appliance (`hosts/owner_access.py`; Docker feature step 3, proposed): the setup code,
the passphrase, owner sessions and the owner's API keys, through the host's own `Authenticator`. Each refusal of the step's
"proves" column is an attack case here: the setup code works once; no session is 401; a cross-site POST is refused;
guessing is slowed; a revoked key fails at once.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from agentogami.contracts import PolicySpec, Principal
from agentogami.hosts import owner_access
from agentogami.hosts.api import _invalid, bearer
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.owner_access import OwnerAccess, owner_router

HOST = "agent.example:8080"
PRODUCTION_COST = (owner_access.SCRYPT_N, owner_access.SCRYPT_R, owner_access.SCRYPT_P)  # before the cheap fixture
SAME = {"Origin": f"http://{HOST}"}
PASSPHRASE = "a long owner passphrase"


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    """The production cost (2**17) is checked once, below; the rest use a cheap one so the suite stays fast."""
    monkeypatch.setattr(owner_access, "SCRYPT_N", 2 ** 12)


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def opened(path: Path, caplog, clock=None) -> tuple[OwnerAccess, str | None]:
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="agentogami.hosts.owner_access"):
        access = OwnerAccess.open(path, client_id="bakery", policy=PolicySpec(), clock=clock or Clock())
    found = re.search(r"owner setup code: ([0-9A-Z-]+)", caplog.text)
    return access, found.group(1) if found else None


def app_for(access: OwnerAccess, environ: dict | None = None) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, _invalid)  # the host's: never the input back
    authenticator = Authenticator((), owner=access)

    @app.get("/api/whoami")
    async def whoami(principal: Principal = Depends(bearer(authenticator))):
        return {"subject": principal.subject_id, "scopes": sorted(principal.scopes)}

    @app.post("/api/runs-like")
    async def change(principal: Principal = Depends(bearer(authenticator))):
        return {"subject": principal.subject_id}

    app.include_router(owner_router(access, environ={} if environ is None else environ))
    return TestClient(app, base_url=f"http://{HOST}")


def signed_in(tmp_path: Path, caplog) -> tuple[OwnerAccess, TestClient]:
    access, code = opened(tmp_path / "owner.json", caplog)
    client = app_for(access)
    assert client.post("/api/owner/setup", json={"code": code, "passphrase": PASSPHRASE}, headers=SAME).status_code == 201
    return access, client


def test_the_setup_code_works_once(tmp_path, caplog) -> None:
    access, code = opened(tmp_path / "owner.json", caplog)
    assert code is not None and access.set_up is False
    client = app_for(access)
    assert client.get("/api/owner/state").json() == {"set_up": False, "signed_in": False, "product": "agentogami"}
    assert client.post("/api/owner/setup", json={"code": "WRNG-CODE-0000", "passphrase": PASSPHRASE},
                       headers=SAME).status_code == 401
    typed = code.lower().replace("-", " ")  # as a person might type it from the log
    first = client.post("/api/owner/setup", json={"code": typed, "passphrase": PASSPHRASE}, headers=SAME)
    assert first.status_code == 201 and client.get("/api/whoami").json()["subject"] == "owner"
    again = app_for(access).post("/api/owner/setup", json={"code": code, "passphrase": "another passphrase!!"},
                                 headers=SAME)
    assert again.status_code == 401
    reopened, new_code = opened(tmp_path / "owner.json", caplog)
    assert reopened.set_up and new_code is None  # set up: no new code at the next start


def test_the_state_names_the_product_before_any_session(tmp_path, caplog) -> None:
    """The sign-in page shows the product's name beside the logo, so a rename (`APPLIANCE_PRODUCT_NAME`) reaches it too;
    a blank setting is the default, never an empty name."""
    access, _ = opened(tmp_path / "owner.json", caplog)
    named = app_for(access, {"APPLIANCE_PRODUCT_NAME": "  Acme agents "}).get("/api/owner/state").json()
    assert named == {"set_up": False, "signed_in": False, "product": "Acme agents"}
    assert app_for(access, {"APPLIANCE_PRODUCT_NAME": "   "}).get("/api/owner/state").json()["product"] == "agentogami"


def test_a_code_from_an_earlier_start_no_longer_works(tmp_path, caplog) -> None:
    _, old = opened(tmp_path / "owner.json", caplog)
    access, new = opened(tmp_path / "owner.json", caplog)
    client = app_for(access)
    assert client.post("/api/owner/setup", json={"code": old, "passphrase": PASSPHRASE}, headers=SAME).status_code == 401
    assert client.post("/api/owner/setup", json={"code": new, "passphrase": PASSPHRASE}, headers=SAME).status_code == 201


def test_a_short_passphrase_is_refused(tmp_path, caplog) -> None:
    access, code = opened(tmp_path / "owner.json", caplog)
    answer = app_for(access).post("/api/owner/setup", json={"code": code, "passphrase": "tiny9pw"}, headers=SAME)
    assert answer.status_code == 422 and "tiny9pw" not in answer.text and code not in answer.text
    assert access.set_up is False


def test_no_session_means_401(tmp_path, caplog) -> None:
    access, _ = signed_in(tmp_path, caplog)
    stranger = app_for(access)
    assert stranger.get("/api/whoami").status_code == 401
    assert stranger.get("/api/owner/keys", headers=SAME).status_code == 401
    stranger.cookies.set("agentogami_owner", "a-guessed-session-token-0123456789")
    assert stranger.get("/api/whoami").status_code == 401


def test_a_cross_site_post_is_refused_even_with_the_cookie(tmp_path, caplog) -> None:
    _, client = signed_in(tmp_path, caplog)
    assert client.post("/api/runs-like", headers=SAME).status_code == 200
    for headers in ({"Origin": "https://evil.example"}, {}, {"Origin": "null"}):
        assert client.post("/api/runs-like", headers=headers).status_code == 401
        assert client.post("/api/owner/keys", json={"name": "ci"}, headers=headers).status_code == 403
    assert client.get("/api/whoami", headers={"Origin": "https://evil.example"}).status_code == 200  # a read: SameSite


def test_guessing_is_slowed_and_never_hashes_past_the_limit(tmp_path, caplog, monkeypatch) -> None:
    access, client = signed_in(tmp_path, caplog)
    hashed = []
    real = owner_access._scrypt
    monkeypatch.setattr(owner_access, "_scrypt", lambda *args: hashed.append(1) or real(*args))
    codes = [client.post("/api/owner/login", json={"passphrase": f"guess number {n:04d}"}, headers=SAME).status_code
             for n in range(owner_access.LOGIN_ATTEMPTS - 1)]  # the setup above used one try of the window
    assert set(codes) == {401}
    limited = client.post("/api/owner/login", json={"passphrase": PASSPHRASE}, headers=SAME)
    assert limited.status_code == 429 and len(hashed) == owner_access.LOGIN_ATTEMPTS - 1


def test_the_owners_keys_are_shown_once_and_a_revoked_key_fails_at_once(tmp_path, caplog) -> None:
    access, client = signed_in(tmp_path, caplog)
    made = client.post("/api/owner/keys", json={"name": "website backend"}, headers=SAME)
    assert made.status_code == 201
    key = made.json()["key"]
    assert key.startswith("ak_") and len(key) > 40
    listed = client.get("/api/owner/keys").json()["keys"]
    assert listed == [{"id": made.json()["id"], "name": "website backend", "hint": key[-4:],
                       "created_at": made.json()["created_at"], "revoked_at": None}]
    system = app_for(access)
    who = system.get("/api/whoami", headers={"Authorization": f"Bearer {key}"})
    assert who.status_code == 200 and who.json()["subject"] == f"key-{made.json()['id']}"
    assert "credentials.write" not in who.json()["scopes"]
    identity = access.current("bakery", "bakery", who.json()["subject"])
    assert identity is not None and identity.client_staff is False  # a key never approves
    assert system.post("/api/owner/keys", json={"name": "x"}, headers={**SAME, "Authorization": f"Bearer {key}"}
                       ).status_code == 401  # a key cannot make keys
    assert client.delete(f"/api/owner/keys/{made.json()['id']}", headers=SAME).status_code == 204
    assert system.get("/api/whoami", headers={"Authorization": f"Bearer {key}"}).status_code == 401
    assert access.current("bakery", "bakery", who.json()["subject"]) is None


def test_a_new_passphrase_ends_every_other_session(tmp_path, caplog) -> None:
    access, first = signed_in(tmp_path, caplog)
    second = app_for(access)
    assert second.post("/api/owner/login", json={"passphrase": PASSPHRASE}, headers=SAME).status_code == 200
    changed = first.post("/api/owner/passphrase", json={"current": PASSPHRASE, "new": "the new owner passphrase"},
                         headers=SAME)
    assert changed.status_code == 200
    assert first.get("/api/whoami").status_code == 200 and second.get("/api/whoami").status_code == 401
    assert second.post("/api/owner/login", json={"passphrase": PASSPHRASE}, headers=SAME).status_code == 401


def test_sign_out_ends_the_session_and_clears_the_cookie(tmp_path, caplog) -> None:
    _, client = signed_in(tmp_path, caplog)
    token = client.cookies.get("agentogami_owner")
    out = client.post("/api/owner/logout", headers=SAME)
    assert out.status_code == 204 and "agentogami_owner=\"\"" in ";".join(out.headers.get_list("set-cookie"))
    client.cookies.set("agentogami_owner", token)
    assert client.get("/api/whoami").status_code == 401


def test_a_session_expires(tmp_path, caplog) -> None:
    clock = Clock()
    access, code = opened(tmp_path / "owner.json", caplog, clock)
    client = app_for(access)
    client.post("/api/owner/setup", json={"code": code, "passphrase": PASSPHRASE}, headers=SAME)
    clock.now += owner_access.SESSION_TTL_S + 1
    assert client.get("/api/whoami").status_code == 401


def test_the_session_cookie_is_httponly_strict_and_host_prefixed_over_https(tmp_path, caplog) -> None:
    access, code = opened(tmp_path / "owner.json", caplog)
    plain = app_for(access).post("/api/owner/setup", json={"code": code, "passphrase": PASSPHRASE}, headers=SAME)
    cookie = plain.headers["set-cookie"]
    assert cookie.startswith("agentogami_owner=") and "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert "Path=/" in cookie and "Secure" not in cookie
    secure_client = TestClient(app_for(access).app, base_url=f"https://{HOST}")
    signed = secure_client.post("/api/owner/login", json={"passphrase": PASSPHRASE},
                                headers={"Origin": f"https://{HOST}"})
    assert signed.headers["set-cookie"].startswith("__Host-agentogami_owner=") and "Secure" in signed.headers["set-cookie"]


def test_the_record_holds_no_secret_in_the_clear_and_only_its_owner_reads_it(tmp_path, caplog) -> None:
    access, client = signed_in(tmp_path, caplog)
    key = client.post("/api/owner/keys", json={"name": "ci"}, headers=SAME).json()["key"]
    path = tmp_path / "owner.json"
    text = path.read_text()
    assert PASSPHRASE not in text and key not in text and client.cookies.get("agentogami_owner") not in text
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(text)["setup_code"] is None


def test_the_production_scrypt_cost_and_the_staff_grant_match_their_sources() -> None:
    from agentogami.hosts import golive_deployer

    assert PRODUCTION_COST == (2 ** 17, 8, 1)  # OWASP's scrypt minimum
    assert owner_access.STAFF_SCOPES == golive_deployer.STAFF_SCOPES
    assert owner_access.VISITOR_ROLE == golive_deployer.VISITOR_ROLE


def test_owner_access_is_a_setting_that_refuses_a_missing_folder(tmp_path) -> None:
    from agentogami.hosts.settings import HostSettings, SettingsError

    base = {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "artifacts")}
    assert HostSettings.from_env(base).owner_access is None
    assert HostSettings.from_env({**base, "AGENTOGAMI_OWNER_ACCESS": str(tmp_path / "owner.json")}).owner_access == (
        tmp_path / "owner.json")
    with pytest.raises(SettingsError, match="AGENTOGAMI_OWNER_ACCESS must name a file in an existing folder"):
        HostSettings.from_env({**base, "AGENTOGAMI_OWNER_ACCESS": str(tmp_path / "missing" / "owner.json")})


@pytest.mark.postgres
@pytest.mark.parametrize("on", [True, False], ids=["appliance", "any-other-host"])
def test_the_real_host_mounts_owner_access_only_when_it_is_set(pg_schema, monkeypatch, tmp_path, on: bool) -> None:
    from dataclasses import replace

    import httpx

    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.testing.reference.harness import ReferenceKernel

    original = ReferenceKernel._settings
    record = tmp_path / "owner.json"
    monkeypatch.setattr(ReferenceKernel, "_settings",
                        lambda self, store: replace(original(self, store), owner_access=record if on else None))

    async def check(kernel):
        authenticator = await authenticator_for(kernel)
        app = create_app(kernel, authenticator)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://appliance") as client:
            return (await client.get("/api/owner/state")).status_code, (await client.get("/api/runs/none")).status_code

    state, run = ReferenceKernel(pg_schema)._drive(check)
    assert state == (200 if on else 404)
    assert run == 401  # no session and no key: the run API still refuses
    assert record.exists() is on


def test_an_owner_given_an_identity_is_that_person_and_no_one_else(tmp_path, caplog) -> None:
    """The appliance gives its owner the identity that approved the agent's connections, so the keys the owner enters
    are the ones the connectors read. The owner is then exactly that account and user, and the owner's keys live there too."""
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="agentogami.hosts.owner_access"):
        access = OwnerAccess.open(tmp_path / "owner.json", client_id="agentogami", policy=PolicySpec(), clock=Clock(),
                                  identity=("ws-owner-7", "google:4471"))
    owner = access.current("agentogami", "ws-owner-7", "google:4471")
    assert owner is not None and owner.client_staff and owner.principal.tenant_id == "ws-owner-7"
    assert access.current("agentogami", "agentogami", owner_access.OWNER_USER) is None, "the default owner is not this owner"
    assert access.current("agentogami", "ws-owner-7", owner_access.OWNER_USER) is None
    import asyncio
    made = asyncio.run(access.create_key("ops"))
    key = access.current("agentogami", "ws-owner-7", f"key-{made['id']}")
    assert key is not None and not key.client_staff and key.principal.tenant_id == "ws-owner-7"


@pytest.mark.parametrize("value", ['["only-one"]', '["*", "u"]', '["a", " b"]', "a/b", '["a", ""]'])
def test_an_owner_identity_that_is_not_a_pair_of_plain_names_is_refused(tmp_path, value) -> None:
    from agentogami.hosts.settings import HostSettings, SettingsError

    base = {"AGENTOGAMI_DATABASE_URL": "postgresql+psycopg://u@/d?host=/run", "AGENTOGAMI_CLIENT_ID": "bakery"}
    with pytest.raises(SettingsError, match="AGENTOGAMI_OWNER_IDENTITY"):
        HostSettings.from_env({**base, "AGENTOGAMI_OWNER_IDENTITY": value})


@pytest.mark.postgres
def test_the_kernels_authority_knows_the_appliance_owner_and_each_live_key(pg_schema, monkeypatch, tmp_path) -> None:
    """Container proof 2026-11-29: an internal agent with memory, run by its appliance owner, failed every chat with
    `VolatileStateFailed` before a request was sent, because dispatch, memory and the credential reads asked a kernel
    authority that held only the deploy file's tokens: the owner the API signed in was a stranger to the kernel. The two must
    read one owner record, so a key the owner revokes is gone for both at once."""
    from dataclasses import replace

    from agentogami.hosts.auth import authenticator_for
    from agentogami.testing.reference.harness import ReferenceKernel

    original = ReferenceKernel._settings
    monkeypatch.setattr(ReferenceKernel, "_settings",
                        lambda self, store: replace(original(self, store), owner_access=tmp_path / "owner.json"))

    async def check(kernel):
        authenticator = await authenticator_for(kernel)
        authority = kernel.composer._authority   # what dispatch, memory and the credential reads ask
        client = kernel.host.settings.client_id
        owner = await authority.current(client, client, owner_access.OWNER_USER)
        made = await authenticator.owner.create_key("ops")
        held = await authority.current(client, client, f"key-{made['id']}")
        await authenticator.owner.revoke_key(made["id"])
        revoked = await authority.current(client, client, f"key-{made['id']}")
        stranger = await authority.current(client, client, "someone-else")
        return owner, held, revoked, stranger

    owner, held, revoked, stranger = ReferenceKernel(pg_schema)._drive(check)
    assert owner is not None and owner.client_staff and "credentials.write" in owner.principal.scopes
    assert held is not None and not held.client_staff, "a live key is known, and never staff"
    assert revoked is None, "a revoked key is gone for the kernel at once, not at the next start"
    assert stranger is None


# --- the review's findings (ratchet) ------------------------------------------------------------------------------


def test_concurrent_changes_never_fail_or_damage_the_record(tmp_path, caplog) -> None:
    # Review C1: two writes at once shared one temporary file: a 500 and, at times, a record the host could not read.
    import asyncio

    access, _ = signed_in(tmp_path, caplog)
    access = OwnerAccess.open(tmp_path / "owner.json", client_id="bakery", policy=PolicySpec())  # this loop's lock

    async def bursts():
        rounds = []
        for _ in range(5):  # one event loop, as in the host
            made = await asyncio.gather(*(access.create_key(f"key {n}") for n in range(8)))
            revoked = await asyncio.gather(*(access.revoke_key(item["id"]) for item in made[:4]),
                                           access.login(PASSPHRASE), access.login(PASSPHRASE))
            rounds.append((made, revoked))
        return rounds

    for made, revoked in asyncio.run(bursts()):
        assert all(made) and all(revoked[:4]) and all(revoked[4:])
        reread, _ = opened(tmp_path / "owner.json", caplog)
        keys = {k["id"]: k for k in reread.keys()}
        assert all(item["id"] in keys for item in made)
        assert all(keys[item["id"]]["revoked_at"] for item in made[:4])
    assert not list(tmp_path.glob(".owner.json.*.tmp"))


def test_a_sign_in_with_the_old_passphrase_cannot_outlive_its_change(tmp_path, caplog, monkeypatch) -> None:
    # Review I1: a login that read the old hash before a change, and hashed after it, kept a session the change
    # should have ended. The login's hash is held until the change has finished.
    import asyncio

    signed_in(tmp_path, caplog)
    access = OwnerAccess.open(tmp_path / "owner.json", client_id="bakery", policy=PolicySpec())
    real = access._hash
    hold = {"on": True}

    async def race():
        gate = asyncio.Event()

        async def gated(passphrase, *rest):
            if hold["on"] and passphrase == PASSPHRASE:
                await gate.wait()
            return await real(passphrase, *rest)

        monkeypatch.setattr(access, "_hash", gated)
        login = asyncio.create_task(access.login(PASSPHRASE))
        await asyncio.sleep(0.02)  # the login is inside its hash
        hold["on"] = False
        change = asyncio.create_task(access.change(PASSPHRASE, "the new owner passphrase"))
        await asyncio.sleep(0.2)
        gate.set()
        return await login, await change

    stolen, changed = asyncio.run(race())
    assert changed is not None
    if stolen is not None:
        client = app_for(access)
        client.cookies.set("agentogami_owner", stolen)
        assert client.get("/api/whoami").status_code == 401, "a session from the old passphrase outlived the change"


def test_a_key_holds_no_reviewer_role(tmp_path, caplog) -> None:
    # Review I2: a key carried the owner's roles, and policy/decisions.py lets any USER whose roles meet the rule
    # decide an ordinary write approval.
    access, client = signed_in(tmp_path, caplog)
    made = client.post("/api/owner/keys", json={"name": "ci"}, headers=SAME).json()
    identity = access.current("bakery", "bakery", f"key-{made['id']}")
    owner = access.current("bakery", "bakery", "owner")
    assert identity.roles == frozenset() and identity.client_staff is False
    assert owner.roles and owner.client_staff is True


@pytest.mark.parametrize("damage", [
    "{not json", '{"version": 1, "passphrase": {"salt": "00"}}', '{"version": 1, "keys": [{"id": "a", "evil": 1}]}',
    '[]', '{"version": 2}',
    '{"version": 1, "keys": [{"id": "a", "name": "n", "digest": 5, "hint": "h", "created_at": "t"}]}',
    '{"version": 1, "passphrase": {"salt": "00", "n": 1, "r": 8, "p": 1, "hash": "00"}}',
    '{"version": 1, "passphrase": {"salt": "00", "n": 1048576, "r": 8, "p": 1, "hash": "00"}}',
    '{"version": 1, "sessions": {"a": "Infinity"}}'])
def test_a_damaged_record_refuses_the_start_in_one_line_with_the_reset(tmp_path, damage) -> None:
    from agentogami.hosts.settings import SettingsError

    path = tmp_path / "owner.json"
    path.write_text(damage)
    with pytest.raises(SettingsError) as refused:
        OwnerAccess.open(path, client_id="bakery", policy=PolicySpec())
    assert "delete it and restart" in str(refused.value) and "\n" not in str(refused.value)
    assert path.read_text() == damage  # never overwritten


def test_many_waiting_hashes_are_429_not_a_queue(tmp_path, caplog, monkeypatch) -> None:
    # Review M4: requests from many addresses could queue the owner's own sign-in behind them.
    import asyncio

    access, _ = signed_in(tmp_path, caplog)

    async def burst():
        release = asyncio.Event()
        real = access._hash

        async def slow(*args):
            await release.wait()
            return await real(*args)

        monkeypatch.setattr(access, "_hash", slow)
        tasks = [asyncio.create_task(access.login(f"guess {n:08d}")) for n in range(owner_access.MAX_HASH_WAITERS + 3)]
        await asyncio.sleep(0.05)
        release.set()
        return await asyncio.gather(*tasks, return_exceptions=True)

    results = asyncio.run(burst())
    assert sum(isinstance(r, owner_access.Busy) for r in results) >= 2
    assert all(r is None or isinstance(r, owner_access.Busy) for r in results)


def test_revoked_keys_do_not_grow_the_record_without_bound(tmp_path, caplog) -> None:
    import asyncio

    access, _ = signed_in(tmp_path, caplog)

    async def churn():
        for n in range(owner_access.MAX_REVOKED_KEPT + 10):
            made = await access.create_key(f"k{n}")
            await access.revoke_key(made["id"])

    asyncio.run(churn())
    assert len(access.keys()) == owner_access.MAX_REVOKED_KEPT


def test_a_passphrase_with_a_lone_surrogate_is_not_a_500(tmp_path, caplog) -> None:
    access, code = opened(tmp_path / "owner.json", caplog)
    answer = app_for(access).post("/api/owner/setup", content='{"code": "%s", "passphrase": "twelve chars \\ud800 ok"}'
                                  % code, headers={**SAME, "Content-Type": "application/json"})
    assert answer.status_code in (201, 422)


def test_a_proxy_that_rewrites_host_is_refused_until_it_passes_host_on(tmp_path, caplog) -> None:
    # Review M1: behind a TLS proxy the browser's Origin names the public host; nginx's default `proxy_pass` sends its
    # upstream as Host. The README says to pass `Host $host`; until then a change is refused, never let through.
    access, code = opened(tmp_path / "owner.json", caplog)
    client = app_for(access)
    rewritten = client.post("/api/owner/setup", json={"code": code, "passphrase": PASSPHRASE},
                            headers={"Origin": "https://bakery.example", "Host": "127.0.0.1:8080"})
    assert rewritten.status_code == 403
    passed_on = client.post("/api/owner/setup", json={"code": code, "passphrase": PASSPHRASE},
                            headers={"Origin": "https://bakery.example", "Host": "bakery.example"})
    assert passed_on.status_code == 201

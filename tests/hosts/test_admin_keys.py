"""The Operator area's provider keys (`hosts/admin_keys.py`): the admin sees the keys this server uses and replaces one from
the page (paste, a free check against the provider, save; the previous key is kept to put back; no restart).

On the real host and Postgres, with the People page's harness (Google sign-in through the host's own routes, the token table
of the API tests), the sealed key store on a temporary volume before the environment (`ChainedSecrets`), a scripted model
(the census transport, which records the key each request carries) and a mock provider for the key check that records every
request it gets.

Attacks first, each proving nothing was written (the store file, the audit rows, no request to the provider): a non-operator,
another account's operator, a Google person who is not an admin and a caller with no credential; a team builder and a member;
the operator token where Google sign-in is on; a cookie write without the deployment's own Origin; a key the provider refuses;
an address in the body; a reference with `#` or one the deploy file does not name; removing the last usable key. Then the
regression of the feature: a replaced key is the one the next model attempt carries, with no restart; restore swaps; remove
falls back to the server's key. No answer, log line, audit row or event ever holds the key.
"""
from __future__ import annotations

import dataclasses
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from sqlalchemy import text
from test_admin_people import BOSS, GOOGLE_ID, GOOGLE_SECRET, ORIGIN, RITA, SAFE, Served, people_client, run
from test_api import ALICE, CAROL, OPS, TOKENS, Clock, api_client, api_db, no_network, start, token_variable  # noqa: F401
from test_google_signin import FakeGoogle
from wiring_harness import FAKE_KEY, KEY_VARIABLE, new_id, settings_for

from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.provider_keys import ChainedSecrets, ProviderKeys
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

REF = "assist-minimal/dev/anthropic"   # the example client's one provider key reference (deploy/dev.yaml)
KEYS = "/api/admin/keys"
ONE = f"{KEYS}/{REF}"
NEW_KEY = "sk-test-0123456789ABCD"     # a planted fake; every "never shown" check looks for any 5 characters of it
SECOND_KEY = "sk-test-second-key-7777WXYZ"
PLACEHOLDER = "local-compose-set-anthropic-api-key"   # the self-hosting compose file's default: not a usable key
ADDRESS = "https://api.anthropic.com"
MODELS_LIST = {"data": [{"id": "claude-sonnet-4-6"}]}


def leaks(blob: str, key: str = NEW_KEY) -> list[str]:
    """Every 5-character piece of `key` found in `blob`, except the last four characters alone (the hint)."""
    return sorted({key[i:i + 5] for i in range(len(key) - 4) if key[i:i + 5] in blob})


class Provider:
    """The provider the key check talks to: answers its scripted status and records every request (URL and key header)."""

    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.status, self.body, self.seen = status, MODELS_LIST if body is None else body, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((str(request.url), request.headers.get("x-api-key")))
        if request.url.path.endswith("/models"):
            return httpx.Response(self.status, json=self.body)
        return httpx.Response(200, text="ok")


def env_for(key: str | None, google: bool = True) -> EnvSecretResolver:
    """`google`: the Google client id and secret are set (True), or both variables are empty, as the self-hosting compose
    file leaves them on a token-only install (False)."""
    values = {token_variable(name): value for name, value in TOKENS.items()}
    values[variable_for(SecretRef(secret="google_client_id"))] = GOOGLE_ID if google else ""
    values[variable_for(SecretRef(secret="google_client_secret"))] = GOOGLE_SECRET if google else ""
    if key is not None:
        values[KEY_VARIABLE] = key
    return EnvSecretResolver(values)


class KeysHost(Served):
    store: ProviderKeys | None
    provider: Provider
    model: CensusTransport
    store_path: Path

    earlier: set = set()

    async def audit(self) -> list[tuple]:
        """The audit rows this test wrote (the module's schema is shared, and the rows are insert-only)."""
        rows = await self.rows("SELECT audit_id, actor, action, target, detail FROM operator_audit WHERE client_id = 't1' "
                               "ORDER BY created_at, audit_id")
        return [row[1:] for row in rows if row[0] not in self.earlier]

    def file(self) -> bytes | None:
        return self.store_path.read_bytes() if self.store_path.exists() else None

    async def written(self) -> list[Any]:   # type: ignore[override]
        return [self.file(), await self.audit()]

    async def turn(self) -> str:
        """One run of Alice's on the worker; answers the key its model request carried."""
        before = len(self.model.requests)
        await start(self, ALICE, new_id("session"))
        [lease] = await self.kernel.runtime.claim(new_id("worker"), 1)
        await self.kernel.runtime.execute(lease)
        [sent] = self.model.requests[before:]
        [key] = sent.header("x-api-key")
        return key


@asynccontextmanager
async def keys_host(api_db, tmp: Path, root: Path, *, store: bool = True, env_key: str | None = FAKE_KEY,
                    provider: Provider | None = None, replies: int = 0, google: bool = True):
    settings = dataclasses.replace(settings_for(api_db, tmp, root), client_id="t1")
    folder = tmp / f"volume-{new_id('v')}"
    folder.mkdir()
    store_path = folder / "provider-keys.json"
    keys = ProviderKeys.open(store_path) if store else None
    secrets = env_for(env_key, google) if keys is None else ChainedSecrets(keys, env_for(env_key, google))
    google = FakeGoogle()
    model = CensusTransport("anthropic", [Text(f"answer {n}") for n in range(replies)])
    provider = provider or Provider()
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
        async with host.engine.begin() as conn:
            await conn.execute(text("DELETE FROM google_invites"))
        async with open_kernel(host, load_client(root, "dev"), http_client=http, clock=Clock()) as kernel:
            authenticator = await authenticator_for(kernel)
            if authenticator.google is not None:
                authenticator.google.transport = httpx.MockTransport(google.handler)
            app = create_app(kernel, authenticator)
            app.state.probe_http_client = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
                api = KeysHost(app, client, kernel, host, authenticator, google)
                api.store, api.provider, api.model, api.store_path = keys, provider, model, store_path
                api.earlier = {row[0] for row in await api.rows("SELECT audit_id FROM operator_audit")}
                yield api
            await app.state.probe_http_client.aclose()


def refused(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["code"] == code and response.json()["detail"], response.text


WRITES = (("PUT", ONE, {"key": NEW_KEY}), ("POST", f"{ONE}/restore", None), ("DELETE", ONE, None),
          ("POST", f"{ONE}/test", {"live": False}))
EVERY = (("GET", KEYS, None), *WRITES)


# --- who may reach it ---------------------------------------------------------------------------------------------------------


def test_a_non_operator_another_accounts_operator_and_a_google_person_get_404_and_no_credential_401_with_nothing_written(
        api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root) as api:
            rita = await api.browser(RITA["email"])
            before = await api.written()
            for name, http, headers in (("alice", api.client, ALICE), ("carol (another account's operator)", api.client, CAROL),
                                        ("rita (Google, not admin)", rita, SAFE)):
                absent = await http.get("/api/admin/not-a-route", headers=headers)
                for method, path, body in EVERY:
                    answer = await http.request(method, path, headers=headers, **({} if body is None else {"json": body}))
                    assert answer.status_code == 404 and answer.content == absent.content, (name, method, path, answer.text)
            for method, path, body in EVERY:
                answer = await api.client.request(method, path, **({} if body is None else {"json": body}))
                assert answer.status_code == 401, (method, path)
            assert await api.written() == before and api.provider.seen == []

    run(root, scenario())


def test_a_team_builder_of_an_admins_account_and_a_member_are_refused_and_nothing_is_written(
        api_db, tmp_path_factory, monkeypatch) -> None:
    from test_team_builder_gate import MIA, ZED, seed

    from agentogami.hosts.identity_registry import TEAM_INVITES_VAR

    monkeypatch.setenv(TEAM_INVITES_VAR, "1")
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root) as api:
            # the builder and the member are in the account of BOSS, a Google admin of the deployment
            await seed(api, owners=(), builders=(MIA,), members=(ZED,), account=BOSS["account"])
        async with keys_host(api_db, tmp, root) as api:   # the start-up read holds the rows
            mia, zed = await api.browser(MIA), await api.browser(ZED)
            boss = await api.browser(BOSS["email"])
            assert (await boss.get(KEYS)).status_code == 200, "the admin herself reads the page"
            before = await api.written()
            for name, http, codes in (("builder", mia, {"owner_only"}), ("member", zed, {"member"})):
                for method, path, body in EVERY:
                    answer = await http.request(method, path, headers=SAFE, **({} if body is None else {"json": body}))
                    code = answer.json().get("code") if answer.status_code == 403 else None
                    assert answer.status_code == 404 or code in codes, (name, method, path, answer.status_code, answer.text)
            assert await api.written() == before and api.provider.seen == []

    run(root, scenario())


def test_with_google_sign_in_on_the_operator_token_reads_but_every_write_is_403_person_required(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root) as api:
            assert (await api.client.get(KEYS, headers=OPS)).status_code == 200
            # the Google host's session answer says whether a sent token is an operator's (Studio then asks no admin route)
            assert (await api.client.get("/api/auth/session", headers=OPS)).json()["token_operator"] is True
            assert (await api.client.get("/api/auth/session", headers=ALICE)).json()["token_operator"] is False
            before = await api.written()
            for method, path, body in WRITES[:3]:
                answer = await api.client.request(method, path, headers=OPS, **({} if body is None else {"json": body}))
                refused(answer, 403, "person_required")
                assert leaks(answer.text) == []
            assert api.file() == before[0] and not api.store.has(REF) and api.provider.seen == [], "the key is unchanged"
            # Regression: the refused new key was not listed. It is, once, with who and why, and nothing of the key: the body is
            # never read, so not even its last four characters can reach the row.
            assert await api.audit() == [("u9", "key_refused", REF, {"outcome": "person_required"})]
            assert NEW_KEY not in repr(await api.audit()) and NEW_KEY[-4:] not in repr(await api.audit())
            [change] = [change for change in (await api.client.get(KEYS, headers=OPS)).json()["changes"]
                        if change["action"] == "key_refused"]
            assert (change["actor"], change["target"], change["outcome"], "hint" in change) == ("u9", REF, "person_required", False)
            # a reference the deploy file does not name is refused the same way and leaves no row (no caller text becomes a target)
            refused(await api.client.put("/api/admin/keys/NOT_A_REF", json={"key": NEW_KEY}, headers=OPS), 403, "person_required")
            # a non-operator's attempt is the admin area's 404 and is not listed
            assert (await api.client.put(ONE, json={"key": NEW_KEY}, headers=ALICE)).status_code == 404
            assert len(await api.audit()) == 1

    run(root, scenario())


def test_a_cookie_write_without_the_deployments_origin_is_401_and_nothing_is_written(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            before = await api.written()
            for headers in ({}, {"Origin": "https://evil.example"}):
                for method, path, body in WRITES:
                    answer = await boss.request(method, path, headers=headers, **({} if body is None else {"json": body}))
                    assert answer.status_code == 401, (headers, method, path, answer.text)
            assert await api.written() == before and api.provider.seen == []

    run(root, scenario())


def test_without_google_sign_in_the_operator_token_may_write(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = api_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root) as api:
            saved = await api.client.put(ONE, json={"key": NEW_KEY}, headers=OPS)
            assert saved.status_code == 200, saved.text
            assert saved.json()["source"] == "set_here" and saved.json()["set_by"] == "u9"
            assert await api.audit() == [("u9", "key_set", REF, {"hint": NEW_KEY[-4:]})]

    run(root, scenario())


def test_a_token_only_install_with_no_google_client_lets_the_operator_token_save_a_key_and_nobody_else(
        api_db, tmp_path_factory, monkeypatch) -> None:
    """The self-hosting compose file's default install: the deploy file has identity.google, but the Google client id and
    secret are both empty. Google sign-in is off, so the operator token is the person who may write; a non-operator token is
    still the admin area's 404, and the Google-only routes (the session's Google flag, QA sign-in, team invites) answer as on a
    host without Google."""
    from agentogami.hosts.identity_registry import TEAM_INVITES_VAR

    monkeypatch.setenv(TEAM_INVITES_VAR, "1")
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root, google=False) as api:
            assert api.authenticator.google is None and api.authenticator.registry is None
            session = (await api.client.get("/api/auth/session")).json()
            assert session["google"] is False and session["signed_in"] is False
            absent = await api.client.get("/api/not-a-route", headers=OPS)
            for method, path in (("POST", "/api/auth/qa"), ("GET", "/api/auth/google/start"), ("GET", "/api/account/team"),
                                 ("POST", "/api/account/team/invites")):
                answer = await api.client.request(method, path, headers=OPS, json={})
                assert answer.status_code == 404 and answer.content == absent.content, (method, path, answer.text)
            before = await api.written()
            denied = await api.client.put(ONE, json={"key": NEW_KEY}, headers=ALICE)
            assert denied.status_code == 404 and await api.written() == before, "a non-operator token is refused and writes nothing"
            saved = await api.client.put(ONE, json={"key": NEW_KEY}, headers=OPS)
            assert saved.status_code == 200, saved.text
            assert saved.json()["source"] == "set_here" and api.store.has(REF)
            assert await api.audit() == [("u9", "key_set", REF, {"hint": NEW_KEY[-4:]})]
        async with keys_host(api_db, tmp, root) as api:   # the same deploy file with the client set: Google is on again
            assert api.authenticator.google is not None
            assert (await api.client.get("/api/auth/session")).json()["google"] is True
            assert (await api.client.get("/api/account/team", headers=OPS)).status_code != 404, "team routes exist with Google on"
            refused(await api.client.put(ONE, json={"key": SECOND_KEY}, headers=OPS), 403, "person_required")

    run(root, scenario())


# --- the key check ------------------------------------------------------------------------------------------------------------


def test_a_key_the_provider_refuses_is_never_saved_even_when_asked_to_skip_the_check(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root, provider=Provider(401, {"error": f"bad key {NEW_KEY}"})) as api:
            boss = await api.browser(BOSS["email"])
            before = await api.written()
            for body in ({"key": NEW_KEY}, {"key": NEW_KEY, "skip_check": True}):
                answer = await boss.put(ONE, json=body, headers=SAFE)
                refused(answer, 422, "key_refused")
                assert leaks(answer.text) == [], "the provider's echo of the key is not passed on"
            assert api.file() == before[0], "nothing is saved"
            # the refusal is listed (who, when, the outcome), with nothing of the key: not even its last four characters
            assert await api.audit() == [("boss", "key_refused", REF, {"outcome": "key_refused"})] * 2
            changes = (await boss.get(KEYS)).json()["changes"]
            assert [(change["action"], change["outcome"], change["actor"]) for change in changes[:2]] == [
                ("key_refused", "key_refused", "boss")] * 2
            assert all("hint" not in change for change in changes[:2]) and NEW_KEY[-4:] not in repr(await api.audit())
            assert not api.store.has(REF)
            assert (await api.kernel.host.secrets.resolve(SecretRef(secret=REF))).reveal() == FAKE_KEY, "the server's key applies"
            assert {url for url, _ in api.provider.seen} <= {ADDRESS, f"{ADDRESS}/v1/models?limit=1000"}

    run(root, scenario())


def test_an_unclear_check_is_409_unchecked_and_saving_without_the_check_keeps_it(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root, provider=Provider(404)) as api:
            boss = await api.browser(BOSS["email"])
            unclear = await boss.put(ONE, json={"key": NEW_KEY}, headers=SAFE)
            refused(unclear, 409, "unchecked")
            assert [step["outcome"] for step in unclear.json()["steps"]] == ["ok", "not_found"]
            assert await api.audit() == [("boss", "key_refused", REF, {"outcome": "not_found"})] and not api.store.has(REF)
            saved = await boss.put(ONE, json={"key": NEW_KEY, "skip_check": True}, headers=SAFE)
            assert saved.status_code == 200 and saved.json()["hint"] == NEW_KEY[-4:], saved.text
            assert (await api.kernel.host.secrets.resolve(SecretRef(secret=REF))).reveal() == NEW_KEY

    run(root, scenario())


def test_the_test_route_takes_a_reference_only_and_sends_the_stored_key_only_to_the_deploy_files_address(
        api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            for path, body in ((f"{ONE}/test", {"live": False, "base_url": "https://attacker.example/v1"}),
                               (f"{ONE}/test", {"address": "https://attacker.example"}),
                               (ONE, {"key": NEW_KEY, "base_url": "https://attacker.example/v1"})):
                answer = await boss.request("PUT" if path == ONE else "POST", path, json=body, headers=SAFE)
                refused(answer, 422, "invalid")
                assert leaks(answer.text) == []
            assert api.provider.seen == [] and await api.audit() == []
            checked = await boss.post(f"{ONE}/test", json={"live": False}, headers=SAFE)
            assert checked.status_code == 200 and checked.json()["ok"] is True, checked.text
            assert [step["outcome"] for step in checked.json()["steps"]] == ["ok", "ok"]
            assert api.provider.seen == [(ADDRESS, None), (f"{ADDRESS}/v1/models?limit=1000", FAKE_KEY)], "the key only in the key step"
            assert FAKE_KEY not in checked.text
            # the check is listed with its outcome, never with the key
            assert await api.audit() == [("boss", "key_tested", REF, {"outcome": "accepted"})]
            api.provider.status = 401
            failed = await boss.post(f"{ONE}/test", json={"live": False}, headers=SAFE)
            assert failed.status_code == 200 and failed.json()["ok"] is False, failed.text
            assert (await api.audit())[-1] == ("boss", "key_tested", REF, {"outcome": "key_refused"})
            assert FAKE_KEY[-4:] not in repr(await api.audit())

    run(root, scenario())


def test_a_reference_with_a_hash_or_one_the_deploy_file_does_not_name_is_refused(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            before = await api.written()
            for ref in (REF + "#previous", "openai_api_key", "google_client_secret"):
                path = f"{KEYS}/{quote(ref, safe='/')}"
                for method, suffix, body in (("PUT", "", {"key": NEW_KEY}), ("POST", "/restore", None), ("DELETE", "", None),
                                             ("POST", "/test", {"live": False})):
                    answer = await boss.request(method, path + suffix, headers=SAFE, **({} if body is None else {"json": body}))
                    refused(answer, 404, "unknown_ref")
            assert await api.written() == before and api.provider.seen == []

    run(root, scenario())


# --- rotation (the regression of the feature) ----------------------------------------------------------------------------------


def test_a_replaced_key_is_the_one_the_next_model_attempt_carries_with_no_restart(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root, replies=3) as api:
            boss = await api.browser(BOSS["email"])
            assert await api.turn() == FAKE_KEY, "the server's key before anything is set here"
            assert (await boss.put(ONE, json={"key": NEW_KEY}, headers=SAFE)).status_code == 200
            assert await api.turn() == NEW_KEY, "the next attempt carries the key set here"
            assert (await boss.post(f"{ONE}/restore", headers=SAFE)).status_code == 404   # nothing was replaced yet
            assert (await boss.delete(ONE, headers=SAFE)).status_code == 200
            assert await api.turn() == FAKE_KEY, "removed: the server's key applies again"

    run(root, scenario())


def test_replace_restore_and_remove_with_the_changes_listed(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def resolved(api) -> str:
        return (await api.kernel.host.secrets.resolve(SecretRef(secret=REF))).reveal()

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            page = (await boss.get(KEYS)).json()
            assert page["store"] == "on" and page["first_run"] is False
            [row] = page["keys"]
            assert row == {"ref": REF, "providers": ["anthropic"], "roles": ["main"], "first_for": ["main"], "address": ADDRESS,
                           "settable": True, "source": "server", "hint": None, "set_at": None, "set_by": None,
                           "previous": None, "last_used_day": None, "live_agents": None}
            assert page["tenants_own_keys"] == {"accounts": 0, "by_provider": {}}
            assert (await boss.put(ONE, json={"key": NEW_KEY}, headers=SAFE)).status_code == 200
            second = await boss.put(ONE, json={"key": SECOND_KEY}, headers=SAFE)
            assert second.status_code == 200, second.text
            assert second.json()["hint"] == SECOND_KEY[-4:] and second.json()["previous"]["hint"] == NEW_KEY[-4:]
            assert await resolved(api) == SECOND_KEY
            back = await boss.post(f"{ONE}/restore", headers=SAFE)
            assert back.status_code == 200 and back.json()["hint"] == NEW_KEY[-4:], back.text
            assert back.json()["previous"]["hint"] == SECOND_KEY[-4:] and await resolved(api) == NEW_KEY
            gone = await boss.delete(ONE, headers=SAFE)
            assert gone.status_code == 200 and gone.json()["source"] == "server" and gone.json()["hint"] is None
            assert await resolved(api) == FAKE_KEY
            assert await api.audit() == [("boss", "key_set", REF, {"hint": NEW_KEY[-4:]}),
                                         ("boss", "key_set", REF, {"hint": SECOND_KEY[-4:]}),
                                         ("boss", "key_restored", REF, {"hint": NEW_KEY[-4:]}),
                                         ("boss", "key_removed", REF, {})]
            changes = (await boss.get(KEYS)).json()["changes"]
            assert [change["action"] for change in changes[:4]] == ["key_removed", "key_restored", "key_set", "key_set"]
            assert changes[0]["actor"] == "boss" and changes[0]["target"] == REF

    run(root, scenario())


def test_removing_the_last_usable_key_is_409_and_keeps_it(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root, env_key=PLACEHOLDER) as api:
            boss = await api.browser(BOSS["email"])
            page = (await boss.get(KEYS)).json()
            assert page["first_run"] is True and page["keys"][0]["source"] == "missing"
            assert (await boss.get("/api/admin/system")).json()["keys_missing"] == 1
            assert (await boss.get("/api/admin/overview")).json()["now"]["keys_missing"] == 1, "the Overview's line lights up too"
            assert (await boss.put(ONE, json={"key": NEW_KEY}, headers=SAFE)).status_code == 200
            assert (await boss.get(KEYS)).json()["first_run"] is False
            assert (await boss.get("/api/admin/system")).json()["keys_missing"] == 0
            before = await api.written()
            refused(await boss.delete(ONE, headers=SAFE), 409, "last_key")
            assert await api.written() == before and api.store.has(REF)

    run(root, scenario())


def test_without_the_store_setting_the_page_is_read_only_and_names_it(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)

    async def scenario() -> None:
        async with keys_host(api_db, tmp, root, store=False) as api:
            boss = await api.browser(BOSS["email"])
            page = (await boss.get(KEYS)).json()
            assert page["store"] == "off" and page["keys"][0]["source"] == "server"
            answer = await boss.put(ONE, json={"key": NEW_KEY}, headers=SAFE)
            refused(answer, 409, "store_off")
            assert "AGENTOGAMI_PROVIDER_KEYS" in answer.json()["detail"]
            assert api.provider.seen == [] and await api.audit() == []

    run(root, scenario())


# --- the key is never shown ----------------------------------------------------------------------------------------------------


def test_no_answer_log_line_audit_row_or_event_holds_the_key(api_db, tmp_path_factory, caplog) -> None:
    tmp = tmp_path_factory.mktemp("keys")
    root = people_client(tmp)
    echo = Provider(200)

    async def scenario() -> list[str]:
        async with keys_host(api_db, tmp, root, provider=echo) as api:
            boss = await api.browser(BOSS["email"])
            answers = []
            echo.status, echo.body = 401, {"error": {"message": f"invalid x-api-key {NEW_KEY}"}}
            answers.append(await boss.put(ONE, json={"key": NEW_KEY}, headers=SAFE))        # refused
            echo.status, echo.body = 404, {"detail": f"no models for {NEW_KEY}"}
            answers.append(await boss.put(ONE, json={"key": NEW_KEY}, headers=SAFE))        # unchecked
            echo.status, echo.body = 200, MODELS_LIST
            answers.append(await boss.put(ONE, json={"key": NEW_KEY}, headers=SAFE))        # saved
            answers.append(await boss.put(ONE, json={"key": NEW_KEY + " \n"}, headers=SAFE))
            answers.append(await boss.put(ONE, json={"key": "é" + NEW_KEY}, headers=SAFE))  # refused by the body bound
            answers.append(await boss.post(f"{ONE}/test", json={"live": False}, headers=SAFE))
            answers.append(await boss.get(KEYS))
            answers.append(await boss.get("/api/admin/system"))
            seen = [answer.text for answer in answers]
            seen.append(repr(await api.audit()))
            seen.append(repr(await api.rows("SELECT * FROM outbox_events")))
            seen.append(api.store_path.read_text())
            return seen

    with caplog.at_level(logging.DEBUG):
        seen = run(root, scenario())
    for blob in [*seen, caplog.text]:
        assert leaks(blob) == [], blob[:200]


# --- who imports it -----------------------------------------------------------------------------------------------------------


def test_only_the_admin_router_imports_the_keys_routes_and_nothing_of_the_brain_reaches_them() -> None:
    import ast

    repo = Path(__file__).resolve().parents[2]

    def importers(module: str) -> set[str]:
        found = set()
        for top in (repo / "agentogami", repo / "clients" / "brain" / "src"):
            for path in top.rglob("*.py"):
                for node in ast.walk(ast.parse(path.read_text("utf-8"))):
                    names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                             else [node.module or ""] + [f"{node.module}.{alias.name}" for alias in node.names]
                             if isinstance(node, ast.ImportFrom) else [])
                    if any(name == module or name.startswith(module + ".") for name in names):
                        found.add(str(path.relative_to(repo)))
        return found

    def callers(attribute: str) -> set[str]:
        found = set()
        for top in (repo / "agentogami", repo / "clients" / "brain" / "src"):
            for path in top.rglob("*.py"):
                for node in ast.walk(ast.parse(path.read_text("utf-8"))):
                    if isinstance(node, ast.Attribute) and node.attr == attribute:
                        found.add(str(path.relative_to(repo)))
        return found

    # provider_api reads `server_keys` (the `.env` names of the chat models' keys and whether each is set, never a value) and the
    # host's start names a placeholder key (`note_placeholder_keys`): neither mounts a keys route nor writes a key
    assert importers("agentogami.hosts.admin_keys") <= {"agentogami/hosts/admin_routes.py", "agentogami/hosts/admin_system.py",
                                                        "agentogami/hosts/admin_routing.py", "agentogami/hosts/provider_api.py",
                                                        "agentogami/hosts/__main__.py"}
    assert importers("agentogami.hosts.operator_audit") == {"agentogami/hosts/admin_keys.py", "agentogami/hosts/admin_routing.py"}
    assert callers("replace") & callers("restore_previous") <= {"agentogami/hosts/admin_keys.py",
                                                                 "agentogami/hosts/provider_keys.py"}
    assert {path for path in callers("restore_previous")} <= {"agentogami/hosts/admin_keys.py", "agentogami/hosts/provider_keys.py"}

"""The Operator area's model routing (`hosts/admin_routing.py`, `hosts/operator_routes.py`): the admin sees which models the brain's
roles use and changes a role's model and its two fallbacks from the page; the next run uses them, with no restart.

On the real host and Postgres, with the People page's harness (Google sign-in through the host's own routes, the token table of the
API tests), a scripted model (the census transport) and a mock provider for the test route that records every request.

Attacks first, each proving nothing was written (the route row, the audit rows): a non-operator, another account's operator, a Google
person who is not an admin and a caller with no credential; a team builder and a member; the operator token where Google sign-in is
on; a cookie write without the deployment's own Origin; a model that is not a deploy row, a third fallback, a duplicate, an embedding
row in a chat role, the judge or the embedding role in the body, a route the validator refuses, a stale revision. Then the feature: a
saved route is what the next brain run uses, in the operator's order; a run assembled before keeps its models; a workspace agent is
not affected; an earlier version is used again as a new revision; "Back to the server file" is the file's chain again; the
deployment's readers (a new built agent's model, the Models table, the keys page) follow the route; and the test route sends one live
step per link of the chain, at the deploy file's addresses only.
"""
from __future__ import annotations

import dataclasses
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from test_admin_keys import KeysHost, Provider, env_for
from test_admin_people import BOSS, ORIGIN, RITA, SAFE, people_client, run
from test_api import ALICE, CAROL, OPS, Clock, api_client, api_db, no_network  # noqa: F401
from test_google_signin import FakeGoogle
from wiring_harness import FAKE_KEY, edit_yaml, settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

ROUTING = "/api/admin/routing"
SONNET, OPUS, HAIKU, TINY = ("anthropic:claude-sonnet-4-6", "anthropic:claude-opus-4-6", "anthropic:claude-haiku-4-5",
                             "anthropic:claude-tiny-1")
EMBED = "router:baai/bge-m3"
SPARE = "spare:spare-chat-1"            # a chat row on a provider whose key is not set
FILE_MAIN = [SONNET]                  # agent.yaml's main role, no fallback
FILE_CLIENT = [SONNET, HAIKU]         # deploy/dev.models.yaml's client role


def routing_client(tmp: Path, *, google: bool = True) -> Path:
    """The example client with more priced rows (one with a smaller window, one whose output limit is under the agent's), an
    embedding row on a second provider, the judge in the deploy file and a `client` role in the models file."""
    def extra(deploy: dict[str, Any]) -> None:
        models = deploy["providers"]["anthropic"]["models"]
        base = dict(models["claude-sonnet-4-6"])
        models["claude-opus-4-6"] = {**base, "max_output": 4096}
        models["claude-haiku-4-5"] = {**base, "window": 200000}            # a smaller window than the others' 1,000,000
        models["claude-tiny-1"] = {**base, "max_output": 512}              # under the agent's 1,000 output tokens
        deploy["providers"]["router"] = {"wire": "openai", "base_url": "https://router.example/v1",
                                         "api_key": {"secret": "router_key"},
                                         "models": {"baai/bge-m3": {**base, "window": 8192, "max_output": 1}}}
        deploy["providers"]["spare"] = {"wire": "anthropic", "base_url": "https://spare.example",
                                        "api_key": {"secret": "spare_key"}, "models": {"spare-chat-1": dict(base)}}
        deploy["roles"] = {"judge": HAIKU}

    if google:
        root = people_client(tmp, extra=extra)
    else:
        root = api_client(tmp)
        edit_yaml(root / "deploy" / "dev.yaml", extra)
    (root / "deploy" / "dev.models.yaml").write_text(
        f"roles:\n  client:\n    model: {SONNET}\n    max_output_tokens: 1000\n    fallback: [{HAIKU}]\n", encoding="utf-8")
    return root


class RoutesHost(KeysHost):
    async def audit(self) -> list[tuple]:   # type: ignore[override]
        return [row for row in await super().audit() if row[1].startswith("route_")]

    async def route_row(self) -> list[tuple]:
        return await self.rows("SELECT revision, roles, note, history, updated_by FROM operator_model_routes WHERE client_id = 't1'")

    async def written(self) -> list[Any]:   # type: ignore[override]
        return [await self.route_row(), await self.audit()]

    async def chain(self, ref: Any = None) -> list[str]:
        """The models of the brain's `main` chain, in order, as a run assembled now gets them."""
        assembled = await self.kernel.composer.assemble(ref or self.kernel.spec_ref)
        return [link.model_name for link in assembled.engine.model.chain]


class LiveProvider(Provider, httpx.AsyncBaseTransport):
    """The test route's provider: the reach and key steps answered here, each live step by the scripted model."""

    def __init__(self, replies: int) -> None:
        super().__init__()
        self.model = CensusTransport("anthropic", [Text("ok") for _ in range(replies)])

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.seen.append((str(request.url), request.headers.get("x-api-key")))
            return await self.model.handle_async_request(request)
        return self.handler(request)


@asynccontextmanager
async def routing_host(api_db, tmp: Path, root: Path, *, replies: int = 0, provider: Any = None):
    settings = dataclasses.replace(settings_for(api_db, tmp, root), client_id="t1")
    google = FakeGoogle()
    model = CensusTransport("anthropic", [Text(f"answer {n}") for n in range(replies)])
    provider = provider or Provider()
    transport = provider if isinstance(provider, httpx.AsyncBaseTransport) else httpx.MockTransport(provider.handler)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=env_for(FAKE_KEY)) as host:
        async with host.engine.begin() as conn:   # the module's schema is shared: start on the server file's models
            await conn.execute(text("DELETE FROM google_invites"))
            await conn.execute(text("DELETE FROM operator_model_routes"))
        async with open_kernel(host, load_client(root, "dev"), http_client=http, clock=Clock()) as kernel:
            authenticator = await authenticator_for(kernel)
            if authenticator.google is not None:
                authenticator.google.transport = httpx.MockTransport(google.handler)
            app = create_app(kernel, authenticator)
            app.state.probe_http_client = httpx.AsyncClient(transport=transport)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
                api = RoutesHost(app, client, kernel, host, authenticator, google)
                api.store, api.provider, api.model, api.store_path = None, provider, model, tmp / "no-store"
                api.earlier = {row[0] for row in await api.rows("SELECT audit_id FROM operator_audit")}
                yield api
            await app.state.probe_http_client.aclose()


def refused(response: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code and body["detail"], body
    return body


def chain(model: str, *fallback: str) -> dict[str, Any]:
    return {"model": model, "fallback": list(fallback)}


WRITES = (("PUT", ROUTING, {"revision": 0, "roles": {"main": chain(OPUS)}}),
          ("POST", f"{ROUTING}/restore", {"revision": 1, "current": 0}))
EVERY = (("GET", ROUTING, None), *WRITES, ("POST", f"{ROUTING}/test", {"role": "main"}))


# --- who may reach it ---------------------------------------------------------------------------------------------------------


def test_a_non_operator_another_accounts_operator_and_a_google_person_get_404_and_no_credential_401_with_nothing_written(
        api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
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
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            await seed(api, owners=(), builders=(MIA,), members=(ZED,), account=BOSS["account"])
        async with routing_host(api_db, tmp, root) as api:
            mia, zed = await api.browser(MIA), await api.browser(ZED)
            assert (await (await api.browser(BOSS["email"])).get(ROUTING)).status_code == 200, "the admin herself reads it"
            before = await api.written()
            for name, http, codes in (("builder", mia, {"owner_only"}), ("member", zed, {"member"})):
                for method, path, body in EVERY:
                    answer = await http.request(method, path, headers=SAFE, **({} if body is None else {"json": body}))
                    code = answer.json().get("code") if answer.status_code == 403 else None
                    assert answer.status_code == 404 or code in codes, (name, method, path, answer.status_code, answer.text)
            assert await api.written() == before and api.provider.seen == []

    run(root, scenario())


def test_with_google_sign_in_on_the_operator_token_reads_but_every_write_is_403_person_required(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            assert (await api.client.get(ROUTING, headers=OPS)).status_code == 200
            before = await api.written()
            for method, path, body in WRITES:
                refused(await api.client.request(method, path, headers=OPS, json=body), 403, "person_required")
            assert await api.written() == before

    run(root, scenario())


def test_a_cookie_write_without_the_deployments_origin_is_401_and_nothing_is_written(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            before = await api.written()
            for headers in ({}, {"Origin": "https://evil.example"}):
                for method, path, body in WRITES:
                    answer = await boss.request(method, path, headers=headers, json=body)
                    assert answer.status_code == 401, (headers, method, path, answer.text)
            assert await api.written() == before

    run(root, scenario())


def test_without_google_sign_in_the_operator_token_may_write(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp, google=False)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            saved = await api.client.put(ROUTING, json={"revision": 0, "roles": {"main": chain(OPUS, SONNET)}}, headers=OPS)
            assert saved.status_code == 200, saved.text
            assert saved.json()["revision"] == 1 and saved.json()["updated_by"] == "u9"
            assert await api.audit() == [("u9", "route_saved", "routes", {"revision": 1})]

    run(root, scenario())


# --- what a save refuses ------------------------------------------------------------------------------------------------------


def test_every_refused_route_is_answered_with_its_reason_and_nothing_is_written(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            before = await api.written()

            async def put(roles: Any, revision: int = 0, **more: Any) -> httpx.Response:
                return await boss.put(ROUTING, json={"revision": revision, "roles": roles, **more}, headers=SAFE)

            def where(body: dict[str, Any]) -> list[tuple[str, str]]:
                return [(item["where"], item["message"]) for item in body["refusals"]]

            body = refused(await put({"main": chain("anthropic:claude-unknown-9")}), 422, "refused")
            assert where(body) == [("roles.main.model", "anthropic:claude-unknown-9 is not a model this server's deploy file "
                                                        "serves")]
            body = refused(await put({"main": chain("claude-opus-4-6")}), 422, "refused")
            assert "provider:model" in where(body)[0][1], "a bare model name is not a deploy row's name"
            body = refused(await put({"main": chain(SONNET, EMBED)}), 422, "refused")
            assert where(body) == [("roles.main.fallback.1", f"{EMBED} is an embedding model, not a chat model")]
            body = refused(await put({"main": chain(SONNET, OPUS, HAIKU, TINY)}), 422, "refused")
            assert where(body) == [("roles.main.fallback", "at most 2 fallbacks")]
            for roles in ({"main": chain(SONNET, OPUS, OPUS)}, {"main": chain(SONNET, SONNET)}):
                body = refused(await put(roles), 422, "refused")
                assert where(body)[0][1].endswith("is in the chain twice"), body
            for role, reason in (("judge", "pinned per self-test set"), ("embedding", "pinned to the model")):
                body = refused(await put({role: chain(SONNET)}), 422, "refused")
                assert where(body)[0][0] == f"roles.{role}" and reason in where(body)[0][1], body
            body = refused(await put({"summarizer": chain(SONNET)}), 422, "refused")
            assert where(body) == [("roles.summarizer", "is not a role of this server's agent")]
            # the validator's own sentence, as the host prints it at start
            body = refused(await put({"main": chain(TINY)}), 422, "refused")
            assert where(body) == [("models.main.max_output_tokens",
                                    "anthropic:claude-tiny-1: max_output_tokens 1000 is over the model's max_output 512")]
            refused(await put({"main": chain(OPUS)}, base_url="https://elsewhere.example"), 422, "invalid")
            refused(await put({"main": chain(OPUS)}, revision=7), 409, "stale")
            assert await api.written() == before

    run(root, scenario())


# --- applying it --------------------------------------------------------------------------------------------------------------


def test_a_saved_route_is_what_the_next_brain_run_uses_in_the_operators_order_and_a_run_assembled_before_keeps_its_own(
        api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root, replies=2) as api:
            boss = await api.browser(BOSS["email"])
            page = (await boss.get(ROUTING)).json()
            assert page["revision"] == 0 and page["source"] == "file"
            main = next(role for role in page["roles"] if role["role"] == "main")
            assert [link["model"] for link in main["chain"]] == FILE_MAIN and main["file_chain"] == FILE_MAIN
            assert main["editable"] is True and main["source"] == "file"
            assert {role["role"]: role.get("reason") for role in page["roles"] if not role["editable"]} == {
                "judge": "pinned_per_test_set"}
            assert EMBED not in {choice["model"] for choice in page["choices"]} and OPUS in {c["model"] for c in page["choices"]}
            before = await api.kernel.composer.assemble(api.kernel.spec_ref)
            await api.turn()
            assert json.loads(api.model.requests[-1].body)["model"] == "claude-sonnet-4-6"

            saved = await boss.put(ROUTING, json={"revision": 0, "roles": {"main": chain(OPUS, HAIKU, SONNET)},
                                                  "note": "Opus first"}, headers=SAFE)
            assert saved.status_code == 200, saved.text
            assert saved.json()["revision"] == 1 and saved.json()["source"] == "operator"
            assert [warning["model"] for warning in saved.json()["warnings"]] == [HAIKU], "a smaller window: a warning only"
            assert await api.chain() == ["claude-opus-4-6", "claude-haiku-4-5", "claude-sonnet-4-6"], "the gateway's order"
            await api.turn()
            assert json.loads(api.model.requests[-1].body)["model"] == "claude-opus-4-6", "the next run, with no restart"
            assert [link.model_name for link in before.engine.model.chain] == ["claude-sonnet-4-6"], "assembled before: kept"
            assert await api.audit() == [("boss", "route_saved", "routes", {"revision": 1, "note": "Opus first"})]
            changes = (await boss.get("/api/admin/keys")).json()["changes"]
            assert changes[0]["action"] == "route_saved" and changes[0]["revision"] == 1, "the Changes list shows it"

    run(root, scenario())


def test_a_smaller_fallback_window_is_a_warning_and_saves(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            saved = await boss.put(ROUTING, json={"revision": 0, "roles": {"main": chain(SONNET, HAIKU)}}, headers=SAFE)
            assert saved.status_code == 200, saved.text
            assert saved.json()["warnings"] == [{"where": "roles.main.fallback.1", "code": "smaller_window",
                                                 "model": HAIKU, "window": 200000, "primary_window": 1000000}]

    run(root, scenario())


def test_a_workspace_agents_assembly_is_not_affected_by_the_route(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            agent = api.kernel.spec.model_copy(update={"name": "ws_0123456789ab"})
            ref = await api.kernel.composer.register(agent)
            assert await api.chain(ref) == ["claude-sonnet-4-6"]
            assert (await boss.put(ROUTING, json={"revision": 0, "roles": {"main": chain(OPUS)}}, headers=SAFE)).status_code == 200
            assert await api.chain() == ["claude-opus-4-6"], "the brain's own spec follows the route"
            assert await api.chain(ref) == ["claude-sonnet-4-6"], "a workspace agent carries its models in its build"

    run(root, scenario())


def test_an_earlier_version_is_used_again_as_a_new_revision_and_back_to_the_server_file_is_the_files_chain(
        api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            assert (await boss.put(ROUTING, json={"revision": 0, "roles": {"main": chain(OPUS, SONNET)}, "note": "one"},
                                   headers=SAFE)).status_code == 200
            assert (await boss.put(ROUTING, json={"revision": 1, "roles": {"main": chain(HAIKU)}, "note": "two"},
                                   headers=SAFE)).status_code == 200
            refused(await boss.post(f"{ROUTING}/restore", json={"revision": 1, "current": 1}, headers=SAFE), 409, "stale")
            refused(await boss.post(f"{ROUTING}/restore", json={"revision": 9, "current": 2}, headers=SAFE), 404, "no_revision")
            back = await boss.post(f"{ROUTING}/restore", json={"revision": 1, "current": 2}, headers=SAFE)
            assert back.status_code == 200, back.text
            assert back.json()["revision"] == 3 and back.json()["note"] == "one"
            assert [entry["revision"] for entry in back.json()["history"]] == [2, 1]
            assert await api.chain() == ["claude-opus-4-6", "claude-sonnet-4-6"]
            file = await boss.put(ROUTING, json={"revision": 3, "roles": {}}, headers=SAFE)
            assert file.status_code == 200 and file.json()["source"] == "file" and file.json()["revision"] == 4
            assert await api.chain() == ["claude-sonnet-4-6"], "the server file's chain again"
            assert await api.audit() == [("boss", "route_saved", "routes", {"revision": 1, "note": "one"}),
                                         ("boss", "route_saved", "routes", {"revision": 2, "note": "two"}),
                                         ("boss", "route_restored", "routes", {"revision": 1, "note": "one"}),
                                         ("boss", "route_file", "routes", {"revision": 4})], \
                "Back to the server file is listed as itself, not as a save of models (regression)"
            assert (await boss.get("/api/admin/keys")).json()["changes"][0]["action"] == "route_file"
        async with routing_host(api_db, tmp, root) as api:   # a new start: no row left over from the other tests
            assert await api.chain() == ["claude-sonnet-4-6"]

    run(root, scenario())


def test_the_deployments_readers_follow_the_route_a_new_built_agents_model_and_chain_the_models_table_and_the_keys_page(
        api_db, tmp_path_factory) -> None:
    from agentogami.hosts.built_agent_base import base_chain, base_model

    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            assert base_model(api.kernel.client.spec) == (SONNET, 1000) and base_chain(api.kernel.client.spec) == (HAIKU,)
            assert (await boss.put(ROUTING, json={"revision": 0, "roles": {"client": chain(OPUS, SONNET, HAIKU)}},
                                   headers=SAFE)).status_code == 200
            assert base_model(api.kernel.client.spec) == (OPUS, 1000), "agents built from now on start from it"
            assert base_chain(api.kernel.client.spec) == (SONNET, HAIKU)
            rows = (await boss.get("/api/admin/models")).json()["models"]
            assert [(row["model"], row["fallback"]) for row in rows if row["role"] == "client"] == [
                ("claude-opus-4-6", 0), ("claude-sonnet-4-6", 1), ("claude-haiku-4-5", 2)]
            [key] = [row for row in (await boss.get("/api/admin/keys")).json()["keys"] if row["providers"] == ["anthropic"]]
            assert "client.fallback.2" in key["roles"]

    run(root, scenario())


# --- a model whose key is missing ---------------------------------------------------------------------------------------------


async def attempts(api: RoutesHost) -> list[tuple[str, str, str | None]]:
    """Every model attempt of the client, oldest first: its purpose, its model and why it settled at 0."""
    return [tuple(row) for row in await api.rows(
        "SELECT r.purpose, r.model, e.payload->>'settled_zero' FROM reservations r LEFT JOIN outbox_events e "
        "ON e.attempt_id = r.attempt_id AND e.type = 'attempt.settled' WHERE r.client_id = 't1' AND r.purpose IN "
        "('main', 'fallback', 'retry') ORDER BY r.created_at, r.attempt_id")]


def test_a_chain_whose_first_model_has_no_key_saves_with_a_warning_and_the_test_and_the_next_run_agree(
        api_db, tmp_path_factory) -> None:
    """The defect: a Brain chain whose first model's provider has no key was saved without a word; "Test this chain" said the first
    link was missing and the second answered, while a real run failed ("the AI service is not set up") and never called the second.
    Now the page marks the keyless row, the save warns, and the test and the run agree: the run answers on the second model and the
    first is on record as not served for a missing key."""
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)
    provider = LiveProvider(replies=1)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root, replies=1, provider=provider) as api:
            boss = await api.browser(BOSS["email"])
            page = (await boss.get(ROUTING)).json()
            keys = {choice["model"]: choice["key_ok"] for choice in page["choices"]}
            assert keys[SPARE] is False and keys[SONNET] is True, "the Edit dialog's choices say which rows have no key"
            saved = await boss.put(ROUTING, json={"revision": 0, "roles": {"main": chain(SPARE, SONNET)}}, headers=SAFE)
            assert saved.status_code == 200, saved.text
            assert saved.json()["warnings"] == [{"where": "roles.main.model", "code": "no_key", "model": SPARE, "runs_on": SONNET}]
            main = next(role for role in saved.json()["roles"] if role["role"] == "main")
            assert [(link["model"], link["key_ok"]) for link in main["chain"]] == [(SPARE, False), (SONNET, True)]

            tested = (await boss.post(f"{ROUTING}/test", json={"role": "main"}, headers=SAFE)).json()
            assert [(link["model"], link["ok"], link["outcome"]) for link in tested["links"]] == [
                (SPARE, False, "missing"), (SONNET, True, "ok")]
            before = await attempts(api)
            await api.turn()
            assert [json.loads(request.body)["model"] for request in api.model.requests] == ["claude-sonnet-4-6"]
            assert (await attempts(api))[len(before):] == [("main", "spare-chat-1", "key_missing"),
                                                           ("fallback", "claude-sonnet-4-6", None)]
            assert [url for url, _ in provider.seen if "spare.example" in url] == [], "nothing is sent to the keyless provider"

    run(root, scenario())


def test_attack_a_chain_where_no_model_has_a_key_is_refused_with_a_plain_sentence_and_nothing_is_written(
        api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            before = await api.written()
            body = refused(await boss.put(ROUTING, json={"revision": 0, "roles": {"main": chain(SPARE)}}, headers=SAFE),
                           422, "refused")
            assert [(item["where"], item["message"]) for item in body["refusals"]] == [
                ("roles.main", "no model of this chain has a key: set a key for one of them on the Keys list first")]
            assert body["detail"] == ("The models were not saved: no model of this chain has a key: set a key for one of them on "
                                      "the Keys list first.")
            assert await api.written() == before
            assert await api.chain() == ["claude-sonnet-4-6"]

    run(root, scenario())


# --- the test route -----------------------------------------------------------------------------------------------------------


def test_the_test_route_sends_one_live_step_per_link_in_order_at_the_deploy_files_address(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("routing")
    root = routing_client(tmp)
    provider = LiveProvider(replies=2)

    async def scenario() -> None:
        async with routing_host(api_db, tmp, root, provider=provider) as api:
            boss = await api.browser(BOSS["email"])
            assert (await boss.put(ROUTING, json={"revision": 0, "roles": {"main": chain(OPUS, HAIKU)}},
                                   headers=SAFE)).status_code == 200
            refused(await boss.post(f"{ROUTING}/test", json={"role": "embedding"}, headers=SAFE), 422, "invalid")
            refused(await boss.post(f"{ROUTING}/test", json={"role": "main", "base_url": "https://x.example"}, headers=SAFE),
                    422, "invalid")
            assert provider.seen == []
            answer = await boss.post(f"{ROUTING}/test", json={"role": "main"}, headers=SAFE)
            assert answer.status_code == 200, answer.text
            links = answer.json()["links"]
            assert [(link["model"], link["ok"], link["outcome"]) for link in links] == [(OPUS, True, "ok"), (HAIKU, True, "ok")]
            assert all(isinstance(link["total_ms"], int) for link in links)
            assert [json.loads(request.body)["model"] for request in provider.model.requests] == ["claude-opus-4-6", "claude-haiku-4-5"]
            assert {url.split("/v1")[0] for url, _ in provider.seen} == {"https://api.anthropic.com"}
            assert FAKE_KEY not in answer.text

    run(root, scenario())


# --- who imports it -----------------------------------------------------------------------------------------------------------


def test_only_the_admin_router_imports_the_routing_routes_and_nothing_of_the_brain_writes_the_route() -> None:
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

    assert importers("agentogami.hosts.admin_routing") == {"agentogami/hosts/admin_routes.py"}
    assert importers("agentogami.hosts.operator_routes") <= {
        "agentogami/hosts/admin_routing.py", "agentogami/hosts/wiring.py", "agentogami/hosts/built_agent_base.py",
        "agentogami/hosts/provider_api.py", "agentogami/hosts/admin_keys.py"}
    assert not any(path.startswith(("clients/", "agentogami/capabilities/", "agentogami/kernel/"))
                   for path in importers("agentogami.hosts.operator_routes"))

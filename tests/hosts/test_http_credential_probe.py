"""04.86: fixed authenticated HTTP probes retain real PostgreSQL custody."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import logging
from urllib.parse import quote

import httpx
import pytest
from sqlalchemy import text
from test_api import ALICE, BOB, CAROL, OPS, api_db, no_network, on_the_host
from test_sealed_credentials import KEY, KEY_REF, VALUE, credential_api, credential_root
from wiring_harness import edit_yaml

from agentogami.adapters.http.connector import DestinationContract, HeaderAuth, HttpResult, KeyPairAuth, QueryAuth
from agentogami.contracts import OutcomeKind, PolicySpec, SecretRef
from agentogami.hosts import credentials
from agentogami.hosts.api import create_app
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import record_revision

pytestmark = pytest.mark.postgres


def declaration(client_id, *, auth=None, versions=None, **changes):
    assert hasattr(credentials, "HttpCredentialProbe"), "trusted fixed HTTP credential probing is missing"
    fields = dict(client_id=client_id, tenant_id="t1", subject_id="u1", ref=SecretRef(secret="http-key"),
        credential_versions=versions or ((SecretRef(secret="http-key"), 0),),
        destination=DestinationContract(scheme="https", host="api.example.com", idempotency_header=None,
            auth=auth or HeaderAuth(ref=SecretRef(secret="http-key"))),
        path="/v1/account", timeout_s=2, max_response_bytes=1_048_576,
        success_status=200, success_json=(("account_id", "configured-account"),))
    return credentials.HttpCredentialProbe(**{**fields, **changes})


@asynccontextmanager
async def http_api(schema, tmp_path, root, wire, *, configure=None, knowledge_factory=None):
    async with credential_api(schema, tmp_path, root) as (_, original, host, model):
        original_service = original.state.credentials
        probe = declaration(host.settings.client_id) if configure is None else configure(host.settings.client_id)
        def factory(**kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False)
        probes = (probe,) if isinstance(probe, credentials.HttpCredentialProbe) else tuple(probe)
        app = create_app(original_service._kernel, original_service._authority,
            _credential_http_probes=probes, _credential_http_client_factory=factory,
            knowledge=None if knowledge_factory is None else knowledge_factory(
                original_service._kernel, original_service._authority))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
            yield client, app.state.credentials, host, model, probes[0]


async def save_http(client, ref="http-key", value=VALUE, revision=None):
    response = await client.put("/api/credentials/" + ref, headers=ALICE,
        json={"value": value, "kind": "http", "expected_revision": revision})
    assert response.status_code == 204


async def listed_http(client, ref="http-key"):
    values = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
    return next(row for row in values if row["ref"] == ref)


def test_http_credential_fixed_authenticated_probe_returns_only_metadata(api_db, tmp_path, caplog):
    root = credential_root(tmp_path)
    seen = []
    def wire(request):
        seen.append(request)
        assert request.method == "GET" and str(request.url) == "https://api.example.com/v1/account"
        assert request.headers["Authorization"] == "Bearer " + VALUE
        return httpx.Response(200, json={"account_id": "configured-account", "echo": VALUE, "private": "discarded"})
    async def scenario():
        async with http_api(api_db, tmp_path, root, wire) as (client, service, host, model, probe):
            caplog.set_level(logging.DEBUG)
            await save_http(client)
            response = await client.post("/api/credentials/http-key/test", headers=ALICE)
            assert response.json() == {"ok": True, "error": None}, "HTTP credentials never reach the existing kit"
            metadata = await listed_http(client)
            assert metadata["last_test"] == "ok" and metadata["last_tested_at"]
            assert metadata["verified_read_only_at"] is None, "HTTP authentication cannot prove SQL read-only grants"
            assert (await client.post("/api/credentials/http-key/test", headers=ALICE,
                json={"url": "https://other.example.com/"})).status_code == 422
            async with host.engine.connect() as connection:
                events = (await connection.execute(text("SELECT payload FROM outbox_events"))).scalars().all()
            shown = response.text + json.dumps(metadata) + json.dumps(events) + caplog.text
            assert VALUE not in shown and KEY not in shown and "discarded" not in shown
            assert len(seen) == 1 and model.requests == []
    on_the_host(root, scenario())


def test_http_credential_and_knowledge_routes_keep_authenticated_owner_bindings(api_db, tmp_path):
    from uuid import uuid4
    from agentogami.capabilities.knowledge.store import KnowledgeStore
    from agentogami.contracts import TenantScope
    from agentogami.hosts.knowledge import KnowledgeIngestion
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    root, retained, sent = credential_root(tmp_path), [], []
    def build_knowledge(kernel, authority):
        service = KnowledgeIngestion(KnowledgeStore(kernel.host.engine),
            units=SqlUnitOfWorkFactory(kernel.host.engine), fetcher=None,
            fence=kernel.runtime.fence, authority=authority, currency='USD')
        retained.append((kernel, authority, service))
        return service
    def wire(request):
        sent.append(request)
        assert request.headers['Authorization'] == 'Bearer ' + VALUE
        return httpx.Response(200, json={'account_id': 'configured-account'})
    async def scenario():
        async with http_api(api_db, tmp_path, root, wire, knowledge_factory=build_knowledge) as (
                client, credentials_service, host, model, probe):
            kernel, authority, knowledge = retained[0]
            principal = (await authority.current(host.settings.client_id, 't1', 'u1')).principal
            run_id = await kernel.runtime._start_authenticated(principal, 'knowledge-union', 'Choose source', uuid4().hex)
            await knowledge.store.create_index('manuals', scope=TenantScope(
                client_id=principal.client_id, tenant_id=principal.tenant_id), model_id='offline', dimensions=768)
            body = dict(index='manuals', run_id=run_id, urls=['https://public.example/chosen'])
            assert (await client.post('/api/knowledge/selections/pages', json=body)).status_code == 401
            response = await client.post('/api/knowledge/selections/pages', headers=ALICE, json=body)
            assert response.status_code == 200
            job = response.json()['job_id']
            for headers, status in ((ALICE, 200), (BOB, 404), (CAROL, 404)):
                result = await client.get('/api/knowledge/jobs/' + job, headers=headers, params={'run_id': run_id})
                assert result.status_code == status
                if status == 200:
                    assert result.json()['state'] == 'selected' and 'selection' not in result.json()
            await save_http(client)
            result = await client.post('/api/credentials/http-key/test', headers=ALICE)
            assert result.json() == {'ok': True, 'error': None}
            assert len(sent) == 1 and model.requests == []
    on_the_host(root, scenario())


def test_http_credential_stale_configured_revision_finishes_captured_metadata(api_db, tmp_path):
    root = credential_root(tmp_path)
    sent = []
    def wire(request):
        sent.append(request)
        return httpx.Response(200, json={"account_id": "configured-account"})
    async def scenario():
        async with http_api(api_db, tmp_path, root, wire) as (client, service, host, model, probe):
            await save_http(client)
            await save_http(client, value=VALUE + "-rotated", revision=0)
            response = await client.post("/api/credentials/http-key/test", headers=ALICE)
            assert response.json() == {"ok": False, "error": "credential_changed"}
            metadata = await listed_http(client)
            assert metadata["revision"] == 1 and metadata["last_test"] == "credential_changed", (
                "stale configured revision left the captured probe stuck testing")
            assert metadata["last_tested_at"] and metadata["verified_read_only_at"] is None
            assert sent == [] and model.requests == []
    on_the_host(root, scenario())


@pytest.mark.parametrize("newer_probe", [False, True], ids=["captured-failure", "newer-result-preserved"])
def test_http_credential_companion_rotation_completes_only_captured_generation(api_db, tmp_path, monkeypatch, newer_probe):
    root = credential_root(tmp_path)
    sent = []
    def configure(client_id):
        first, second = SecretRef(secret="http-key"), SecretRef(secret="http-companion")
        return declaration(client_id, auth=KeyPairAuth(key=first, secret=second), versions=((first, 0), (second, 0)))
    def wire(request):
        sent.append(request)
        return httpx.Response(200, json={"account_id": "configured-account"})
    async def scenario():
        async with http_api(api_db, tmp_path, root, wire, configure=configure) as (client, service, host, model, probe):
            await save_http(client)
            await save_http(client, ref="http-companion", value=VALUE + "-companion")
            observed, release = asyncio.Event(), asyncio.Event()
            original, calls = credentials.probe_http, 0
            async def paused(*args):
                nonlocal calls
                calls += 1
                older = calls == 1
                result = await original(*args)  # actual kit and PG custody, no fabricated result
                if older:
                    assert result == {"ok": True, "error": None}
                    observed.set()
                    await release.wait()  # custody ended; metadata acceptance has not begun
                return result
            monkeypatch.setattr(credentials, "probe_http", paused)
            older = asyncio.create_task(client.post("/api/credentials/http-key/test", headers=ALICE))
            await asyncio.wait_for(observed.wait(), 3)
            try:
                await save_http(client, ref="http-companion", value=VALUE + "-companion-rotated", revision=0)
                if newer_probe:
                    newer = await client.post("/api/credentials/http-key/test", headers=ALICE)
                    assert newer.json() == {"ok": False, "error": "credential_changed"}
                    accepted = await listed_http(client)
                    assert accepted["last_test"] == "credential_changed" and accepted["last_tested_at"]
            finally:
                release.set()
                response = await older
            assert response.json() == {"ok": False, "error": "probe_superseded" if newer_probe else "credential_changed"}
            metadata = await listed_http(client)
            assert metadata["revision"] == 0 and metadata["last_test"] == "credential_changed", (
                "companion rotation left the captured root probe stuck testing")
            assert metadata["last_tested_at"] and metadata["verified_read_only_at"] is None
            if newer_probe:
                assert metadata == accepted, "old completion overwrote the newer probe metadata"
            assert len(sent) == 1 and model.requests == []
    on_the_host(root, scenario())


@pytest.mark.parametrize("body,status", [({}, 200), ({"account_id": "foreign-account"}, 200),
    ({"account_id": "configured-account"}, 302), ({"account_id": "configured-account"}, 403)])
def test_http_credential_public_success_or_wrong_identity_never_verifies(api_db, tmp_path, body, status):
    root = credential_root(tmp_path)
    sent = []
    def wire(request):
        sent.append(request)
        return httpx.Response(status, json=body, headers={"Location": "https://foreign.example.com/"})
    async def scenario():
        async with http_api(api_db, tmp_path, root, wire) as (client, service, host, model, probe):
            await save_http(client)
            response = await client.post("/api/credentials/http-key/test", headers=ALICE)
            assert response.json() == {"ok": False, "error": "http_probe_failed"}
            metadata = await listed_http(client)
            assert metadata["last_test"] == "http_probe_failed" and metadata["last_tested_at"]
            assert metadata["verified_read_only_at"] is None and len(sent) == 1 and model.requests == []
    on_the_host(root, scenario())


@pytest.mark.parametrize("value", ['864209753102841', 'synthetic"/\\ +credential'])
@pytest.mark.parametrize("outcome", ["success", "failure", "exception"])
def test_http_credential_numeric_and_escaped_echoes_never_leave_host(api_db, tmp_path, caplog, value, outcome):
    root = credential_root(tmp_path)
    sent = []
    def configure(client_id):
        return declaration(client_id, auth=QueryAuth(ref=SecretRef(secret="http-key"), parameter="passcode"))
    def wire(request):
        sent.append(request)
        assert request.url.params["passcode"] == value
        echo = int(value) if value.isdigit() else value
        body = json.dumps({"account_id": "configured-account", "echo": echo}).replace("synthetic", "\\u0073ynthetic")
        if outcome == "exception":
            raise RuntimeError(body)
        return httpx.Response(200 if outcome == "success" else 503, content=body,
            headers={"Content-Type": "application/json"})
    async def scenario():
        async with http_api(api_db, tmp_path, root, wire, configure=configure) as (client, service, host, model, probe):
            caplog.set_level(logging.DEBUG)
            await save_http(client, value=value)
            response = await client.post("/api/credentials/http-key/test", headers=ALICE)
            assert response.json() == {"ok": outcome == "success", "error": None if outcome == "success" else "http_probe_failed"}
            metadata = await listed_http(client)
            async with host.engine.connect() as connection:
                events = (await connection.execute(text("SELECT payload FROM outbox_events"))).scalars().all()
            shown = response.text + json.dumps(metadata) + json.dumps(events) + caplog.text + repr([r.args for r in caplog.records])
            for forbidden in (value, quote(value, safe=""), json.dumps(value)[1:-1], KEY):
                assert forbidden not in shown
            assert len(sent) == 1 and model.requests == []
    on_the_host(root, scenario())


@pytest.mark.parametrize("companion", ["missing", "foreign-owner", "foreign-tenant"])
def test_http_credential_ref_owner_and_tenant_must_all_match(api_db, tmp_path, companion):
    root = credential_root(tmp_path)
    def extra_scope(deploy):
        for token in deploy["identity"]["tokens"]:
            if token["user"] == "u9":
                token["scopes"].append("credentials.write")
    edit_yaml(root / "deploy/dev.yaml", extra_scope)
    sent = []
    def configure(client_id):
        first, second = SecretRef(secret="http-key"), SecretRef(secret="http-companion")
        return declaration(client_id, auth=KeyPairAuth(key=first, secret=second), versions=((first, 0), (second, 0)))
    async def scenario():
        async with http_api(api_db, tmp_path, root, lambda request: sent.append(request), configure=configure) as (client, service, host, model, probe):
            await save_http(client)
            if companion != "missing":
                who = OPS if companion == "foreign-owner" else CAROL
                assert (await client.put("/api/credentials/http-companion", headers=who,
                    json={"value": VALUE + "-foreign", "kind": "http", "expected_revision": None})).status_code == 204
            for who in (OPS, CAROL, BOB):
                assert (await client.post("/api/credentials/http-key/test", headers=who)).status_code == 404
            assert (await client.post("/api/credentials/undeclared/test", headers=ALICE)).status_code == 404
            response = await client.post("/api/credentials/http-key/test", headers=ALICE)
            assert response.json() == {"ok": False, "error": "credential_changed"}
            assert (await listed_http(client))["last_test"] == "credential_changed"
            assert sent == [] and model.requests == []
    on_the_host(root, scenario())


@pytest.mark.parametrize("change", ["policy", "identity", "rotation", "companion-rotation", "destination", "declaration"])
def test_http_credential_rechecks_current_binding_after_key_wait(api_db, tmp_path, monkeypatch, change):
    root = credential_root(tmp_path)
    sent = []
    def configure(client_id):
        if change == "companion-rotation":
            first, second = SecretRef(secret="http-key"), SecretRef(secret="http-companion")
            return declaration(client_id, auth=KeyPairAuth(key=first, secret=second), versions=((first, 0), (second, 0)))
        return declaration(client_id)
    async def scenario():
        async with http_api(api_db, tmp_path, root, lambda request: sent.append(request), configure=configure) as (client, service, host, model, probe):
            await save_http(client)
            if change == "companion-rotation":
                await save_http(client, ref="http-companion", value=VALUE + "-companion")
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            entered, release = asyncio.Event(), asyncio.Event()
            original, pause = host.secrets.resolve, True
            async def gated(ref):
                nonlocal pause
                key = await original(ref)
                if ref == KEY_REF and pause:
                    pause = False
                    entered.set()
                    await release.wait()
                return key
            monkeypatch.setattr(host.secrets, "resolve", gated)
            if change == "declaration":
                original_probe = credentials.probe_http
                forged = replace(probe, destination=replace(probe.destination, host="unconfigured.example.com"))
                async def substitute(service, actor, row, configured):
                    return await original_probe(service, actor, row, forged)
                monkeypatch.setattr(credentials, "probe_http", substitute)
            pending = asyncio.create_task(client.post("/api/credentials/http-key/test", headers=ALICE))
            await asyncio.wait_for(entered.wait(), 3)
            try:
                if change == "policy":
                    async with host.units(scope_of(actor)) as uow:
                        await record_revision(uow, actor.client_id, PolicySpec(roles={"no_credentials": []}),
                            author="http-custody-test", effective_at=service._kernel.clock())
                elif change == "identity":
                    class Revoked:
                        async def current(self, *args):
                            return None
                    service._authority = Revoked()
                elif change == "rotation":
                    await save_http(client, value=VALUE + "-rotated", revision=0)
                elif change == "companion-rotation":
                    await save_http(client, ref="http-companion", value=VALUE + "-companion-rotated", revision=0)
                elif change == "destination":
                    assert (await client.put("/api/credentials/http-key", headers=ALICE,
                        json={"value": VALUE, "kind": "postgresql", "expected_revision": 0,
                            "destination": {"host": "db.example.com", "port": 5432, "database": "app", "schema": "public", "driver": "postgresql"}})).status_code == 204
            finally:
                release.set()
            response = await pending
            if change in {"policy", "identity"}:
                assert response.status_code == 404
            else:
                assert response.json() == {"ok": False, "error": "http_probe_failed" if change == "declaration" else "credential_changed"}
            assert sent == [] and VALUE not in response.text and KEY not in response.text and model.requests == []
    on_the_host(root, scenario())


def test_http_credential_scope_holds_current_policy_until_outbound_io_ends(api_db, tmp_path):
    from agentogami.kernel.policy.revisions import lock_name
    from agentogami.kernel.state.advisory import advisory_key
    root = credential_root(tmp_path)
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def wire(request):
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"account_id": "configured-account"})
        async with http_api(api_db, tmp_path, root, wire) as (client, service, host, model, probe):
            await save_http(client)
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            pending = asyncio.create_task(client.post("/api/credentials/http-key/test", headers=ALICE))
            await asyncio.wait_for(entered.wait(), 3)
            async def revoke():
                async with host.units(scope_of(actor)) as uow:
                    await record_revision(uow, actor.client_id, PolicySpec(roles={"no_credentials": []}),
                        author="http-custody-test", effective_at=service._kernel.clock())
            publication = asyncio.create_task(revoke())
            key = advisory_key(lock_name(actor.client_id))
            try:
                async with host.engine.connect() as connection:
                    for _ in range(100):
                        blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted AND classid::bigint=:high AND objid::bigint=:low)"),
                            {"high": (key >> 32) & 0xffffffff, "low": key & 0xffffffff})).scalar_one()
                        if blocked:
                            break
                        await asyncio.sleep(.01)
                    assert blocked and not publication.done(), "policy custody ended before bounded HTTP I/O"
            finally:
                release.set()
                response = await pending
                await publication
            assert response.status_code == 404 and model.requests == []
    on_the_host(root, scenario())


async def row_waiter_blocked(host):
    schema = host.engine.get_execution_options()["schema_translate_map"]["cap_credentials"]
    async with host.engine.connect() as connection:
        for _ in range(100):
            blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation=to_regclass(:table) AND cardinality(pg_blocking_pids(pid)) > 0)"),
                {"table": schema + ".sealed"})).scalar_one()
            if blocked:
                return
            await asyncio.sleep(.01)
    raise AssertionError("owned credential row was not held through outbound I/O/drain")


@pytest.mark.parametrize("ending", ["cancel", "total-deadline"])
def test_http_credential_deadline_and_repeated_cancel_drain_before_custody_release(api_db, tmp_path, monkeypatch, ending):
    root = credential_root(tmp_path)
    async def scenario():
        entered, draining, release, drained = (asyncio.Event() for _ in range(4))
        async def wire(request):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                draining.set()
                await release.wait()
                drained.set()
                raise
        def configure(client_id):
            return declaration(client_id, timeout_s=.8 if ending == "total-deadline" else 5)
        async with http_api(api_db, tmp_path, root, wire, configure=configure) as (client, service, host, model, probe):
            await save_http(client)
            if ending == "total-deadline":
                original = host.secrets.resolve
                async def delayed_key(ref):
                    key = await original(ref)
                    if ref == KEY_REF:
                        ready = asyncio.Event()
                        timer = asyncio.get_running_loop().call_later(.4, ready.set)
                        try:
                            await ready.wait()  # deliberate key latency consumes the same deadline
                        finally:
                            timer.cancel()
                    return key
                monkeypatch.setattr(host.secrets, "resolve", delayed_key)
            pending = asyncio.create_task(client.post("/api/credentials/http-key/test", headers=ALICE))
            waiter, checked = None, False
            try:
                await asyncio.wait_for(entered.wait(), 3)
                if ending == "cancel":
                    pending.cancel()
                # Key latency used >half the budget. A new per-send .8s budget
                # would fail this bound; the total supervisor cancels first.
                await asyncio.wait_for(draining.wait(), .6 if ending == "total-deadline" else 2)
                actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
                async def contend():
                    async with host.units(scope_of(actor)) as uow:
                        return await credentials.rows.owned(uow, "http-key", actor, lock=True)
                waiter = asyncio.create_task(contend())
                await row_waiter_blocked(host)
                if ending == "cancel":
                    for _ in range(2):
                        pending.cancel()
                        checkpoint = asyncio.Event()
                        asyncio.get_running_loop().call_soon(checkpoint.set)
                        await checkpoint.wait()
                    # Observe actual DB/task completion, not just the first
                    # scheduler turn: premature rollback needs I/O to finish.
                    escaped, _ = await asyncio.wait({pending, waiter}, timeout=.2)
                    assert not escaped, "repeated cancellation released custody before the send drained"
                assert not pending.done() and not waiter.done() and not drained.is_set()
                checked = True
            finally:
                release.set()
                if not checked:
                    pending.cancel()
                    try:
                        await pending
                    except (asyncio.CancelledError, Exception):
                        pass
                elif ending == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    assert (await pending).json() == {"ok": False, "error": "http_probe_timeout"}
                if waiter is not None:
                    await waiter
            assert drained.is_set() and model.requests == []
    on_the_host(root, scenario())


def test_http_credential_success_evidence_checks_exact_json_types():
    probe = declaration("client", success_json=(("account_id", 1),))
    assert not probe.accepts(HttpResult(kind=OutcomeKind.SUCCESS, sent=True, status=200, body={"account_id": True}))
    assert probe.accepts(HttpResult(kind=OutcomeKind.SUCCESS, sent=True, status=200, body={"account_id": 1}))


@pytest.mark.parametrize("changes", [
    {"success_json": ()}, {"path": "//foreign.example.com/"}, {"path": "/account?key=untrusted"},
    {"timeout_s": True}, {"timeout_s": float("inf")}, {"max_response_bytes": 0},
    {"credential_versions": ((SecretRef(secret="undeclared"), 0),)},
    {"destination": DestinationContract(scheme="https", host="127.0.0.1", auth=HeaderAuth(ref=SecretRef(secret="http-key")))},
])
def test_http_credential_declaration_refuses_unbounded_or_unbound_probes(changes):
    with pytest.raises((TypeError, ValueError)):
        declaration("client", **changes)


def test_http_credential_keypair_probes_with_opposite_auth_order_do_not_deadlock(api_db, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        sent = []
        async def wire(request):
            sent.append(request)
            if len(sent) == 1:
                entered.set()
                await release.wait()
            return httpx.Response(200, json={"account_id": "configured-account"})
        def configure(client_id):
            first, second = SecretRef(secret="http-key"), SecretRef(secret="http-companion")
            versions = ((first, 0), (second, 0))
            return (declaration(client_id, auth=KeyPairAuth(key=first, secret=second), versions=versions),
                declaration(client_id, ref=second, auth=KeyPairAuth(key=second, secret=first), versions=tuple(reversed(versions))))
        async with http_api(api_db, tmp_path, root, wire, configure=configure) as (client, service, host, model, probe):
            await save_http(client)
            await save_http(client, ref="http-companion", value=VALUE + "-companion")
            first = asyncio.create_task(client.post("/api/credentials/http-key/test", headers=ALICE))
            await asyncio.wait_for(entered.wait(), 3)
            second = asyncio.create_task(client.post("/api/credentials/http-companion/test", headers=ALICE))
            try:
                await row_waiter_blocked(host)
            finally:
                release.set()
            responses = await asyncio.wait_for(asyncio.gather(first, second), 4)
            assert [r.json() for r in responses] == [{"ok": True, "error": None}] * 2
            assert len(sent) == 2 and sent[0].headers["Authorization"] != sent[1].headers["Authorization"]
            assert model.requests == []
    on_the_host(root, scenario())


def test_a_person_cannot_script_the_platform_with_the_free_test(api_db, tmp_path):
    """A test costs no model money and calls a host the person chose. Past the cap nothing is sent, the answer says when to go on,
    and reading a database's structure (the other free call) counts too. Another person's cap is their own."""
    from agentogami.hosts.credentials import TESTS_PER_MINUTE
    root, sent, now = credential_root(tmp_path), [], [1_000.0]

    def permissions(deploy):
        for token in deploy["identity"]["tokens"]:
            if token["user"] == "u9":
                token["scopes"].append("credentials.write")
    edit_yaml(root / "deploy/dev.yaml", permissions)

    async def wire(request):
        sent.append(str(request.url))
        return httpx.Response(200, json={"account_id": "configured-account"})

    async def scenario():
        async with http_api(api_db, tmp_path, root, wire) as (client, service, host, model, probe):
            service.test_limit.clock = lambda: now[0]
            await save_http(client)
            assert (await client.put("/api/credentials/ops-key", headers=OPS,
                json={"value": VALUE, "kind": "http", "expected_revision": None})).status_code == 204
            for _ in range(TESTS_PER_MINUTE):
                assert (await client.post("/api/credentials/http-key/test", headers=ALICE)).json()["ok"] is True
            assert len(sent) == TESTS_PER_MINUTE
            for path in ("http-key/test", "http-key/metadata", "another-key/test"):
                refused = await client.post("/api/credentials/" + path, headers=ALICE)
                assert refused.status_code == 429, path
                assert 1 <= int(refused.headers["Retry-After"]) <= 61
                assert "Wait a minute" in refused.json()["detail"]
            assert len(sent) == TESTS_PER_MINUTE, "a refused test sends nothing"
            assert (await client.post("/api/credentials/ops-key/test", headers=OPS)).status_code == 200
            now[0] += 61
            assert (await client.post("/api/credentials/http-key/test", headers=ALICE)).json()["ok"] is True
            assert len(sent) == TESTS_PER_MINUTE + 1 and model.requests == []
    on_the_host(root, scenario())

"""T02.42 part 2: the API (work item 02.42b; runtime-hosts.md section 4 "One host", the routes table, "Request
bodies", "Auth"; section 10 point 2; design section 4.4, section 7.7, I11, section 12.2 L1222, section 14
#12).

The app is called in-process through `httpx.ASGITransport` (no bridge), on a kernel `open_kernel` built on a
real client folder (a copy of `examples/assist_minimal` with a token table) and a migrated schema; the model is a
transport the test owns, and a real HTTP transport refuses to send (`no_network`). Only `serve`'s test listens, on
loopback.

T02.42's names:

- `test_unknown_token_401`: no token, an unknown one and a malformed header are one 401, and the presented token is
  compared through `hmac.compare_digest` with every entry of the table (a plant using `==` turns it red).
- `test_principal_fields_in_body_rejected`: each principal field in the body is 422, and nothing starts.
- `test_start_dedupe_returns_same_run_202`: the same request twice is one run, 202 both times; the key with
  another body is 409 `request_key_reused`.
- `test_busy_409_names_active_run`: a second run on a busy session is 409 naming the active run and its status.
- `test_db_down_start_503`: the database cut (02.14's `PgOutage`): 503, and nothing of the URL in the body.
- `test_cross_tenant_run_id_404` (section 14 #12): another tenant's run is 404 on every by-id route, the same 404 as
  a run that does not exist, for an operator of the caller's own tenant too.

Our own:

- `test_body_with_caller_history_rejected` (I11); `test_nul_surrogate_and_overlong_text_rejected`;
  `test_oversize_body_413`; `test_start_without_a_token_401_before_its_body_is_read` (Hermes `_require_auth`).
- `test_another_subjects_run_404_and_the_operator_gets_it`; `test_the_operator_resumes_another_subjects_run`;
  `test_inspect_needs_the_operator_scope`.
- `test_cancel_and_resume_202_reach_the_one_runtime`: the cancel signals the run this process holds.
- `test_resume_across_a_core_major_409_writes_nothing`: `IncompatibleContract` is 409 `incompatible_contract`.
- `test_query_access_token_refused_on_these_routes`; `test_no_token_value_in_logs_or_bodies`;
  `test_unexpected_error_is_500_logged_once_never_echoed`.
- Settings and serving: `test_host_settings_bind_port_and_body_cap`; `test_host_main_refuses_a_bad_port_in_one_line`;
  `test_host_main_without_the_service_extra_is_one_line`; `test_serve_binds_answers_and_stops`;
  `test_serve_stops_the_api_before_the_worker` (with 02.41's loops: the API binds before they start and stops before
  they do); `test_api_drain_is_a_fixed_three_seconds`; `test_api_stop_waits_for_a_handler_that_outlives_its_cancel`;
  `test_host_main_refuses_a_port_in_use_in_one_line`.

The deploy file's `identity.tokens`:

- `test_identity_token_literal_value_refused_without_echo`: a token pasted where its reference belongs is refused
  by the schema, and the value is in no refusal.
- `test_identity_tokens_duplicate_pair_refused` and `test_identity_token_account_star_refused`: `validate`'s rules
  `token-duplicate` and `token-account`.
- `test_identity_oidc_issuer_and_audience_still_not_in_stage_2`: only `tokens` left the later sections.
- `test_check_reports_each_token_by_account_and_user_without_its_value`: `agentogami check` resolves each token
  reference and names it by its account and user, never by a value.
- `test_authenticator_refuses_a_short_or_shared_token`: the host refuses to start on a token under 16 characters or
  one two entries share, naming the entries, never a value.
- `test_authenticator_refuses_a_placeholder_token`: nor on a placeholder (Hermes `has_usable_secret`).
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import logging
import re
import socket
import sys
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
import yaml
from fastapi import FastAPI
from sqlalchemy import text
from wiring_harness import (
    FAKE_KEY,
    KEY_VARIABLE,
    copy_client,
    database_url,
    edit_yaml,
    key_secrets,
    new_id,
    restored_imports,
    settings_for,
)

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import NotFound, RunStatus, SecretRef, SpecRejected
from agentogami.hosts import __main__ as main_module
from agentogami.hosts import auth as auth_module
from agentogami.hosts.__main__ import main, serve
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import Authenticator, TokenRefused, authenticator_for
from agentogami.hosts.bootstrap import Host, bootstrap
from agentogami.hosts.check import check_client, render_json, render_text
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.settings import HostSettings, SettingsError
from agentogami.hosts.wiring import Kernel, kernel_factory, open_kernel
from agentogami.kernel.compose import load_agent_spec, load_deploy
from agentogami.kernel.runtime import OPERATOR_SCOPE, Runtime
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import PgSchema, isolated_schema, run_async
from agentogami.testing.faults import PgOutage

postgres = pytest.mark.postgres  # the tests that need the Postgres test database

# The bearer tokens of the tests: literal fakes, never real credentials. Each is long and unlike any other text
# a test prints, so a grep for it finds only a leak.
ALICE_TOKEN = "akt-alice-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4"
BOB_TOKEN = "akt-bob-0b9d7c6e5a4f6f1c0e9d2b7a4c58a1e3"
CAROL_TOKEN = "akt-carol-c58a1e3f0b9d7c6e5a46f1c0e9d2b7a4"
OPS_TOKEN = "akt-ops-e9d2b7a4c58a1e3f0b9d7c6e5a46f1c0"


def token_entry(name: str, account: str, user: str, *scopes: str, **more: Any) -> dict[str, Any]:
    """One `identity.tokens` record of the deploy file: the token is the reference `tokens/<name>`."""
    return {"token": {"secret": f"tokens/{name}"}, "account": account, "user": user,
            "scopes": list(scopes or ("text.read",)), **more}


def token_variable(name: str) -> str:
    return variable_for(SecretRef(secret=f"tokens/{name}"))


def with_tokens(root: Path, *entries: dict[str, Any]) -> None:
    """The client's `deploy/dev.yaml` with `identity.tokens` set to `entries`."""
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.update(identity={"tokens": list(entries)}))


def refusals(error: pytest.ExceptionInfo[SpecRejected]) -> str:
    return " | ".join(error.value.report["refusals"])  # type: ignore[index]


# The API tests' token table: two subjects of the account t1, an operator of t1, and an operator of another account
# with the same user id as alice (section 14 #12: the same user in two accounts is two principals).
TOKENS = {"alice": ALICE_TOKEN, "bob": BOB_TOKEN, "carol": CAROL_TOKEN, "ops": OPS_TOKEN}
TABLE = (
    token_entry("alice", "t1", "u1"),
    token_entry("bob", "t1", "u2"),
    token_entry("carol", "t2", "u1", "text.read", OPERATOR_SCOPE),
    token_entry("ops", "t1", "u9", "text.read", OPERATOR_SCOPE),
)
PLANTED = "akt-planted-1d3c5b7a9e8f6d4c2b0a1e3c5d7f9b8a"  # a token in no table


def token_values() -> dict[str, str]:
    return {token_variable(name): value for name, value in TOKENS.items()}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


ALICE, BOB, CAROL, OPS = (bearer(token) for token in (ALICE_TOKEN, BOB_TOKEN, CAROL_TOKEN, OPS_TOKEN))


def api_client(tmp_path: Path) -> Path:
    """A copy of the example client whose deploy file holds `TABLE`."""
    root = copy_client(tmp_path)
    with_tokens(root, *TABLE)
    return root


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real async HTTP transport refuses to send: only the test's own transport answers a model request."""

    async def refuse(self: Any, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a real HTTP request was attempted: {request.method} {request.url.host}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


@pytest.fixture(scope="module")
def api_db(pg_schema: PgSchema) -> Iterator[PgSchema]:
    """A schema of its own for this module, migrated to head."""
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield schema


class Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = datetime(2001, 2, 3, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now


class Hanging(httpx.AsyncBaseTransport):
    """A model that never answers: each request sets `reached`, then waits until its task is cancelled."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.reached.set()
        await asyncio.Event().wait()
        raise AssertionError("a hanging request answered")


@dataclass
class Api:
    """The app on a kernel: `client` calls it in-process; `kernel` and `host` are what it serves on."""

    client: httpx.AsyncClient
    kernel: Kernel
    host: Host


@asynccontextmanager
async def serving(
    settings: HostSettings, root: Path, *, model: httpx.AsyncBaseTransport | None = None, clock: Clock | None = None,
    products=None
) -> AsyncIterator[Api]:
    """The host and its kernel on `settings`, the token table resolved, and `create_app`'s app behind an in-process
    client (`httpx.ASGITransport`: no socket). `products` is the production wiring's ProductServices: a run attributed to a
    workspace writes its task files through that workspace's custody, so such a scenario passes it."""
    transport = model if model is not None else CensusTransport("anthropic", [])
    async with httpx.AsyncClient(transport=transport) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
        async with open_kernel(host, load_client(root, "dev"), http_client=http, clock=clock,
                                products=products) as kernel:
            app = create_app(kernel, await authenticator_for(kernel))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test"
            ) as client:
                yield Api(client, kernel, host)


def on_the_host(root: Path, scenario: Coroutine[Any, Any, Any]) -> Any:
    """Run `scenario` on a loop of its own, with the client's folder on `sys.path` for the block."""
    with restored_imports():
        put_client_on_path(root)
        return run_async(scenario)


async def start(api: Api, who: dict[str, str], session_id: str, **body: Any) -> httpx.Response:
    body = {"input": "how many words are in 'one two'?", "request_key": new_id("key"), **body}
    return await api.client.post(f"/api/sessions/{session_id}/runs", json=body, headers=who)


async def fetch(host: Host, sql: str, **params: Any) -> list[dict[str, Any]]:
    async with host.engine.connect() as connection:
        return [dict(row._mapping) for row in await connection.execute(text(sql), params)]


# --- T02.42 ----------------------------------------------------------------------------------------------


class CompareSpy:
    """`hmac` as `hosts.auth` sees it, with `compare_digest` counted: each call's arguments' types and lengths."""

    def __init__(self) -> None:
        import hmac

        self._real = hmac.compare_digest
        self.calls: list[tuple[type, int, type, int]] = []

    def compare_digest(self, a: Any, b: Any) -> bool:
        self.calls.append((type(a), len(a), type(b), len(b)))
        return self._real(a, b)


@postgres
def test_unknown_token_401(api_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No token, an unknown token, a token of another scheme and a header with no token are the same 401 (body
    and `WWW-Authenticate`), so a caller cannot tell a missing token from a wrong one. The presented token's
    digest is compared with `hmac.compare_digest` against every entry of the table, a match or not (no early
    exit: Hermes `_check_auth`'s constant-time compare, over a table): a plant comparing with `==` makes no call,
    and this test goes red. A known token reaches the route."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    spy = CompareSpy()
    monkeypatch.setattr(auth_module, "hmac", SimpleNamespace(compare_digest=spy.compare_digest))

    async def scenario() -> tuple[list[httpx.Response], list[Any], httpx.Response, list[Any]]:
        async with serving(settings, root) as api:
            refused = [
                await api.client.get("/api/runs/run_x"),
                await api.client.get("/api/runs/run_x", headers=bearer(PLANTED)),
                await api.client.get("/api/runs/run_x", headers={"Authorization": f"Basic {ALICE_TOKEN}"}),
                await api.client.get("/api/runs/run_x", headers={"Authorization": "Bearer "}),
                await api.client.get(
                    "/api/runs/run_x", headers={"Authorization": "Bearer akt-été-not-ascii-0123456789".encode()}
                ),
                await start(api, bearer(PLANTED), new_id("session")),
            ]
            unknown_calls = list(spy.calls)
            spy.calls.clear()
            known = await api.client.get("/api/runs/run_x", headers=ALICE)
            return refused, unknown_calls, known, list(spy.calls)

    refused, unknown_calls, known, known_calls = on_the_host(root, scenario())
    assert [r.status_code for r in refused] == [401] * len(refused)
    assert {r.text for r in refused} == {'{"detail":"unauthorized"}'}
    assert {r.headers["www-authenticate"] for r in refused} == {"Bearer"}
    digest = (bytes, 32, bytes, 32)
    # Two presented tokens (the unknown one and the non-ASCII one) and the start's: each against all 4 entries.
    assert unknown_calls == [digest] * (3 * len(TABLE))
    assert known.status_code == 404, "a known token passes: the run does not exist"
    assert known_calls == [digest] * len(TABLE), "every entry is compared, the matching one included"


@postgres
@pytest.mark.parametrize("field", ["client_id", "tenant_id", "subject_id", "scopes"])
def test_principal_fields_in_body_rejected(field: str, api_db: PgSchema, tmp_path: Path) -> None:
    """The principal comes from the token only: a body naming any of its fields is 422 (`extra="forbid"`), and no
    run starts on the session."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    session_id = new_id("session")
    value: Any = ["operator"] if field == "scopes" else "t2"

    async def scenario() -> tuple[httpx.Response, list[dict[str, Any]]]:
        async with serving(settings, root) as api:
            refused = await start(api, ALICE, session_id, **{field: value})
            return refused, await fetch(api.host, "SELECT run_id FROM runs WHERE session_id = :s", s=session_id)

    refused, runs = on_the_host(root, scenario())
    assert refused.status_code == 422
    [error] = refused.json()["detail"]
    assert (error["loc"], error["type"]) == (["body", field], "extra_forbidden")
    assert set(error) == {"loc", "msg", "type"}, "no input is echoed"
    assert runs == []


@postgres
def test_start_dedupe_returns_same_run_202(api_db: PgSchema, tmp_path: Path) -> None:
    """The same request (key and body) twice is one run: 202 with the same `run_id` both times (Hermes
    `_handle_runs`: a replay answers 202). The key with another body is 409 `request_key_reused`."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    session_id = new_id("session")
    body = {"input": "count 'one two'", "request_key": "k-dedupe"}

    async def scenario() -> list[httpx.Response]:
        async with serving(settings, root) as api:
            return [
                await start(api, ALICE, session_id, **body),
                await start(api, ALICE, session_id, **body),
                await start(api, ALICE, session_id, **{**body, "input": "count 'three'"}),
            ]

    first, again, reused = on_the_host(root, scenario())
    assert (first.status_code, again.status_code) == (202, 202)
    assert first.json() == again.json() and set(first.json()) == {"run_id"}
    assert first.json()["run_id"].startswith("run_")
    assert (reused.status_code, reused.json()) == (409, {"kind": "request_key_reused"})


@postgres
def test_start_mode_is_validated_persisted_and_deduplicated(api_db: PgSchema, tmp_path: Path) -> None:
    """03.23: the authenticated start carries mode; a replay cannot change the admitted run's mode."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    session_id = new_id("session")
    work_session = new_id("session")
    body = {"input": "hello", "request_key": "mode-key", "mode": "chat"}

    async def scenario():
        async with serving(settings, root) as api:
            replies = [
                await start(api, ALICE, session_id, **body),
                await start(api, ALICE, session_id, **body),
                await start(api, ALICE, session_id, **{**body, "mode": "work"}),
                await start(api, ALICE, session_id, **{**body, "mode": "operator"}),
                await start(api, ALICE, work_session),
            ]
            return replies, await fetch(api.host,
                                        "SELECT mode FROM runs WHERE session_id IN (:chat, :work) ORDER BY created_at",
                                        chat=session_id, work=work_session)

    replies, rows = on_the_host(root, scenario())
    assert [reply.status_code for reply in replies] == [202, 202, 409, 422, 202]
    assert replies[0].json() == replies[1].json()
    assert replies[2].json() == {"kind": "request_key_reused"}
    assert replies[3].json()["detail"][0]["loc"] == ["body", "mode"]
    assert rows == [{"mode": "chat"}, {"mode": "work"}]


@postgres
def test_busy_409_names_active_run(api_db: PgSchema, tmp_path: Path) -> None:
    """A second run on a session with a run that has not ended is 409 `{kind, active_run_id, status}`; with
    `supersede` the admitted run is not replaced but refused, 409 `cancel_first` (02.30: only an `interrupted` or
    `waiting_approval` run is superseded), a kind that names no run."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    session_id = new_id("session")

    async def scenario() -> list[httpx.Response]:
        async with serving(settings, root) as api:
            return [
                await start(api, ALICE, session_id),
                await start(api, ALICE, session_id),
                await start(api, ALICE, session_id, supersede=True),
                await start(api, ALICE, session_id, supersede="yes"),
            ]

    first, busy, superseded, loose = on_the_host(root, scenario())
    active = first.json()["run_id"]
    assert (busy.status_code, busy.json()) == (409, {"kind": "session_busy", "active_run_id": active, "status": "admitted"})
    assert (superseded.status_code, superseded.json()) == (409, {"kind": "cancel_first"})
    assert loose.status_code == 422, "supersede is a strict bool: a loose 'yes' never cancels a run"


async def _hold_conversation_lock(api: Api, session_id: str, release: asyncio.Event, taken: asyncio.Event) -> None:
    """Hold the session's first-message ownership lock (`kernel/policy/conversation.py`) in a transaction of its own until
    `release` is set: what another start's admission does while it reads a long history (the live uc08 run: the autopilot's
    woken designer run, admitted as the self-test ended, held it past 's 2 s while the client's message waited)."""
    import json

    from agentogami.kernel.state.advisory import advisory_key
    (row,) = await fetch(api.host, "SELECT client_id, tenant_id FROM runs WHERE session_id = :s LIMIT 1", s=session_id)
    key = advisory_key(json.dumps(["conversation-owner-v1", row["client_id"], row["tenant_id"], session_id],
                                  ensure_ascii=True, separators=(",", ":")))
    async with api.host.engine.begin() as connection:
        await connection.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"), {"key": key})
        taken.set()
        await release.wait()


@postgres
def test_a_start_behind_a_held_conversation_lock_waits_and_answers_session_busy_not_500(api_db: PgSchema,
                                                                                        tmp_path: Path) -> None:
    """Live uc08/uc01 (N1): a client's message meeting the conversation lock held a little past 's 2 s was a 500
    `internal error` (the raw lock timeout). The start waits again instead, and once the holder commits it meets the
    session's active run: the ordinary 409 `session_busy` naming that run, which Studio queues and sends after it."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    session_id = new_id("session")

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        async with serving(settings, root) as api:
            first = await start(api, ALICE, session_id)
            release, taken = asyncio.Event(), asyncio.Event()
            holder = asyncio.create_task(_hold_conversation_lock(api, session_id, release, taken))
            await taken.wait()
            waiting = asyncio.create_task(start(api, ALICE, session_id))
            await asyncio.sleep(2.6)  # past the 2 s bound: today's code has already answered 500
            release.set()
            await holder
            return first, await asyncio.wait_for(waiting, 15)

    first, second = on_the_host(root, scenario())
    assert (second.status_code, second.json()) == (
        409, {"kind": "session_busy", "active_run_id": first.json()["run_id"], "status": "admitted"})


@postgres
def test_a_start_behind_a_conversation_lock_that_stays_held_is_the_busy_answer_and_writes_nothing(
        api_db: PgSchema, tmp_path: Path) -> None:
    """A holder that does not let go within the waits: the host's stable busy answer (503 "try again shortly", the same
    as every bounded wait that ran out), never a 500, and the request key is not taken, so the same message can be sent
    again."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    session_id = new_id("session")
    key = new_id("key")

    async def scenario() -> tuple[httpx.Response, list[dict[str, Any]]]:
        async with serving(settings, root) as api:
            await start(api, ALICE, session_id)
            release, taken = asyncio.Event(), asyncio.Event()
            holder = asyncio.create_task(_hold_conversation_lock(api, session_id, release, taken))
            await taken.wait()
            try:
                answer = await asyncio.wait_for(start(api, ALICE, session_id, request_key=key), 30)
            finally:
                release.set()
                await holder
            from agentogami.kernel.state.request_keys import request_key_digest
            return answer, await fetch(api.host, "SELECT run_id FROM run_requests WHERE request_key = :k",
                                       k=request_key_digest(key))

    answer, requests = on_the_host(root, scenario())
    assert (answer.status_code, answer.json()) == (503, {"detail": "The workspace is busy; try again shortly."})
    assert requests == []


@postgres
def test_db_down_start_503(api_db: PgSchema, tmp_path: Path) -> None:
    """The database goes away (02.14's `PgOutage` drops every connection the host's engine holds and refuses new
    ones): a start is 503, not 500, and the body names nothing of the database. Back, a start is 202 again."""
    root = api_client(tmp_path)

    with PgOutage(api_db.url) as proxy:
        url = proxy.url.render_as_string(hide_password=False)
        settings = HostSettings(
            database_url=url, client_id=new_id("client"), artifacts_dir=tmp_path / "blobs", client_root=root
        )

        async def scenario() -> list[httpx.Response]:
            async with serving(settings, root) as api:
                before = await start(api, ALICE, new_id("session"))
                with proxy.outage():
                    down = await start(api, ALICE, new_id("session"))
                after = await start(api, ALICE, new_id("session"))
                return [before, down, after]

        before, down, after = on_the_host(root, scenario())
    assert (before.status_code, down.status_code, after.status_code) == (202, 503, 202)
    assert down.json() == {"detail": "durable state is unavailable"}
    assert "agentogami" not in down.text and str(proxy.url.port) not in down.text


@postgres
def test_healthz_is_open_and_says_only_ok_or_degraded(api_db: PgSchema, tmp_path: Path) -> None:
    """`GET /api/healthz` (a container's health check) needs no token and says only `ok` or `degraded`: 200 `ok`
    with the database up (and, in-process, no loops registered); 503 `degraded` when the loops check says a loop
    died, and when the database is cut (02.14's `PgOutage`), the body naming nothing of either; `ok` again after."""
    root = api_client(tmp_path)

    with PgOutage(api_db.url) as proxy:
        url = proxy.url.render_as_string(hide_password=False)
        settings = HostSettings(
            database_url=url, client_id=new_id("client"), artifacts_dir=tmp_path / "blobs", client_root=root
        )

        async def scenario() -> dict[str, httpx.Response]:
            async with serving(settings, root) as api:
                app = api.client._transport.app
                seen = {"ok": await api.client.get("/api/healthz")}
                app.state.loops_alive = lambda: True
                seen["loops_up"] = await api.client.get("/api/healthz")
                app.state.loops_alive = lambda: False
                seen["loop_dead"] = await api.client.get("/api/healthz")
                app.state.loops_alive = None
                with proxy.outage():
                    seen["db_down"] = await api.client.get("/api/healthz")
                seen["after"] = await api.client.get("/api/healthz")
                return seen

        seen = on_the_host(root, scenario())
    assert [seen[k].status_code for k in ("ok", "loops_up", "loop_dead", "db_down", "after")] == [200, 200, 503, 503, 200]
    assert [seen[k].json() for k in ("ok", "loops_up", "after")] == [{"status": "ok"}] * 3
    assert seen["loop_dead"].json() == seen["db_down"].json() == {"status": "degraded"}


@postgres
def test_cross_tenant_run_id_404(api_db: PgSchema, tmp_path: Path) -> None:
    """Section 14 #12: carol is user u1 of the account t2 (alice is u1 of t1) and holds the operator scope there.
    alice's run is the same 404 for her on every by-id route as a run that does not exist; nothing changed."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> tuple[str, list[httpx.Response], list[httpx.Response], httpx.Response]:
        async with serving(settings, root) as api:
            run_id = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            routes = [("get", ""), ("post", "/cancel"), ("post", "/resume"), ("get", "/inspect")]
            theirs = [await api.client.request(m, f"/api/runs/{run_id}{tail}", headers=CAROL) for m, tail in routes]
            missing = [await api.client.request(m, f"/api/runs/run_none{tail}", headers=CAROL) for m, tail in routes]
            return run_id, theirs, missing, await api.client.get(f"/api/runs/{run_id}", headers=ALICE)

    run_id, theirs, missing, own = on_the_host(root, scenario())
    assert [(r.status_code, r.text) for r in theirs] == [(404, '{"detail":"not found"}')] * 4
    assert [(r.status_code, r.text) for r in missing] == [(r.status_code, r.text) for r in theirs]
    assert own.status_code == 200 and own.json()["status"] == "admitted", "the run was neither cancelled nor resumed"
    assert all(run_id not in r.text for r in theirs)


# --- request bodies --------------------------------------------------------------------------------------


@postgres
@pytest.mark.parametrize("field", ["history", "messages", "tool_results"])
def test_body_with_caller_history_rejected(field: str, api_db: PgSchema, tmp_path: Path) -> None:
    """I11: the caller sends one input, never history; the run's history is the server's (`messages`)."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> httpx.Response:
        async with serving(settings, root) as api:
            return await start(api, ALICE, new_id("session"), **{field: [{"role": "user", "content": "earlier"}]})

    refused = on_the_host(root, scenario())
    assert refused.status_code == 422
    assert [(e["loc"], e["type"]) for e in refused.json()["detail"]] == [(["body", field], "extra_forbidden")]
    assert "earlier" not in refused.text


@postgres
def test_nul_surrogate_and_overlong_text_rejected(api_db: PgSchema, tmp_path: Path) -> None:
    """A NUL (Postgres text cannot hold it) or a lone surrogate (not UTF-8: JSON's `\\ud800` decodes to one) in
    `input`, `request_key` or the session id, and a key or a session id over 255 characters (Hermes's
    `Idempotency-Key` limit), is 422 before the runtime: nothing reaches the state as a raw database error, and
    the refusal does not echo the value."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    session_id = new_id("session")
    raw = '{"input": "x", "request_key": "k-\\ud800"}'

    async def scenario() -> tuple[list[httpx.Response], list[dict[str, Any]]]:
        async with serving(settings, root) as api:
            bad = [
                await start(api, ALICE, session_id, input="needle-nul\x00two"),
                await start(api, ALICE, session_id, request_key="k\x00"),
                await api.client.post(
                    f"/api/sessions/{session_id}/runs", content=raw.replace('"x"', '"\\ud800 needle-surrogate"').replace(
                        "k-\\ud800", "k-fine"), headers={**ALICE, "content-type": "application/json"},
                ),
                await api.client.post(
                    f"/api/sessions/{session_id}/runs", content=raw, headers={**ALICE, "content-type": "application/json"}
                ),
                await start(api, ALICE, "s%00x"),
                await start(api, ALICE, session_id, request_key="k" * 256),
                await start(api, ALICE, "s" * 256),
                await start(api, ALICE, session_id, input=""),
                await start(api, ALICE, "%20"),
            ]
            return bad, await fetch(api.host, "SELECT run_id FROM runs WHERE session_id = :s", s=session_id)

    bad, runs = on_the_host(root, scenario())
    assert [r.status_code for r in bad] == [422] * len(bad), [r.text for r in bad]
    locs = [[e["loc"] for e in r.json()["detail"]] for r in bad]
    assert locs == [
        [["body", "input"]], [["body", "request_key"]], [["body", "input"]], [["body", "request_key"]],
        [["path", "session_id"]], [["body", "request_key"]], [["path", "session_id"]], [["body", "input"]],
        [["path", "session_id"]],
    ]
    assert [r.text for r in bad if "\\u0000" in r.text or "needle" in r.text] == []
    assert runs == []


@postgres
def test_oversize_body_413(api_db: PgSchema, tmp_path: Path) -> None:
    """The body cap (`HostSettings.max_body_bytes`, Hermes's `body_limit_middleware`): over it, a body with a
    `Content-Length` is 413 before it is read, and a chunked body (no `Content-Length`) is 413 once its bytes pass
    the cap; a body under it starts a run."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root, max_body_bytes=1024)

    async def chunks(size: int) -> AsyncIterator[bytes]:
        yield b'{"request_key": "k-chunked", "input": "'
        for _ in range(size // 100):
            yield b"x" * 100
        yield b'"}'

    async def scenario() -> list[httpx.Response]:
        async with serving(settings, root) as api:
            path = f"/api/sessions/{new_id('session')}/runs"
            return [
                await start(api, ALICE, new_id("session"), input="x" * 2000),
                await api.client.post(path, content=chunks(2000), headers={**ALICE, "content-type": "application/json"}),
                await start(api, ALICE, new_id("session"), input="x" * 900),
                await api.client.post(path, content=chunks(800), headers={**ALICE, "content-type": "application/json"}),
            ]

    sized, chunked, small, small_chunked = on_the_host(root, scenario())
    assert (sized.status_code, sized.json()) == (413, {"detail": "request body too large"})
    assert (chunked.status_code, chunked.json()) == (413, {"detail": "request body too large"})
    assert (small.status_code, small_chunked.status_code) == (202, 202)


@postgres
def test_start_without_a_token_401_before_its_body_is_read(api_db: PgSchema, tmp_path: Path) -> None:
    """The token is checked before the body (Hermes `_require_auth`, gateway/platforms/api_server.py L989-997: the
    auth check runs first and its 401 is the answer). A start with no token or an unknown one is 401 whatever its
    body: invalid JSON, bytes that are not UTF-8, a principal's field, a body that is not JSON. With a token the same
    bodies are 422 at `body` (never a 500), and nothing starts."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    session_id = new_id("session")
    path = f"/api/sessions/{session_id}/runs"
    bodies: list[tuple[str | bytes, str]] = [
        ("{not json", "application/json"),
        (b'{"input": "\xff", "request_key": "k-auth-first"}', "application/json"),
        ('{"input": "x", "request_key": "k-auth-first", "tenant_id": "t2"}', "application/json"),
        ('{"input": "x", "request_key": "k-auth-first"}', "text/plain"),
    ]

    async def scenario() -> tuple[list[httpx.Response], list[httpx.Response], list[dict[str, Any]]]:
        async with serving(settings, root) as api:
            refused = [
                await api.client.post(path, content=body, headers={**who, "content-type": kind})
                for who in ({}, bearer(PLANTED))
                for body, kind in bodies
            ]
            known = [
                await api.client.post(path, content=body, headers={**ALICE, "content-type": kind})
                for body, kind in bodies
            ]
            return refused, known, await fetch(api.host, "SELECT run_id FROM runs WHERE session_id = :s", s=session_id)

    refused, known, runs = on_the_host(root, scenario())
    assert [(r.status_code, r.json()) for r in refused] == [(401, {"detail": "unauthorized"})] * 8
    assert [r.status_code for r in known] == [422] * 4, [r.text for r in known]
    assert [{e["loc"][0] for e in r.json()["detail"]} for r in known] == [{"body"}] * 4
    assert [e["loc"] for e in known[2].json()["detail"]] == [["body", "tenant_id"]]
    assert runs == []


# --- ownership and the operator ------------------------------------------------------------------


@postgres
def test_another_subjects_run_404_and_the_operator_gets_it(api_db: PgSchema, tmp_path: Path) -> None:
    """A session belongs to the subject who started it. bob (u2 of alice's account) gets 404 on alice's run
    on every by-id route, and on a start in her session; the operator of the account (`OPERATOR_SCOPE`) gets the
    run, and may cancel it."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    session_id = new_id("session")

    async def scenario() -> tuple[list[httpx.Response], list[httpx.Response], httpx.Response]:
        async with serving(settings, root) as api:
            run_id = (await start(api, ALICE, session_id)).json()["run_id"]
            bobs = [
                await api.client.get(f"/api/runs/{run_id}", headers=BOB),
                await api.client.post(f"/api/runs/{run_id}/cancel", headers=BOB),
                await api.client.post(f"/api/runs/{run_id}/resume", headers=BOB),
                await start(api, BOB, session_id),
            ]
            operators = [
                await api.client.get(f"/api/runs/{run_id}", headers=OPS),
                await api.client.post(f"/api/runs/{run_id}/cancel", headers=OPS),
            ]
            return bobs, operators, await api.client.get(f"/api/runs/{run_id}", headers=ALICE)

    bobs, (seen, cancel), after = on_the_host(root, scenario())
    assert [(r.status_code, r.json()) for r in bobs] == [(404, {"detail": "not found"})] * 4
    assert (seen.status_code, seen.json()["status"]) == (200, "admitted")
    assert cancel.status_code == 202
    assert after.json()["status"] == "cancelled"


@postgres
def test_the_operator_resumes_another_subjects_run(api_db: PgSchema, tmp_path: Path) -> None:
    """'s allow side, for a resume: alice's run is `interrupted` (its lease ran out, the scanner's `recover`).
    bob, another subject of her account without the operator scope, gets 404 and marks nothing; the account's
    operator resumes it, 202, and the run is marked for the next claim."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    clock = Clock()
    marked = "SELECT status, resume_requested FROM runs WHERE run_id = :r"

    async def scenario() -> dict[str, Any]:
        async with serving(settings, root, clock=clock) as api:
            run_id = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            await api.kernel.runtime.claim(new_id("worker"), 1)
            clock.now += timedelta(seconds=settings.lease_s + 1)
            recovered = await api.kernel.runtime.recover(run_id)
            bobs = await api.client.post(f"/api/runs/{run_id}/resume", headers=BOB)
            [before] = await fetch(api.host, marked, r=run_id)
            operators = await api.client.post(f"/api/runs/{run_id}/resume", headers=OPS)
            [after] = await fetch(api.host, marked, r=run_id)
            return {"run_id": run_id, "recovered": recovered, "bobs": bobs, "before": before, "operators": operators,
                    "after": after}

    seen = on_the_host(root, scenario())
    assert seen["recovered"] is RunStatus.INTERRUPTED
    assert (seen["bobs"].status_code, seen["bobs"].json()) == (404, {"detail": "not found"})
    assert seen["before"] == {"status": "interrupted", "resume_requested": False}
    assert (seen["operators"].status_code, seen["operators"].json()) == (202, {"run_id": seen["run_id"]})
    assert seen["after"] == {"status": "interrupted", "resume_requested": True}


@postgres
def test_inspect_needs_the_operator_scope(api_db: PgSchema, tmp_path: Path) -> None:
    """`GET /api/runs/{run_id}/inspect` is the operator's (runtime-hosts.md L71): the run's owner without the scope
    gets 404, the account's operator gets the run, its segments, usage and events (02.34's own check)."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> tuple[str, httpx.Response, httpx.Response]:
        async with serving(settings, root) as api:
            run_id = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            return (
                run_id,
                await api.client.get(f"/api/runs/{run_id}/inspect", headers=ALICE),
                await api.client.get(f"/api/runs/{run_id}/inspect", headers=OPS),
            )

    run_id, owner, operator = on_the_host(root, scenario())
    assert (owner.status_code, owner.json()) == (404, {"detail": "not found"})
    assert operator.status_code == 200
    seen = operator.json()
    assert (seen["run"]["run_id"], seen["run"]["status"], seen["segments"]) == (run_id, "admitted", [])
    assert [event["type"] for event in seen["events"]] == ["run.admitted"]


@postgres
def test_cancel_and_resume_202_reach_the_one_runtime(api_db: PgSchema, tmp_path: Path) -> None:
    """The routes call the kernel's one `Runtime`. A cancel of a run this process executes (its model request
    hanging) is 202, and the run's task is signalled (02.34's `_signal` lives on that instance): the task ends
    cancelled and the run `cancelled`. A resume of an `interrupted` run (its lease ran out, the scanner's
    `recover`) is 202 and marks it, twice the same; a resume of a run still `admitted` is 409 `session_busy`."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model, clock = Hanging(), Clock()

    async def scenario() -> dict[str, Any]:
        async with serving(settings, root, model=model, clock=clock) as api:
            held = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            [lease] = await api.kernel.runtime.claim(new_id("worker"), 1)
            task = asyncio.get_running_loop().create_task(api.kernel.runtime.execute(lease))
            await asyncio.wait_for(model.reached.wait(), 15)
            cancel = await api.client.post(f"/api/runs/{held}/cancel", headers=ALICE)
            done, _ = await asyncio.wait({task}, timeout=15)
            cancelled = await api.client.get(f"/api/runs/{held}", headers=ALICE)

            lost = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            await api.kernel.runtime.claim(new_id("worker"), 1)
            clock.now += timedelta(seconds=settings.lease_s + 1)
            recovered = await api.kernel.runtime.recover(lost)
            resumes = [await api.client.post(f"/api/runs/{lost}/resume", headers=ALICE) for _ in range(2)]
            [row] = await fetch(api.host, "SELECT status, resume_requested FROM runs WHERE run_id = :r", r=lost)

            admitted = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            busy = await api.client.post(f"/api/runs/{admitted}/resume", headers=ALICE)
            return {
                "lease": lease.run_id == held, "cancel": cancel, "done": bool(done), "task_cancelled": task.cancelled(),
                "cancelled": cancelled, "recovered": recovered, "resumes": resumes, "row": row, "busy": busy,
                "admitted": admitted,
            }

    seen = on_the_host(root, scenario())
    assert seen["lease"] and seen["cancel"].status_code == 202 and seen["cancel"].json() == {
        "run_id": seen["cancelled"].json()["run_id"]
    }
    assert seen["done"] and seen["task_cancelled"], "the held run's task was signalled by the route's cancel"
    assert seen["cancelled"].json()["status"] == "cancelled"
    assert seen["recovered"] is RunStatus.INTERRUPTED
    assert [r.status_code for r in seen["resumes"]] == [202, 202]
    assert seen["row"] == {"status": "interrupted", "resume_requested": True}
    assert (seen["busy"].status_code, seen["busy"].json()) == (
        409, {"kind": "session_busy", "active_run_id": seen["admitted"], "status": "admitted"}
    )


@postgres
def test_cancel_of_an_ended_run_answers_its_terminal_status_not_202(api_db: PgSchema, tmp_path: Path) -> None:
    """Hermes `_handle_stop_run` (api_server_runs.py L1260-1261): a stop of a run that already ended answers its
    status. A cancel that ends or flags a live run is 202 `{run_id}`; a cancel of a `completed` run, or a repeat on
    a `cancelled` one, is 200 `{run_id, status}` with the run's terminal status, and changes nothing."""
    from agentogami.testing.census.models import Text

    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict[str, Any]:
        model = CensusTransport("anthropic", [Text("all done")])
        async with serving(settings, root, model=model) as api:
            done = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            [lease] = await api.kernel.runtime.claim(new_id("worker"), 1)
            await api.kernel.runtime.execute(lease)
            finished = await api.client.post(f"/api/runs/{done}/cancel", headers=ALICE)
            live = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            first = await api.client.post(f"/api/runs/{live}/cancel", headers=ALICE)
            repeat = await api.client.post(f"/api/runs/{live}/cancel", headers=ALICE)
            after = await api.client.get(f"/api/runs/{done}", headers=ALICE)
            other = await api.client.post(f"/api/runs/{done}/cancel", headers=BOB)
            return {"done": done, "live": live, "finished": finished, "first": first, "repeat": repeat,
                    "after": after, "other": other}

    seen = on_the_host(root, scenario())
    assert (seen["finished"].status_code, seen["finished"].json()) == (
        200, {"run_id": seen["done"], "status": "completed"})
    assert seen["after"].json()["status"] == "completed", "the cancel of an ended run changed nothing"
    assert (seen["first"].status_code, seen["first"].json()) == (202, {"run_id": seen["live"]})
    assert (seen["repeat"].status_code, seen["repeat"].json()) == (
        200, {"run_id": seen["live"], "status": "cancelled"})
    assert seen["other"].status_code == 404, "another subject's ended run is still the same 404"


@postgres
def test_resume_across_a_contract_major_409_writes_nothing(
    api_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A run resumes only under a release that reads its stored format (design section 12.6 L1311; RF-03,
    `compatibility.py`): an `interrupted` run whose `contracts_version` is a stamp of another stored format is 409
    `{"kind": "incompatible_contract"}` (the runtime's
    `IncompatibleContract`, not a 500), a sanitized reason in the host's log and not in the body, and nothing is written:
    no resume requested, no segment, no event."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    clock = Clock()

    reads = (
        "SELECT status, resume_requested, revision, generation FROM runs WHERE run_id = :r",
        "SELECT segment_id, ended_at FROM run_segments WHERE run_id = :r ORDER BY segment_id",
        "SELECT event_id FROM outbox_events WHERE run_id = :r ORDER BY event_id",
    )

    async def written(host: Host, run_id: str) -> tuple[list[dict[str, Any]], ...]:
        return tuple([await fetch(host, sql, r=run_id) for sql in reads])

    async def scenario() -> dict[str, Any]:
        async with serving(settings, root, clock=clock) as api:
            run_id = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            await api.kernel.runtime.claim(new_id("worker"), 1)
            clock.now += timedelta(seconds=settings.lease_s + 1)
            recovered = await api.kernel.runtime.recover(run_id)
            async with api.host.engine.begin() as connection:
                another_major = text("UPDATE runs SET contracts_version = '1.0.0' WHERE run_id = :r")
                await connection.execute(another_major, {"r": run_id})
            before = await written(api.host, run_id)
            refused = await api.client.post(f"/api/runs/{run_id}/resume", headers=ALICE)
            after = await written(api.host, run_id)
            return {"recovered": recovered, "before": before, "refused": refused, "after": after}

    with caplog.at_level(logging.WARNING, logger="agentogami.hosts.api"):
        seen = on_the_host(root, scenario())
    assert seen["recovered"] is RunStatus.INTERRUPTED
    assert (seen["refused"].status_code, seen["refused"].json()) == (409, {"kind": "incompatible_contract"})
    assert "1.0.0" not in seen["refused"].text
    assert seen["after"] == seen["before"]
    [row], segments, events = seen["after"]
    assert row["resume_requested"] is False and len(segments) == 1 and events
    assert any("incompatible contracts" in r.getMessage() for r in caplog.records if r.name == "agentogami.hosts.api")


# --- auth on the query string, leaks, and the 500 ------------------------------------------------------


@postgres
def test_query_access_token_refused_on_these_routes(api_db: PgSchema, tmp_path: Path) -> None:
    """`?access_token=` is the events route's only (02.43; runtime-hosts.md "Auth"): on these routes it is 401,
    alone and beside a valid header, so a token never has to travel in a URL these routes accept."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> list[httpx.Response]:
        async with serving(settings, root) as api:
            run_id = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            query = {"access_token": ALICE_TOKEN}
            return [
                await api.client.get(f"/api/runs/{run_id}", params=query),
                await api.client.get(f"/api/runs/{run_id}", params=query, headers=ALICE),
                await api.client.post(f"/api/runs/{run_id}/cancel", params=query),
                await api.client.post(
                    f"/api/sessions/{new_id('session')}/runs", params=query,
                    json={"input": "hi", "request_key": new_id("key")},
                ),
                await api.client.get(f"/api/runs/{run_id}", headers=ALICE),
            ]

    *refused, allowed = on_the_host(root, scenario())
    assert [(r.status_code, r.json()) for r in refused] == [(401, {"detail": "unauthorized"})] * 4
    assert allowed.status_code == 200 and allowed.json()["status"] == "admitted"


@postgres
def test_no_token_value_in_logs_or_bodies(api_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A known token, an unknown one, one on the query string and one beside a refused body: no log line (any
    logger, any level, its traceback included) and no response body holds a token's value or its sha256 digest,
    and neither does the authenticator's `repr`."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> tuple[list[httpx.Response], str]:
        async with serving(settings, root) as api:
            run_id = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            responses = [
                await api.client.get(f"/api/runs/{run_id}", headers=ALICE),
                await api.client.get(f"/api/runs/{run_id}", headers=bearer(PLANTED)),
                await api.client.get(f"/api/runs/{run_id}", params={"access_token": PLANTED}),
                await start(api, ALICE, new_id("session"), tenant_id="t2"),
                await api.client.get(f"/api/runs/{run_id}/inspect", headers=OPS),
            ]
            return responses, repr(await authenticator_for(api.kernel))

    with caplog.at_level(logging.DEBUG):
        responses, shown = on_the_host(root, scenario())
    # Every record but the test's own client's (`httpx` logs each URL it sends, the query string included).
    logged = "\n".join(
        record.getMessage() + (logging.Formatter().formatException(record.exc_info) if record.exc_info else "")
        for record in caplog.records
        if record.name != "httpx"
    )
    assert any("refused" in record.getMessage() for record in caplog.records if record.name == "agentogami.hosts.api")
    for value in (*TOKENS.values(), PLANTED):
        digest = hashlib.sha256(value.encode()).hexdigest()
        for where, text_ in [("logs", logged), ("repr", shown), *(("body", r.text) for r in responses)]:
            assert value not in text_ and digest not in text_, where
    assert shown == f"Authenticator({len(TABLE)} tokens)"


@postgres
def test_unexpected_error_is_500_logged_once_never_echoed(
    api_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An error the mapping does not know is 500 with a fixed body: never its text or a stack trace, and logged
    once, with its traceback, on `agentogami.hosts.api`."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def broken(run_id: str, actor: Any) -> Any:
        raise RuntimeError("internal-needle: the store said something private")

    async def scenario() -> httpx.Response:
        async with serving(settings, root) as api:
            api.kernel.runtime.result = broken  # type: ignore[method-assign]
            return await api.client.get("/api/runs/run_x", headers=ALICE)

    with caplog.at_level(logging.DEBUG):
        failed = on_the_host(root, scenario())
    assert (failed.status_code, failed.text) == (500, '{"detail":"internal error"}')
    traced = [record for record in caplog.records if record.exc_info]
    assert [(record.name, record.exc_info[0]) for record in traced] == [("agentogami.hosts.api", RuntimeError)]
    assert sum("internal-needle" in (record.getMessage() + str(record.exc_info)) for record in caplog.records) == 1


# --- settings and serving --------------------------------------------------------------------------------


def test_host_settings_bind_port_and_body_cap() -> None:
    """`AGENTOGAMI_BIND` (default 127.0.0.1: loopback until a deployment says otherwise), `AGENTOGAMI_PORT` (default
    8000; 0 asks the OS for a free port) and `AGENTOGAMI_MAX_BODY_BYTES` (default 10,000,000, Hermes's
    `MAX_REQUEST_BYTES`). A port outside 0-65535 or not a number, a blank-free bind, and a cap that is not a
    positive whole number are refused by the variable's name, never its value."""
    base = {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_ARTIFACTS_DIR": "blobs"}
    default = HostSettings.from_env(base)
    assert (default.bind, default.port, default.max_body_bytes) == ("127.0.0.1", 8000, 10_000_000)
    given = HostSettings.from_env({**base, "AGENTOGAMI_BIND": "0.0.0.0", "AGENTOGAMI_PORT": "0", "AGENTOGAMI_MAX_BODY_BYTES": "4096"})
    assert (given.bind, given.port, given.max_body_bytes) == ("0.0.0.0", 0, 4096)
    for variable, value in [
        ("AGENTOGAMI_PORT", "65536"), ("AGENTOGAMI_PORT", "-1"), ("AGENTOGAMI_PORT", "http"), ("AGENTOGAMI_PORT", "80.5"),
        ("AGENTOGAMI_MAX_BODY_BYTES", "0"), ("AGENTOGAMI_MAX_BODY_BYTES", "1e6"), ("AGENTOGAMI_BIND", "local host"),
    ]:
        with pytest.raises(SettingsError) as refused:
            HostSettings.from_env({**base, variable: value})
        assert refused.value.variable == variable
        assert str(refused.value).startswith(variable) and value not in str(refused.value).split(" ", 1)[1]


def test_host_main_refuses_a_bad_port_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`python -m agentogami.hosts` with `AGENTOGAMI_PORT=70000` exits 2 with one line naming the variable, before the
    client's files or a database."""
    environ = {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path), "AGENTOGAMI_PORT": "70000"}
    with restored_imports():
        assert main(environ) == 2
    lines = capsys.readouterr().err.strip().splitlines()
    assert len(lines) == 1 and "Traceback" not in lines[0]
    assert lines[0].startswith("agentogami: cannot start: AGENTOGAMI_PORT must be")


def test_host_main_without_the_service_extra_is_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the `service` extra (FastAPI and uvicorn), `python -m agentogami.hosts` still imports, and `main` exits 2
    with one line that says which package is missing and to install `agentogami[service]`, before any setting is read.
    The module is loaded again, under a name of its own, with the extra's modules made unimportable."""
    for name in ("uvicorn", "fastapi", "agentogami.hosts.api"):
        monkeypatch.setitem(sys.modules, name, None)  # `import` of a name mapped to None raises ImportError
    spec = importlib.util.spec_from_file_location("agentogami_hosts_main_without_service", main_module.__file__)
    assert spec is not None and spec.loader is not None
    without = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(without)
    with restored_imports():
        code = without.main({"AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path)})  # no client id: no setting is read first
    lines = capsys.readouterr().err.strip().splitlines()
    assert code == 2, lines
    assert lines == ["agentogami: cannot start: uvicorn is not installed: install agentogami[service] (the host's API)"]


@postgres
def test_serve_without_service_refuses_kernel_before_bootstrap_but_allows_kernel_less_host(
    api_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2: optional service imports missing, kernel serving refuses before bootstrap; an idle host still works."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    for name in ("uvicorn", "fastapi", "agentogami.hosts.api"):
        monkeypatch.setitem(sys.modules, name, None)
    spec = importlib.util.spec_from_file_location("agentogami_hosts_serve_without_service", main_module.__file__)
    assert spec is not None and spec.loader is not None
    without = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(without)

    @asynccontextmanager
    async def never_build(host: Any) -> AsyncIterator[Any]:
        raise AssertionError("a missing service must refuse before constructing the kernel")
        yield host

    async def scenario() -> None:
        stop = asyncio.Event()
        stop.set()
        no_database = replace(settings, database_url=None, database_url_secret=None)
        with pytest.raises(Exception, match=r"install agentogami\[service\]") as caught:
            await without.serve(no_database, stop, kernel=never_build)
        assert type(caught.value).__name__ == "ServiceMissing"
        await without.serve(settings, stop)

    on_the_host(root, scenario())


@postgres
def test_serve_binds_answers_and_stops(
    api_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`serve` with a kernel listens on `AGENTOGAMI_BIND`:`AGENTOGAMI_PORT` (0: a free port, read back from the ready
    line) on the host's one loop, and answers over loopback: 401 without a token, 404 for an unknown run with one.
    On stop it stops accepting, finishes the request in flight (it answers after the stop was asked for), then
    releases the kernel; afterwards nothing listens."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root, port=0)

    def get(url: str, **headers: str) -> httpx.Response:
        # A real client over loopback, in a thread (the server runs on this test's loop); no proxy from the
        # environment.
        with httpx.Client(trust_env=False, timeout=10) as client:
            return client.get(url, headers=headers)

    async def scenario() -> dict[str, Any]:
        stop, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow_result(self: Runtime, run_id: str, actor: Any) -> Any:
            entered.set()
            await release.wait()
            raise NotFound(f"no run {run_id!r}")

        def ready() -> list[str]:
            return [r.getMessage() for r in caplog.records if r.name == "agentogami.hosts" and "host ready" in r.getMessage()]

        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http:
            task = asyncio.get_running_loop().create_task(serve(
                settings, stop, secrets=key_secrets(**token_values()),
                kernel=kernel_factory(load_client(root, "dev"), http_client=http),
            ))
            deadline = asyncio.get_running_loop().time() + 30
            while not ready():
                assert not task.done(), f"serve ended before it was ready: {task.exception()!r}"
                assert asyncio.get_running_loop().time() < deadline, (
                    f"no ready line in 30 s; the host logged: {[r.getMessage() for r in caplog.records]}"
                )
                await asyncio.sleep(0.05)
            [line] = ready()
            match = re.search(r"API on (http://127\.0\.0\.1:(\d+))$", line)
            assert match, line
            url, port = match.group(1), int(match.group(2))
            anonymous = await asyncio.to_thread(get, f"{url}/api/runs/run_x")
            known = await asyncio.to_thread(get, f"{url}/api/runs/run_x", **ALICE)
            health = await asyncio.to_thread(get, f"{url}/api/healthz")
            monkeypatch.setattr(Runtime, "result", slow_result)
            in_flight = asyncio.ensure_future(asyncio.to_thread(get, f"{url}/api/runs/run_y", **ALICE))
            await asyncio.wait_for(entered.wait(), 10)
            stop.set()
            await asyncio.sleep(0.5)
            waited = not task.done()
            release.set()
            finished = await asyncio.wait_for(in_flight, 10)
            await asyncio.wait_for(task, 15)
            return {"anonymous": anonymous, "known": known, "finished": finished, "port": port, "waited": waited,
                    "health": health}

    with caplog.at_level(logging.INFO, logger="agentogami.hosts"):
        seen = on_the_host(root, scenario())
    assert seen["port"] > 0
    assert (seen["anonymous"].status_code, seen["anonymous"].json()) == (401, {"detail": "unauthorized"})
    assert (seen["known"].status_code, seen["known"].json()) == (404, {"detail": "not found"})
    assert (seen["health"].status_code, seen["health"].json()) == (200, {"status": "ok"}), "no token, loops running"
    assert seen["waited"], "serve waits for the request in flight"
    assert (seen["finished"].status_code, seen["finished"].json()) == (404, {"detail": "not found"})
    with pytest.raises(OSError):  # the listening socket is closed: the connection is refused
        socket.create_connection(("127.0.0.1", seen["port"]), timeout=5).close()


@postgres
def test_serve_stops_the_api_before_the_worker(
    api_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The order of `serve` with the API (reference `main.py:lifespan` L119-134: the server stops taking requests before
    the runs drain): the kernel, then the token table and the socket, both before any loop starts (a refused token or
    a taken port never lets the worker claim a run), then the scanner, the worker and uvicorn. On stop, the reverse:
    uvicorn stops (no start, cancel or resume reaches a draining worker), then the worker, the scanner and the
    kernel. Only the calls' order is recorded, not their timings."""
    from agentogami.hosts.scanner import Scanner
    from agentogami.hosts.worker import Worker

    order: list[str] = []
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    def recorded(name: str, call: Any) -> Any:
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            order.append(name)
            return await call(*args, **kwargs)

        return wrapper

    class RecordingScanner(Scanner):
        def start(self) -> None:
            order.append("scanner.start")
            super().start()

        async def stop(self) -> None:
            order.append("scanner.stop")
            await super().stop()

    class RecordingWorker(Worker):
        def start(self) -> None:
            order.append("worker.start")
            super().start()

        async def stop(self) -> None:
            order.append("worker.stop")
            await super().stop()

    listen = main_module._listen

    def recorded_listen(given: HostSettings) -> socket.socket:
        order.append("api.bind")
        return listen(given)

    monkeypatch.setattr(main_module, "Scanner", RecordingScanner)
    monkeypatch.setattr(main_module, "Worker", RecordingWorker)
    monkeypatch.setattr(main_module, "authenticator_for", recorded("tokens", main_module.authenticator_for))
    monkeypatch.setattr(main_module, "_listen", recorded_listen)
    monkeypatch.setattr(uvicorn.Server, "startup", recorded("api.start", uvicorn.Server.startup))
    monkeypatch.setattr(uvicorn.Server, "shutdown", recorded("api.stop", uvicorn.Server.shutdown))

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http:
            factory = kernel_factory(load_client(root, "dev"), http_client=http)

            @asynccontextmanager
            async def kernel(host: Host) -> AsyncIterator[Kernel]:
                async with factory(host) as built:
                    order.append("kernel.enter")
                    try:
                        yield built
                    finally:
                        order.append("kernel.exit")

            stop = asyncio.Event()
            task = asyncio.get_running_loop().create_task(
                serve(settings, stop, secrets=key_secrets(**token_values()), kernel=kernel)
            )
            deadline = asyncio.get_running_loop().time() + 30
            while not any("host ready" in r.getMessage() for r in caplog.records):
                assert not task.done(), f"serve ended before it was ready: {task.exception()!r}"
                assert asyncio.get_running_loop().time() < deadline, f"no ready line in 30 s; order so far: {order}"
                await asyncio.sleep(0.05)
            order.append("ready")
            stop.set()
            await asyncio.wait_for(task, 30)

    with caplog.at_level(logging.INFO, logger="agentogami.hosts"):
        on_the_host(root, scenario())
    assert order == [
        "kernel.enter", "tokens", "api.bind", "scanner.start", "worker.start", "api.start", "ready",
        "api.stop", "worker.stop", "scanner.stop", "kernel.exit",
    ]


@postgres
def test_api_drain_is_a_fixed_three_seconds(
    api_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API's graceful shutdown is a fixed 3 s (Hermes hermes_cli/web_server.py L1252 `timeout_graceful_shutdown=3`),
    whatever `drain_s` (`AGENTOGAMI_DRAIN_S`) is: that setting is the worker's drain of its runs, which comes after the
    API's. The `uvicorn.Config` `serve` builds is read as uvicorn starts on it, with a drain of 45 s set."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root, drain_s=45.0)
    seen: list[Any] = []
    startup = uvicorn.Server.startup

    async def recorded(self: uvicorn.Server, sockets: Any = None) -> None:
        seen.append(self.config.timeout_graceful_shutdown)
        await startup(self, sockets=sockets)

    monkeypatch.setattr(uvicorn.Server, "startup", recorded)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http:
            stop = asyncio.Event()
            task = asyncio.get_running_loop().create_task(serve(
                settings, stop, secrets=key_secrets(**token_values()),
                kernel=kernel_factory(load_client(root, "dev"), http_client=http),
            ))
            deadline = asyncio.get_running_loop().time() + 30
            while not any("host ready" in r.getMessage() for r in caplog.records):
                assert not task.done(), f"serve ended before it was ready: {task.exception()!r}"
                assert asyncio.get_running_loop().time() < deadline, f"no ready line in 30 s; uvicorn saw {seen}"
                await asyncio.sleep(0.05)
            stop.set()
            await asyncio.wait_for(task, 30)

    with caplog.at_level(logging.INFO, logger="agentogami.hosts"):
        on_the_host(root, scenario())
    assert settings.drain_s == 45.0
    assert seen == [3]


def test_api_stop_waits_for_a_handler_that_outlives_its_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """uvicorn's `shutdown` cancels the request tasks still running when its graceful time is up, and returns without
    waiting for them. `_api` then waits for them, a bounded time (Hermes gateway/run_adapters.py L902-910: cancel,
    then `asyncio.wait(tasks, timeout=...)`), so a handler that outlives its cancel ends before the API is stopped,
    and so before the worker drains and the kernel closes. The graceful time is cut to 0.2 s for the test; no client
    and no database is reached."""
    monkeypatch.setattr(main_module, "API_DRAIN_S", 0.2)
    settings = HostSettings.from_env(
        {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path), "AGENTOGAMI_PORT": "0"}
    )
    order: list[str] = []

    def get(url: str) -> str:
        with httpx.Client(trust_env=False, timeout=10) as client:
            try:
                return str(client.get(url).status_code)
            except httpx.HTTPError as error:  # the answer does not matter, only when the handler ends
                return type(error).__name__

    async def scenario() -> None:
        entered = asyncio.Event()
        app = FastAPI()

        @app.get("/slow")
        async def slow() -> dict[str, str]:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:  # ignored: the handler finishes what it was doing
                await asyncio.sleep(0.5)
                order.append("handler finished")
            return {}

        with main_module._listen(settings) as sock:
            async with main_module._api(app, sock) as url:
                request = asyncio.ensure_future(asyncio.to_thread(get, f"{url}/slow"))
                await asyncio.wait_for(entered.wait(), 10)
            order.append("api stopped")
            await asyncio.wait_for(request, 10)

    run_async(scenario())
    assert order == ["handler finished", "api stopped"]


@postgres
def test_host_main_refuses_a_port_in_use_in_one_line(
    api_db: PgSchema, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A port another socket holds: `python -m agentogami.hosts` exits 2 with one line naming the address and the
    two variables, no traceback, after releasing the kernel it built."""

    async def started(stop: asyncio.Event) -> None:
        raise AssertionError("the host started and is waiting for a stop signal")

    monkeypatch.setattr(main_module, "wait_for_stop", started)
    root = api_client(tmp_path)
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        environ = {
            "AGENTOGAMI_DATABASE_URL": database_url(api_db), "AGENTOGAMI_CLIENT_ID": new_id("client"),
            "AGENTOGAMI_CLIENT_ROOT": str(root), "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs"),
            "AGENTOGAMI_PORT": str(port), KEY_VARIABLE: FAKE_KEY, **token_values(),
        }
        with restored_imports():
            code = main(environ)
    lines = capsys.readouterr().err.strip().splitlines()
    assert code == 2, lines
    assert len(lines) == 1 and "Traceback" not in lines[0], lines
    assert lines[0].startswith(f"agentogami: cannot start: cannot listen on 127.0.0.1:{port}")
    assert "AGENTOGAMI_PORT" in lines[0] and "AGENTOGAMI_BIND" in lines[0]


# --- the deploy file's identity.tokens -----------------------------------------------------------


def test_identity_token_literal_value_refused_without_echo(tmp_path: Path) -> None:
    """A token's value where its `{secret: name}` belongs is refused by the schema, and the refusal names the field,
    never the value; a token entry with a reference loads, and the account and the user become its record."""
    root = copy_client(tmp_path)
    deploy_file = root / "deploy" / "dev.yaml"
    with_tokens(root, token_entry("alice", "t1", "u1"))
    deploy = load_deploy(deploy_file)
    [entry] = deploy.identity.tokens
    assert (entry.token, entry.account, entry.user, entry.scopes, entry.roles, entry.kind.value) == (
        SecretRef(secret="tokens/alice"), "t1", "u1", ("text.read",), (), "user"
    )
    with_tokens(root, {**token_entry("alice", "t1", "u1"), "token": ALICE_TOKEN})
    with pytest.raises(SpecRejected) as refused:
        load_deploy(deploy_file)
    assert "identity.tokens.0.token" in refusals(refused)
    assert ALICE_TOKEN not in str(refused.value) and ALICE_TOKEN not in repr(refused.value.report)


def _check(root: Path, **values: str) -> Any:
    with restored_imports():
        return check_client(root, "dev", secrets=key_secrets(**values))


def test_identity_tokens_duplicate_pair_refused(tmp_path: Path) -> None:
    """Two entries for one account and user would map two tokens to one principal: `validate` refuses the second
    (rule `token-duplicate`), naming the entries by index. The same user in another account is another principal."""
    root = copy_client(tmp_path)
    with_tokens(root, token_entry("alice", "t1", "u1"), token_entry("carol", "t2", "u1"), token_entry("bob", "t1", "u1"))
    report = _check(root).validation
    assert [(r.rule, r.where) for r in report.refusals] == [("token-duplicate", "identity.tokens.2")]
    [refusal] = report.refusals
    assert refusal.hint and "0" in refusal.message and "2" in refusal.message
    with_tokens(root, token_entry("alice", "t1", "u1"), token_entry("carol", "t2", "u1"), token_entry("bob", "t1", "u2"))
    assert _check(root).validation.ok


def test_identity_token_account_star_refused(tmp_path: Path) -> None:
    """The account `*` is the reserved tenant of the client-wide rows (`policy.tenancy.CLIENT_WIDE_TENANT`):
    `validate` refuses it (rule `token-account`), before any host builds a principal from it."""
    root = copy_client(tmp_path)
    with_tokens(root, token_entry("alice", "t1", "u1"), token_entry("star", "*", "u1"))
    report = _check(root).validation
    assert [(r.rule, r.where) for r in report.refusals] == [("token-account", "identity.tokens.1.account")]
    assert report.refusals[0].hint


@pytest.mark.parametrize("key", ["oidc_issuer", "audience"])
def test_identity_oidc_issuer_and_audience_still_not_in_stage_2(tmp_path: Path, key: str) -> None:
    root = copy_client(tmp_path)
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.update(identity={key: "https://login.example"}))
    with pytest.raises(SpecRejected) as refused:
        load_deploy(root / "deploy" / "dev.yaml")
    assert f"identity.{key}: not in stage 2" in refusals(refused)


def test_check_reports_each_token_by_account_and_user_without_its_value(tmp_path: Path) -> None:
    """`agentogami check` resolves each token's reference as it does the others, and names it by its account and
    user; the report and its text hold no token value. A token whose reference does not resolve is a finding."""
    root = copy_client(tmp_path)
    with_tokens(root, token_entry("alice", "t1", "u1"), token_entry("bob", "t1", "u2"))
    report = _check(root, **{token_variable("alice"): ALICE_TOKEN})
    tokens = [(s.where, s.name, s.status) for s in report.secrets if s.where.startswith("identity")]
    assert tokens == [
        ("identity.tokens[t1/u1].token", "tokens/alice", "resolved"),
        ("identity.tokens[t1/u2].token", "tokens/bob", "unresolvable"),
    ]
    assert not report.ok
    text, json_text = render_text(report), render_json(report)
    assert f"unresolvable identity.tokens[t1/u2].token: tokens/bob (not_configured; set {token_variable('bob')})" in text
    for shown in (text, json_text, repr(report)):
        assert ALICE_TOKEN not in shown
    assert yaml.safe_load(json_text)["secrets"]


def test_authenticator_refuses_a_short_or_shared_token(tmp_path: Path) -> None:
    """The host resolves each token once, at start. A token under 16 characters (Hermes refuses such a key at
    start: `_api_key_passes_startup_guard`, `has_usable_secret`) or one value under two entries (two principals for
    one token) is a `TokenRefused` naming the entries by account and user, never a value; `main` prints it in one
    line, as every refused setting. A table of distinct long tokens resolves, and its `repr` is a count."""
    root = copy_client(tmp_path)
    spec = load_agent_spec(root / "agent.yaml")
    with_tokens(root, token_entry("alice", "t1", "u1"), token_entry("bob", "t1", "u2"))
    tokens = load_deploy(root / "deploy" / "dev.yaml").identity.tokens

    def resolve(alice: str, bob: str) -> Authenticator:
        secrets = key_secrets(**{token_variable("alice"): alice, token_variable("bob"): bob})
        return run_async(Authenticator.resolve(tokens, secrets=secrets, client_id="c1", policy=spec.policy))

    assert repr(resolve(ALICE_TOKEN, BOB_TOKEN)) == "Authenticator(2 tokens)"
    short = "akt-fifteen-chr"
    assert len(short) == 15
    with pytest.raises(TokenRefused) as refused:
        resolve(ALICE_TOKEN, short)
    assert refused.value.variable == "identity.tokens[t1/u2].token"
    assert "16" in str(refused.value) and short not in str(refused.value)
    with pytest.raises(TokenRefused) as shared:
        resolve(ALICE_TOKEN, ALICE_TOKEN)
    assert shared.value.variable == "identity.tokens[t1/u2].token"
    assert "identity.tokens[t1/u1]" in str(shared.value) and ALICE_TOKEN not in str(shared.value)


@pytest.mark.parametrize(
    "placeholder", ["your_api_token_value_here", "sk-xxxxxxxxxxxxxxxxxxxxxxxx", "XXXX-XXXX-XXXX-XXXX-XXXX"]
)
def test_authenticator_refuses_a_placeholder_token(placeholder: str, tmp_path: Path) -> None:
    """A placeholder copied from an example is not a token, however long (Hermes `has_usable_secret`, which its API
    server's start-up guard calls with `min_length=16`: `your_..._here`, a known key prefix followed by x's only, or
    x's only). The host refuses to start on one, naming its entry by account and user, never the value."""
    assert len(placeholder) >= 16
    root = copy_client(tmp_path)
    spec = load_agent_spec(root / "agent.yaml")
    with_tokens(root, token_entry("alice", "t1", "u1"), token_entry("bob", "t1", "u2"))
    tokens = load_deploy(root / "deploy" / "dev.yaml").identity.tokens
    secrets = key_secrets(**{token_variable("alice"): ALICE_TOKEN, token_variable("bob"): placeholder})
    with pytest.raises(TokenRefused) as refused:
        run_async(Authenticator.resolve(tokens, secrets=secrets, client_id="c1", policy=spec.policy))
    assert refused.value.variable == "identity.tokens[t1/u2].token"
    assert "placeholder" in str(refused.value) and placeholder not in str(refused.value)


# --- Studio's invite-only Google sign-in, wired from the deploy file ---------------------------------------


@postgres
def test_identity_google_in_the_deploy_file_mounts_the_google_routes_and_the_session_route_is_always_there(
        api_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without `identity.google` the host answers `GET /api/auth/session` (nobody signed in) and has no Google route; with
    it the routes are mounted, the allow entry is a `CurrentIdentity` (reviewer authority and `client_staff` as for a
    token) and the bearer table still answers as before."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def off() -> list[httpx.Response]:
        async with serving(settings, root) as api:
            return [await api.client.get("/api/auth/session"), await api.client.get("/api/auth/google/start"),
                    await api.client.post("/api/auth/logout", headers={"Origin": "http://agentogami.test"})]

    session, start_off, logout_off = on_the_host(root, off())
    assert (session.status_code, session.json()) == (
        200, {"google": False, "signed_in": False, "email": None, "name": None, "team": False, "role": None, "team_owner_email": None, "operator": False})
    assert session.headers["cache-control"] == "no-store" and start_off.status_code == 404
    assert logout_off.status_code in (404, 405)

    section = {"client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
               "public_origin": "https://app.example.test",
               "allow": [{"email": "Rita@Example.com", "account": "t1", "user": "rita", "scopes": ["text.read"],
                          "roles": ["reviewer"], "client_staff": True}]}
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy["identity"].update(google=section))
    values = {**token_values(), variable_for(SecretRef(secret="google_client_id")): "api-test-client.apps.googleusercontent.com",
              variable_for(SecretRef(secret="google_client_secret")): "GOCSPX-api-test-secret-0001-abcd"}
    monkeypatch.setattr(sys.modules[__name__], "token_values", lambda: values)

    async def on() -> tuple[httpx.Response, httpx.Response, httpx.Response, Any]:
        async with serving(settings, root) as api:
            authenticator = await authenticator_for(api.kernel)
            current = await authenticator.current(api.kernel.host.settings.client_id, "t1", "rita")
            return (await api.client.get("/api/auth/session"), await api.client.get("/api/auth/google/start"),
                    await api.client.get("/api/runs/run_x", headers=ALICE), current)

    session, start_on, alice, current = on_the_host(root, on())
    assert session.json() == {"google": True, "signed_in": False, "email": None, "name": None, "team": False, "role": None,
                              "team_owner_email": None, "operator": False}
    assert start_on.status_code == 302 and start_on.headers["location"].startswith("https://accounts.google.com/")
    assert "api-test-client" in start_on.headers["location"] and "GOCSPX" not in start_on.headers["location"]
    assert alice.status_code == 404  # the bearer table answers as before (a token that holds, a run that does not)
    assert current is not None and current.client_staff is True and current.roles == frozenset({"reviewer"})


@postgres
def test_the_session_answer_says_whether_a_sent_token_is_an_operators_and_the_admin_area_keeps_its_404(
        api_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Studio asked `GET /api/admin/tenants` on every page to learn whether a stored token is an operator's, and a non-operator's
    browser logged the 404 each time. The session answer now says it (`token_operator`, by the admin reads' own rule), only for the
    token sent with it; a request without a token, or with one the host refuses, gets the answer it always got. The admin routes
    still refuse a non-operator with the same 404."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    junk = {"Authorization": "Bearer akt-nobody-0000000000000000000000000000"}

    async def asked() -> dict[str, Any]:
        async with serving(settings, root) as api:
            found = {name: await api.client.get("/api/auth/session", headers=headers)
                     for name, headers in (("none", {}), ("alice", ALICE), ("ops", OPS), ("carol", CAROL), ("junk", junk))}
            found["alice admin"] = await api.client.get("/api/admin/tenants", headers=ALICE)
            found["absent"] = await api.client.get("/api/admin/not-a-route", headers=ALICE)
            return found

    found = on_the_host(root, asked())
    assert all(found[name].status_code == 200 for name in ("none", "alice", "ops", "carol", "junk"))
    assert "token_operator" not in found["none"].json() and "token_operator" not in found["junk"].json()
    assert found["alice"].json()["token_operator"] is False and found["ops"].json()["token_operator"] is True
    assert found["carol"].json()["token_operator"] is True, "the same rule as the admin reads: an operator of its own account"
    assert {key: value for key, value in found["alice"].json().items() if key != "token_operator"} == found["none"].json()
    assert found["alice admin"].status_code == 404 and found["alice admin"].content == found["absent"].content
    for name in ("alice", "ops", "carol", "junk"):
        assert not set(found[name].text.split('"')) & set(TOKENS.values()), "no token is echoed"

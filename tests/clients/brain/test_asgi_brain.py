"""T02.02/02.02f: the brain is an authenticated client of the existing ASGI host.

Hermes@0a374d167 gateway/session_transcript.py:load_transcript fails closed on
canonical DB read failure. reference chat.py:_assert_conversation_owner and
message_repo.py:get_by_conversation bind ownership before ordered history reads.
We reuse the kernel's existing implementation, rather than their file fallback.
Precautions: poisoned JSONL and legacy build tripwires, reopened kernels, real
principal isolation, corrupt/unavailable DB history, actual busy ID and cancel.
No model request leaves the fake census transport; the database is real Postgres.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import re
import shutil
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import yaml
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from sqlalchemy import text

REPO = Path(__file__).resolve().parents[3]
for helper in (REPO / "tests" / "hosts", REPO / "tests" / "kernel" / "compose"):
    if str(helper) not in sys.path:
        sys.path.insert(0, str(helper))

from wiring_harness import FAKE_KEY, new_id, settings_for  # noqa: E402
from test_wiring import fetch  # noqa: E402
from agentogami.adapters.secrets import EnvSecretResolver, variable_for  # noqa: E402
from agentogami.contracts import Principal, PrincipalKind, Scope, SecretRef, StateUnavailable  # noqa: E402
from brain.records import brain_state  # noqa: E402
from agentogami.hosts import __main__ as host_main  # noqa: E402
from agentogami.hosts.api import create_app  # noqa: E402
from agentogami.hosts.auth import authenticator_for  # noqa: E402
from agentogami.hosts.bootstrap import bootstrap  # noqa: E402
from agentogami.hosts.client import load_client  # noqa: E402
from agentogami.hosts.wiring import kernel_factory, open_kernel  # noqa: E402
from agentogami.kernel.state.migrate import upgrade  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Text, ToolCall, model_census  # noqa: E402
from agentogami.kernel.budget.scopes import principal_key  # noqa: E402
from agentogami.testing.db import isolated_schema, run_async  # noqa: E402
from agentogami.testing.faults import PgOutage  # noqa: E402
from agentogami.testing.reference.harness import HarnessClock  # noqa: E402

BRAIN = REPO / "clients" / "brain"
TOKENS = {"alice": "akt-brain-alice-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4",
          "bob": "akt-brain-bob-0b9d7c6e5a4f6f1c0e9d2b7a4c58a1e3",
          "carol": "akt-brain-carol-c58a1e3f0b9d7c6e5a46f1c0e9d2b7a4"}


@pytest.fixture(scope="module")
def brain_api_db(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        async def migrate():
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()
        run_async(migrate())
        yield schema


@pytest.fixture
def brain_client(tmp_path, monkeypatch):
    root = tmp_path / "brain-client"
    shutil.copytree(BRAIN, root, ignore=shutil.ignore_patterns("__pycache__"))
    from clients.brain.host_states import match_process_prompt
    match_process_prompt(root)   # a p11-variant process runs on the committed p11 file
    deploy_path = root / "deploy" / "dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    deploy["identity"] = {"tokens": [
        {"token": {"secret": f"tokens/{name}"}, "account": account, "user": user,
         "scopes": ["tools.read"], "roles": ["client"]}
        for name, account, user in (("alice", "t1", "u1"), ("bob", "t1", "u2"), ("carol", "t2", "u1"))]}
    deploy["budget"] = {"principal_day": {"amount": 5_000_000, "currency": "USD"}}
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(root))
    monkeypatch.setenv("AGENTOGAMI_ENV", "dev")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", "brain-api-test")
    monkeypatch.setenv("WORKSPACES_DIR", str(tmp_path / "workspaces"))
    # Explicit operator opt-in on this private fake-model fixture. Configuration
    # is inert; these READ/history/build cases never launch generated code.
    digest = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
    sandbox = tmp_path/'task-sandbox.json'
    sandbox.write_text(json.dumps({'image_digest':digest,'image':'python@'+digest,
        'staging_root':str(tmp_path),'limits':{'cpus':1.0,'memory_bytes':64*1024*1024,
            'max_processes':24,'wall_time_s':20.0,'output_bytes':4096},
        'scratch_quota_bytes':5*1024*1024,'manifest_limit_bytes':65536,'sandbox_python':'python'}),encoding='utf-8')
    monkeypatch.setenv('AGENTOGAMI_TASK_SANDBOX_CONFIG',str(sandbox))
    return root


def _secret_values():
    values = {variable_for(SecretRef(secret=f"tokens/{name}")): token for name, token in TOKENS.items()}
    values["AGENTOGAMI_SECRET_ANTHROPIC_API_KEY"] = FAKE_KEY
    values["AGENTOGAMI_SECRET_OPENAI_API_KEY"] = FAKE_KEY
    values["AGENTOGAMI_SECRET_OPENROUTER_API_KEY"] = FAKE_KEY  
    values["AGENTOGAMI_SECRET_POSTGRES_DSN"] = "postgresql+psycopg://fake:fake@127.0.0.1:1/brain"
    return values


def _secrets():
    return EnvSecretResolver(_secret_values())


def _who(client_id):
    return Principal(client_id=client_id, tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER,
                     scopes=frozenset({"tools.read"}))


def _headers(name="alice"):
    return {"Authorization": f"Bearer {TOKENS[name]}"}


@asynccontextmanager
async def _serving(settings, root, model, *, clock=None):
    # These original stage-2 cases prove the standalone native READ composition and its
    # canonical history. The packaged Work path has its own native host tests.
    with pytest.MonkeyPatch.context() as patch:
        _stage2_read_composition(patch)
        from agentogami.hosts.product import ProductServices
        products = ProductServices(Path(os.environ.get("WORKSPACES_DIR") or root / "workspaces"))
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            from agentogami.hosts.task_sandbox import configured_task_sandbox
            async with open_kernel(host, load_client(root, "dev"), http_client=http, clock=clock,
                    _task_sandbox=configured_task_sandbox(), products=products) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://brain.test") as api:
                    yield api, kernel, host


def _stage2_read_composition(patch):
    """Explicit historical kernel composition; never a product fallback: the notes and the draft check are the native READ
    forms that fold the conversation (`agentogami.testing.brain_history_tools`), the research tools are the brain's own."""
    from brain import kernel
    from agentogami.testing import brain_history_tools
    brain_history_tools.install(patch, kernel)
    for name in ("record_connection_need", "test_connection", "introspect_database"):
        # Keep attribute insertion order: deleting/restoring a declaration
        # would reorder the later packaged inventory and its static prompt.
        if hasattr(kernel, name):
            patch.setattr(kernel, name, None)


async def _start(api, session, prompt="design it", name="alice", *, request_key=None):
    return await api.post(f"/api/sessions/{session}/runs", headers=_headers(name),
                          json={"input": prompt, "request_key": request_key or new_id("request")})


async def _execute(kernel, run_id):
    [lease] = await kernel.runtime.claim(new_id("worker"), 1)
    assert lease.run_id == run_id
    await kernel.runtime.execute(lease)


def assert_canonical_reopen(brain_api_db, brain_client, tmp_path, monkeypatch):
    from brain.ext.workspace import WorkspaceStore
    from clients.brain.snapshot import _playbook_snapshot, _workspace_snapshot
    workspace = "ws_brain-poison"
    workspaces = tmp_path / "workspaces"
    poisoned = workspaces / "t1" / workspace / "transcripts" / "brain.jsonl"
    poisoned.parent.mkdir(parents=True)
    poisoned.write_text("brain-poison-must-not-be-read: not JSON\n", encoding="utf-8")
    before = _workspace_snapshot(workspaces)
    monkeypatch.setattr(WorkspaceStore, "brain_transcript_path", lambda *_: pytest.fail("brain looked up legacy JSONL"))
    # The legacy JSONL store (`agentogami.persistence`) and the legacy `buildspec.build()` no longer exist (05.73): the guard that the
    # brain used neither is now structural. The poisoned file, the path tripwire and the tree snapshot stay.
    first_model = CensusTransport("anthropic", [
        ToolCall("record_needs", {"statements": "Private customer replies"}), Text("first answer")])
    second_model = CensusTransport("anthropic", [
        ToolCall("record_needs", {"statements": "Cheap replies"}), Text("second answer")])
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    session = f"brain:{workspace}"
    async def scenario():
        scope = Scope(client_id=settings.client_id, tenant_id="t1")
        async with _serving(settings, brain_client, first_model) as (api, kernel, host):
            response = await _start(api, session, "My shop sells tea")
            assert response.status_code == 202
            first = response.json()["run_id"]
            await _execute(kernel, first)
            assert (await api.get(f"/api/runs/{first}", headers=_headers())).json()["status"] == "completed"
            first_census = await model_census(host.units, scope, first, first_model)
        playbooks = _playbook_snapshot(workspaces)
        assert playbooks, "the host's start keeps its playbooks"
        # Neither an engine nor its run-local notes survives this reopen.
        async with _serving(settings, brain_client, second_model) as (api, kernel, host):
            response = await _start(api, session, "Continue from my needs")
            assert response.status_code == 202
            second = response.json()["run_id"]
            await _execute(kernel, second)
            second_census = await model_census(host.units, scope, second, second_model)
            # Match each real HTTP attempt, then its one settlement event, to its
            # durable reservation. Reopening must neither lose nor double charge.
            attempt_ids = []
            for run_id, census in ((first, first_census), (second, second_census)):
                assert len(census.http_requests) == len(census.attempts) == 2, census.summary()
                assert census.mismatches() == [], census.summary()
                assert all(attempt.actual is not None and attempt.actual.amount == 1000
                           and attempt.held.amount == 0 for attempt in census.attempts)
                ids = [attempt.attempt_id for attempt in census.attempts]
                attempt_ids.extend(ids)
                rows = await fetch(host, "SELECT client_id, tenant_id, principal, status FROM runs WHERE run_id=:r", r=run_id)
                assert len(rows) == 1 and rows[0]["status"] == "completed"
                assert (rows[0]["client_id"], rows[0]["tenant_id"], rows[0]["principal"]["subject_id"]) == (settings.client_id, "t1", "u1")
                settled = await fetch(host, "SELECT client_id, tenant_id, attempt_id, payload FROM outbox_events "
                                     "WHERE run_id=:r AND type='attempt.settled'", r=run_id)
                assert len(settled) == 2 and {row["attempt_id"] for row in settled} == set(ids)
                assert all((row["client_id"], row["tenant_id"], row["payload"]["actual"]) ==
                           (settings.client_id, "t1", 1000) for row in settled)
                [budget] = await fetch(host, "SELECT settled, held, model_requests FROM budget_scopes "
                                      "WHERE client_id=:c AND tenant_id='t1' AND kind='root_run' AND key=:r",
                                      c=settings.client_id, r=run_id)
                assert budget == {"settled": 2000, "held": 0, "model_requests": 2}
            assert len(set(attempt_ids)) == 4
            days = await fetch(host, "SELECT client_id, tenant_id, key, settled, held, model_requests FROM budget_scopes "
                               "WHERE client_id=:c AND kind='principal'", c=settings.client_id)
            assert days == [{"client_id": settings.client_id, "tenant_id": "t1", "key": principal_key("t1", "u1"),
                             "settled": 4000, "held": 0, "model_requests": 4}]
            async with host.engine.connect() as connection:
                # Run IDs are random; retrieve in canonical run order, not lexical order.
                per_run = []
                for run_id in (first, second):
                    found = await connection.execute(text("SELECT payload FROM messages WHERE run_id=:r ORDER BY idx"), {"r": run_id})
                    per_run.extend(row.payload for row in found)
            assert _playbook_snapshot(workspaces) == playbooks, 'the reopen wrote the kept playbooks again'
            return ModelMessagesTypeAdapter.validate_json(json.dumps(per_run))
    messages = run_async(scenario())
    assert brain_state(messages).needs == "- [S1] Private customer replies\n- [S2] Cheap replies"
    bodies = [json.loads(request.body) for model in (first_model, second_model) for request in model.requests]
    assert len(bodies) == 4
    assert all(body["max_tokens"] == 32_000 for body in bodies), "the configured brain reply cap did not reach the wire"
    assert "My shop sells tea" in json.dumps(bodies[2]["messages"])
    assert "first answer" in json.dumps(bodies[2]["messages"])
    # p11 sends the notes in the per-turn text of the client's message. p12 (the default since 2026-11-19) sends them once, from the
    # workspace's records, as the host's own block (tests/hosts/test_brain_tail_resume.py); this workspace id is a bare path with
    # no registered workspace, so p12 has no records to send. The history's own replay (above) holds at both.
    from brain import tool_text
    if tool_text.PROMPT not in tool_text.P12_SURFACE:
        assert "[S1] Private customer replies" in json.dumps(bodies[2]["messages"])
        assert "[S2] Cheap replies" in json.dumps(bodies[3]["messages"])
    assert "brain-poison" not in json.dumps(bodies)
    assert _workspace_snapshot(workspaces) == before
    assert [part.content for message in messages for part in message.parts
            if isinstance(part, (UserPromptPart, TextPart))] == [
                "My shop sells tea", "first answer", "Continue from my needs", "second answer"]
    return messages, bodies


@pytest.mark.postgres
def test_asgi_brain_reopens_canonical_notes_without_reading_or_creating_jsonl(brain_api_db, brain_client, tmp_path, monkeypatch):
    assert_canonical_reopen(brain_api_db, brain_client, tmp_path, monkeypatch)


@pytest.mark.postgres
def test_asgi_brain_guessed_workspace_session_grants_no_other_subject_or_tenant_history(brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    session = "brain:ws_guessed"
    model = CensusTransport("anthropic", [Text("private alice answer"), Text("fresh carol answer")])
    async def scenario():
        async with _serving(settings, brain_client, model) as (api, kernel, host):
            first = (await _start(api, session, "Alice private shop")).json()["run_id"]
            await _execute(kernel, first)
            bob = await _start(api, session, "guessed workspace", "bob")
            carol_read = await api.get(f"/api/runs/{first}", headers=_headers("carol"))
            carol = await _start(api, session, "Carol fresh shop", "carol")
            assert carol.status_code == 202
            await _execute(kernel, carol.json()["run_id"])
            return bob, carol_read
    bob, carol_read = run_async(scenario())
    assert (bob.status_code, bob.json()) == (404, {"detail": "not found"})
    assert carol_read.status_code == 404
    bodies = [json.loads(request.body) for request in model.requests]
    assert len(bodies) == 2 and "Alice private" not in json.dumps(bodies[1])
    assert "private alice answer" not in json.dumps(bodies[1])


class _Hanging(httpx.AsyncBaseTransport):
    def __init__(self):
        self.reached = asyncio.Event()
    async def handle_async_request(self, request):
        self.reached.set()
        await asyncio.Event().wait()
        raise AssertionError("a hanging model answered")


def assert_busy_and_cancel(brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    session = "brain:ws_busy"
    async def scenario():
        model = _Hanging()
        async with _serving(settings, brain_client, model) as (api, kernel, host):
            run_id = (await _start(api, session)).json()["run_id"]
            execution = asyncio.create_task(_execute(kernel, run_id))
            try:
                await asyncio.wait_for(model.reached.wait(), 10)
                busy = await _start(api, session)
                guessed = await _start(api, session, name="bob")
                cancel = await api.post(f"/api/runs/{run_id}/cancel", headers=_headers())
                [ended] = await asyncio.wait_for(asyncio.gather(execution, return_exceptions=True), 10)
                assert isinstance(ended, asyncio.CancelledError)
                result = await api.get(f"/api/runs/{run_id}", headers=_headers())
                return run_id, busy, guessed, cancel, result
            finally:
                if not execution.done():
                    execution.cancel()
                    await asyncio.gather(execution, return_exceptions=True)
    run_id, busy, guessed, cancel, result = run_async(scenario())
    assert (busy.status_code, busy.json()) == (409, {"kind": "session_busy", "active_run_id": run_id, "status": "running"})
    assert guessed.status_code == 404 and run_id not in guessed.text
    assert cancel.status_code == 202 and result.json()["status"] == "cancelled"


@pytest.mark.postgres
def test_asgi_brain_busy_names_existing_run_and_cancel_uses_the_runtime(brain_api_db, brain_client, tmp_path):
    assert_busy_and_cancel(brain_api_db, brain_client, tmp_path)


def assert_settlement_failure_is_not_committed(brain_api_db, brain_client, tmp_path):
    """A real received answer cannot become a saved answer with the store down."""
    with PgOutage(brain_api_db.url) as proxy:
        settings = dataclasses.replace(settings_for(brain_api_db, tmp_path, brain_client),
                                       database_url=proxy.url.render_as_string(hide_password=False))

        class CutAfterResponse(CensusTransport):
            async def handle_async_request(self, request):
                response = await super().handle_async_request(request)
                proxy.cut()
                return response

        model = CutAfterResponse("anthropic", [Text("received but not committed")])

        async def scenario():
            async with _serving(settings, brain_client, model) as (api, kernel, host):
                run_id = (await _start(api, "brain:ws_settlement-down")).json()["run_id"]
                try:
                    with pytest.raises(StateUnavailable) as caught:
                        await _execute(kernel, run_id)
                    assert caught.value.commit_unknown is False
                finally:
                    proxy.restore()
                result = (await api.get(f"/api/runs/{run_id}", headers=_headers())).json()
                assert result["status"] == "running" and result["output"] is None
                census = await model_census(host.units, Scope(client_id=settings.client_id, tenant_id="t1"), run_id, model)
                assert len(census.http_requests) == len(census.attempts) == 1, census.summary()
                assert census.mismatches() == [], census.summary()
                [attempt] = census.attempts
                assert attempt.actual is None and attempt.held.amount > 0
                events = await fetch(host, "SELECT type FROM outbox_events WHERE run_id=:r ORDER BY seq", r=run_id)
                assert "attempt.settled" not in [row["type"] for row in events]
                assert "run.completed" not in [row["type"] for row in events]
                rows = await fetch(host, "SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=run_id)
                assert "received but not committed" not in json.dumps(rows)
                [budget] = await fetch(host, "SELECT settled, held, model_requests FROM budget_scopes "
                                      "WHERE client_id=:c AND tenant_id='t1' AND kind='root_run' AND key=:r",
                                      c=settings.client_id, r=run_id)
                assert budget == {"settled": 0, "held": attempt.held.amount, "model_requests": 1}
        run_async(scenario())


def assert_start_ack_loss_is_idempotent(brain_api_db, brain_client, tmp_path):
    """The actual admission COMMIT lands; its lost reply never burns a new run."""
    with PgOutage(brain_api_db.url) as proxy:
        settings = dataclasses.replace(settings_for(brain_api_db, tmp_path, brain_client),
                                       database_url=proxy.url.render_as_string(hide_password=False))
        model = CensusTransport("anthropic", [Text("exactly one answer")])
        key = new_id("lost-ack")
        async def scenario():
            async with _serving(settings, brain_client, model) as (api, kernel, host):
                proxy.cut_during_commit("INSERT INTO runs ", landed=True)
                lost = await _start(api, "brain:ws_ack", request_key=key)
                assert (lost.status_code, lost.json()) == (503, {"detail": "durable state is unavailable"})
                rows = await fetch(host, "SELECT run_id, status, input FROM runs WHERE client_id=:c", c=settings.client_id)
                assert len(rows) == 1 and rows[0]["status"] == "admitted" and rows[0]["input"] == "design it"
                run_id = rows[0]["run_id"]
                assert model.requests == []
                replay = await _start(api, "brain:ws_ack", request_key=key)
                assert (replay.status_code, replay.json()) == (202, {"run_id": run_id})
                await _execute(kernel, run_id)
                replay = await _start(api, "brain:ws_ack", request_key=key)
                assert (replay.status_code, replay.json()) == (202, {"run_id": run_id})
                assert len(await fetch(host, "SELECT run_id FROM runs WHERE client_id=:c", c=settings.client_id)) == 1
                census = await model_census(host.units, Scope(client_id=settings.client_id, tenant_id="t1"), run_id, model)
                assert len(census.http_requests) == len(census.attempts) == 1 and not census.mismatches()
                [attempt] = census.attempts
                assert attempt.actual.amount == 1000 and attempt.held.amount == 0
                events = await fetch(host, "SELECT type FROM outbox_events WHERE run_id=:r", r=run_id)
                assert [row["type"] for row in events].count("attempt.settled") == 1
                assert [row["type"] for row in events].count("run.completed") == 1
        run_async(scenario())


def assert_active_attempt_settles_once(brain_api_db, brain_client, tmp_path):
    """A caller stops waiting; the existing asynchronous worker still owns its run."""
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    async def scenario():
        reached, release = asyncio.Event(), asyncio.Event()
        async def slow(_request):
            reached.set()
            await release.wait()
            return Text("eventually accounted")
        model = CensusTransport("anthropic", [slow])
        async with _serving(settings, brain_client, model) as (api, kernel, host):
            run_id = (await _start(api, "brain:ws_wait")).json()["run_id"]
            execution = asyncio.create_task(_execute(kernel, run_id))
            try:
                await asyncio.wait_for(reached.wait(), 10)
                done, pending = await asyncio.wait({execution}, timeout=0.01)
                assert not done and pending == {execution}
                busy = await _start(api, "brain:ws_wait")
                assert (busy.status_code, busy.json()) == (409, {
                    "kind": "session_busy", "active_run_id": run_id, "status": "running"})
                before = await model_census(host.units, Scope(client_id=settings.client_id, tenant_id="t1"), run_id, model)
                assert len(before.http_requests) == len(before.attempts) == 1 and not before.mismatches()
                assert before.attempts[0].actual is None and before.attempts[0].held.amount > 0
                release.set()
                await asyncio.wait_for(execution, 10)
                result = (await api.get(f"/api/runs/{run_id}", headers=_headers())).json()
                assert (result["status"], result["output"]) == ("completed", "eventually accounted")
                after = await model_census(host.units, Scope(client_id=settings.client_id, tenant_id="t1"), run_id, model)
                assert len(after.http_requests) == len(after.attempts) == 1 and not after.mismatches()
                [attempt] = after.attempts
                assert attempt.attempt_id == before.attempts[0].attempt_id
                assert attempt.actual.amount == 1000 and attempt.held.amount == 0
                events = await fetch(host, "SELECT type FROM outbox_events WHERE run_id=:r", r=run_id)
                assert [row["type"] for row in events].count("attempt.settled") == 1
                assert [row["type"] for row in events].count("run.completed") == 1
            finally:
                release.set()
                if not execution.done():
                    execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
    run_async(scenario())


def assert_deadline_stops_brain(brain_api_db, brain_client, tmp_path):
    path = brain_client / "agent.yaml"
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    spec["limits"]["per_run"]["deadline"] = "10s"
    path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    clock = HarnessClock(datetime.now(timezone.utc))
    async def crossed(_request):
        clock.advance(11)
        return ToolCall("record_needs", {"statements": "never admitted after deadline"}, text="partial work")
    model = CensusTransport("anthropic", [crossed, Text("next run answered")])
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    async def scenario():
        async with _serving(settings, brain_client, model, clock=clock) as (api, kernel, host):
            run_id = (await _start(api, "brain:ws_deadline")).json()["run_id"]
            await _execute(kernel, run_id)
            result = (await api.get(f"/api/runs/{run_id}", headers=_headers())).json()
            assert (result["status"], result["limit_reason"], result["output"], result["partial"]) == (
                "limit_reached", "deadline", "partial work", "partial work")
            assert len(model.requests) == 1
            rows = await fetch(host, "SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=run_id)
            messages = ModelMessagesTypeAdapter.validate_json(json.dumps([row["payload"] for row in rows]))
            assert brain_state(messages).needs == ""
            next_id = (await _start(api, "brain:ws_deadline", "again")).json()["run_id"]
            assert next_id != run_id
            await _execute(kernel, next_id)
            assert (await api.get(f"/api/runs/{next_id}", headers=_headers())).json()["output"] == "next run answered"
            assert len(model.requests) == 2
    run_async(scenario())


def assert_cancel_keeps_partial_and_accounting(brain_api_db, brain_client, tmp_path):
    """Completed requests settle; an interrupted request stays held.

    Port of the original wrap-up cancellation invariant through the actual brain.
    The kernel has no wrap-up call; cancel the fourth working request instead.
    """
    path = brain_client / "agent.yaml"
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    spec["budget"]["per_deployment_day"] = "5.000000"
    path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    async def scenario():
        reached = asyncio.Event()
        async def silent(_request):
            reached.set()
            await asyncio.Event().wait()
        model = CensusTransport("anthropic", [
            *(ToolCall("record_needs", {"statements": f"Need {number}"}, text=f"saved work {number}")
              for number in (1, 2, 3)), silent])
        async with _serving(settings, brain_client, model) as (api, kernel, host):
            run_id = (await _start(api, "brain:ws_cancel_partial")).json()["run_id"]
            execution = asyncio.create_task(_execute(kernel, run_id))
            try:
                await asyncio.wait_for(reached.wait(), 10)
                assert (await api.post(f"/api/runs/{run_id}/cancel", headers=_headers())).status_code == 202
                [ended] = await asyncio.wait_for(asyncio.gather(execution, return_exceptions=True), 10)
                assert isinstance(ended, asyncio.CancelledError)
                result = (await api.get(f"/api/runs/{run_id}", headers=_headers())).json()
                assert (result["status"], result["partial"], result["output"]) == (
                    "cancelled", "saved work 3", "saved work 3")
                scope = Scope(client_id=settings.client_id, tenant_id="t1")
                census = await model_census(host.units, scope, run_id, model)
                assert len(census.http_requests) == len(census.attempts) == 4 and not census.mismatches()
                paid = [attempt for attempt in census.attempts if attempt.actual is not None]
                cut = [attempt for attempt in census.attempts if attempt.actual is None]
                assert len(paid) == 3 and all(attempt.actual.amount == 1000 and attempt.held.amount == 0 for attempt in paid)
                assert len(cut) == 1 and cut[0].held.amount == cut[0].reserved.amount > 0
                budgets = await fetch(host, "SELECT kind, tenant_id, settled, held, model_requests FROM budget_scopes "
                    "WHERE client_id=:c", c=settings.client_id)
                assert {row["kind"] for row in budgets} == {"root_run", "deployment", "principal"}
                assert all(row["tenant_id"] == ("*" if row["kind"] == "deployment" else "t1") for row in budgets)
                assert all((row["settled"], row["held"], row["model_requests"]) ==
                           (3000, cut[0].held.amount, 4) for row in budgets)
                events = await fetch(host, "SELECT attempt_id FROM outbox_events "
                    "WHERE run_id=:r AND type='attempt.settled'", r=run_id)
                assert len(events) == 3 and {row["attempt_id"] for row in events} == {attempt.attempt_id for attempt in paid}
                rows = await fetch(host, "SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=run_id)
                messages = ModelMessagesTypeAdapter.validate_json(json.dumps([row["payload"] for row in rows]))
                assert brain_state(messages).needs == "- [S1] Need 1\n- [S2] Need 2\n- [S3] Need 3"
                next_id = (await _start(api, "brain:ws_cancel_partial", "again")).json()["run_id"]
                assert next_id != run_id and len(model.requests) == 4
                assert (await api.get(f"/api/runs/{next_id}", headers=_headers())).json()["status"] == "admitted"
            finally:
                if not execution.done():
                    execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
    run_async(scenario())


def assert_unknown_usage_holds_brain_budget(brain_api_db, brain_client, tmp_path):
    """Unknown usage stays charged as a hold, including after cancellation."""
    path = brain_client / "deploy" / "dev.yaml"
    deploy = yaml.safe_load(path.read_text(encoding="utf-8"))
    deploy["budget"]["principal_day"]["amount"] = 1
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    async def scenario():
        reached = asyncio.Event()
        async def silent(_request):
            reached.set()
            await asyncio.Event().wait()
        model = CensusTransport("anthropic", [silent])
        async with _serving(settings, brain_client, model) as (api, kernel, host):
            run_id = (await _start(api, "brain:ws_held")).json()["run_id"]
            execution = asyncio.create_task(_execute(kernel, run_id))
            try:
                await asyncio.wait_for(reached.wait(), 10)
                busy = await _start(api, "brain:ws_held")
                assert (busy.status_code, busy.json()) == (409, {
                    "kind": "session_busy", "active_run_id": run_id, "status": "running"})
                assert (await api.post(f"/api/runs/{run_id}/cancel", headers=_headers())).status_code == 202
                [ended] = await asyncio.wait_for(asyncio.gather(execution, return_exceptions=True), 10)
                assert isinstance(ended, asyncio.CancelledError)
                assert (await api.get(f"/api/runs/{run_id}", headers=_headers())).json()["status"] == "cancelled"
                census = await model_census(host.units, Scope(client_id=settings.client_id, tenant_id="t1"), run_id, model)
                assert len(census.http_requests) == len(census.attempts) == 1 and not census.mismatches()
                [attempt] = census.attempts
                assert attempt.actual is None and attempt.held.amount > 1
                [principal] = await fetch(host, "SELECT settled, held FROM budget_scopes "
                                         "WHERE client_id=:c AND tenant_id='t1' AND kind='principal'",
                                         c=settings.client_id)
                assert principal == {"settled": 0, "held": attempt.held.amount}
                assert await fetch(host, "SELECT type FROM outbox_events WHERE run_id=:r AND type='attempt.settled'", r=run_id) == []
            finally:
                if not execution.done():
                    execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
        refused_model = CensusTransport("anthropic", [Text("must not bypass the hold")])
        async with _serving(settings, brain_client, refused_model) as (api, kernel, _host):
            refused_id = (await _start(api, "brain:ws_held", "overlap after cancel")).json()["run_id"]
            await _execute(kernel, refused_id)
            result = (await api.get(f"/api/runs/{refused_id}", headers=_headers())).json()
            assert (result["status"], result["limit_reason"]) == ("limit_reached", "budget")
            assert refused_model.requests == []
        other_model = CensusTransport("anthropic", [Text("another tenant progresses")])
        async with _serving(settings, brain_client, other_model) as (api, kernel, host):
            other_id = (await _start(api, "brain:ws_held", name="carol")).json()["run_id"]
            await _execute(kernel, other_id)
            result = (await api.get(f"/api/runs/{other_id}", headers=_headers("carol"))).json()
            assert (result["status"], result["output"]) == ("completed", "another tenant progresses")
            other = await model_census(host.units, Scope(client_id=settings.client_id, tenant_id="t2"), other_id, other_model)
            assert len(other.http_requests) == len(other.attempts) == 1 and not other.mismatches()
            assert other.attempts[0].actual.amount == 1000 and other.attempts[0].held.amount == 0
            [held] = await fetch(host, "SELECT settled, held FROM budget_scopes "
                                "WHERE client_id=:c AND tenant_id='t1' AND kind='principal'", c=settings.client_id)
            assert held == principal
    run_async(scenario())


def assert_active_research_wiring(brain_api_db, brain_client, tmp_path):
    from brain.ext.research import ResearchStore
    pack = REPO / "tests" / "fixtures" / "research" / "pack-b14-budgets.js"
    snapshot = "610e405cf3707e32"
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    from brain import tool_text
    opened = []   # The research reads stay offered at p13
    model = CensusTransport("anthropic", [Text("no research loaded"), *opened,
        ToolCall("research_read", {"ref": "topic:budgets"}), Text("read the active research")])
    async def scenario():
        async with _serving(settings, brain_client, model) as (api, kernel, host):
            first = (await _start(api, "brain:ws_pack")).json()["run_id"]
            await _execute(kernel, first)
            ResearchStore(tmp_path / "workspaces" / ".platform").copy_in(pack, snapshot)
            second = (await _start(api, "brain:ws_pack", "read budgets")).json()["run_id"]
            await _execute(kernel, second)
            rows = await fetch(host, "SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=second)
            messages = ModelMessagesTypeAdapter.validate_json(json.dumps([row["payload"] for row in rows]))
            results = [part for message in messages for part in message.parts
                       if isinstance(part, ToolReturnPart) and part.tool_name == "research_read"]
            assert len(results) == 1 and snapshot in results[0].content
            assert len(await fetch(host, "SELECT type FROM outbox_events WHERE run_id=:r AND type='tool.audited'", r=second)) == 1 + len(opened)
    run_async(scenario())
    bodies = [json.loads(request.body) for request in model.requests]
    assert len(bodies) == 3 + len(opened)
    assert snapshot not in json.dumps(bodies[0]) and "Research snapshot" not in json.dumps(bodies[0])
    assert snapshot in json.dumps(bodies[1]["messages"]) and "cite the id" in json.dumps(bodies[1]["messages"])
    assert all(body["system"] == bodies[0]["system"] for body in bodies)
    names = {tool["name"] for tool in bodies[1 + len(opened)]["tools"]}
    assert {"research_read", "research_search", "research_compare", "research_what_is_built"} <= names
    assert not {"propose_spec", "propose_enhancement", "write_file", "run_agent_test"} & names


def assert_adr_survives_three_opens(brain_api_db, brain_client, tmp_path, snapshot):
    from test_fr_or2_restart_keeps_checks import NEED, READ_R1, TIED, _check
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    models = [CensusTransport("anthropic", [
        *(ToolCall(name, args) for name, args in (NEED, READ_R1, TIED, _check(snapshot))), Text("paused 1")]),
        *[CensusTransport("anthropic", [ToolCall(*READ_R1), ToolCall(*_check(snapshot)), Text(f"paused {phase}")])
          for phase in (2, 3)]]
    async def scenario():
        all_messages = []
        for phase, model in enumerate(models, 1):
            async with _serving(settings, brain_client, model) as (api, kernel, host):
                run_id = (await _start(api, "brain:ws_adr", f"continue {phase}")).json()["run_id"]
                await _execute(kernel, run_id)
                rows = await fetch(host, "SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=run_id)
                messages = ModelMessagesTypeAdapter.validate_json(json.dumps([row["payload"] for row in rows]))
                [checked] = [json.loads(part.content) for message in messages for part in message.parts
                             if isinstance(part, ToolReturnPart) and part.tool_name == "check_spec"]
                # The ADR's left-out line holds no check any more (tests/test_he_fix_left_out.py); what must
                # survive each reopen is the note itself and the same answer from the same history.
                assert checked["ok"] and checked["refusals"] == [], checked
                all_messages.extend(messages)
        return all_messages
    messages = run_async(scenario())
    calls = [part for message in messages for part in message.parts if isinstance(part, ToolCallPart)]
    assert [call.tool_name for call in calls].count("write_adr") == 1
    assert len({call.tool_call_id for call in calls}) == len(calls)
    state = brain_state(messages)
    assert state.needs == "- [S1] Remind me what is left after each job" and len(state.adrs) == 1
    assert all("planning_tools" in json.dumps(json.loads(model.requests[0].body)["messages"]) for model in models[1:])


@pytest.mark.postgres
def test_asgi_brain_corrupted_messages_refuse_before_any_new_model_request(brain_api_db, brain_client, tmp_path):
    from clients.brain.test_check_spec import _tables
    from wiring_harness import eventually

    settings = settings_for(brain_api_db, tmp_path, brain_client)
    model = CensusTransport("anthropic", [Text("first answer"), Text("must never answer")])
    async def scenario():
        async with _serving(settings, brain_client, model) as (api, kernel, host):
            session = "brain:ws_corrupt"
            first = (await _start(api, session)).json()["run_id"]
            await _execute(kernel, first)
            async with host.engine.begin() as connection:
                await connection.execute(text(
                    "INSERT INTO messages (client_id, tenant_id, run_id, idx, session_id, segment_id, payload, sdk_version) "
                    "SELECT client_id, tenant_id, run_id, (SELECT MAX(idx)+1 FROM messages WHERE run_id=:r), "
                    "session_id, segment_id, CAST(:bad AS jsonb), '9.0.0' FROM messages WHERE run_id=:r AND idx=0"),
                                         {"bad": json.dumps({"kind": "unreadable-private-history"}), "r": first})
            async def exported():
                [row] = await fetch(host, "SELECT count(*) AS pending FROM outbox_events "
                                   "WHERE client_id=:c AND exported_at IS NULL", c=settings.client_id)
                return row["pending"] == 0
            await eventually(exported, "first turn events to be relayed")
            before = await _tables(host)
            refused = await _start(api, session)
            assert (refused.status_code, refused.json()) == (409, {"kind": "incompatible_contract"})
            assert await _tables(host) == before, "corrupt history admission changed durable state"
            assert not await kernel.runtime.claim(new_id("empty-worker"), 1)
            return refused
    result = run_async(scenario())
    assert "unreadable-private-history" not in result.text and "9.0.0" not in result.text
    assert len(model.requests) == 1, "corrupt history was replaced with empty memory"


@pytest.mark.postgres
def test_asgi_brain_unavailable_durable_history_is_503_never_empty_memory(brain_api_db, brain_client, tmp_path):
    with PgOutage(brain_api_db.url) as proxy:
        settings = dataclasses.replace(settings_for(brain_api_db, tmp_path, brain_client),
                                       database_url=proxy.url.render_as_string(hide_password=False))
        model = CensusTransport("anthropic", [Text("private first answer")])
        async def scenario():
            async with _serving(settings, brain_client, model) as (api, kernel, host):
                session = "brain:ws_outage"
                first = (await _start(api, session)).json()["run_id"]
                await _execute(kernel, first)
                with proxy.outage():
                    return await _start(api, session, "continue")
        refused = run_async(scenario())
    assert (refused.status_code, refused.json()) == (503, {"detail": "durable state is unavailable"})
    assert len(model.requests) == 1 and "private first" not in refused.text


def test_brain_legacy_host_module_and_export_are_retired():
    import importlib.util
    import brain as brain
    assert not hasattr(brain, "BrainHost"), "legacy brain still exported"
    assert importlib.util.find_spec("brain.host") is None, "legacy turn engine still exists"


@pytest.mark.postgres
def test_documented_brain_host_main_loads_temporary_client_and_serves_a_real_run(
    brain_api_db, brain_client, tmp_path, tmp_path_factory, monkeypatch, caplog,
):
    """The `python -m agentogami.hosts` entry point loads the folder, validates it,
    resolves fake references and serves the real API/worker. Only the model
    transport and the host's stop signal are supplied by the test."""
    model = CensusTransport("anthropic", [Text("the kernel brain answered")])
    monkeypatch.setenv("WORKSPACES_DIR", str(tmp_path_factory.mktemp("bme") / "w"))
    environment = {
        "AGENTOGAMI_CLIENT_ROOT": str(brain_client), "AGENTOGAMI_CLIENT_ID": new_id("entry-brain"),
        "AGENTOGAMI_ENV": "dev", "AGENTOGAMI_DATABASE_URL": brain_api_db.url.render_as_string(hide_password=False),
        "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "entry-artifacts"),
        "AGENTOGAMI_BIND": "127.0.0.1", "AGENTOGAMI_PORT": "0",
        'AGENTOGAMI_TASK_SANDBOX_CONFIG':str(brain_client.parent/'task-sandbox.json'),
        **_secret_values(),
    }
    observed = []
    async def controlled_run(settings, client, secrets, *, _task_sandbox=None):
        assert _task_sandbox is not None, 'ordinary startup must retain its explicit host backend'
        from agentogami.hosts.brain import host_brain_deps
        client_deps = await host_brain_deps(settings, client, secrets)
        stop = asyncio.Event()
        async with httpx.AsyncClient(transport=model) as provider:
            task = asyncio.create_task(host_main.serve(settings, stop, secrets=secrets,
                database_ref=client.deploy.state.postgres_dsn,
                kernel=kernel_factory(client, http_client=provider, client_deps=client_deps,_task_sandbox=_task_sandbox)))
            try:
                deadline = asyncio.get_running_loop().time() + 20
                base = None
                while base is None:
                    assert not task.done(), "host stopped before serving"
                    assert asyncio.get_running_loop().time() < deadline, "host never became ready"
                    for record in caplog.records:
                        match = re.search(r"API on (http://127\.0\.0\.1:\d+)$", record.getMessage())
                        if match:
                            base = match.group(1)
                    if base is None:
                        await asyncio.sleep(0.02)
                async with httpx.AsyncClient(base_url=base, trust_env=False) as api:
                    created = await api.post("/api/workspaces", headers=_headers(), json={})
                    assert created.status_code == 201, created.text
                    started = await _start(api, f"brain:{created.json()['workspace_id']}", "Hello kernel brain")
                    assert started.status_code == 202
                    run_id = started.json()["run_id"]
                    while True:
                        result = await api.get(f"/api/runs/{run_id}", headers=_headers())
                        assert result.status_code == 200
                        if result.json()["status"] == "completed":
                            observed.append(result.json())
                            break
                        assert asyncio.get_running_loop().time() < deadline, "worker never completed the brain turn"
                        await asyncio.sleep(0.02)
            finally:
                stop.set()
                await asyncio.wait_for(task, 20)
    monkeypatch.setattr(host_main, "_run", controlled_run)
    with caplog.at_level(logging.INFO, logger="agentogami.hosts"):
        assert host_main.main(environment) == 0
    assert len(observed) == len(model.requests) == 1
    assert "the kernel brain answered" in json.dumps(observed[0])
    assert not list(tmp_path.rglob("brain.jsonl"))


@pytest.mark.parametrize("factory", [None, object()], ids=["missing", "not-callable"])
def test_brain_host_entrypoint_refuses_invalid_act_factory_before_start(
    brain_client, monkeypatch, capsys, factory,
):
    """ACT's real construction plan is required before any database or model."""
    from agentogami.hosts import requirements
    trusted = requirements.act_requirements()
    monkeypatch.setattr(requirements, "act_requirements", lambda: dataclasses.replace(
        trusted, approval_endpoint=factory))
    monkeypatch.setattr(host_main, "_run", lambda *_: pytest.fail("invalid ACT host started"))
    assert load_client(brain_client, "dev").spec.profile.value == "operator"
    assert host_main.main({"AGENTOGAMI_CLIENT_ROOT": str(brain_client), "AGENTOGAMI_ENV": "dev",
                           "AGENTOGAMI_CLIENT_ID": "invalid-act-host",
                           'AGENTOGAMI_TASK_SANDBOX_CONFIG':str(brain_client.parent/'task-sandbox.json')}) == 2
    error = capsys.readouterr().err
    assert "profile.requires.approval-endpoint" in error
    assert "profile.requires.postgres" not in error
    assert "profile.requires.scanner" not in error
    assert "profile.requires.operator-queue" not in error

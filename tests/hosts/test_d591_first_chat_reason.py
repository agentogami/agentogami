"""addition B (live uc22 continuation, 2026-11-21): a Go live whose first chat failed told the client only "the first chat failed:
run run_07c5... ended failed". The cause, an HTTP 401 from the model provider for the served agent's key, was in the meter alone, and
the served agent's container and log were gone by then.

Now the first chat's check reads the failed run's own `run.failed` event once (`reason` `provider_auth` for a refused account or
key, and `error`, the class name) and says it: the AI provider did not accept the account or key. A generic failure keeps today's words
plus the bounded error class. The deployer keeps the run id, the class and the reason with the Go live attempt's state, which the client
reads after the container is gone; never a provider's text and never a secret.

1. The chain: a served agent (the real host) whose scripted provider answers 401, a worker, and the real `smoke_chat` reading it through
   the agent's own routes (the chat page itself is the proxy's, so this test answers `/`).
2. The deployer: the attempt's state and the client's live view carry the reason.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from delivery_harness import delivery_client, serving_delivery
from test_api import ALICE, ALICE_TOKEN, api_db, on_the_host  # noqa: F401
from tests.hosts.test_golive import owned  # noqa: F401 (fixture)
from wiring_harness import settings_for

from agentogami.hosts import package
from agentogami.testing.census.models import Error, Text
from agentogami.testing.db import PgSchema
from tests.hosts.test_run_failure_reason_host import working

postgres = pytest.mark.postgres
PROVIDER_SECRET = "sk-provider-said-this-0123456789"   # what a provider might echo: it must never reach the line or the record


def _through(api, loop):
    """`smoke_chat`'s one HTTP call, answered by the served agent's own app (a sync call from the smoke's thread)."""
    def call(method, path, body=None, auth=True):
        if path == "/":
            return 200, "<html>chat page</html>"   # the chat page is the proxy's, not the host's
        headers = {"Authorization": f"Bearer {ALICE_TOKEN}"} if auth else {}
        future = asyncio.run_coroutine_threadsafe(api.client.request(method, path, json=body, headers=headers), loop)
        reply = future.result(timeout=60)
        text = reply.text
        return reply.status_code, (reply.json() if text[:1] in ("{", "[") else text)
    return call


@postgres
@pytest.mark.parametrize(("reply", "words", "kept"), [
    pytest.param(Error(401, f"Invalid API key {PROVIDER_SECRET}", code="authentication_error"),
                 "ended failed: the AI provider did not accept the account or key the agent uses (provider_auth)",
                 {"error": "Fatal", "reason": "provider_auth"}, id="401"),
    pytest.param(Error(400, f"scripted refusal {PROVIDER_SECRET}", code="invalid_request_error"), "ended failed (",
                 {"reason": None}, id="generic"),
])
def test_the_first_chat_names_why_the_served_agent_failed(api_db: PgSchema, tmp_path: Path, reply, words, kept) -> None:
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[reply]) as api:
            async with working(api.kernel):
                facts = {}
                ok, line = await asyncio.to_thread(package.smoke_chat, "http://agent.test", ALICE_TOKEN, wait_s=30,
                                                   facts=facts, _call=_through(api, asyncio.get_running_loop()))
            return ok, line, facts

    ok, line, facts = on_the_host(root, scenario())
    assert ok is False and words in line, line
    assert line.startswith("run run_") and PROVIDER_SECRET not in line and "Invalid API key" not in line
    assert facts["run_id"] in line and all(facts.get(key) == value for key, value in kept.items()), facts
    assert facts["error"] and len(facts["error"]) <= 64 and PROVIDER_SECRET not in json.dumps(facts)


@postgres
def test_a_first_chat_that_completes_reads_no_events(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("Hello.")]) as api:
            async with working(api.kernel):
                facts, seen = {}, []
                inner = _through(api, asyncio.get_running_loop())

                def call(method, path, body=None, auth=True):
                    seen.append(path)
                    return inner(method, path, body, auth)
                ok, line = await asyncio.to_thread(package.smoke_chat, "http://agent.test", ALICE_TOKEN, wait_s=30,
                                                   facts=facts, _call=call)
            return ok, line, facts, seen

    ok, line, facts, seen = on_the_host(root, scenario())
    assert ok is True and facts == {} and not any(path.endswith("/events") for path in seen), (line, seen)


# --- 2. the deployer keeps the reason with the attempt, and the client's live view carries it -------------------------------------

RUN = 'run_' + 'a' * 32


def _failing_smoke(facts_given, line_tail):
    def smoke(base, token, *, wait_s, facts=None):
        if facts is not None:
            facts.update(facts_given)
        return False, f'run {RUN} ended failed{line_tail}'
    return smoke


def _internal_serve(tmp_path, monkeypatch, smoke):
    from tests.hosts.test_golive_deployer import deployer_of, enqueue, export_zip, state
    monkeypatch.setattr(package, 'smoke_chat', smoke)
    deployer = deployer_of(tmp_path, smoke_chat=True)
    enqueue(deployer, audience='internal', data=export_zip(audience='internal'))
    deployer.tick()
    return state(deployer)


def test_a_refused_provider_key_on_the_first_chat_is_named_and_kept_with_the_attempt(tmp_path, monkeypatch):
    from agentogami.hosts.golive_spool import FirstChat
    failed = _internal_serve(tmp_path, monkeypatch, _failing_smoke(
        {'run_id': RUN, 'error': 'Fatal', 'reason': 'provider_auth'}, ': ' + package.PROVIDER_AUTH_WORDS))
    assert failed.status == 'failed', failed
    assert failed.reason == f'the first chat failed: run {RUN} ended failed: {package.PROVIDER_AUTH_WORDS}'
    assert failed.first_chat == FirstChat(run_id=RUN, error='Fatal', reason='provider_auth')


def test_a_generic_first_chat_failure_keeps_its_words_and_only_a_class_name(tmp_path, monkeypatch):
    failed = _internal_serve(tmp_path, monkeypatch, _failing_smoke({'run_id': RUN, 'error': 'ModelHTTPError', 'reason': None},
                                                                   ' (ModelHTTPError)'))
    assert failed.reason == f'the first chat failed: run {RUN} ended failed (ModelHTTPError)'
    assert (failed.first_chat.error, failed.first_chat.reason) == ('ModelHTTPError', None)


def test_a_kept_record_holds_names_and_codes_only(tmp_path, monkeypatch):
    """Anything that is not a class name or a fixed code (a provider's sentence, a key) is dropped, and the state is still written."""
    failed = _internal_serve(tmp_path, monkeypatch, _failing_smoke(
        {'run_id': RUN, 'error': f'Invalid API key {PROVIDER_SECRET}', 'reason': 'provider_said_no'}, ''))
    assert failed.status == 'failed' and failed.first_chat is None
    assert PROVIDER_SECRET not in failed.model_dump_json()


def test_the_live_view_names_the_provider_refusal_after_the_container_is_gone(tmp_path, owned):
    from developer_harness import serve_state, write_state
    from agentogami.hosts.golive_spool import FirstChat, request_id_for
    from tests.hosts.test_golive import click, golive_of, run
    from tests.hosts.test_golive_deployer import SPEC
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    rid = request_id_for(wid, click(store, wid, alice)['event_id'])
    reason = f'the first chat failed: run {RUN} ended failed: {package.PROVIDER_AUTH_WORDS}'
    failed = serve_state(wid, spec=SPEC, status='failed', serving=False).model_copy(
        update={'request_id': rid, 'reason': reason, 'first_chat': FirstChat(run_id=RUN, error='Fatal', reason='provider_auth')})
    write_state(tmp_path / 'spool', failed)
    view = run(golive.view(alice, wid, write=False))
    assert (view.status, view.failure_reason) == ('failed', 'provider_auth') and view.reason.startswith(reason)
    # an app older than the field still reads a state with nothing to say: the key is written only when set
    assert 'first_chat' not in serve_state(wid, spec=SPEC, status='failed', serving=False).dump()


@pytest.mark.parametrize(("reason", "words"), [
    pytest.param("byok_key_unavailable", "own provider key", id="own-key"),
    pytest.param("model_settings_refused", "model settings", id="model-settings"),
])
def test_a_first_chat_refused_for_the_owners_key_or_model_settings_names_it_and_points_to_models_and_providers(reason, words):
    events = f'event: run.failed\ndata: {json.dumps({"payload": {"error": "ByokKeyGone", "reason": reason}})}\n\n'
    facts = {}
    line = package._failed_line(lambda method, path, body=None, auth=True: (200, events), RUN, facts)
    assert line.startswith(f"run {RUN} ended failed: ") and words in line and "Models & Providers" in line and reason in line
    assert facts == {"run_id": RUN, "error": "ByokKeyGone", "reason": reason}
